"""业务编排：把纯核验逻辑与 SQLite 事务接起来。"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Optional

from .database import transaction
from .verification import Determination, Scan, SwitchConfig, build_determination


class ServiceError(Exception):
    """携带 HTTP 状态码的业务错误。"""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def current_time() -> int:
    """服务端当前本地整数秒；测试可 monkeypatch 本函数。"""
    return int(time.time())


# ---------- 数据装载 ----------

def _course_points(conn: sqlite3.Connection, course_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT station FROM timing_points WHERE course_id = ? ORDER BY position",
        (course_id,),
    ).fetchall()
    return [r["station"] for r in rows]


def _runner_scans(conn: sqlite3.Connection, bib: int) -> list[Scan]:
    rows = conn.execute(
        "SELECT id, station, ts FROM scans WHERE bib = ? ORDER BY ts, id",
        (bib,),
    ).fetchall()
    return [Scan(scan_id=r["id"], station=r["station"], ts=r["ts"]) for r in rows]


def _switch_config(
    conn: sqlite3.Connection, course_id: int
) -> Optional[SwitchConfig]:
    row = conn.execute(
        """
        SELECT backup_course_id, switch_position, activated_at
        FROM route_switch_configs WHERE course_id = ?
        """,
        (course_id,),
    ).fetchone()
    if row is None:
        return None
    backup_stations = _course_points(conn, row["backup_course_id"])
    return SwitchConfig(
        backup_stations=backup_stations,
        switch_position=row["switch_position"],
        activated_at=row["activated_at"],
    )


def _get_runner(conn: sqlite3.Connection, bib: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT bib, course_id, started_at FROM runners WHERE bib = ?", (bib,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, f"选手 {bib} 不存在")
    return row


def determine(conn: sqlite3.Connection, bib: int) -> Determination:
    """按当前库内全部扫描重新计算选手判定（查询不计算排名，只做个人核验）。"""
    runner = _get_runner(conn, bib)
    stations = _course_points(conn, runner["course_id"])
    scans = _runner_scans(conn, bib)
    switch = _switch_config(conn, runner["course_id"])
    return build_determination(stations, scans, switch)


# ---------- 赛道 / 选手 ----------

def create_course(
    conn: sqlite3.Connection, name: str, points: list[tuple[int, str]]
) -> int:
    positions = [p for p, _ in points]
    if len(set(positions)) != len(positions):
        raise ServiceError(422, "计时点 position 不可重复")
    if sorted(positions) != list(range(1, len(positions) + 1)):
        raise ServiceError(422, "position 必须从 1 开始连续编号")
    # 站点编号允许重复（同一站点可在赛道的不同位置出现，由不同扫描满足）
    with transaction(conn):
        try:
            cur = conn.execute(
                "INSERT INTO courses (name, created_at) VALUES (?, ?)",
                (name, current_time()),
            )
        except sqlite3.IntegrityError:
            raise ServiceError(409, f"赛道名 {name} 已存在")
        course_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO timing_points (course_id, position, station) VALUES (?, ?, ?)",
            [(course_id, p, s) for p, s in points],
        )
    return course_id


def create_runner(
    conn: sqlite3.Connection, bib: int, course_id: int, started_at: int
) -> None:
    if not conn.execute(
        "SELECT 1 FROM courses WHERE id = ?", (course_id,)
    ).fetchone():
        raise ServiceError(404, f"赛道 {course_id} 不存在")
    with transaction(conn):
        try:
            conn.execute(
                "INSERT INTO runners (bib, course_id, started_at) VALUES (?, ?, ?)",
                (bib, course_id, started_at),
            )
        except sqlite3.IntegrityError:
            raise ServiceError(409, f"号码牌 {bib} 已登记")


# ---------- 备用路线配置与启用 ----------

def configure_switch(
    conn: sqlite3.Connection,
    course_id: int,
    backup_course_id: int,
    switch_position: int,
) -> None:
    if course_id == backup_course_id:
        raise ServiceError(422, "备用路线必须是另一条赛道")
    original = _course_points(conn, course_id)
    if not original:
        raise ServiceError(404, f"赛道 {course_id} 不存在")
    backup = _course_points(conn, backup_course_id)
    if not backup:
        raise ServiceError(404, f"备用赛道 {backup_course_id} 不存在")
    if not 1 <= switch_position <= len(original):
        raise ServiceError(422, "switch_position 超出原赛道位置范围")
    if len(backup) < switch_position:
        raise ServiceError(422, "备用赛道长度不足以覆盖共用前缀")
    # 配置给出共用前缀：两条赛道前 switch_position 个点必须逐一相同
    if original[:switch_position] != backup[:switch_position]:
        raise ServiceError(
            422, "两条赛道的共用前缀计时点不一致，无法在该位置切换"
        )

    existing = conn.execute(
        "SELECT activated_at FROM route_switch_configs WHERE course_id = ?",
        (course_id,),
    ).fetchone()
    with transaction(conn):
        if existing is not None:
            if existing["activated_at"] is not None:
                raise ServiceError(409, "备用路线已启用，配置锁定不可修改")
            conn.execute(
                """
                UPDATE route_switch_configs
                SET backup_course_id = ?, switch_position = ?, configured_at = ?
                WHERE course_id = ?
                """,
                (backup_course_id, switch_position, current_time(), course_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO route_switch_configs
                  (course_id, backup_course_id, switch_position, configured_at)
                VALUES (?, ?, ?, ?)
                """,
                (course_id, backup_course_id, switch_position, current_time()),
            )


