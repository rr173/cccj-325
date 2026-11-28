"""SQLite 连接管理与表结构。

时间一律使用本地整数秒（由现场设备给出，服务端不做时区换算）。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB_PATH = os.environ.get("RACE_VERIFY_DB", "/workspace/race_verify.db")

SCHEMA = """
PRAGMA foreign_keys = ON;

-- 赛道
CREATE TABLE IF NOT EXISTS courses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    created_at  INTEGER NOT NULL
);

-- 赛道上的有序计时点（position 从 1 开始）
-- 注意：同一站点编号允许在一条赛道的不同位置重复出现，
-- 因此只对 position 加唯一约束，station 不唯一。
CREATE TABLE IF NOT EXISTS timing_points (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER NOT NULL REFERENCES courses(id),
    position    INTEGER NOT NULL,
    station     TEXT NOT NULL,
    UNIQUE(course_id, position)
);

-- 备用路线配置（每场赛道至多一条；active 后锁定不可再改，全场只切换一次）
CREATE TABLE IF NOT EXISTS route_switch_configs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id           INTEGER NOT NULL UNIQUE REFERENCES courses(id),
    backup_course_id    INTEGER NOT NULL REFERENCES courses(id),
    switch_position     INTEGER NOT NULL,
    activated_at        INTEGER,
    configured_at       INTEGER NOT NULL,
    CHECK (course_id != backup_course_id),
    CHECK (switch_position >= 1)
);

-- 选手：出发时取得一条赛道
CREATE TABLE IF NOT EXISTS runners (
    bib         INTEGER PRIMARY KEY,
    course_id   INTEGER NOT NULL REFERENCES courses(id),
    started_at  INTEGER NOT NULL
);

-- 核验员上报的实测扫描：同一扫描编号可原样重送（幂等）
CREATE TABLE IF NOT EXISTS scans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_code   TEXT NOT NULL UNIQUE,
    bib         INTEGER NOT NULL REFERENCES runners(bib),
    station     TEXT NOT NULL,
    ts          INTEGER NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scans_bib_ts ON scans(bib, ts);

-- 终点登记的实际离场；credential_snapshot 保留登记时刻的判定凭据（不可变）
CREATE TABLE IF NOT EXISTS departures (
    bib                     INTEGER PRIMARY KEY REFERENCES runners(bib),
    departed_at             INTEGER NOT NULL,
    credential_snapshot     TEXT NOT NULL,
    needs_review            INTEGER NOT NULL DEFAULT 0,
    review_reason           TEXT,
    reviewed_at             INTEGER
);

-- 接驳班次：active 正常 / truncated 已折返（new_terminal_position 为新终点）/ cancelled 已取消
CREATE TABLE IF NOT EXISTS shuttle_trips (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    capacity                INTEGER NOT NULL CHECK (capacity > 0),
    status                  TEXT NOT NULL DEFAULT 'active',
    new_terminal_position   INTEGER,
    created_at              INTEGER NOT NULL
);

-- 班次的有序停靠点：position 从 1 连续编号，同名站由 position 区分；
-- status: pending 未办结 / completed 已办结 / skipped 折返或取消后不再停靠
CREATE TABLE IF NOT EXISTS shuttle_stops (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id         INTEGER NOT NULL REFERENCES shuttle_trips(id),
    position        INTEGER NOT NULL,
    station         TEXT NOT NULL,
    planned_ts      INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    completed_at    INTEGER,
    UNIQUE(trip_id, position)
);

-- 接驳请求：同一号码牌至多一单未完成（pending/booked），到达目的站实际下车后结单
CREATE TABLE IF NOT EXISTS shuttle_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bib         INTEGER NOT NULL REFERENCES runners(bib),
    origin      TEXT NOT NULL,
    destination TEXT NOT NULL,
    earliest_ts INTEGER NOT NULL,
    status      TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shuttle_requests_bib ON shuttle_requests(bib, status);

-- 一次安排（直达或换乘一次）订妥的整段行程
CREATE TABLE IF NOT EXISTS shuttle_bookings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  INTEGER NOT NULL REFERENCES shuttle_requests(id),
    kind        TEXT NOT NULL,  -- initial 受理时订妥 / rebook 失效后重排
    status      TEXT NOT NULL DEFAULT 'active',  -- active / released / fulfilled
    created_at  INTEGER NOT NULL
);

