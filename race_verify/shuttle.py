"""接驳调度：班次、接驳请求、站点办结、取消/折返与自动重排。

时间一律使用本地整数秒。所有变更命令携带操作编号（op_id，幂等）与当前
赛事时间（now，按非递减顺序办理）。每条命令在单个 BEGIN IMMEDIATE 事务
内完成「幂等检查 → 时间检查 → 业务处理 → 记录结果」，并持有进程级锁，
因此并发的订座、办结与折返总能按某一个合法的办理顺序解释；校验失败时
事务整体回滚，不留下部分预约、释放或乘车记录。

核心规则（详见 README）：
- 班次 = 有序停靠点（position 区分同名站）+ 各站计划时间（严格递增）+ 载客量；
- 请求按已登记号码牌受理，同一选手至多一单未完成；
- 每次安排直达或换乘一次：换乘须同站，且前车计划到达早于后车计划发车；
  各段上车站须未办结且计划时间不早于当前时间；
- 载客量按相邻停靠点区间分别计算，已预约与已上车均占座；
- 有座时一次订妥整段行程：优先最早到达，其次少换乘，再按班次编号与停靠位置；
- 办结按停靠顺序、不早于该站计划时间，同一站先下后上；未上车预约失效；
- 取消（首站办结前）或折返（指定未办结位置为新终点）使预约失效时，释放
  受影响者所有尚未上车的车段，并按请求受理顺序重排；
- 到达目的站须有实际下车记录才能结单。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Callable, Optional

from .database import transaction
from .services import ServiceError

# 进程内串行化：配合 BEGIN IMMEDIATE 事务，保证并发命令可串行解释。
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
    """调度命令的统一入口。

    - 同一 op_id 且内容一致：直接取回首次处理结果（不重算、不改状态）；
    - 同一 op_id 内容不一致：409；
    - 新命令的 now 不得早于上一已处理命令；处理失败整体回滚，op_id 不占用。
    """
    with _LOCK:
        canonical = _canonical(content)
        with transaction(conn):
            row = conn.execute(
                "SELECT kind, content, response, status_code "
                "FROM shuttle_operations WHERE op_id = ?",
                (op_id,),
            ).fetchone()
            if row is not None:
                if row["kind"] != kind or row["content"] != canonical:
                    raise ServiceError(409, f"操作编号 {op_id} 已存在且内容不一致")
                return row["status_code"], json.loads(row["response"])
            last = conn.execute(
                "SELECT value FROM shuttle_meta WHERE key = 'last_now'"
            ).fetchone()
            if last is not None and now < last["value"]:
                raise ServiceError(
                    409,
                    f"当前赛事时间 {now} 早于上一命令时间 {last['value']}，"
                    "命令须按非递减时间办理",
                )
            status_code, body = handler(conn, now)
            conn.execute(
                """
                INSERT INTO shuttle_operations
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
                INSERT INTO shuttle_meta (key, value) VALUES ('last_now', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (now,),
            )
            return status_code, body


# ---------- 基础装载 ----------

