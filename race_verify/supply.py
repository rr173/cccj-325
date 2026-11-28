"""补给调拨：入库、调拨预留与发运、点收结清、站内发放与批号召回。

时间一律使用赛事本地整数秒。所有补给写操作携带操作编号（op_id，幂等）与
当前赛事时间（now，按非递减顺序办理；查询以最近一次成功操作的时间为准）。
每条命令在单个 BEGIN IMMEDIATE 事务内完成「幂等检查 → 时间检查 → 业务处理
→ 记录结果」，并持有进程级锁；发放、发运、点收与召回并发时，库存与履约
结果总能按某一个合法的办理顺序解释，校验失败整体回滚、不留部分变化。

核心规则（详见 README）：
- 入库按站、品种、批号、到期时刻与正整数数量登记；同一品种同一批号跨站
  共用到期时刻与召回状态，召回不可撤销；召回/到期的货仍记账但隔离，
  不得发放或发运；
- 调拨单给出来源站、目的站、品种、数量与保质下限；合格批次的到期时刻
  必须同时严格晚于当前时间与该下限；可分批发运，不够也受理；
- 每单尚需落实量 = 所需数量 − 已按合格货确认的数量 − 当前仍合格的在途量；
- 来源站合格库存按调拨单受理顺序预留（可只预留一部分），后单不能挤掉
  前单可得到的数量；预留不指定批号，每次查询/操作都用最新库存重新分配；
- 发运由服务按「先到期先出、同到期按批号字典序」选批，数量不超过该单
  预留；站内直接发放同样 FEFO 选批，但不能占用任何调拨单的预留；
- 目的站按发运批次分次点收；召回/到期的在途货照实入隔离库存，不计合格
履约；结清时未收到的余量记短缺，不退回来源站。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Callable, Optional

from .database import transaction
from .services import ServiceError

# 进程内串行化：与接驳模块各自独立加锁，配合 BEGIN IMMEDIATE 保证可串行解释。
_LOCK = threading.RLock()


# ---------- 命令框架：幂等 + 时间非递减 + 原子 ----------

def _canonical(content: dict) -> str:
    return json.dumps(content, sort_keys=True, ensure_ascii=False)


def run_command(
    conn: sqlite3.Connection,
    op_id: str,
    kind: str,
    content: dict,
    now: int,
    handler: Callable[[sqlite3.Connection, int], tuple[int, dict]],
) -> tuple[int, dict]:
    """补给写操作统一入口，语义与接驳调度命令一致。

    - 同一 op_id 且内容一致：直接取回首次处理结果（不重算、不改状态）；
    - 同一 op_id 内容不一致：409；
    - 新操作的 now 不得早于上一成功操作；失败整体回滚，op_id 不占用。
    """
    with _LOCK:
        canonical = _canonical(content)
        with transaction(conn):
            row = conn.execute(
                "SELECT kind, content, response, status_code "
                "FROM supply_operations WHERE op_id = ?",
                (op_id,),
            ).fetchone()
            if row is not None:
                if row["kind"] != kind or row["content"] != canonical:
                    raise ServiceError(409, f"操作编号 {op_id} 已存在且内容不一致")
                return row["status_code"], json.loads(row["response"])
            last = conn.execute(
                "SELECT value FROM supply_meta WHERE key = 'last_now'"
            ).fetchone()
            if last is not None and now < last["value"]:
                raise ServiceError(
                    409,
                    f"当前赛事时间 {now} 早于上一操作时间 {last['value']}，"
                    "补给操作须按非递减时间办理",
                )
            status_code, body = handler(conn, now)
            conn.execute(
                """
                INSERT INTO supply_operations
                  (op_id, kind, content, response, status_code, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    op_id,
                    kind,
                    canonical,
                    json.dumps(body, ensure_ascii=False),
                    status_code,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO supply_meta (key, value) VALUES ('last_now', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (now,),
            )
            return status_code, body


# ---------- 基础装载 ----------

def current_now(conn: sqlite3.Connection) -> int:
    """查询基准时间：最近一次成功补给操作的赛事时间；尚无操作时为 0。"""
    row = conn.execute(
        "SELECT value FROM supply_meta WHERE key = 'last_now'"
    ).fetchone()
    return row["value"] if row is not None else 0


def _require_station(conn: sqlite3.Connection, station: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM supply_stations WHERE station = ?", (station,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, f"补给站 {station} 未登记")
    return row


def _get_lot(
    conn: sqlite3.Connection, variety: str, lot_no: str
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM supply_lots WHERE variety = ? AND lot_no = ?",
        (variety, lot_no),
    ).fetchone()


def _require_lot(conn: sqlite3.Connection, variety: str, lot_no: str) -> sqlite3.Row:
    row = _get_lot(conn, variety, lot_no)
    if row is None:
        raise ServiceError(404, f"品种 {variety} 的批号 {lot_no} 不存在")
    return row


def _get_or_create_lot(
    conn: sqlite3.Connection, variety: str, lot_no: str, expiry_at: int, now: int
) -> sqlite3.Row:
    """同品种同批号跨站共用到期时刻：重复登记须给出相同到期时刻。"""
    row = _get_lot(conn, variety, lot_no)
    if row is not None:
        if row["expiry_at"] != expiry_at:
            raise ServiceError(
                409,
                f"批号 {lot_no} 已登记到期时刻 {row['expiry_at']}，"
                f"与本次 {expiry_at} 不一致；同品种同批号跨站共用到期时刻",
            )
        return row
    cur = conn.execute(
        """
        INSERT INTO supply_lots (variety, lot_no, expiry_at, recalled, created_at)
        VALUES (?, ?, ?, 0, ?)
        """,
        (variety, lot_no, expiry_at, now),
    )
    return conn.execute(
        "SELECT * FROM supply_lots WHERE id = ?", (cur.lastrowid,)
    ).fetchone()


def _lot_usable(lot: sqlite3.Row, now: int) -> bool:
    """合格 ⟺ 未召回且到期时刻严格晚于当前时间。"""
    return not lot["recalled"] and lot["expiry_at"] > now


def _apply_stock_delta(
    conn: sqlite3.Connection, station: str, lot_id: int, delta: int
) -> None:
    """在单站单批账目上增减；归零即删行，不足由调用方预先校验。"""
    row = conn.execute(
        "SELECT quantity FROM supply_stock WHERE station = ? AND lot_id = ?",
        (station, lot_id),
    ).fetchone()
    current = row["quantity"] if row is not None else 0
    new_qty = current + delta
    if new_qty < 0:
        raise ServiceError(409, "库存不足")  # 理论上不可达：调用方已校验
    if row is None:
        conn.execute(
            "INSERT INTO supply_stock (station, lot_id, quantity) VALUES (?, ?, ?)",
            (station, lot_id, new_qty),
        )
    elif new_qty == 0:
        conn.execute(
            "DELETE FROM supply_stock WHERE station = ? AND lot_id = ?",
            (station, lot_id),
        )
    else:
        conn.execute(
            "UPDATE supply_stock SET quantity = ? WHERE station = ? AND lot_id = ?",
            (new_qty, station, lot_id),
        )


def _stock_lots(
    conn: sqlite3.Connection, station: str, variety: str
) -> list[sqlite3.Row]:
    """某站某品种全部持批账目（关联批号台账），按 FEFO 次序排列。"""
    return conn.execute(
        """
        SELECT l.id AS lot_id, l.variety, l.lot_no, l.expiry_at, l.recalled,
               s.quantity
        FROM supply_stock s
        JOIN supply_lots l ON l.id = s.lot_id
        WHERE s.station = ? AND l.variety = ? AND s.quantity > 0
        ORDER BY l.expiry_at, l.lot_no, l.id
        """,
        (station, variety),
    ).fetchall()


def _get_transfer(conn: sqlite3.Connection, transfer_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM supply_transfers WHERE id = ?", (transfer_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, f"调拨单 {transfer_id} 不存在")
    return row


# ---------- 履约口径 ----------

def _confirmed_qualified(conn: sqlite3.Connection, transfer_id: int) -> int:
    """已按合格货确认的实收量（点收时刻判定，事后召回/到期不倒扣）。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) AS q "
        "FROM supply_receipts WHERE transfer_id = ? AND qualified = 1",
        (transfer_id,),
    ).fetchone()
    return row["q"]


def _transfer_figures(
    conn: sqlite3.Connection, order: sqlite3.Row, now: int
) -> dict:
    """一张调拨单的履约口径。

    - confirmed_qualified：已按合格货确认的实收量；
    - in_transit_qualified：当前仍合格的在途余量（召回/到期后不再算可用到货，
      但不抹掉仍须点收的货，in_transit_total 仍照实给出）；
    - outstanding：尚需从来源站落实的数量
      = 所需数量 − 合格确认量 − 当前仍合格在途量（不为负）。
    """
    transfer_id = order["id"]
    confirmed = _confirmed_qualified(conn, transfer_id)
    shipments = conn.execute(
        """
        SELECT sh.*, l.expiry_at, l.recalled, l.lot_no
        FROM supply_shipments sh
        JOIN supply_lots l ON l.id = sh.lot_id
        WHERE sh.transfer_id = ?
        """,
        (transfer_id,),
    ).fetchall()
    in_transit_total = 0
    in_transit_qualified = 0
    for sh in shipments:
        remaining = sh["quantity"] - sh["received"]
        in_transit_total += remaining
        if remaining > 0 and not sh["recalled"] and sh["expiry_at"] > now:
            in_transit_qualified += remaining
    outstanding = max(
        0, order["quantity"] - confirmed - in_transit_qualified
    )
    return {
        "confirmed_qualified": confirmed,
        "in_transit_total": in_transit_total,
        "in_transit_qualified": in_transit_qualified,
        "outstanding": outstanding,
    }


# ---------- 预留分配（纯读取计算，不落库；预留不指定批号） ----------

def _allocation_plan(
    conn: sqlite3.Connection, source: str, variety: str, now: int
) -> dict:
    """按受理顺序为来源站该品种的全部未结清调拨单重算预留与选批。

    库存或有效性每次变化后整体重算，因此查询与后续操作永远使用新分配：
    - 按单号升序（受理顺序）逐单处理，后单只能使用前单落实后剩余的库存，
      因此后单不可能挤掉前单可得到的数量；
    - 每单在满足「到期时刻严格晚于当前时间与保质下限」的批次中，按
      FEFO（先到期先出、同到期按批号字典序）取用；
    - 可只预留一部分（库存不够就预留能拿到的量）；
    - 两张单都能保住的量不会因早单曾预留某批而少算：早单先取走最短保质期
      的批次，本身就是把长保质期批次留给高下限后单的最优次序。

    返回：
      reservations: 单号 → 预留总量
      assignments:  单号 → [(lot_id, lot_no, expiry_at, 数量), ...]（FEFO）
      free:         lot_id → 扣除全部预留后的自由合格库存
    """
    orders = conn.execute(
        "SELECT * FROM supply_transfers "
        "WHERE source = ? AND variety = ? AND status = 'open' ORDER BY id",
        (source, variety),
    ).fetchall()
    pool: dict[int, int] = {}
    lot_meta: dict[int, sqlite3.Row] = {}
    for row in _stock_lots(conn, source, variety):
        if row["recalled"] or row["expiry_at"] <= now:
            continue  # 隔离货不得预留或发运
        pool[row["lot_id"]] = row["quantity"]
        lot_meta[row["lot_id"]] = row

    reservations: dict[int, int] = {}
    assignments: dict[int, list[tuple]] = {}
    for order in orders:
        figures = _transfer_figures(conn, order, now)
        need = figures["outstanding"]
        floor = max(now, order["min_expiry"])
        picks: list[tuple] = []
        for lot_id in sorted(pool, key=lambda lid: (lot_meta[lid]["expiry_at"],
                                                    lot_meta[lid]["lot_no"], lid)):
            if need == 0:
                break
            lot = lot_meta[lot_id]
            if lot["expiry_at"] <= floor:
                continue  # 严格晚于当前时间与保质下限
            avail = pool[lot_id]
            if avail <= 0:
                continue
            take = min(need, avail)
            picks.append((lot_id, lot["lot_no"], lot["expiry_at"], take))
            pool[lot_id] -= take
            need -= take
        reserved = figures["outstanding"] - need
        reservations[order["id"]] = reserved
        assignments[order["id"]] = picks
    return {"reservations": reservations, "assignments": assignments, "free": pool}


# ---------- 写操作命令 ----------

def register_station(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        station = payload["station"]
        if conn.execute(
            "SELECT 1 FROM supply_stations WHERE station = ?", (station,)
        ).fetchone():
            raise ServiceError(409, f"补给站 {station} 已登记")
        conn.execute(
            "INSERT INTO supply_stations (station, created_at) VALUES (?, ?)",
            (station, now),
        )
        return 201, {"station": station, "created_at": now}

    return run_command(conn, payload["op_id"], "register_station", payload,
                       payload["now"], handler)


def inbound(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        _require_station(conn, payload["station"])
        lot = _get_or_create_lot(
            conn, payload["variety"], payload["lot_no"],
            payload["expiry_at"], now,
        )
        _apply_stock_delta(conn, payload["station"], lot["id"], payload["quantity"])
        # 召回或到期的货照样记账，视图中归入隔离库存，不得发放或发运
        return 201, {
            "lot": _lot_dict(lot),
            "usable": _lot_usable(lot, now),
            "station": station_view(conn, payload["station"], now),
        }

    return run_command(conn, payload["op_id"], "inbound", payload,
                       payload["now"], handler)


def create_transfer(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        if payload["source"] == payload["destination"]:
            raise ServiceError(422, "来源站与目的站不能相同")
        _require_station(conn, payload["source"])
        _require_station(conn, payload["destination"])
        cur = conn.execute(
            """
            INSERT INTO supply_transfers
              (source, destination, variety, quantity, min_expiry, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                payload["source"], payload["destination"], payload["variety"],
                payload["quantity"], payload["min_expiry"], now,
            ),
        )
        # 不够也能受理：受理后立即按当前库存给出预留与缺口
        return 201, transfer_view(conn, cur.lastrowid, now)

    return run_command(conn, payload["op_id"], "create_transfer", payload,
                       payload["now"], handler)


def ship_transfer(
    conn: sqlite3.Connection, transfer_id: int, payload: dict
) -> tuple[int, dict]:
    content = {**payload, "transfer_id": transfer_id}

    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        order = _get_transfer(conn, transfer_id)
        if order["status"] != "open":
            raise ServiceError(409, f"调拨单 {transfer_id} 已结清，不能再发运")
        plan = _allocation_plan(conn, order["source"], order["variety"], now)
        reserved = plan["reservations"].get(transfer_id, 0)
        if payload["quantity"] > reserved:
            raise ServiceError(
                409,
                f"发运数量 {payload['quantity']} 超过该单当前预留 {reserved}",
            )
        # 服务选批：取该单 FEFO 分配，数量不超过预留
        remaining = payload["quantity"]
        created: list[dict] = []
        for lot_id, lot_no, expiry_at, take_all in plan["assignments"][transfer_id]:
            if remaining == 0:
                break
            take = min(remaining, take_all)
            _apply_stock_delta(conn, order["source"], lot_id, -take)
            cur = conn.execute(
                """
                INSERT INTO supply_shipments
                  (transfer_id, lot_id, quantity, received, shipped_at)
                VALUES (?, ?, ?, 0, ?)
                """,
                (transfer_id, lot_id, take, now),
            )
            created.append({
                "shipment_id": cur.lastrowid,
                "lot_no": lot_no,
                "expiry_at": expiry_at,
                "quantity": take,
            })
            remaining -= take
        if remaining > 0:
            raise ServiceError(409, "合格库存不足以完成本次发运")  # 理论不可达
        return 200, {
            "transfer": transfer_view(conn, transfer_id, now),
            "shipments": created,
        }

    return run_command(conn, payload["op_id"], "ship_transfer", content,
                       payload["now"], handler)


def receive_shipment(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        shipment = conn.execute(
            "SELECT * FROM supply_shipments WHERE id = ?",
            (payload["shipment_id"],),
        ).fetchone()
        if shipment is None:
            raise ServiceError(404, f"发运批次 {payload['shipment_id']} 不存在")
        order = _get_transfer(conn, shipment["transfer_id"])
        if order["status"] != "open":
            raise ServiceError(409, "调拨单已结清，不能再点收")
        remaining = shipment["quantity"] - shipment["received"]
        if payload["quantity"] > remaining:
            raise ServiceError(
                409,
                f"点收数量 {payload['quantity']} 超过在途余量 {remaining}",
            )
        lot = conn.execute(
            "SELECT * FROM supply_lots WHERE id = ?", (shipment["lot_id"],)
        ).fetchone()
        if payload.get("lot_no") is not None and payload["lot_no"] != lot["lot_no"]:
            raise ServiceError(
                409,
                f"批号核对失败：发运批批号为 {lot['lot_no']}，"
                f"申报为 {payload['lot_no']}",
            )
        # 点收时刻的合格性判定；事后召回/到期不倒扣已确认的合格履约
        qualified = _lot_usable(lot, now)
        rc_cur = conn.execute(
            """
            INSERT INTO supply_receipts
              (shipment_id, transfer_id, lot_id, station, quantity,
               qualified, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                shipment["id"], order["id"], lot["id"], order["destination"],
                payload["quantity"], 1 if qualified else 0, now,
            ),
        )
        conn.execute(
            "UPDATE supply_shipments SET received = received + ? WHERE id = ?",
            (payload["quantity"], shipment["id"]),
        )
        # 召回或到期的货照实入目的站隔离库存，不计为合格履约
        _apply_stock_delta(conn, order["destination"], lot["id"], payload["quantity"])
        return 200, {
            "transfer": transfer_view(conn, order["id"], now),
            "receipt": {
                "receipt_id": rc_cur.lastrowid,
                "shipment_id": shipment["id"],
                "lot_no": lot["lot_no"],
                "quantity": payload["quantity"],
                "qualified": qualified,
                "received_at": now,
            },
        }

    return run_command(conn, payload["op_id"], "receive_shipment", payload,
                       payload["now"], handler)


def settle_transfer(
    conn: sqlite3.Connection, transfer_id: int, payload: dict
) -> tuple[int, dict]:
    content = {**payload, "transfer_id": transfer_id}

    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        order = _get_transfer(conn, transfer_id)
        if order["status"] != "open":
            raise ServiceError(409, f"调拨单 {transfer_id} 已结清")
        pending = conn.execute(
            "SELECT COALESCE(SUM(quantity - received), 0) AS q "
            "FROM supply_shipments WHERE transfer_id = ?",
            (transfer_id,),
        ).fetchone()["q"]
        if pending > 0:
            raise ServiceError(
                409, f"尚有 {pending} 件在途货未点收，不能结清"
            )
        # 未收到的余量记短缺，不退回来源站；隔离点收不计合格履约
        confirmed = _confirmed_qualified(conn, transfer_id)
        shortage = max(0, order["quantity"] - confirmed)
        conn.execute(
            """
            UPDATE supply_transfers
            SET status = 'settled', shortage = ?, settled_at = ?
            WHERE id = ?
            """,
            (shortage, now, transfer_id),
        )
        return 200, transfer_view(conn, transfer_id, now)

    return run_command(conn, payload["op_id"], "settle_transfer", content,
                       payload["now"], handler)


def issue_stock(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        _require_station(conn, payload["station"])
        # 先重算全部调拨预留：直接发放只能动用扣除预留后的自由合格库存，
        # 在不损害剩余预留的前提下 FEFO 取用
        plan = _allocation_plan(
            conn, payload["station"], payload["variety"], now
        )
        free = dict(plan["free"])
        remaining = payload["quantity"]
        picks: list[dict] = []
        for row in _stock_lots(conn, payload["station"], payload["variety"]):
            if remaining == 0:
                break
            if row["recalled"] or row["expiry_at"] <= now:
                continue
            take = min(remaining, free.get(row["lot_id"], 0))
            if take <= 0:
                continue
            free[row["lot_id"]] -= take
            picks.append({
                "lot_id": row["lot_id"],
                "lot_no": row["lot_no"],
                "expiry_at": row["expiry_at"],
                "quantity": take,
            })
            remaining -= take
        if remaining > 0:
            raise ServiceError(
                409,
                f"扣除调拨预留后的合格库存不足，尚缺 {remaining} 件，"
                "隔离库存不得发放",
            )
        for pick in picks:
            _apply_stock_delta(
                conn, payload["station"], pick["lot_id"], -pick["quantity"]
            )
            conn.execute(
                """
                INSERT INTO supply_issues
                  (station, variety, lot_id, quantity, issued_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    payload["station"], payload["variety"],
                    pick["lot_id"], pick["quantity"], now,
                ),
            )
        return 200, {
            "station": payload["station"],
            "variety": payload["variety"],
            "quantity": payload["quantity"],
            "issued_at": now,
            "picks": picks,
        }

    return run_command(conn, payload["op_id"], "issue_stock", payload,
                       payload["now"], handler)


def recall_lot(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        lot = _require_lot(conn, payload["variety"], payload["lot_no"])
        if lot["recalled"]:
            raise ServiceError(
                409, f"批号 {lot['lot_no']} 已召回，召回不可撤销"
            )
        # 全局置召回：各站尚存该批货与相关在途量即刻不再合格（账目保留、
        # 视图转隔离）；此前已按合格货确认的履约不倒扣
        conn.execute(
            "UPDATE supply_lots SET recalled = 1, recalled_at = ? WHERE id = ?",
            (now, lot["id"]),
        )
        lot = conn.execute(
            "SELECT * FROM supply_lots WHERE id = ?", (lot["id"],)
        ).fetchone()
        holdings = [
            {"station": r["station"], "quantity": r["quantity"]}
            for r in conn.execute(
                "SELECT station, quantity FROM supply_stock "
                "WHERE lot_id = ? AND quantity > 0 ORDER BY station",
                (lot["id"],),
            ).fetchall()
        ]
        in_transit = conn.execute(
            "SELECT COALESCE(SUM(quantity - received), 0) AS q "
            "FROM supply_shipments WHERE lot_id = ?",
            (lot["id"],),
        ).fetchone()["q"]
        return 200, {
            "lot": _lot_dict(lot),
            "recalled_at": now,
            "quarantined_stock": holdings,
            "in_transit_pending_receipt": in_transit,
        }

    return run_command(conn, payload["op_id"], "recall_lot", payload,
                       payload["now"], handler)


# ---------- 查询 ----------

def _lot_dict(lot: sqlite3.Row) -> dict:
    return {
        "id": lot["id"],
        "variety": lot["variety"],
        "lot_no": lot["lot_no"],
        "expiry_at": lot["expiry_at"],
        "recalled": bool(lot["recalled"]),
        "recalled_at": lot["recalled_at"],
    }


def station_view(
    conn: sqlite3.Connection, station: str, now: Optional[int] = None
) -> dict:
    """按站查看各批可用与隔离库存（查询时间取最近一次成功操作时间）。"""
    with _LOCK:
        _require_station(conn, station)
        if now is None:
            now = current_now(conn)
        rows = conn.execute(
            """
            SELECT l.id AS lot_id, l.variety, l.lot_no, l.expiry_at,
                   l.recalled, s.quantity
            FROM supply_stock s
            JOIN supply_lots l ON l.id = s.lot_id
            WHERE s.station = ? AND s.quantity > 0
            ORDER BY l.variety, l.expiry_at, l.lot_no, l.id
            """,
            (station,),
        ).fetchall()
        available: list[dict] = []
        quarantined: list[dict] = []
        totals: dict[str, dict[str, int]] = {}
        for r in rows:
            entry = {
                "variety": r["variety"],
                "lot_no": r["lot_no"],
                "expiry_at": r["expiry_at"],
                "recalled": bool(r["recalled"]),
                "quantity": r["quantity"],
            }
            bucket = totals.setdefault(r["variety"], {"available": 0, "quarantined": 0})
            if r["recalled"] or r["expiry_at"] <= now:
                entry["reason"] = "recalled" if r["recalled"] else "expired"
                quarantined.append(entry)
                bucket["quarantined"] += r["quantity"]
            else:
                available.append(entry)
                bucket["available"] += r["quantity"]
        return {
            "station": station,
            "as_of": now,
            "available": available,
            "quarantined": quarantined,
            "totals": totals,
        }


def list_stations(conn: sqlite3.Connection) -> list[dict]:
    with _LOCK:
        return [
            {"station": r["station"], "created_at": r["created_at"]}
            for r in conn.execute(
                "SELECT * FROM supply_stations ORDER BY station"
            ).fetchall()
        ]


def list_lots(conn: sqlite3.Connection, variety: Optional[str] = None) -> list[dict]:
    with _LOCK:
        now = current_now(conn)
        if variety is None:
            rows = conn.execute(
                "SELECT * FROM supply_lots ORDER BY variety, lot_no"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM supply_lots WHERE variety = ? ORDER BY lot_no",
                (variety,),
            ).fetchall()
        return [{**_lot_dict(r), "usable": _lot_usable(r, now)} for r in rows]


def transfer_view(
    conn: sqlite3.Connection, transfer_id: int, now: Optional[int] = None
) -> dict:
    """按调拨单查看合格实收、预计可用在途、预留、扣除预留后的缺口等。"""
    with _LOCK:
        order = _get_transfer(conn, transfer_id)
        if now is None:
            now = current_now(conn)
        figures = _transfer_figures(conn, order, now)
        plan = _allocation_plan(conn, order["source"], order["variety"], now)
        reserved = plan["reservations"].get(transfer_id, 0) if order["status"] == "open" else 0

        shipments = []
        for sh in conn.execute(
            """
            SELECT sh.*, l.lot_no, l.expiry_at, l.recalled
            FROM supply_shipments sh
            JOIN supply_lots l ON l.id = sh.lot_id
            WHERE sh.transfer_id = ?
            ORDER BY sh.id
            """,
            (transfer_id,),
        ).fetchall():
            receipts = [
                {
                    "receipt_id": rc["id"],
                    "quantity": rc["quantity"],
                    "qualified": bool(rc["qualified"]),
                    "received_at": rc["received_at"],
                }
                for rc in conn.execute(
                    "SELECT * FROM supply_receipts WHERE shipment_id = ? ORDER BY id",
                    (sh["id"],),
                ).fetchall()
            ]
            remaining = sh["quantity"] - sh["received"]
            shipments.append({
                "shipment_id": sh["id"],
                "lot_no": sh["lot_no"],
                "expiry_at": sh["expiry_at"],
                "recalled": bool(sh["recalled"]),
                "quantity": sh["quantity"],
                "received": sh["received"],
                "remaining": remaining,
                "currently_usable": bool(
                    remaining > 0 and not sh["recalled"] and sh["expiry_at"] > now
                ),
                "shipped_at": sh["shipped_at"],
                "receipts": receipts,
            })

        # 各批实际收货与短缺汇总
        lot_receipts: dict[int, dict] = {}
        for rc in conn.execute(
            """
            SELECT r.*, l.lot_no, l.expiry_at, l.recalled
            FROM supply_receipts r
            JOIN supply_lots l ON l.id = r.lot_id
            WHERE r.transfer_id = ?
            ORDER BY r.id
            """,
            (transfer_id,),
        ).fetchall():
            entry = lot_receipts.setdefault(rc["lot_id"], {
                "lot_no": rc["lot_no"],
                "expiry_at": rc["expiry_at"],
                "recalled": bool(rc["recalled"]),
                "received_qualified": 0,
                "received_quarantined": 0,
            })
            if rc["qualified"]:
                entry["received_qualified"] += rc["quantity"]
            else:
                entry["received_quarantined"] += rc["quantity"]

        return {
            "id": order["id"],
            "source": order["source"],
            "destination": order["destination"],
            "variety": order["variety"],
            "quantity": order["quantity"],
            "min_expiry": order["min_expiry"],
            "status": order["status"],
            "shortage": order["shortage"],
            "settled_at": order["settled_at"],
            "created_at": order["created_at"],
            "as_of": now,
            "confirmed_qualified": figures["confirmed_qualified"],
            "in_transit_qualified": figures["in_transit_qualified"],
            "in_transit_total": figures["in_transit_total"],
            "reserved": reserved,
            "outstanding": figures["outstanding"],
            "gap_after_reservation": max(0, figures["outstanding"] - reserved),
            "shipments": shipments,
            "lot_receipts": list(lot_receipts.values()),
        }


def list_transfers(
    conn: sqlite3.Connection, status: Optional[str] = None
) -> list[dict]:
    with _LOCK:
        if status is None:
            rows = conn.execute(
                "SELECT id FROM supply_transfers ORDER BY id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM supply_transfers WHERE status = ? ORDER BY id",
                (status,),
            ).fetchall()
        return [transfer_view(conn, r["id"]) for r in rows]