-- 行程车段：booked 已预约 → boarded 已上车 → completed 已下车；released 失效释放
CREATE TABLE IF NOT EXISTS shuttle_legs (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id              INTEGER NOT NULL REFERENCES shuttle_bookings(id),
    request_id              INTEGER NOT NULL REFERENCES shuttle_requests(id),
    leg_index               INTEGER NOT NULL,
    trip_id                 INTEGER NOT NULL REFERENCES shuttle_trips(id),
    board_position          INTEGER NOT NULL,
    alight_position         INTEGER NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'booked',
    boarded_at              INTEGER,
    alighted_at             INTEGER,
    actual_alight_position  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_shuttle_legs_request ON shuttle_legs(request_id, status);
CREATE INDEX IF NOT EXISTS idx_shuttle_legs_trip ON shuttle_legs(trip_id, status);

-- 调度命令幂等：操作编号 → 原处理结果（仅记录处理成功的命令）
CREATE TABLE IF NOT EXISTS shuttle_operations (
    op_id       TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    content     TEXT NOT NULL,
    response    TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);

-- 调度命令流元数据（last_now = 上一命令的赛事时间，保证非递减办理）
CREATE TABLE IF NOT EXISTS shuttle_meta (
    key     TEXT PRIMARY KEY,
    value   INTEGER NOT NULL
);

-- ========== 补给调拨 ==========

-- 补给站（调拨单与入库均引用已登记站）
CREATE TABLE IF NOT EXISTS supply_stations (
    station     TEXT PRIMARY KEY,
    created_at  INTEGER NOT NULL
);

-- 批号台账：同一品种的同一批号跨站共用到期时刻与召回状态；召回不可撤销
CREATE TABLE IF NOT EXISTS supply_lots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    variety     TEXT NOT NULL,
    lot_no      TEXT NOT NULL,
    expiry_at   INTEGER NOT NULL,
    recalled    INTEGER NOT NULL DEFAULT 0,
    recalled_at INTEGER,
    created_at  INTEGER NOT NULL,
    UNIQUE(variety, lot_no)
);

-- 各站各批库存单量账目；合格/隔离状态由批号召回状态与当前赛事时间派生
-- （批号全局召回或到期后，各站尚存货物统一视为隔离，不再搬移账目）
CREATE TABLE IF NOT EXISTS supply_stock (
    station     TEXT NOT NULL REFERENCES supply_stations(station),
    lot_id      INTEGER NOT NULL REFERENCES supply_lots(id),
    quantity    INTEGER NOT NULL CHECK (quantity >= 0),
    PRIMARY KEY (station, lot_id)
);

-- 调拨单：open 办理中 / settled 已结清（shortage 记短缺，不退回来源站）
CREATE TABLE IF NOT EXISTS supply_transfers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL REFERENCES supply_stations(station),
    destination   TEXT NOT NULL REFERENCES supply_stations(station),
    variety       TEXT NOT NULL,
    quantity      INTEGER NOT NULL CHECK (quantity > 0),
    min_expiry    INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open',
    shortage      INTEGER,
    settled_at    INTEGER,
    created_at    INTEGER NOT NULL,
    CHECK (source <> destination)
);
CREATE INDEX IF NOT EXISTS idx_supply_transfers_open
    ON supply_transfers(source, variety, status);

-- 在途批次：一次发运由服务选批，按实际批号拆成若干批，立即离开来源站
CREATE TABLE IF NOT EXISTS supply_shipments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    transfer_id   INTEGER NOT NULL REFERENCES supply_transfers(id),
    lot_id        INTEGER NOT NULL REFERENCES supply_lots(id),
    quantity      INTEGER NOT NULL CHECK (quantity > 0),
    received      INTEGER NOT NULL DEFAULT 0 CHECK (received <= quantity),
    shipped_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_supply_shipments_transfer ON supply_shipments(transfer_id);

-- 点收流水：可分次点收；qualified 为点收时刻判定，事后召回/到期不倒扣
CREATE TABLE IF NOT EXISTS supply_receipts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    shipment_id   INTEGER NOT NULL REFERENCES supply_shipments(id),
    transfer_id   INTEGER NOT NULL REFERENCES supply_transfers(id),
    lot_id        INTEGER NOT NULL REFERENCES supply_lots(id),
    station       TEXT NOT NULL,
    quantity      INTEGER NOT NULL CHECK (quantity > 0),
    qualified     INTEGER NOT NULL,
    received_at   INTEGER NOT NULL
);

-- 站内直接发放流水（发给选手，不占用任何调拨单预留）
CREATE TABLE IF NOT EXISTS supply_issues (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    station     TEXT NOT NULL,
    variety     TEXT NOT NULL,
    lot_id      INTEGER NOT NULL REFERENCES supply_lots(id),
    quantity    INTEGER NOT NULL CHECK (quantity > 0),
    issued_at   INTEGER NOT NULL
);

-- 补给写操作幂等：操作编号 → 原处理结果（仅记录处理成功的命令）
CREATE TABLE IF NOT EXISTS supply_operations (
    op_id       TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    content     TEXT NOT NULL,
    response    TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);

-- 补给命令流元数据（last_now = 上一成功操作的赛事时间；查询以此为准）
CREATE TABLE IF NOT EXISTS supply_meta (
    key     TEXT PRIMARY KEY,
    value   INTEGER NOT NULL
);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个连接（WAL，行外外键；本应用为单进程，允许跨线程复用）。"""
    conn = sqlite3.connect(
        db_path or DEFAULT_DB_PATH,
        check_same_thread=False,
        isolation_level=None,  # 自动提交，事务由服务层显式控制
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式事务：提交成功才落库，异常一律回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