def activate_switch(conn: sqlite3.Connection, course_id: int, activated_at: int) -> None:
    row = conn.execute(
        "SELECT activated_at FROM route_switch_configs WHERE course_id = ?",
        (course_id,),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "该赛道尚未配置备用路线")
    if row["activated_at"] is not None:
        raise ServiceError(409, "备用路线已启用，全场只切换一次")

    with transaction(conn):
        conn.execute(
            "UPDATE route_switch_configs SET activated_at = ? WHERE course_id = ?",
            (activated_at, course_id),
        )
        # 启用可能改变已出发选手的路线判定；对已离场者复核，未离场者直接用新判定
        bibs = [
            r["bib"]
            for r in conn.execute(
                "SELECT bib FROM runners WHERE course_id = ?", (course_id,)
            ).fetchall()
        ]
    # 复核刷新在事务外逐条执行（各自独立事务，互不影响）
    for bib in bibs:
        _refresh_review_flag(conn, bib)


# ---------- 扫描上报 ----------

def record_scan(
    conn: sqlite3.Connection,
    scan_code: str,
    bib: int,
    station: str,
    ts: int,
) -> bool:
    """登记一次扫描。返回 True 为新记录，False 为同编号原样重送。"""
    # 先做存在性检查（号码牌不存在直接 404，不产生任何写入）
    _get_runner(conn, bib)

    existing = conn.execute(
        "SELECT bib, station, ts FROM scans WHERE scan_code = ?", (scan_code,)
    ).fetchone()
    if existing is not None:
        if (existing["bib"], existing["station"], existing["ts"]) != (
            bib,
            station,
            ts,
        ):
            raise ServiceError(409, f"扫描编号 {scan_code} 已存在且内容不一致")
        return False  # 原样重送：幂等，不重算

    with transaction(conn):
        conn.execute(
            """
            INSERT INTO scans (scan_code, bib, station, ts, received_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (scan_code, bib, station, ts, current_time()),
        )
    # 迟报/乱序点可能补足缺口或改变路线判定：离场者按规则复核
    _refresh_review_flag(conn, bib)
    return True


def record_scan_batch(conn: sqlite3.Connection, items: list[dict]) -> list[bool]:
    """批量上报：任一号码牌不存在则整批回滚。"""
    # 预校验，保证事务内不再抛 404
    for item in items:
        _get_runner(conn, item["bib"])
    created_flags: list[bool] = []
    touched_bibs: set[int] = set()
    with transaction(conn):
        for item in items:
            existing = conn.execute(
                "SELECT bib, station, ts FROM scans WHERE scan_code = ?",
                (item["scan_code"],),
            ).fetchone()
            if existing is not None:
                if (existing["bib"], existing["station"], existing["ts"]) != (
                    item["bib"],
                    item["station"],
                    item["ts"],
                ):
                    raise ServiceError(
                        409, f"扫描编号 {item['scan_code']} 已存在且内容不一致"
                    )
                created_flags.append(False)
                continue
            conn.execute(
                """
                INSERT INTO scans (scan_code, bib, station, ts, received_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    item["scan_code"],
                    item["bib"],
                    item["station"],
                    item["ts"],
                    current_time(),
                ),
            )
            created_flags.append(True)
            touched_bibs.add(item["bib"])
    for bib in touched_bibs:
        _refresh_review_flag(conn, bib)
    return created_flags


# ---------- 离场登记与复核 ----------