def _get_trip(conn: sqlite3.Connection, trip_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM shuttle_trips WHERE id = ?", (trip_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, f"班次 {trip_id} 不存在")
    return row


def _get_request(conn: sqlite3.Connection, request_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM shuttle_requests WHERE id = ?", (request_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, f"接驳单 {request_id} 不存在")
    return row


def _trip_stops(conn: sqlite3.Connection, trip_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM shuttle_stops WHERE trip_id = ? ORDER BY position",
        (trip_id,),
    ).fetchall()


def _terminal(trip: sqlite3.Row, stops: list[sqlite3.Row]) -> int:
    """班次的有效终点位置（折返后为新终点）。"""
    if trip["new_terminal_position"] is not None:
        return trip["new_terminal_position"]
    return stops[-1]["position"] if stops else 0


def _active_legs_on_trip(conn: sqlite3.Connection, trip_id: int) -> list[sqlite3.Row]:
    """班次上仍占座的车段：已预约（booked）与已上车（boarded）。"""
    return conn.execute(
        "SELECT * FROM shuttle_legs WHERE trip_id = ? AND status IN ('booked','boarded')",
        (trip_id,),
    ).fetchall()


def _occupancy(conn: sqlite3.Connection, trip_id: int, terminal: int) -> dict[int, int]:
    """每个相邻停靠点区间 [i, i+1) 的占座数（键为区间起点位置）。"""
    occ: dict[int, int] = {}
    for leg in _active_legs_on_trip(conn, trip_id):
        # 折返后在车乘客改在新终点下车，占座只算到新终点为止
        eff_alight = min(leg["alight_position"], terminal)
        for seg in range(leg["board_position"], eff_alight):
            occ[seg] = occ.get(seg, 0) + 1
    return occ


# ---------- 行程搜索 ----------

class _TripState:
    __slots__ = ("id", "capacity", "terminal", "stops", "pending", "occ")

    def __init__(self, trip, stops, occ):
        self.id = trip["id"]
        self.capacity = trip["capacity"]
        self.terminal = _terminal(trip, stops)
        # 仍在服务范围内的停靠点（办结的保留在 stops 中供查询，pending 才可上车）
        self.stops = [
            s for s in stops
            if s["position"] <= self.terminal and s["status"] != "skipped"
        ]
        self.pending = [s for s in self.stops if s["status"] == "pending"]
        self.occ = occ


def _load_trip_states(conn: sqlite3.Connection) -> list[_TripState]:
    trips = conn.execute(
        "SELECT * FROM shuttle_trips WHERE status != 'cancelled' ORDER BY id"
    ).fetchall()
    states = []
    for trip in trips:
        stops = _trip_stops(conn, trip["id"])
        terminal = _terminal(trip, stops)
        states.append(_TripState(trip, stops, _occupancy(conn, trip["id"], terminal)))
    return states


def _capacity_ok(state: _TripState, board_pos: int, alight_pos: int) -> bool:
    return all(
        state.occ.get(seg, 0) < state.capacity
        for seg in range(board_pos, alight_pos)
    )


def _search_plan(
    conn: sqlite3.Connection,
    origin: str,
    destination: str,
    earliest_ts: int,
    now: int,
    ref_ts: Optional[int],
) -> Optional[list[tuple[int, int, int]]]:
    """为一段行程搜索可订方案，返回 [(trip_id, 上车位置, 下车位置), ...]。

    - 直达或换乘一次；换乘须同站且前车计划到达早于后车计划发车（严格）；
    - 首段上车：计划时间 >= max(原请求时间下限, 当前时间)，且（换乘式接续时）
      严格大于 ref_ts；上车站须未办结；
    - 排序：先最早到达，再少换乘，再按班次编号与停靠位置。
    """
    lo = max(earliest_ts, now)
    states = _load_trip_states(conn)
    best_key: Optional[tuple] = None
    best_legs: Optional[list[tuple[int, int, int]]] = None

    def consider(key: tuple, legs: list[tuple[int, int, int]]) -> None:
        nonlocal best_key, best_legs
        if best_key is None or key < best_key:
            best_key = key
            best_legs = legs

    def first_board_ok(stop) -> bool:
        if stop["planned_ts"] < lo:
            return False
        if ref_ts is not None and stop["planned_ts"] <= ref_ts:
            return False
        return True

    # 直达
    for st in states:
        for p in st.pending:
            if p["station"] != origin or not first_board_ok(p):
                continue
            for q in st.stops:
                if q["position"] <= p["position"] or q["station"] != destination:
                    continue
                if not _capacity_ok(st, p["position"], q["position"]):
                    continue
                key = (q["planned_ts"], 1, st.id, p["position"], q["position"], 0, 0, 0)
                consider(key, [(st.id, p["position"], q["position"])])

    # 换乘一次
    for t1 in states:
        for p1 in t1.pending:
            if p1["station"] != origin or not first_board_ok(p1):
                continue
            for q1 in t1.stops:
                if q1["position"] <= p1["position"]:
                    continue
                mid = q1["station"]
                if mid == origin or mid == destination:
                    continue  # 换乘站与起/终点同名是退化方案，排除
                if not _capacity_ok(t1, p1["position"], q1["position"]):
                    continue
                for t2 in states:
                    if t2.id == t1.id:
                        continue
                    for p2 in t2.pending:
                        if p2["station"] != mid:
                            continue
                        # 前车计划到达须早于后车计划发车（严格）
                        if p2["planned_ts"] <= q1["planned_ts"]:
                            continue
                        if p2["planned_ts"] < now:
                            continue  # 各段上车站计划时间不得早于当前时间
                        for q2 in t2.stops:
                            if q2["position"] <= p2["position"] or q2["station"] != destination:
                                continue
                            if not _capacity_ok(t2, p2["position"], q2["position"]):
                                continue
                            key = (
                                q2["planned_ts"], 2,
                                t1.id, p1["position"], q1["position"],
                                t2.id, p2["position"], q2["position"],
                            )
                            consider(
                                key,
                                [
                                    (t1.id, p1["position"], q1["position"]),
                                    (t2.id, p2["position"], q2["position"]),
                                ],
                            )

    return best_legs


# ---------- 预约 / 释放 / 重排 ----------

def _create_booking(
    conn: sqlite3.Connection,
    request_id: int,
    legs: list[tuple[int, int, int]],
    now: int,
    kind: str,
) -> None:
    cur = conn.execute(
        "INSERT INTO shuttle_bookings (request_id, kind, status, created_at) "
        "VALUES (?, ?, 'active', ?)",
        (request_id, kind, now),
    )
    booking_id = cur.lastrowid
    for idx, (trip_id, board_pos, alight_pos) in enumerate(legs, start=1):
        conn.execute(
            """
            INSERT INTO shuttle_legs
              (booking_id, request_id, leg_index, trip_id,
               board_position, alight_position, status)
            VALUES (?, ?, ?, ?, ?, ?, 'booked')
            """,
            (booking_id, request_id, idx, trip_id, board_pos, alight_pos),
        )
    conn.execute(
        "UPDATE shuttle_requests SET status = 'booked' WHERE id = ?", (request_id,)
    )


def _close_booking_if_done(conn: sqlite3.Connection, booking_id: int) -> None:
    legs = conn.execute(
        "SELECT status FROM shuttle_legs WHERE booking_id = ?", (booking_id,)
    ).fetchall()
    if any(l["status"] in ("booked", "boarded") for l in legs):
        return
    status = "fulfilled" if all(l["status"] == "completed" for l in legs) else "released"
    conn.execute(
        "UPDATE shuttle_bookings SET status = ? WHERE id = ? AND status = 'active'",
        (status, booking_id),
    )


def _release_booked_legs(conn: sqlite3.Connection, request_id: int) -> None:
    """释放该单所有尚未上车的车段（已上车、已下车的不动）。"""
    legs = conn.execute(
        "SELECT id, booking_id FROM shuttle_legs "
        "WHERE request_id = ? AND status = 'booked'",
        (request_id,),
    ).fetchall()
    for leg in legs:
        conn.execute(
            "UPDATE shuttle_legs SET status = 'released' WHERE id = ?", (leg["id"],)
        )
    for booking_id in {l["booking_id"] for l in legs}:
        _close_booking_if_done(conn, booking_id)


def _continuation(conn: sqlite3.Connection, request: sqlite3.Row) -> tuple[str, Optional[int]]:
    """重排接续点：返回 (车站, 参考计划时间)。

    - 还在车上：从必须下车的位置（约定下车位置与新终点取早）及其计划时间起接续；
    - 已下车：从最后一次实际下车处起接续（参考该站计划时间）；
    - 其余：从原候车站起接续（参考时间 None，不做严格大于约束）。
    """
    leg = conn.execute(
        "SELECT * FROM shuttle_legs WHERE request_id = ? AND status = 'boarded' "
        "ORDER BY id DESC LIMIT 1",
        (request["id"],),
    ).fetchone()
    if leg is not None:
        trip = _get_trip(conn, leg["trip_id"])
        stops = _trip_stops(conn, leg["trip_id"])
        must_alight = min(leg["alight_position"], _terminal(trip, stops))
        stop = next(s for s in stops if s["position"] == must_alight)
        return stop["station"], stop["planned_ts"]
    leg = conn.execute(
        "SELECT * FROM shuttle_legs WHERE request_id = ? AND status = 'completed' "
        "ORDER BY alighted_at DESC, id DESC LIMIT 1",
        (request["id"],),
    ).fetchone()
    if leg is not None:
        stop = conn.execute(
            "SELECT * FROM shuttle_stops WHERE trip_id = ? AND position = ?",
            (leg["trip_id"], leg["actual_alight_position"]),
        ).fetchone()
        return stop["station"], stop["planned_ts"]
    return request["origin"], None


def _rearrange(conn: sqlite3.Connection, request_id: int, now: int) -> None:
    """释放受影响单的所有未上车车段，并从接续点重排剩余行程。"""
    request = conn.execute(
        "SELECT * FROM shuttle_requests WHERE id = ?", (request_id,)
    ).fetchone()
    if request is None or request["status"] == "completed":
        return
    _release_booked_legs(conn, request_id)
    station, ref_ts = _continuation(conn, request)
    if station == request["destination"]:
        # 仅当仍在车上且必须下车的位置就是目的站时可达：
        # 原车即可送达，无需再订，待实际下车后结单。
        conn.execute(
            "UPDATE shuttle_requests SET status = 'booked' WHERE id = ?",
            (request_id,),
        )
        return
    legs = _search_plan(
        conn, station, request["destination"], request["earliest_ts"], now, ref_ts
    )
    if legs is None:
        conn.execute(
            "UPDATE shuttle_requests SET status = 'pending' WHERE id = ?",
            (request_id,),
        )
    else:
        _create_booking(conn, request_id, legs, now, "rebook")


def _rearrange_many(
    conn: sqlite3.Connection, request_ids: list[int], now: int
) -> list[dict]:
    """按接驳请求的受理顺序（单号递增）重排受影响者。"""
    out = []
    for rid in sorted(set(request_ids)):
        _rearrange(conn, rid, now)
        out.append(_request_summary(conn, rid))
    return out


def _request_summary(conn: sqlite3.Connection, request_id: int) -> dict:
    row = conn.execute(
        "SELECT id, bib, status FROM shuttle_requests WHERE id = ?", (request_id,)
    ).fetchone()
    return {"request_id": row["id"], "bib": row["bib"], "status": row["status"]}


# ---------- 班次命令 ----------

def create_trip(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        stops = sorted(payload["stops"], key=lambda s: s["position"])
        positions = [s["position"] for s in stops]
        if positions != list(range(1, len(positions) + 1)):
            raise ServiceError(422, "停靠位置须从 1 开始连续编号且不重复")
        times = [s["planned_ts"] for s in stops]
        if any(b <= a for a, b in zip(times, times[1:])):
            raise ServiceError(422, "各站计划时间须为递增的整数秒")
        cur = conn.execute(
            "INSERT INTO shuttle_trips (capacity, status, created_at) "
            "VALUES (?, 'active', ?)",
            (payload["capacity"], now),
        )
        trip_id = cur.lastrowid
        for s in stops:
            conn.execute(
                "INSERT INTO shuttle_stops (trip_id, position, station, planned_ts) "
                "VALUES (?, ?, ?, ?)",
                (trip_id, s["position"], s["station"], s["planned_ts"]),
            )
        return 201, trip_view(conn, trip_id)

    return run_command(conn, payload["op_id"], "create_trip", payload, payload["now"], handler)


def cancel_trip(conn: sqlite3.Connection, trip_id: int, payload: dict) -> tuple[int, dict]:
    content = {**payload, "trip_id": trip_id}

    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        trip = _get_trip(conn, trip_id)
        if trip["status"] == "cancelled":
            raise ServiceError(409, f"班次 {trip_id} 已取消")
        stops = _trip_stops(conn, trip_id)
        if any(s["status"] == "completed" for s in stops):
            raise ServiceError(409, "已有停靠点办结，班次不可取消（仅可在首站办结前取消）")
        conn.execute(
            "UPDATE shuttle_trips SET status = 'cancelled' WHERE id = ?", (trip_id,)
        )
        conn.execute(
            "UPDATE shuttle_stops SET status = 'skipped' "
            "WHERE trip_id = ? AND status = 'pending'",
            (trip_id,),
        )
        affected = [
            r["request_id"]
            for r in conn.execute(
                "SELECT DISTINCT request_id FROM shuttle_legs "
                "WHERE trip_id = ? AND status = 'booked'",
                (trip_id,),
            ).fetchall()
        ]
        rearranged = _rearrange_many(conn, affected, now)
        return 200, {"trip": trip_view(conn, trip_id), "rearranged": rearranged}

    return run_command(conn, payload["op_id"], "cancel_trip", content, payload["now"], handler)


def truncate_trip(conn: sqlite3.Connection, trip_id: int, payload: dict) -> tuple[int, dict]:
    content = {**payload, "trip_id": trip_id}
    new_terminal = payload["new_terminal_position"]

    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        trip = _get_trip(conn, trip_id)
        if trip["status"] == "cancelled":
            raise ServiceError(409, f"班次 {trip_id} 已取消")
        stops = _trip_stops(conn, trip_id)
        terminal = _terminal(trip, stops)
        stop = next((s for s in stops if s["position"] == new_terminal), None)
        if stop is None:
            raise ServiceError(422, f"班次 {trip_id} 没有停靠位置 {new_terminal}")
        if new_terminal >= terminal:
            raise ServiceError(422, "新终点须早于当前终点位置")
        if stop["status"] != "pending":
            raise ServiceError(409, "新终点须为仍未办结的停靠位置")
        conn.execute(
            "UPDATE shuttle_trips SET status = 'truncated', new_terminal_position = ? "
            "WHERE id = ?",
            (new_terminal, trip_id),
        )
        conn.execute(
            "UPDATE shuttle_stops SET status = 'skipped' "
            "WHERE trip_id = ? AND position > ? AND status = 'pending'",
            (trip_id, new_terminal),
        )
        affected: set[int] = set()
        # 未上车预约失效：上车站被截掉，或约定下车位置在截掉部分
        for leg in conn.execute(
            "SELECT * FROM shuttle_legs WHERE trip_id = ? AND status = 'booked'",
            (trip_id,),
        ).fetchall():
            if leg["board_position"] > new_terminal or leg["alight_position"] > new_terminal:
                affected.add(leg["request_id"])
        # 在车乘客：原计划在截掉部分下车的，改在新终点下车（仍须现场确认）
        for leg in conn.execute(
            "SELECT * FROM shuttle_legs WHERE trip_id = ? AND status = 'boarded'",
            (trip_id,),
        ).fetchall():
            if leg["alight_position"] > new_terminal:
                affected.add(leg["request_id"])
        rearranged = _rearrange_many(conn, list(affected), now)
        return 200, {"trip": trip_view(conn, trip_id), "rearranged": rearranged}

    return run_command(conn, payload["op_id"], "truncate_trip", content, payload["now"], handler)


# ---------- 站点办结 ----------

def complete_stop(
    conn: sqlite3.Connection, trip_id: int, position: int, payload: dict
) -> tuple[int, dict]:
    content = {**payload, "trip_id": trip_id, "position": position}

    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        trip = _get_trip(conn, trip_id)
        if trip["status"] == "cancelled":
            raise ServiceError(409, f"班次 {trip_id} 已取消，不能办结")
        stops = _trip_stops(conn, trip_id)
        terminal = _terminal(trip, stops)
        stop = next((s for s in stops if s["position"] == position), None)
        if stop is None:
            raise ServiceError(404, f"班次 {trip_id} 没有停靠位置 {position}")
        if stop["status"] == "completed":
            raise ServiceError(409, f"停靠位置 {position} 已办结")
        if stop["status"] == "skipped" or position > terminal:
            raise ServiceError(409, f"停靠位置 {position} 已因折返/取消不再停靠")
        earlier = [
            s for s in stops
            if s["position"] < position and s["position"] <= terminal
            and s["status"] == "pending"
        ]
        if earlier:
            raise ServiceError(409, "须按停靠顺序办结，前面还有未办结的停靠点")
        if now < stop["planned_ts"]:
            raise ServiceError(
                409, f"办结时间 {now} 早于该站计划时间 {stop['planned_ts']}"
            )

        alighting: list[int] = payload["alighting"]
        boarding: list[int] = payload["boarding"]
        if len(set(alighting)) != len(alighting):
            raise ServiceError(422, "下车名单存在重复号码牌")
        if len(set(boarding)) != len(boarding):
            raise ServiceError(422, "上车名单存在重复号码牌")
        if set(alighting) & set(boarding):
            raise ServiceError(422, "同一号码牌不能在同一站既下车又上车")

        # 约定下车位置 = min(预约下车位置, 新终点)；到约定位置的在车乘客必须逐一登记下车
        expected: dict[int, sqlite3.Row] = {}
        for leg in _active_legs_on_trip(conn, trip_id):
            if leg["status"] != "boarded":
                continue
            if min(leg["alight_position"], terminal) == position:
                bib = conn.execute(
                    "SELECT bib FROM shuttle_requests WHERE id = ?",
                    (leg["request_id"],),
                ).fetchone()["bib"]
                expected[bib] = leg
        if set(alighting) != set(expected):
            problems = []
            missing = sorted(set(expected) - set(alighting))
            extra = sorted(set(alighting) - set(expected))
            if missing:
                problems.append(f"约定在本站下车的在车乘客未登记下车: {missing}")
            if extra:
                problems.append(f"名单中存在无在车记录或约定下车位置不在本站的号码牌: {extra}")
            raise ServiceError(409, "；".join(problems))

        # 上车校验：须持该段预约；换乘者须已确认从前车下车
        boarding_legs: dict[int, sqlite3.Row] = {}
        for bib in boarding:
            leg = conn.execute(
                """
                SELECT l.* FROM shuttle_legs l
                JOIN shuttle_requests r ON r.id = l.request_id
                WHERE l.trip_id = ? AND l.board_position = ? AND l.status = 'booked'
                  AND r.bib = ?
                ORDER BY l.id LIMIT 1
                """,
                (trip_id, position, bib),
            ).fetchone()
            if leg is None:
                raise ServiceError(409, f"号码牌 {bib} 没有在本站上车的有效预约")
            prev = conn.execute(
                "SELECT status FROM shuttle_legs "
                "WHERE request_id = ? AND id < ? AND status != 'released' ORDER BY id",
                (leg["request_id"], leg["id"]),
            ).fetchall()
            if any(p["status"] != "completed" for p in prev):
                raise ServiceError(
                    409, f"号码牌 {bib} 为换乘乘客，须已确认从前车下车才能上车"
                )
            boarding_legs[bib] = leg

        # 同一站先下后上
        completed_requests: list[int] = []
        for bib in alighting:
            leg = expected[bib]
            conn.execute(
                "UPDATE shuttle_legs SET status = 'completed', alighted_at = ?, "
                "actual_alight_position = ? WHERE id = ?",
                (now, position, leg["id"]),
            )
            _close_booking_if_done(conn, leg["booking_id"])
            req = _get_request(conn, leg["request_id"])
            # 到达目的站须有实际下车记录才能结单
            if req["destination"] == stop["station"] and req["status"] != "completed":
                conn.execute(
                    "UPDATE shuttle_requests SET status = 'completed' WHERE id = ?",
                    (req["id"],),
                )
                # 行程已结束，剩余未上车车段（如有）不再需要
                _release_booked_legs(conn, req["id"])
                completed_requests.append(req["id"])
        for bib in boarding:
            conn.execute(
                "UPDATE shuttle_legs SET status = 'boarded', boarded_at = ? WHERE id = ?",
                (now, boarding_legs[bib]["id"]),
            )
        conn.execute(
            "UPDATE shuttle_stops SET status = 'completed', completed_at = ? WHERE id = ?",
            (now, stop["id"]),
        )

        # 办结后未上车的预约失效，受影响者按受理顺序重排
        noshow_ids = [
            r["request_id"]
            for r in conn.execute(
                "SELECT DISTINCT request_id FROM shuttle_legs "
                "WHERE trip_id = ? AND board_position = ? AND status = 'booked'",
                (trip_id, position),
            ).fetchall()
        ]
        rearranged = _rearrange_many(conn, noshow_ids, now)
        return 200, {
            "trip": trip_view(conn, trip_id),
            "completed_requests": completed_requests,
            "rearranged": rearranged,
        }

    return run_command(conn, payload["op_id"], "complete_stop", content, payload["now"], handler)


# ---------- 接驳请求命令 ----------

def create_request(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        bib = payload["bib"]
        if not conn.execute("SELECT 1 FROM runners WHERE bib = ?", (bib,)).fetchone():
            raise ServiceError(404, f"号码牌 {bib} 未登记，接驳按已登记号码牌办理")
        if payload["origin"] == payload["destination"]:
            raise ServiceError(422, "候车站与目的站不能相同")
        open_req = conn.execute(
            "SELECT id FROM shuttle_requests "
            "WHERE bib = ? AND status IN ('pending','booked')",
            (bib,),
        ).fetchone()
        if open_req is not None:
            raise ServiceError(409, f"选手 {bib} 已有未完成的接驳单 {open_req['id']}")
        cur = conn.execute(
            "INSERT INTO shuttle_requests (bib, origin, destination, earliest_ts, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (bib, payload["origin"], payload["destination"], payload["earliest_ts"], now),
        )
        request_id = cur.lastrowid
        legs = _search_plan(
            conn, payload["origin"], payload["destination"],
            payload["earliest_ts"], now, None,
        )
        if legs is not None:
            _create_booking(conn, request_id, legs, now, "initial")
        # 没有可订行程就登记待安排，调度员可稍后重新安排
        return 201, request_view(conn, request_id)

    return run_command(conn, payload["op_id"], "create_request", payload, payload["now"], handler)


def rearrange_request(
    conn: sqlite3.Connection, request_id: int, payload: dict
) -> tuple[int, dict]:
    content = {**payload, "request_id": request_id}

    def handler(conn: sqlite3.Connection, now: int) -> tuple[int, dict]:
        req = _get_request(conn, request_id)
        if req["status"] != "pending":
            raise ServiceError(409, "该单当前无需重新安排（已有有效预约或已结单）")
        _rearrange(conn, request_id, now)
        return 200, request_view(conn, request_id)

    return run_command(conn, payload["op_id"], "rearrange_request", content, payload["now"], handler)


# ---------- 查询 ----------

def request_view(conn: sqlite3.Connection, request_id: int) -> dict:
    """单查询：当前预约、已发生的上下车、是否还需安排。"""
    with _LOCK:
        req = _get_request(conn, request_id)
        legs = conn.execute(
            "SELECT * FROM shuttle_legs WHERE request_id = ? ORDER BY id",
            (request_id,),
        ).fetchall()
        trip_cache: dict[int, tuple[sqlite3.Row, dict[int, sqlite3.Row], int]] = {}

        def trip_info(trip_id: int):
            if trip_id not in trip_cache:
                trip = _get_trip(conn, trip_id)
                stops = _trip_stops(conn, trip_id)
                trip_cache[trip_id] = (
                    trip,
                    {s["position"]: s for s in stops},
                    _terminal(trip, stops),
                )
            return trip_cache[trip_id]

        reservation = []
        events = []
        for leg in legs:
            _, stops_by_pos, terminal = trip_info(leg["trip_id"])
            if leg["status"] in ("booked", "boarded"):
                # 折返后在车乘客改在新终点下车，预约视图给出有效下车位置
                eff_alight = min(leg["alight_position"], terminal)
                board_stop = stops_by_pos[leg["board_position"]]
                alight_stop = stops_by_pos[eff_alight]
                reservation.append({
                    "leg_id": leg["id"],
                    "booking_id": leg["booking_id"],
                    "trip_id": leg["trip_id"],
                    "board_position": leg["board_position"],
                    "board_station": board_stop["station"],
                    "board_planned_ts": board_stop["planned_ts"],
                    "alight_position": eff_alight,
                    "alight_station": alight_stop["station"],
                    "alight_planned_ts": alight_stop["planned_ts"],
                    "status": leg["status"],
                })
            if leg["boarded_at"] is not None:
                board_stop = stops_by_pos[leg["board_position"]]
                events.append({
                    "type": "boarded",
                    "trip_id": leg["trip_id"],
                    "position": leg["board_position"],
                    "station": board_stop["station"],
                    "ts": leg["boarded_at"],
                })
            if leg["alighted_at"] is not None:
                alight_stop = stops_by_pos[leg["actual_alight_position"]]
                events.append({
                    "type": "alighted",
                    "trip_id": leg["trip_id"],
                    "position": leg["actual_alight_position"],
                    "station": alight_stop["station"],
                    "ts": leg["alighted_at"],
                })
        events.sort(key=lambda e: (e["ts"], e["trip_id"], e["position"], e["type"]))
        return {
            "id": req["id"],
            "bib": req["bib"],
            "origin": req["origin"],
            "destination": req["destination"],
            "earliest_ts": req["earliest_ts"],
            "status": req["status"],
            "needs_arrangement": req["status"] == "pending",
            "created_at": req["created_at"],
            "reservation": reservation,
            "events": events,
        }


def trip_view(conn: sqlite3.Connection, trip_id: int) -> dict:
    """班次查询：各停靠点状态与办结情况、尚未走过的各段占座。"""
    with _LOCK:
        trip = _get_trip(conn, trip_id)
        stops = _trip_stops(conn, trip_id)
        terminal = _terminal(trip, stops)
        occ = _occupancy(conn, trip_id, terminal)
        stops_by_pos = {s["position"]: s for s in stops}

        stop_entries = []
        for s in stops:
            boarded = []
            alighted = []
            if s["status"] == "completed":
                boarded = [
                    r["bib"]
                    for r in conn.execute(
                        """
                        SELECT r.bib FROM shuttle_legs l
                        JOIN shuttle_requests r ON r.id = l.request_id
                        WHERE l.trip_id = ? AND l.board_position = ?
                          AND l.boarded_at IS NOT NULL
                        ORDER BY r.bib
                        """,
                        (trip_id, s["position"]),
                    ).fetchall()
                ]
                alighted = [
                    r["bib"]
                    for r in conn.execute(
                        """
                        SELECT r.bib FROM shuttle_legs l
                        JOIN shuttle_requests r ON r.id = l.request_id
                        WHERE l.trip_id = ? AND l.actual_alight_position = ?
                          AND l.alighted_at IS NOT NULL
                        ORDER BY r.bib
                        """,
                        (trip_id, s["position"]),
                    ).fetchall()
                ]
            stop_entries.append({
                "position": s["position"],
                "station": s["station"],
                "planned_ts": s["planned_ts"],
                "status": s["status"],
                "completed_at": s["completed_at"],
                "boarded": boarded,
                "alighted": alighted,
            })

        segments = []
        for s in stops:
            i = s["position"]
            if i >= terminal:
                continue
            nxt = stops_by_pos.get(i + 1)
            # 区间 (i, i+1) 尚未走过 ⟺ 下一停靠点还未办结且仍会停靠
            if nxt is None or nxt["status"] != "pending":
                continue
            segments.append({
                "from_position": i,
                "to_position": i + 1,
                "occupied": occ.get(i, 0),
                "capacity": trip["capacity"],
            })

        return {
            "id": trip["id"],
            "capacity": trip["capacity"],
            "status": trip["status"],
            "terminal_position": terminal,
            "created_at": trip["created_at"],
            "stops": stop_entries,
            "segments": segments,
        }


def list_trips(conn: sqlite3.Connection) -> list[dict]:
    with _LOCK:
        return [
            trip_view(conn, r["id"])
            for r in conn.execute("SELECT id FROM shuttle_trips ORDER BY id").fetchall()
        ]


def list_requests(conn: sqlite3.Connection, bib: Optional[int] = None) -> list[dict]:
    with _LOCK:
        if bib is None:
            rows = conn.execute(
                "SELECT id FROM shuttle_requests ORDER BY id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM shuttle_requests WHERE bib = ? ORDER BY id", (bib,)
            ).fetchall()
        return [request_view(conn, r["id"]) for r in rows]
