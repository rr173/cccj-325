"""端到端 API 测试：FastAPI + SQLite（每个测试独立临时库）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from race_verify.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def _make_course(client, name: str, stations: list[str]) -> int:
    resp = client.post(
        "/courses",
        json={
            "name": name,
            "points": [
                {"position": i, "station": st}
                for i, st in enumerate(stations, start=1)
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _scan(client, code: str, bib: int, station: str, ts: int):
    return client.post(
        "/scans",
        json={"scan_code": code, "bib": bib, "station": station, "ts": ts},
    )


# ---------- 基础核验链路 ----------

def test_full_flow_completion_and_status(client):
    course = _make_course(client, "10K", ["A", "B", "C"])
    r = client.post(
        "/runners", json={"bib": 101, "course_id": course, "started_at": 0}
    )
    assert r.status_code == 201

    assert _scan(client, "s1", 101, "A", 10).status_code == 201
    assert _scan(client, "s2", 101, "B", 20).status_code == 201
    st = client.get("/runners/101/status").json()
    assert st["verified_up_to"] == 2
    assert st["completed"] is False

    assert _scan(client, "s3", 101, "C", 30).status_code == 201
    st = client.get("/runners/101/status").json()
    assert st["completed"] is True
    assert st["route"] == "original"
    assert st["departure"] is None


def test_scan_idempotent_resend_and_conflict(client):
    course = _make_course(client, "10K", ["A", "B"])
    client.post("/runners", json={"bib": 101, "course_id": course, "started_at": 0})

    r1 = _scan(client, "s1", 101, "A", 10)
    assert r1.json()["created"] is True
    # 原样重送：幂等
    r2 = _scan(client, "s1", 101, "A", 10)
    assert r2.status_code == 200
    assert r2.json()["created"] is False
    # 同编号不同内容：冲突
    r3 = _scan(client, "s1", 101, "A", 99)
    assert r3.status_code == 409
    # 未知号码牌
    r4 = _scan(client, "x", 999, "A", 10)
    assert r4.status_code == 404


def test_late_report_fills_gap_then_departure(client):
    course = _make_course(client, "10K", ["A", "B", "C"])
    client.post("/runners", json={"bib": 101, "course_id": course, "started_at": 0})
    _scan(client, "s1", 101, "A", 10)
    _scan(client, "s3", 101, "C", 30)
    assert client.get("/runners/101/status").json()["verified_up_to"] == 1

    # 未完成不能登记离场
    r = client.post("/departures", json={"bib": 101, "departed_at": 35})
    assert r.status_code == 409

    # 迟报 B 补足缺口
    _scan(client, "s2", 101, "B", 20)
    assert client.get("/runners/101/status").json()["completed"] is True

    r = client.post("/departures", json={"bib": 101, "departed_at": 35})
    assert r.status_code == 201
    dep = r.json()
    assert dep["needs_review"] is False
    # 凭据快照保留了登记时刻的判定
    assert dep["credential_snapshot"]["determination"]["completed"] is True

    # 已登记离场不能撤销/重复登记
    assert client.post(
        "/departures", json={"bib": 101, "departed_at": 36}
    ).status_code == 409


def test_repeated_station_requires_distinct_scans(client):
    course = _make_course(client, "LOOP", ["X", "Y", "X"])
    client.post("/runners", json={"bib": 7, "course_id": course, "started_at": 0})
    _scan(client, "s1", 7, "X", 10)
    _scan(client, "s2", 7, "Y", 20)
    assert client.get("/runners/7/status").json()["verified_up_to"] == 2
    _scan(client, "s3", 7, "X", 30)
    st = client.get("/runners/7/status").json()
    assert st["verified_up_to"] == 3
    assert st["completed"] is True


def test_batch_upload_atomic_on_unknown_bib(client):
    course = _make_course(client, "10K", ["A"])
    client.post("/runners", json={"bib": 101, "course_id": course, "started_at": 0})
    r = client.post(
        "/scans/batch",
        json={
            "scans": [
                {"scan_code": "b1", "bib": 101, "station": "A", "ts": 10},
                {"scan_code": "b2", "bib": 888, "station": "A", "ts": 11},
            ]
        },
    )
    assert r.status_code == 404
    # 整批回滚：b1 也不应落库
    assert _scan(client, "b1", 101, "A", 10).json()["created"] is True


# ---------- 备用路线 ----------

@pytest.fixture()
def switched_courses(client):
    original = _make_course(client, "MAIN", ["A", "B", "C", "D"])
    backup = _make_course(client, "ALT", ["A", "B", "E", "F"])
    return original, backup


def _configure_and_activate(client, original: int, backup: int, at: int):
    r = client.put(
        f"/courses/{original}/switch",
        json={
            "course_id": original,
            "backup_course_id": backup,
            "switch_position": 2,
        },
    )
    assert r.status_code == 200, r.text
    r = client.post(
        f"/courses/{original}/switch/activate", json={"activated_at": at}
    )
    assert r.status_code == 200, r.text


def test_switch_config_validation(client, switched_courses):
    original, backup = switched_courses
    # 前缀不一致
    other = _make_course(client, "OTHER", ["A", "Z"])
    r = client.put(
        f"/courses/{original}/switch",
        json={"course_id": original, "backup_course_id": other,
              "switch_position": 2},
    )
    assert r.status_code == 422
    # 位置越界
    r = client.put(
        f"/courses/{original}/switch",
        json={"course_id": original, "backup_course_id": backup,
              "switch_position": 9},
    )
    assert r.status_code == 422
    # 合法配置
    r = client.put(
        f"/courses/{original}/switch",
        json={"course_id": original, "backup_course_id": backup,
              "switch_position": 2},
    )
    assert r.status_code == 200


def test_switch_routes_split_by_activation_time(client, switched_courses):
    original, backup = switched_courses
    _configure_and_activate(client, original, backup, at=100)
    client.post("/runners", json={"bib": 1, "course_id": original, "started_at": 0})
    client.post("/runners", json={"bib": 2, "course_id": original, "started_at": 0})

    # 选手 1：B 时刻 50 < 100，走原路线
    for code, stn, ts in [
        ("1a", "A", 10), ("1b", "B", 50), ("1c", "C", 60), ("1d", "D", 70)
    ]:
        _scan(client, code, 1, stn, ts)
    det1 = client.get("/runners/1/status").json()
    assert det1["route"] == "original"
    assert det1["completed"] is True

    # 选手 2：B 时刻 100 == 启用时刻，走备用路线
    for code, stn, ts in [
        ("2a", "A", 10), ("2b", "B", 100), ("2e", "E", 110), ("2f", "F", 120)
    ]:
        _scan(client, code, 2, stn, ts)
    det2 = client.get("/runners/2/status").json()
    assert det2["route"] == "backup"
    assert det2["completed"] is True


def test_activation_locks_configuration(client, switched_courses):
    original, backup = switched_courses
    _configure_and_activate(client, original, backup, at=100)
    # 再次启用：全场只切换一次
    r = client.post(
        f"/courses/{original}/switch/activate", json={"activated_at": 200}
    )
    assert r.status_code == 409
    # 启用后改配置：锁定
    r = client.put(
        f"/courses/{original}/switch",
        json={"course_id": original, "backup_course_id": backup,
              "switch_position": 1},
    )
    assert r.status_code == 409


def test_earliest_switch_time_decides_route(client, switched_courses):
    """同时支持两种路线时按最早切换时刻定线，不因备用后缀缺点挑更晚切换。"""
    original, backup = switched_courses
    _configure_and_activate(client, original, backup, at=100)
    client.post("/runners", json={"bib": 9, "course_id": original, "started_at": 0})
    for code, stn, ts in [
        ("a", "A", 10),
        ("b1", "B", 100),   # 最早合法切换时刻 >= 100
        ("b2", "B", 150),   # 更晚的 B
        ("c", "C", 160),
        ("d", "D", 170),    # 原后缀齐全
    ]:
        _scan(client, code, 9, stn, ts)
    det = client.get("/runners/9/status").json()
    assert det["route"] == "backup"
    assert det["switch_ts"] == 100
    assert det["completed"] is False  # 备用后缀 E/F 缺失


# ---------- 离场、迟报与复核 ----------

def test_same_route_late_reports_never_invalidate_departure(client):
    """同路线上新增扫描只会补足缺口，不会缩短已完成前缀，离场保持有效。"""
    course = _make_course(client, "MAIN", ["A", "B", "C"])
    client.post("/runners", json={"bib": 101, "course_id": course, "started_at": 0})
    _scan(client, "s1", 101, "A", 10)
    _scan(client, "s2", 101, "B", 20)
    _scan(client, "s3", 101, "C", 30)
    client.post("/departures", json={"bib": 101, "departed_at": 35})

    # 各种迟报/乱序旧点
    _scan(client, "s4", 101, "B", 15)
    _scan(client, "s5", 101, "C", 25)
    _scan(client, "s6", 101, "A", 5)

    dep = client.get("/departures/101").json()
    assert dep["needs_review"] is False
    # 原凭据快照始终保留
    assert dep["credential_snapshot"]["determination"]["verified_up_to"] == 3
    assert client.get("/runners/101/status").json()["completed"] is True
    # 无待办时调用复核接口报错
    assert client.post("/departures/101/review").status_code == 409


def test_switch_activation_invalidates_departure_then_review_flow(client):
    """启用备用路线后原放行无法验证：标记待复核、凭据保留；补足后复核通过。"""
    original = _make_course(client, "MAIN", ["A", "B", "C", "D"])
    backup = _make_course(client, "ALT", ["A", "B", "E", "F"])
    client.post("/runners", json={"bib": 101, "course_id": original, "started_at": 0})

    # 先配置但不启用，选手按原路线完赛并离场
    r = client.put(
        f"/courses/{original}/switch",
        json={"course_id": original, "backup_course_id": backup,
              "switch_position": 2},
    )
    assert r.status_code == 200
    for code, stn, ts in [
        ("s1", "A", 10), ("s2", "B", 20), ("s3", "C", 30), ("s4", "D", 40)
    ]:
        _scan(client, code, 101, stn, ts)
    assert client.get("/runners/101/status").json()["completed"] is True
    client.post("/departures", json={"bib": 101, "departed_at": 45})

    # 启用时刻 15：B 的有效时刻 20 >= 15，路线切到备用，E/F 缺失
    r = client.post(
        f"/courses/{original}/switch/activate", json={"activated_at": 15}
    )
    assert r.status_code == 200
    dep = client.get("/departures/101").json()
    assert dep["needs_review"] is True
    assert dep["review_reason"]
    # 原凭据保留，未被覆盖
    assert dep["credential_snapshot"]["determination"]["route"] == "original"
    assert dep["reviewed_at"] is None

    # 复核时仍缺点 -> 不能报已验证
    r = client.post("/departures/101/review")
    assert r.status_code == 409
    assert client.get("/departures/101").json()["needs_review"] is True

    # 迟报补足备用后缀
    _scan(client, "s5", 101, "E", 35)
    _scan(client, "s6", 101, "F", 42)
    # 待复核标记不会因迟报自动清除
    assert client.get("/departures/101").json()["needs_review"] is True
    # 赛务按当前判定复核：现在可验证，予以确认
    r = client.post("/departures/101/review")
    assert r.status_code == 200
    body = r.json()
    assert body["needs_review"] is False
    assert body["reviewed_at"] is not None
    # 原凭据仍在
    assert body["credential_snapshot"]["determination"]["route"] == "original"
    assert client.get("/runners/101/status").json()["completed"] is True


def test_switch_activation_keeps_early_runner_on_original(client, switched_courses):
    """切换点时刻早于启用时刻的已离场选手不受启用影响。"""
    original, backup = switched_courses
    client.post("/runners", json={"bib": 3, "course_id": original, "started_at": 0})
    client.put(
        f"/courses/{original}/switch",
        json={"course_id": original, "backup_course_id": backup,
              "switch_position": 2},
    )
    for code, stn, ts in [
        ("a", "A", 10), ("b", "B", 50), ("c", "C", 60), ("d", "D", 70)
    ]:
        _scan(client, code, 3, stn, ts)
    client.post("/departures", json={"bib": 3, "departed_at": 75})

    client.post(
        f"/courses/{original}/switch/activate", json={"activated_at": 100}
    )
    dep = client.get("/departures/3").json()
    assert dep["needs_review"] is False
    assert client.get("/runners/3/status").json()["route"] == "original"
