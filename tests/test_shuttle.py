"""接驳调度端到端测试：FastAPI + SQLite（每个测试独立临时库）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from race_verify.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def race(client):
    """一条赛道 + 若干已登记号码牌。"""
    resp = client.post(
        "/courses",
        json={"name": "RACE", "points": [{"position": 1, "station": "S"}]},
    )
    assert resp.status_code == 201, resp.text
    course_id = resp.json()["id"]
    for bib in (1, 2, 3, 4, 5, 6, 7, 8):
        r = client.post(
            "/runners", json={"bib": bib, "course_id": course_id, "started_at": 0}
        )
        assert r.status_code == 201, r.text
    return course_id


def _trip(client, op, now, capacity, stops):
    """stops: [(station, planned_ts), ...]"""
    return client.post(
        "/shuttles/trips",
        json={
            "op_id": op,
            "now": now,
            "capacity": capacity,
            "stops": [
                {"position": i, "station": st, "planned_ts": ts}
                for i, (st, ts) in enumerate(stops, start=1)
            ],
        },
    )


def _request(client, op, now, bib, origin, destination, earliest=0):
    return client.post(
        "/shuttles/requests",
        json={
            "op_id": op,
            "now": now,
            "bib": bib,
            "origin": origin,
            "destination": destination,
            "earliest_ts": earliest,
        },
    )


def _complete(client, op, now, trip, position, alighting=(), boarding=()):
    return client.post(
        f"/shuttles/trips/{trip}/stops/{position}/complete",
        json={
            "op_id": op,
            "now": now,
            "alighting": list(alighting),
            "boarding": list(boarding),
        },
    )


def _cancel(client, op, now, trip):
    return client.post(
        f"/shuttles/trips/{trip}/cancel", json={"op_id": op, "now": now}
    )


def _truncate(client, op, now, trip, new_terminal):
    return client.post(
        f"/shuttles/trips/{trip}/truncate",
        json={"op_id": op, "now": now, "new_terminal_position": new_terminal},
    )


def _rearrange(client, op, now, request_id):
    return client.post(
        f"/shuttles/requests/{request_id}/rearrange",
        json={"op_id": op, "now": now},
    )


# ---------- 班次录入 ----------

def test_create_trip_validation(client):
    # 计划时间必须严格递增
    r = _trip(client, "t1", 0, 10, [("A", 100), ("B", 100), ("C", 300)])
    assert r.status_code == 422
    # 停靠位置必须从 1 连续编号
    r = client.post(
        "/shuttles/trips",
        json={
            "op_id": "t2",
            "now": 0,
            "capacity": 10,
            "stops": [
                {"position": 1, "station": "A", "planned_ts": 100},
                {"position": 3, "station": "B", "planned_ts": 200},
            ],
        },
    )
    assert r.status_code == 422
    # 载客量必须为正、至少两个停靠点
    r = _trip(client, "t3", 0, 0, [("A", 100), ("B", 200)])
    assert r.status_code == 422
    r = _trip(client, "t4", 0, 10, [("A", 100)])
    assert r.status_code == 422
    # 合法班次
    r = _trip(client, "t5", 0, 40, [("A", 100), ("B", 200), ("C", 300)])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "active"
    assert body["terminal_position"] == 3
    assert [s["station"] for s in body["stops"]] == ["A", "B", "C"]
    assert body["segments"] == [
        {"from_position": 1, "to_position": 2, "occupied": 0, "capacity": 40},
        {"from_position": 2, "to_position": 3, "occupied": 0, "capacity": 40},
    ]


def test_same_name_stops_distinguished_by_position(client, race):
    r = _trip(client, "t1", 0, 10, [("A", 100), ("B", 200), ("A", 300)])
    assert r.status_code == 201
    trip = r.json()["id"]
    # 从 B 到第二次出现的 A：使用位置 2 -> 3
    r = _request(client, "r1", 0, 1, "B", "A")
    assert r.status_code == 201
    leg = r.json()["reservation"][0]
    assert (leg["board_position"], leg["alight_position"]) == (2, 3)
    assert leg["alight_planned_ts"] == 300


# ---------- 订座：直达 / 换乘 / 优先级 ----------

def test_direct_booking_and_request_view(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200), ("D", 300)])
    r = _request(client, "r1", 0, 1, "A", "D", earliest=50)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "booked"
    assert body["needs_arrangement"] is False
    assert len(body["reservation"]) == 1
    leg = body["reservation"][0]
    assert (leg["board_station"], leg["alight_station"]) == ("A", "D")
    assert (leg["board_position"], leg["alight_position"]) == (1, 3)
    assert leg["status"] == "booked"
    assert body["events"] == []


def test_booking_respects_earliest_ts_and_now(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    # 上车站计划时间早于最早可上车时间：不可订
    r = _request(client, "r2", 0, 2, "A", "B", earliest=150)
    assert r.json()["status"] == "pending"
    # 上车站计划时间早于当前时间：不可订
    r = _request(client, "r1", 150, 1, "A", "B")
    assert r.status_code == 201
    assert r.json()["status"] == "pending"
    assert r.json()["needs_arrangement"] is True
    # 满足两个下限后可订
    _trip(client, "t2", 150, 10, [("A", 160), ("B", 260)])
    r = _request(client, "r3", 150, 3, "A", "B", earliest=150)
    assert r.json()["status"] == "booked"


def test_transfer_booking_and_strict_time_condition(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("X", 200)])
    # 计划发车 == 前车计划到达：不满足「早于」，不可换乘
    _trip(client, "t2", 0, 10, [("X", 200), ("D", 300)])
    _trip(client, "t3", 0, 10, [("X", 250), ("D", 350)])
    r = _request(client, "r1", 0, 1, "A", "D")
    body = r.json()
    assert body["status"] == "booked"
    legs = body["reservation"]
    assert len(legs) == 2
    assert legs[0]["alight_station"] == "X"
    assert legs[1]["trip_id"] == 3  # 选了计划发车 250 的班次
    assert legs[1]["board_station"] == "X"


def test_transfer_requires_same_station(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("X", 200)])
    _trip(client, "t2", 0, 10, [("Y", 250), ("D", 350)])  # 不同站，无法换乘
    r = _request(client, "r1", 0, 1, "A", "D")
    assert r.json()["status"] == "pending"


def test_priority_earliest_arrival_then_fewer_legs_then_trip_id(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("X", 200)])
    _trip(client, "t2", 0, 10, [("X", 250), ("D", 400)])   # 换乘到达 400
    _trip(client, "t3", 0, 10, [("A", 100), ("D", 500)])   # 直达到达 500
    # 最早到达优先：换乘 400 胜过直达 500
    r = _request(client, "r1", 0, 1, "A", "D")
    legs = r.json()["reservation"]
    assert len(legs) == 2 and legs[1]["alight_planned_ts"] == 400

    # 直达更早到达：选直达
    _trip(client, "t4", 0, 10, [("A", 100), ("D", 300)])
    r = _request(client, "r2", 0, 2, "A", "D")
    legs = r.json()["reservation"]
    assert len(legs) == 1 and legs[0]["trip_id"] == 4

    # 到达相同则少换乘优先；同为直达再按班次编号
    _trip(client, "t5", 0, 10, [("A", 100), ("D", 300)])
    r = _request(client, "r3", 0, 3, "A", "D")
    legs = r.json()["reservation"]
    assert len(legs) == 1 and legs[0]["trip_id"] == 4  # 编号较小


def test_segment_capacity_independent_and_reusable(client, race):
    # 载客量 1：相邻区间分别计算，前段下车后座位可供后续区间
    _trip(client, "t1", 0, 1, [("A", 100), ("B", 200), ("C", 300)])
    assert _request(client, "r1", 0, 1, "A", "B").json()["status"] == "booked"
    # A->B 区间已满
    assert _request(client, "r2", 0, 2, "A", "B").json()["status"] == "pending"
    # B->C 区间仍空：可订
    assert _request(client, "r3", 0, 3, "B", "C").json()["status"] == "booked"
    # A->C 占用两段，A->B 段满：不可订
    assert _request(client, "r4", 0, 4, "A", "C").json()["status"] == "pending"

    trip = client.get("/shuttles/trips/1").json()
    assert [s["occupied"] for s in trip["segments"]] == [1, 1]


def test_one_unfinished_request_per_bib(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    assert _request(client, "r1", 0, 1, "A", "B").status_code == 201
    # 同一选手已有未完成单
    r = _request(client, "r2", 0, 1, "A", "B")
    assert r.status_code == 409
    # 完成行程结单后可再开新单
    _complete(client, "c1", 100, 1, 1, boarding=[1])
    _complete(client, "c2", 200, 1, 2, alighting=[1])
    assert client.get("/shuttles/requests/1").json()["status"] == "completed"
    assert _request(client, "r3", 200, 1, "A", "B").status_code == 201


def test_request_requires_registered_bib_and_distinct_stations(client, race):
    r = _request(client, "r1", 0, 999, "A", "B")
    assert r.status_code == 404
    r = _request(client, "r2", 0, 1, "A", "A")
    assert r.status_code == 422


# ---------- 站点办结 ----------

def test_stop_completion_flow_and_events(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200), ("D", 300)])
    _request(client, "r1", 0, 1, "A", "D")
    _request(client, "r2", 0, 2, "B", "D")

    # 办结不得早于该站计划时间
    assert _complete(client, "c0", 99, 1, 1, boarding=[1]).status_code == 409
    # 必须按停靠顺序办结
    assert _complete(client, "c0b", 200, 1, 2, boarding=[2]).status_code == 409
    # 无预约不能上车
    assert _complete(client, "c0c", 100, 1, 1, boarding=[9]).status_code == 409

    r = _complete(client, "c1", 100, 1, 1, boarding=[1])
    assert r.status_code == 200, r.text
    assert r.json()["trip"]["stops"][0]["status"] == "completed"
    assert r.json()["trip"]["stops"][0]["boarded"] == [1]

    r = _complete(client, "c2", 200, 1, 2, boarding=[2])
    assert r.status_code == 200
    assert r.json()["trip"]["stops"][1]["boarded"] == [2]

    # 到约定下车位置的在车乘客须逐一登记下车才能办结
    assert _complete(client, "c3", 300, 1, 3, alighting=[1]).status_code == 409
    r = _complete(client, "c3b", 300, 1, 3, alighting=[1, 2])
    assert r.status_code == 200
    assert sorted(r.json()["completed_requests"]) == [1, 2]

    req = client.get("/shuttles/requests/1").json()
    assert req["status"] == "completed"
    assert req["needs_arrangement"] is False
    assert [(e["type"], e["station"], e["ts"]) for e in req["events"]] == [
        ("boarded", "A", 100),
        ("alighted", "D", 300),
    ]
    # 班次查询：各段均已走过
    trip = client.get("/shuttles/trips/1").json()
    assert trip["segments"] == []
    assert trip["stops"][2]["alighted"] == [1, 2]


def test_completion_lists_validation(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    _request(client, "r1", 0, 1, "A", "B")
    # 名单重复
    assert _complete(client, "c1", 100, 1, 1, boarding=[1, 1]).status_code == 422
    # 同站同一人既下又上
    assert (
        _complete(client, "c2", 100, 1, 1, alighting=[1], boarding=[1]).status_code
        == 422
    )


def test_failed_completion_leaves_no_partial_state(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    _request(client, "r1", 0, 1, "A", "B")
    # 上车名单混入无预约号码牌：整单拒绝
    r = _complete(client, "c1", 100, 1, 1, boarding=[1, 9])
    assert r.status_code == 409
    # 状态未变：站点未办结、预约仍有效、占座不变
    trip = client.get("/shuttles/trips/1").json()
    assert trip["stops"][0]["status"] == "pending"
    assert trip["segments"][0]["occupied"] == 1
    req = client.get("/shuttles/requests/1").json()
    assert req["status"] == "booked"
    assert req["events"] == []
    # 失败的命令不占用操作编号：修正后可重办
    r = _complete(client, "c1", 100, 1, 1, boarding=[1])
    assert r.status_code == 200


def test_no_show_reservation_expires_and_rearranged(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    _trip(client, "t2", 0, 10, [("A", 300), ("B", 400)])
    r = _request(client, "r1", 0, 1, "A", "B")
    assert r.json()["reservation"][0]["trip_id"] == 1

    # 班次 1 首站办结，选手未上车：预约失效并自动重排到班次 2
    r = _complete(client, "c1", 100, 1, 1, boarding=[])
    assert r.status_code == 200
    assert r.json()["rearranged"] == [{"request_id": 1, "bib": 1, "status": "booked"}]
    req = client.get("/shuttles/requests/1").json()
    assert req["status"] == "booked"
    assert req["reservation"][0]["trip_id"] == 2
    assert req["events"] == []  # 从未上车

    # 班次 1 的占座已释放
    trip = client.get("/shuttles/trips/1").json()
    assert all(s["occupied"] == 0 for s in trip["segments"])


def test_no_show_releases_all_unboarded_legs(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("X", 200)])
    _trip(client, "t2", 0, 10, [("X", 300), ("D", 400)])
    r = _request(client, "r1", 0, 1, "A", "D")
    assert [l["trip_id"] for l in r.json()["reservation"]] == [1, 2]
    # 未赶上第一段：所有尚未上车的车段（含换乘段）一并失效
    r = _complete(client, "c1", 100, 1, 1, boarding=[])
    assert r.json()["rearranged"] == [{"request_id": 1, "bib": 1, "status": "pending"}]
    req = client.get("/shuttles/requests/1").json()
    assert req["status"] == "pending"
    assert req["reservation"] == []
    trip2 = client.get("/shuttles/trips/2").json()
    assert all(s["occupied"] == 0 for s in trip2["segments"])


def test_transfer_boarding_requires_confirmed_alighting(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("X", 200)])
    _trip(client, "t2", 0, 10, [("X", 300), ("D", 400)])
    _trip(client, "t3", 0, 10, [("X", 350), ("D", 450)])
    _request(client, "r1", 0, 1, "A", "D")
    _complete(client, "c1", 100, 1, 1, boarding=[1])  # 上前车

    # 前车 X 站尚未办结（未确认下车），后车不能为其办理上车
    r = _complete(client, "c2", 300, 2, 1, boarding=[1])
    assert r.status_code == 409
    # 后车 X 站办结时未上车：预约失效；人在车上，从前车约定下车处接续重排
    r = _complete(client, "c3", 300, 2, 1, boarding=[])
    assert r.status_code == 200
    req = client.get("/shuttles/requests/1").json()
    # 重排到班次 3（X 计划发车 350 > 前车 X 计划到达 200 且不早于当前时间）
    assert req["status"] == "booked"
    assert [l["trip_id"] for l in req["reservation"]] == [1, 3]

    # 前车 X 站办结：登记下车
    _complete(client, "c4", 320, 1, 2, alighting=[1])
    # 现已确认下车，可上后车
    _complete(client, "c5", 350, 3, 1, boarding=[1])
    _complete(client, "c6", 450, 3, 2, alighting=[1])
    assert client.get("/shuttles/requests/1").json()["status"] == "completed"


# ---------- 取消与折返 ----------

def test_cancel_trip_rearranges_and_locks_after_first_stop(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    _trip(client, "t2", 0, 10, [("A", 300), ("B", 400)])
    _request(client, "r1", 0, 1, "A", "B")

    r = _cancel(client, "x1", 50, 1)
    assert r.status_code == 200
    assert r.json()["trip"]["status"] == "cancelled"
    assert r.json()["rearranged"] == [{"request_id": 1, "bib": 1, "status": "booked"}]
    req = client.get("/shuttles/requests/1").json()
    assert req["reservation"][0]["trip_id"] == 2

    # 已取消不能重复取消
    assert _cancel(client, "x2", 60, 1).status_code == 409
    # 首站办结后不可取消
    _complete(client, "c1", 300, 2, 1, boarding=[1])
    assert _cancel(client, "x3", 300, 2).status_code == 409


def test_cancel_without_alternative_leaves_pending(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    _request(client, "r1", 0, 1, "A", "B")
    r = _cancel(client, "x1", 50, 1)
    assert r.json()["rearranged"] == [{"request_id": 1, "bib": 1, "status": "pending"}]
    req = client.get("/shuttles/requests/1").json()
    assert req["status"] == "pending"
    assert req["needs_arrangement"] is True
    assert req["reservation"] == []


def test_truncate_moves_alighting_and_rearranges_onboard_passenger(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200), ("C", 300), ("D", 400)])
    _trip(client, "t2", 0, 10, [("B", 500), ("D", 600)])
    _request(client, "r1", 0, 1, "A", "D")
    _complete(client, "c1", 100, 1, 1, boarding=[1])  # 已上车

    # 折返：新终点为位置 2（B），后续各站不再停靠
    r = _truncate(client, "x1", 150, 1, 2)
    assert r.status_code == 200, r.text
    trip = r.json()["trip"]
    assert trip["status"] == "truncated"
    assert trip["terminal_position"] == 2
    assert [s["status"] for s in trip["stops"]] == [
        "completed", "pending", "skipped", "skipped",
    ]
    # 在车乘客改在新终点下车，并从新终点（B，计划 200）接续重排
    req = client.get("/shuttles/requests/1").json()
    legs = req["reservation"]
    assert legs[0]["trip_id"] == 1
    assert (legs[0]["alight_position"], legs[0]["alight_station"]) == (2, "B")
    assert legs[1]["trip_id"] == 2
    assert legs[1]["board_station"] == "B"

    # 新终点办结：仍须现场确认下车
    assert _complete(client, "c2", 200, 1, 2, alighting=[]).status_code == 409
    r = _complete(client, "c2b", 200, 1, 2, alighting=[1])
    assert r.status_code == 200
    # 截掉的各站不能再办结
    assert _complete(client, "c3", 300, 1, 3).status_code == 409

    _complete(client, "c4", 500, 2, 1, boarding=[1])
    _complete(client, "c5", 600, 2, 2, alighting=[1])
    req = client.get("/shuttles/requests/1").json()
    assert req["status"] == "completed"
    assert [(e["type"], e["station"]) for e in req["events"]] == [
        ("boarded", "A"),
        ("alighted", "B"),
        ("boarded", "B"),
        ("alighted", "D"),
    ]


def test_truncate_releases_not_boarded_and_rearranges_from_origin(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200), ("C", 300)])
    _trip(client, "t2", 0, 10, [("A", 350), ("C", 450)])
    r = _request(client, "r1", 0, 1, "A", "C")
    assert r.json()["reservation"][0]["trip_id"] == 1

    # 未上车者的约定下车位置在截掉部分：预约失效，从原候车站重排
    r = _truncate(client, "x1", 50, 1, 2)
    assert r.status_code == 200
    assert r.json()["rearranged"] == [{"request_id": 1, "bib": 1, "status": "booked"}]
    req = client.get("/shuttles/requests/1").json()
    assert req["reservation"][0]["trip_id"] == 2


def test_truncate_validation(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200), ("C", 300)])
    # 新终点不得晚于/等于当前终点
    assert _truncate(client, "x1", 0, 1, 3).status_code == 422
    assert _truncate(client, "x2", 0, 1, 9).status_code == 422
    # 已办结的位置不能作为新终点
    _complete(client, "c1", 100, 1, 1)
    assert _truncate(client, "x3", 100, 1, 1).status_code == 409
    assert _truncate(client, "x4", 100, 1, 2).status_code == 200
    # 取消后不能折返
    _trip(client, "t2", 100, 10, [("A", 100), ("B", 200), ("C", 300)])
    _cancel(client, "x5", 100, 2)
    assert _truncate(client, "x6", 100, 2, 2).status_code == 409


# ---------- 待安排与人工重排 ----------

def test_manual_rearrange_after_new_trip(client, race):
    r = _request(client, "r1", 0, 1, "A", "B")
    assert r.json()["status"] == "pending"
    # 没有班次时重排仍然待安排
    r = _rearrange(client, "rr1", 10, 1)
    assert r.status_code == 200
    assert r.json()["status"] == "pending"
    # 新班次录入后由调度员重新安排
    _trip(client, "t1", 20, 10, [("A", 100), ("B", 200)])
    r = _rearrange(client, "rr2", 30, 1)
    assert r.json()["status"] == "booked"
    assert r.json()["reservation"][0]["trip_id"] == 1
    # 已有有效预约的单不能重排
    assert _rearrange(client, "rr3", 40, 1).status_code == 409


# ---------- 幂等与命令顺序 ----------

def test_operation_idempotency(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    r1 = _request(client, "op1", 0, 1, "A", "B")
    assert r1.status_code == 201
    # 同编号同内容重送：取回原处理结果
    r2 = _request(client, "op1", 0, 1, "A", "B")
    assert r2.status_code == 201
    assert r2.json() == r1.json()
    assert len(client.get("/shuttles/requests").json()) == 1
    # 同编号不同内容：拒绝
    r3 = _request(client, "op1", 0, 2, "A", "B")
    assert r3.status_code == 409

    # 班次创建幂等
    t1 = _trip(client, "op2", 0, 10, [("A", 100), ("B", 200)])
    t2 = _trip(client, "op2", 0, 10, [("A", 100), ("B", 200)])
    assert t2.json() == t1.json()
    assert len(client.get("/shuttles/trips").json()) == 2

    # 办结幂等：重送不产生重复上下车记录
    c1 = _complete(client, "op3", 100, 1, 1, boarding=[1])
    assert c1.status_code == 200
    c2 = _complete(client, "op3", 100, 1, 1, boarding=[1])
    assert c2.status_code == 200
    assert c2.json() == c1.json()
    req = client.get("/shuttles/requests/1").json()
    assert len(req["events"]) == 1
    # 不同编号重复办结同一站：状态冲突
    assert _complete(client, "op4", 100, 1, 1, boarding=[]).status_code == 409


def test_command_time_must_be_non_decreasing(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    _request(client, "r1", 100, 1, "A", "B")
    # 当前赛事时间倒退：拒绝
    assert _request(client, "r2", 99, 2, "A", "B").status_code == 409
    # 相同时间允许（非递减）
    assert _request(client, "r3", 100, 2, "A", "B").status_code == 201
    # 被拒绝的命令不推进时间
    assert _request(client, "r4", 100, 3, "A", "B").status_code == 201


# ---------- 与赛中核验并存 ----------

def test_shuttle_does_not_interfere_with_verification(client, race):
    # 赛中计时扫描与终点离场照常使用
    client.post(
        "/scans", json={"scan_code": "s1", "bib": 1, "station": "S", "ts": 10}
    )
    st = client.get("/runners/1/status").json()
    assert st["completed"] is True
    r = client.post("/departures", json={"bib": 1, "departed_at": 20})
    assert r.status_code == 201
    # 接驳单照常办理
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    assert _request(client, "r1", 0, 1, "A", "B").json()["status"] == "booked"


def test_trip_and_request_not_found(client, race):
    assert client.get("/shuttles/trips/99").status_code == 404
    assert client.get("/shuttles/requests/99").status_code == 404
    assert _cancel(client, "x1", 0, 99).status_code == 404
    assert _rearrange(client, "x2", 0, 99).status_code == 404
    assert _complete(client, "x3", 0, 99, 1).status_code == 404


def test_list_endpoints(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200)])
    _trip(client, "t2", 0, 5, [("A", 300), ("C", 400)])
    _request(client, "r1", 0, 1, "A", "B")
    _request(client, "r2", 0, 2, "A", "C")
    trips = client.get("/shuttles/trips").json()
    assert [t["id"] for t in trips] == [1, 2]
    reqs = client.get("/shuttles/requests", params={"bib": 1}).json()
    assert [r["bib"] for r in reqs] == [1]
    all_reqs = client.get("/shuttles/requests").json()
    assert len(all_reqs) == 2


# ---------- 重排顺序与接续点 ----------

def test_rearrange_follows_request_order_under_capacity(client, race):
    _trip(client, "t1", 0, 2, [("A", 100), ("B", 200)])   # 两个座位
    _trip(client, "t2", 0, 1, [("A", 300), ("B", 400)])   # 只剩一个座位
    _request(client, "r1", 0, 1, "A", "B")
    _request(client, "r2", 0, 2, "A", "B")
    # 班次 1 取消：按受理顺序重排，单 1 拿到班次 2 仅有的座位，单 2 待安排
    r = _cancel(client, "x1", 50, 1)
    assert r.json()["rearranged"] == [
        {"request_id": 1, "bib": 1, "status": "booked"},
        {"request_id": 2, "bib": 2, "status": "pending"},
    ]
    assert client.get("/shuttles/requests/1").json()["reservation"][0]["trip_id"] == 2
    assert client.get("/shuttles/requests/2").json()["reservation"] == []


def test_alighted_passenger_continues_from_last_alighting(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("X", 200)])
    _trip(client, "t2", 0, 10, [("X", 300), ("D", 400)])
    _trip(client, "t3", 0, 10, [("X", 350), ("D", 450)])
    _request(client, "r1", 0, 1, "A", "D")
    _complete(client, "c1", 100, 1, 1, boarding=[1])
    _complete(client, "c2", 200, 1, 2, alighting=[1])  # 已在 X 实际下车
    # 后车取消：已下车者从最后一次实际下车处（X）接续，而非原候车站
    r = _cancel(client, "x1", 250, 2)
    assert r.json()["rearranged"] == [{"request_id": 1, "bib": 1, "status": "booked"}]
    req = client.get("/shuttles/requests/1").json()
    legs = req["reservation"]
    assert len(legs) == 1 and legs[0]["trip_id"] == 3
    assert legs[0]["board_station"] == "X"


def test_truncate_does_not_disturb_passenger_alighting_before_terminal(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200), ("C", 300), ("D", 400)])
    _request(client, "r1", 0, 1, "A", "B")  # 约定下车位置在新终点之前
    _complete(client, "c1", 100, 1, 1, boarding=[1])
    r = _truncate(client, "x1", 150, 1, 3)
    assert r.json()["rearranged"] == []  # 不受影响
    req = client.get("/shuttles/requests/1").json()
    assert (req["reservation"][0]["alight_position"],
            req["reservation"][0]["alight_station"]) == (2, "B")
    _complete(client, "c2", 200, 1, 2, alighting=[1])
    assert client.get("/shuttles/requests/1").json()["status"] == "completed"


def test_boarded_passengers_occupy_seats(client, race):
    _trip(client, "t1", 0, 1, [("A", 100), ("B", 200), ("C", 300)])
    _request(client, "r1", 0, 1, "A", "C")
    _complete(client, "c1", 100, 1, 1, boarding=[1])  # 已上车，占座中
    # 已上车的人同样占座：B->C 区间满
    r = _request(client, "r2", 150, 2, "B", "C")
    assert r.json()["status"] == "pending"
    trip = client.get("/shuttles/trips/1").json()
    # A 已办结，区间 (A,B) 与 (B,C) 均未走过，在车乘客两段都占座
    assert [s["occupied"] for s in trip["segments"]] == [1, 1]


def test_pending_onboard_then_alight_then_manual_rearrange(client, race):
    _trip(client, "t1", 0, 10, [("A", 100), ("B", 200), ("D", 400)])
    _request(client, "r1", 0, 1, "A", "D")
    _complete(client, "c1", 100, 1, 1, boarding=[1])
    # 折返到 B，没有可接续的班次：待安排（人还在车上）
    r = _truncate(client, "x1", 150, 1, 2)
    assert r.json()["rearranged"] == [{"request_id": 1, "bib": 1, "status": "pending"}]
    # 在新终点 B 实际下车后仍待安排（目的站 D 未到）
    _complete(client, "c2", 200, 1, 2, alighting=[1])
    req = client.get("/shuttles/requests/1").json()
    assert req["status"] == "pending"
    assert req["needs_arrangement"] is True
    # 失败的命令不推进命令时间：位置 3 已截停，500 的办结被拒绝后 300 仍可办理
    assert _complete(client, "c3", 500, 1, 3, alighting=[1]).status_code == 409
    _trip(client, "t2", 300, 10, [("B", 500), ("D", 600)])
    # 调度员重新安排：从最后一次实际下车处 B 接续
    r = _rearrange(client, "rr1", 300, 1)
    assert r.json()["status"] == "booked"
    assert r.json()["reservation"][0]["trip_id"] == 2


# ---------- 持久化与并发 ----------

def test_state_persists_across_restarts(client, race, tmp_path):
    # 另起应用实例打开同一库文件，验证持久化与跨重启幂等
    path = str(tmp_path / "persist.db")
    app1 = create_app(path)
    with TestClient(app1) as c1:
        c1.post("/courses", json={
            "name": "RACE", "points": [{"position": 1, "station": "S"}]})
        c1.post("/runners", json={"bib": 1, "course_id": 1, "started_at": 0})
        _trip(c1, "t1", 0, 10, [("A", 100), ("B", 200)])
        r = _request(c1, "op1", 0, 1, "A", "B")
        assert r.status_code == 201
    app2 = create_app(path)
    with TestClient(app2) as c2:
        req = c2.get("/shuttles/requests/1").json()
        assert req["status"] == "booked"
        assert req["reservation"][0]["trip_id"] == 1
        # 重启后重送同一操作编号：仍取回原处理结果
        r = _request(c2, "op1", 0, 1, "A", "B")
        assert r.status_code == 201
        assert r.json()["id"] == 1
        assert len(c2.get("/shuttles/requests").json()) == 1
        # 命令时间约束在重启后仍然有效
        assert _request(c2, "op2", 0, 1, "A", "B").status_code == 409


def test_concurrent_commands_serialize(client, race):
    """并发订座：一个座位只有一个请求能订到，结果可按某一办理顺序解释。"""
    from concurrent.futures import ThreadPoolExecutor

    _trip(client, "t1", 0, 1, [("A", 100), ("B", 200)])

    def book(i):
        return _request(client, f"cr{i}", 0, i + 1, "A", "B")

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(book, range(4)))
    assert all(r.status_code == 201 for r in responses)
    statuses = [r.json()["status"] for r in responses]
    assert sorted(statuses) == ["booked", "pending", "pending", "pending"]
    # 占座与预约一致
    trip = client.get("/shuttles/trips/1").json()
    assert trip["segments"][0]["occupied"] == 1