def _refresh_review_flag(conn: sqlite3.Connection, bib: int) -> None:
    """按最新判定刷新离场记录的复核标记。

    - 未离场：什么都不做，查询时直接采用新判定；
    - 已离场且已在复核中：保留标记，等待赛务人工处理（不自动撤销/恢复）；
    - 已离场且原放行已无法验证：置 needs_review，原凭据快照原样保留；
    - 仍可验证：维持已验证状态。
    """
    departure = conn.execute(
        "SELECT needs_review FROM departures WHERE bib = ?", (bib,)
    ).fetchone()
    if departure is None or departure["needs_review"]:
        return
    det = determine(conn, bib)
    if not det.completed:
        with transaction(conn):
            conn.execute(
                """
                UPDATE departures
                SET needs_review = 1,
                    review_reason = ?
                WHERE bib = ?
                """,
                (
                    "迟报数据或备用路线启用后，原放行判定已无法按当前路线验证",
                    bib,
                ),
            )


def register_departure(
    conn: sqlite3.Connection, bib: int, departed_at: int
) -> Determination:
    _get_runner(conn, bib)
    existing = conn.execute(
        "SELECT 1 FROM departures WHERE bib = ?", (bib,)
    ).fetchone()
    if existing is not None:
        raise ServiceError(409, f"选手 {bib} 已登记离场，离场不可撤销")

    det = determine(conn, bib)
    if not det.completed:
        raise ServiceError(409, "核验未通过（当前判定仍有缺点），不予放行")

    snapshot = {
        "registered_at": current_time(),
        "departed_at": departed_at,
        "determination": det.to_dict(),
    }
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO departures
              (bib, departed_at, credential_snapshot, needs_review)
            VALUES (?, ?, ?, 0)
            """,
            (bib, departed_at, json.dumps(snapshot, ensure_ascii=False)),
        )
    return det


def resolve_review(conn: sqlite3.Connection, bib: int) -> dict:
    """赛务复核：按当前判定处理；仍缺点则不能报已验证。"""
    departure = conn.execute(
        "SELECT * FROM departures WHERE bib = ?", (bib,)
    ).fetchone()
    if departure is None:
        raise ServiceError(404, f"选手 {bib} 没有离场记录")
    if not departure["needs_review"]:
        raise ServiceError(409, "该离场记录不处于待复核状态")

    det = determine(conn, bib)
    if not det.completed:
        raise ServiceError(409, "当前判定仍有缺点，不能报已验证")

    with transaction(conn):
        conn.execute(
            "UPDATE departures SET needs_review = 0, reviewed_at = ? WHERE bib = ?",
            (current_time(), bib),
        )
    refreshed = conn.execute(
        "SELECT * FROM departures WHERE bib = ?", (bib,)
    ).fetchone()
    return _departure_dict(refreshed)


def _departure_dict(row: sqlite3.Row) -> dict:
    return {
        "bib": row["bib"],
        "departed_at": row["departed_at"],
        "needs_review": bool(row["needs_review"]),
        "review_reason": row["review_reason"],
        "reviewed_at": row["reviewed_at"],
        "credential_snapshot": json.loads(row["credential_snapshot"]),
    }


# ---------- 查询 ----------

def get_status(conn: sqlite3.Connection, bib: int) -> dict:
    runner = _get_runner(conn, bib)
    det = determine(conn, bib)  # 每次查询都按当前全部扫描重算
    departure_row = conn.execute(
        "SELECT * FROM departures WHERE bib = ?", (bib,)
    ).fetchone()
    payload = {
        "bib": runner["bib"],
        "course_id": runner["course_id"],
        **det.to_dict(),
        "departure": _departure_dict(departure_row) if departure_row else None,
    }
    return payload


def list_courses(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for c in conn.execute("SELECT id, name FROM courses ORDER BY id").fetchall():
        points = [
            {"position": r["position"], "station": r["station"]}
            for r in conn.execute(
                "SELECT position, station FROM timing_points "
                "WHERE course_id = ? ORDER BY position",
                (c["id"],),
            ).fetchall()
        ]
        out.append({"id": c["id"], "name": c["name"], "points": points})
    return out


def get_switch_config(conn: sqlite3.Connection, course_id: int) -> Optional[dict]:
    row = conn.execute(
        """
        SELECT course_id, backup_course_id, switch_position, activated_at
        FROM route_switch_configs WHERE course_id = ?
        """,
        (course_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "course_id": row["course_id"],
        "backup_course_id": row["backup_course_id"],
        "switch_position": row["switch_position"],
        "activated_at": row["activated_at"],
        "configured": True,
    }
