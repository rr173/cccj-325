"""补给调拨端到端测试：FastAPI + SQLite（每个测试独立临时库）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from race_verify.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


# ---------- 辅助 ----------

def _station(client, op, now, station):
    return client.post(
        "/supply/stations", json={"op_id": op, "now": now, "station": station}
    )


def _inbound(client, op, now, station, variety, lot, expiry, qty):
    return client.post(
        "/supply/inbound",
        json={
            "op_id": op, "now": now, "station": station, "variety": variety,
            "lot_no": lot, "expiry_at": expiry, "quantity": qty,
        },
    )


def _transfer(client, op, now, source, dest, variety, qty, min_expiry):
    return client.post(
        "/supply/transfers",
        json={
            "op_id": op, "now": now, "source": source, "destination": dest,
            "variety": variety, "quantity": qty, "min_expiry": min_expiry,
        },
    )


def _ship(client, op, now, transfer_id, qty):
    return client.post(
        f"/supply/transfers/{transfer_id}/ship",
        json={"op_id": op, "now": now, "quantity": qty},
    )


def _receive(client, op, now, shipment_id, qty, lot_no=None):
    body = {"op_id": op, "now": now, "shipment_id": shipment_id, "quantity": qty}
    if lot_no is not None:
        body["lot_no"] = lot_no
    return client.post(f"/supply/shipments/{shipment_id}/receive", json=body)


def _settle(client, op, now, transfer_id):
    return client.post(
        f"/supply/transfers/{transfer_id}/settle",
        json={"op_id": op, "now": now},
    )


def _issue(client, op, now, station, variety, qty):
    return client.post(
        "/supply/issues",
        json={"op_id": op, "now": now, "station": station,
              "variety": variety, "quantity": qty},
    )


def _recall(client, op, now, variety, lot):
    return client.post(
        "/supply/recalls",
        json={"op_id": op, "now": now, "variety": variety, "lot_no": lot},
    )


@pytest.fixture()
def stations(client):
    assert _station(client, "sa", 0, "A").status_code == 201
    assert _station(client, "sb", 0, "B").status_code == 201
    assert _station(client, "sc", 0, "C").status_code == 201
    return ("A", "B", "C")


# ---------- 站点与入库 ----------

def test_station_registration_and_duplicate(client):
    assert _station(client, "s1", 0, "A").status_code == 201
    r = _station(client, "s2", 1, "A")
    assert r.status_code == 409
    assert [s["station"] for s in client.get("/supply/stations").json()] == ["A"]
    # 未登记站不能入库
    r = _inbound(client, "i1", 1, "Z", "water", "L1", 100, 5)
    assert r.status_code == 404


def test_inbound_positive_qty_and_integer_time(client, stations):
    # 数量必须为正整数（pydantic 422）
    r = client.post(
        "/supply/inbound",
        json={"op_id": "i0", "now": 0, "station": "A", "variety": "water",
              "lot_no": "L1", "expiry_at": 100, "quantity": 0},
    )
    assert r.status_code == 422
    assert _inbound(client, "i1", 10, "A", "water", "L1", 100, 5).status_code == 201


def test_same_lot_shared_expiry_across_stations(client, stations):
    assert _inbound(client, "i1", 10, "A", "water", "L1", 1000, 5).status_code == 201
    # 跨站同品种同批号：到期时刻一致即可
    assert _inbound(client, "i2", 11, "B", "water", "L1", 1000, 3).status_code == 201
    # 到期时刻不一致：拒绝
    r = _inbound(client, "i3", 12, "C", "water", "L1", 999, 2)
    assert r.status_code == 409
    lots = client.get("/supply/lots", params={"variety": "water"}).json()
    assert len(lots) == 1 and lots[0]["expiry_at"] == 1000


def test_inbound_recalled_or_expired_goes_quarantined(client, stations):
    # 入库时刻已到期：照记账但隔离
    r = _inbound(client, "i1", 100, "A", "water", "OLD", 100, 5)
    assert r.status_code == 201
    body = r.json()
    assert body["usable"] is False
    view = client.get("/supply/stations/A").json()
    assert view["as_of"] == 100
    assert view["available"] == []
    assert view["quarantined"][0]["lot_no"] == "OLD"
    assert view["quarantined"][0]["reason"] == "expired"
    assert view["totals"] == {"water": {"available": 0, "quarantined": 5}}

    # 合格入库后召回：尚存货物转隔离
    _inbound(client, "i2", 100, "A", "water", "L1", 500, 7)
    _recall(client, "rc1", 200, "water", "L1")
    view = client.get("/supply/stations/A").json()
    assert view["as_of"] == 200
    assert {q["lot_no"]: q["quantity"] for q in view["quarantined"]} == {
        "OLD": 5, "L1": 7,
    }
    assert view["totals"]["water"]["available"] == 0


def test_queries_use_last_successful_operation_time(client, stations):
    _inbound(client, "i1", 100, "A", "water", "L1", 200, 5)
    view = client.get("/supply/stations/A").json()
    assert view["as_of"] == 100 and len(view["available"]) == 1
    # 时间推进到到期时刻之后（严格晚于才算合格）：自动归隔离，账目不动
    _station(client, "tick", 300, "D")
    view = client.get("/supply/stations/A").json()
    assert view["as_of"] == 300
    assert view["available"] == []
    assert view["quarantined"][0]["reason"] == "expired"


# ---------- 调拨受理与预留 ----------

def test_transfer_accepted_even_when_insufficient(client, stations):
    r = _transfer(client, "t1", 0, "A", "B", "water", 10, 0)
    assert r.status_code == 201
    j = r.json()
    assert j["reserved"] == 0
    assert j["outstanding"] == 10
    assert j["gap_after_reservation"] == 10
    # 来源站与目的站不能相同
    r = _transfer(client, "t2", 0, "A", "A", "water", 1, 0)
    assert r.status_code == 422
    # 未登记站
    r = _transfer(client, "t3", 0, "A", "Z", "water", 1, 0)
    assert r.status_code == 404


def test_reservation_follows_acceptance_order_without_squeezing(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 1000, 10)
    _transfer(client, "t1", 0, "A", "B", "water", 4, 0)
    _transfer(client, "t2", 0, "A", "C", "water", 8, 0)
    j1 = client.get("/supply/transfers/1").json()
    j2 = client.get("/supply/transfers/2").json()
    # 库存 10：前单拿满 4，后单只能拿剩余 6，缺口 2
    assert j1["reserved"] == 4 and j1["gap_after_reservation"] == 0
    assert j2["reserved"] == 6 and j2["gap_after_reservation"] == 2

    # 前单发运 3 后重算：前单尚需 1，仍先保住，后单预留不变
    _ship(client, "sh1", 0, 1, 3)
    j1 = client.get("/supply/transfers/1").json()
    j2 = client.get("/supply/transfers/2").json()
    assert j1["reserved"] == 1 and j2["reserved"] == 6

    # 前单结清后其预留消失，在库的 7 件全部可供后单（受理顺序不再挡路）
    _receive(client, "r1", 10, 1, 3)
    _settle(client, "se1", 20, 1)
    j2 = client.get("/supply/transfers/2").json()
    assert j2["reserved"] == 7 and j2["gap_after_reservation"] == 1


def test_reservation_feefo_preserves_long_life_for_high_floor_order(client, stations):
    # 两张单都能保住的量，不能只因早单曾预留某批次而少算
    _inbound(client, "i1", 0, "A", "water", "EARLY", 300, 5)
    _inbound(client, "i2", 0, "A", "water", "LATE", 1000, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 5, 0)
    _transfer(client, "t2", 0, "A", "C", "water", 5, 500)
    j1 = client.get("/supply/transfers/1").json()
    j2 = client.get("/supply/transfers/2").json()
    # 早单 FEFO 先吃 EARLY（到期 300），高下限晚单拿 LATE（到期 1000）
    assert j1["reserved"] == 5 and j2["reserved"] == 5
    # 发运选批同样 FEFO：早单的两批分配里 EARLY 在前
    r = _ship(client, "sh1", 0, 1, 5)
    lots = [s["lot_no"] for s in r.json()["shipments"]]
    assert lots == ["EARLY"]
    r = _ship(client, "sh2", 0, 2, 5)
    assert [s["lot_no"] for s in r.json()["shipments"]] == ["LATE"]


def test_min_expiry_and_now_strictly_greater(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 500, 5)
    # 保质下限 500：到期时刻须严格晚于下限，L1 不合格 → 无预留
    j = _transfer(client, "t1", 0, "A", "B", "water", 5, 500).json()
    assert j["reserved"] == 0 and j["gap_after_reservation"] == 5
    # 下限 499：合格
    j = _transfer(client, "t2", 0, "A", "C", "water", 5, 499).json()
    assert j["reserved"] == 5
    # 时间推进到到期时刻：严格晚于当前时间不成立，货不可再预留
    _station(client, "tick", 500, "D")
    j = client.get("/supply/transfers/2").json()
    assert j["reserved"] == 0


def test_partial_reservation_and_recompute_after_new_stock(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 1000, 3)
    _transfer(client, "t1", 0, "A", "B", "water", 5, 0)
    j = client.get("/supply/transfers/1").json()
    assert j["reserved"] == 3 and j["gap_after_reservation"] == 2
    # 补货后缺口自动补齐（无需重开单）
    _inbound(client, "i2", 10, "A", "water", "L2", 1000, 2)
    j = client.get("/supply/transfers/1").json()
    assert j["reserved"] == 5 and j["gap_after_reservation"] == 0


# ---------- 发运选批 ----------

def test_ship_cannot_exceed_reservation_and_feefo_tie_break(client, stations):
    _inbound(client, "i1", 0, "A", "water", "B2", 500, 4)
    _inbound(client, "i2", 0, "A", "water", "B1", 500, 4)   # 同到期，字典序 B1 在前
    _inbound(client, "i3", 0, "A", "water", "LONG", 900, 4)
    _transfer(client, "t1", 0, "A", "B", "water", 6, 0)
    # 超过预留拒绝
    assert _ship(client, "sh0", 0, 1, 7).status_code == 409
    r = _ship(client, "sh1", 0, 1, 6)
    assert r.status_code == 200
    # FEFO：先到期 500 的两批，同到期按批号字典序 B1 → B2，各 4 件中取 6
    assert [(s["lot_no"], s["quantity"]) for s in r.json()["shipments"]] == [
        ("B1", 4), ("B2", 2),
    ]
    # 来源站立即减账
    view = client.get("/supply/stations/A").json()
    assert view["totals"]["water"]["available"] == 6


def test_ship_split_and_reallocate_on_invalidity(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 300, 5)
    _inbound(client, "i2", 0, "A", "water", "L2", 900, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 8, 0)
    _ship(client, "sh1", 0, 1, 5)  # 全部取 L1
    # L1 被召回：在途 5 件不再算可用到货，outstanding 回到 8；在库仅剩 L2 合格
    _recall(client, "rc1", 50, "water", "L1")
    j = client.get("/supply/transfers/1").json()
    assert j["outstanding"] == 8 and j["in_transit_qualified"] == 0
    assert j["reserved"] == 5  # L2 全 5 件可预留，仍有 3 件缺口
    r = _ship(client, "sh2", 60, 1, 5)
    assert [s["lot_no"] for s in r.json()["shipments"]] == ["L2"]
    view = client.get("/supply/stations/A").json()
    # L1 已全部发运，站内无 L1 余账；L2 5 件全部发走，站内归零
    quarantined = {q["lot_no"]: q["quantity"] for q in view["quarantined"]}
    assert "L1" not in quarantined
    assert view["totals"] == {}


def test_settled_order_cannot_ship_or_receive(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 5, 0)
    _ship(client, "sh1", 0, 1, 5)
    _receive(client, "r1", 10, 1, 5)
    _settle(client, "se1", 20, 1)
    assert _ship(client, "sh2", 30, 1, 1).status_code == 409
    assert _receive(client, "r2", 30, 1, 1).status_code == 409


# ---------- 点收与结清 ----------

def test_partial_receipt_cannot_exceed_in_transit(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 5, 0)
    _ship(client, "sh1", 0, 1, 5)
    assert _receive(client, "r0", 10, 1, 6).status_code == 409
    assert _receive(client, "r1", 10, 99, 1).status_code == 404
    # 批号核对
    r = _receive(client, "r2", 10, 1, 1, lot_no="OTHER")
    assert r.status_code == 409
    assert _receive(client, "r3", 10, 1, 2, lot_no="L1").status_code == 200
    # 余量只剩 3
    assert _receive(client, "r4", 11, 1, 4).status_code == 409


def test_received_recalled_lot_quarantined_not_fulfillment(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 5, 0)
    _ship(client, "sh1", 0, 1, 5)
    # 在途召回：在途量不再算可用到货，但仍须点收
    _recall(client, "rc1", 20, "water", "L1")
    j = client.get("/supply/transfers/1").json()
    assert j["in_transit_qualified"] == 0
    assert j["in_transit_total"] == 5
    assert j["outstanding"] == 5  # 仍需落实 5
    r = _receive(client, "r1", 30, 1, 5)
    assert r.status_code == 200
    assert r.json()["receipt"]["qualified"] is False
    j = client.get("/supply/transfers/1").json()
    assert j["confirmed_qualified"] == 0
    # 目的站入隔离库存
    view = client.get("/supply/stations/B").json()
    assert view["totals"]["water"] == {"available": 0, "quarantined": 5}
    # 结清：5 件全记短缺
    r = _settle(client, "se1", 40, 1)
    assert r.status_code == 200 and r.json()["shortage"] == 5


def test_expired_in_transit_receipt_quarantined_and_must_be_received(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 100, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 5, 0)
    _ship(client, "sh1", 0, 1, 5)
    # 时间越过到期时刻后点收
    r = _receive(client, "r1", 200, 1, 5)
    assert r.json()["receipt"]["qualified"] is False
    view = client.get("/supply/stations/B").json()
    assert view["quarantined"][0]["reason"] == "expired"
    assert _settle(client, "se1", 210, 1).json()["shortage"] == 5


def test_qualified_confirmation_not_clawed_back_after_later_recall(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 5, 0)
    _ship(client, "sh1", 0, 1, 5)
    _receive(client, "r1", 10, 1, 3)   # 点收时合格
    _recall(client, "rc1", 20, "water", "L1")
    _receive(client, "r2", 30, 1, 2)   # 召回后点收，隔离
    j = client.get("/supply/transfers/1").json()
    # 此前已按合格货确认的 3 件不倒扣
    assert j["confirmed_qualified"] == 3
    r = _settle(client, "se2", 40, 1)
    assert r.json()["shortage"] == 2
    view = client.get("/supply/stations/B").json()
    # 召回是全局的：目的站已收的 3 件也一并隔离，但合格履约量不倒扣
    assert view["totals"]["water"] == {"available": 0, "quarantined": 5}


def test_settle_blocked_until_all_shipments_received(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 10)
    _transfer(client, "t1", 0, "A", "B", "water", 6, 0)
    _ship(client, "sh1", 0, 1, 4)
    _ship(client, "sh2", 0, 1, 2)
    _receive(client, "r1", 10, 1, 4)
    # 第二批尚未点收
    assert _settle(client, "se0", 20, 1).status_code == 409
    _receive(client, "r2", 30, 2, 2)
    r = _settle(client, "se1", 40, 1)
    assert r.status_code == 200 and r.json()["shortage"] == 0


def test_shortage_on_settle_for_unfulfilled_order(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 3)
    _transfer(client, "t1", 0, "A", "B", "water", 8, 0)
    _ship(client, "sh1", 0, 1, 3)
    _receive(client, "r1", 10, 1, 3)
    # 仍有缺口也可结清，未收到余量记短缺
    r = _settle(client, "se1", 20, 1)
    assert r.json()["shortage"] == 5
    assert r.json()["status"] == "settled"


def test_lot_receipts_breakdown_in_transfer_view(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 3)
    _inbound(client, "i2", 0, "A", "water", "L2", 900, 3)
    _transfer(client, "t1", 0, "A", "B", "water", 6, 0)
    _ship(client, "sh1", 0, 1, 3)
    _ship(client, "sh2", 0, 1, 3)
    _receive(client, "r1", 10, 1, 2)
    _receive(client, "r2", 11, 1, 1)
    _recall(client, "rc1", 15, "water", "L2")
    _receive(client, "r3", 20, 2, 3)
    j = client.get("/supply/transfers/1").json()
    by_lot = {x["lot_no"]: x for x in j["lot_receipts"]}
    assert by_lot["L1"]["received_qualified"] == 3
    assert by_lot["L2"]["received_quarantined"] == 3
    assert j["shipments"][1]["currently_usable"] is False


# ---------- 站内直接发放 ----------

def test_issue_feefo_and_never_touches_reservations(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 300, 5)
    _inbound(client, "i2", 0, "A", "water", "L2", 900, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 6, 0)
    # 预留 FEFO：L1 全 5 + L2 中 1；自由库存仅 L2 剩 4
    r = _issue(client, "is1", 0, "A", "water", 4)
    assert r.status_code == 200
    assert [p["lot_no"] for p in r.json()["picks"]] == ["L2"]
    # 再多发会侵占预留：拒绝
    r = _issue(client, "is2", 0, "A", "water", 1)
    assert r.status_code == 409
    # 调拨预留完好无损，仍可按预留发运
    r = _ship(client, "sh1", 0, 1, 6)
    assert r.status_code == 200
    assert [(s["lot_no"], s["quantity"]) for s in r.json()["shipments"]] == [
        ("L1", 5), ("L2", 1),
    ]


def test_issue_rejects_quarantined_and_insufficient(client, stations):
    _inbound(client, "i1", 100, "A", "water", "OLD", 100, 5)  # 已到期
    r = _issue(client, "is1", 100, "A", "water", 1)
    assert r.status_code == 409
    _inbound(client, "i2", 100, "A", "water", "OK", 900, 2)
    assert _issue(client, "is2", 100, "A", "water", 3).status_code == 409
    r = _issue(client, "is3", 100, "A", "water", 2)
    assert r.status_code == 200
    assert client.get("/supply/stations/A").json()["totals"]["water"] == {
        "available": 0, "quarantined": 5,
    }


# ---------- 召回 ----------

def test_recall_is_global_and_irreversible(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 4)
    _inbound(client, "i2", 0, "B", "water", "L1", 900, 6)
    r = _recall(client, "rc1", 50, "water", "L1")
    assert r.status_code == 200
    held = {h["station"]: h["quantity"] for h in r.json()["quarantined_stock"]}
    assert held == {"A": 4, "B": 6}
    # 重复召回拒绝（不可撤销）
    assert _recall(client, "rc2", 60, "water", "L1").status_code == 409
    # 批号台账全局置召回
    lot = client.get("/supply/lots").json()[0]
    assert lot["recalled"] is True and lot["usable"] is False
    # 召回后同批号入库仍可记账，直接入隔离
    r = _inbound(client, "i3", 70, "A", "water", "L1", 900, 2)
    assert r.json()["usable"] is False
    # 召回批号不得发运/发放
    _transfer(client, "t1", 80, "A", "C", "water", 2, 0)
    assert client.get("/supply/transfers/1").json()["reserved"] == 0
    assert _issue(client, "is1", 80, "A", "water", 1).status_code == 409


def test_unknown_lot_recall_404(client, stations):
    assert _recall(client, "rc1", 0, "water", "NOPE").status_code == 404


# ---------- 幂等与时间顺序 ----------

def test_operation_idempotency_same_params(client, stations):
    r1 = _inbound(client, "op1", 0, "A", "water", "L1", 900, 5)
    r2 = _inbound(client, "op1", 0, "A", "water", "L1", 900, 5)
    assert r2.status_code == r1.status_code and r2.json() == r1.json()
    # 不产生重复库存
    assert client.get("/supply/stations/A").json()["totals"]["water"]["available"] == 5
    # 同号异参拒绝
    r3 = _inbound(client, "op1", 0, "A", "water", "L1", 900, 6)
    assert r3.status_code == 409
    # 不同命令类型复用同一 op_id 也算异参
    r4 = _transfer(client, "op1", 0, "A", "B", "water", 1, 0)
    assert r4.status_code == 409


def test_failed_command_does_not_consume_op_or_time(client, stations):
    # 失败的命令不占用 op_id，也不推进时间
    assert _inbound(client, "bad", 100, "Z", "water", "L1", 900, 5).status_code == 404
    r = _inbound(client, "bad", 50, "A", "water", "L1", 900, 5)
    assert r.status_code == 201  # 同 op_id 修正后可重办，且 now=50 未被失败命令推进
    assert client.get("/supply/stations/A").json()["as_of"] == 50


def test_command_time_non_decreasing(client, stations):
    _inbound(client, "i1", 100, "A", "water", "L1", 900, 5)
    assert _inbound(client, "i2", 99, "A", "water", "L2", 900, 5).status_code == 409
    # 相同时间允许
    assert _inbound(client, "i3", 100, "A", "water", "L2", 900, 5).status_code == 201


# ---------- 持久化与并发 ----------

def test_state_persists_across_restarts(client, stations, tmp_path):
    path = str(tmp_path / "persist.db")
    app1 = create_app(path)
    with TestClient(app1) as c1:
        c1.post("/supply/stations", json={"op_id": "sa", "now": 0, "station": "A"})
        c1.post("/supply/stations", json={"op_id": "sb", "now": 0, "station": "B"})
        c1.post("/supply/inbound", json={
            "op_id": "i1", "now": 0, "station": "A", "variety": "water",
            "lot_no": "L1", "expiry_at": 900, "quantity": 5})
        c1.post("/supply/transfers", json={
            "op_id": "t1", "now": 0, "source": "A", "destination": "B",
            "variety": "water", "quantity": 3, "min_expiry": 0})
        c1.post("/supply/transfers/1/ship",
                json={"op_id": "sh1", "now": 0, "quantity": 3})
    app2 = create_app(path)
    with TestClient(app2) as c2:
        j = c2.get("/supply/transfers/1").json()
        assert j["in_transit_total"] == 3 and j["reserved"] == 0
        # 重启后重送同一操作编号：取回原结果，不产生重复在途批
        r = c2.post("/supply/transfers/1/ship",
                    json={"op_id": "sh1", "now": 0, "quantity": 3})
        assert r.status_code == 200
        assert len(c2.get("/supply/transfers/1").json()["shipments"]) == 1
        # 时间约束在重启后仍有效
        r = c2.post("/supply/inbound", json={
            "op_id": "i2", "now": -1, "station": "A", "variety": "water",
            "lot_no": "L2", "expiry_at": 900, "quantity": 1})
        assert r.status_code == 409


def test_concurrent_issues_and_shipments_serialize(client, stations):
    """并发发运/发放/召回：库存不超发，结果可按某一合法顺序解释。"""
    from concurrent.futures import ThreadPoolExecutor

    _inbound(client, "i1", 0, "A", "water", "L1", 900, 10)
    _transfer(client, "t1", 0, "A", "B", "water", 6, 0)
    # 预留 6，自由 4：4 笔并发发放各 2 件，只有 2 笔能成功
    def issue(i):
        return _issue(client, f"is{i}", 0, "A", "water", 2)

    with ThreadPoolExecutor(max_workers=4) as pool:
        issue_results = list(pool.map(issue, range(4)))
    assert sorted(r.status_code for r in issue_results) == [200, 200, 409, 409]

    # 预留仍完好：可足额发运 6
    r = _ship(client, "sh1", 1, 1, 6)
    assert r.status_code == 200
    view = client.get("/supply/stations/A").json()
    # 10 = 发走 6 + 发放 4，站内归零
    assert "water" not in view["totals"]


def test_concurrent_recall_vs_shipment(client, stations):
    """召回与发运并发：要么发运成功（发运时刻仍合格），要么召回先生效。"""
    from concurrent.futures import ThreadPoolExecutor

    _inbound(client, "i1", 0, "A", "water", "L1", 900, 5)
    _transfer(client, "t1", 0, "A", "B", "water", 5, 0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_ship = pool.submit(_ship, client, "sh1", 10, 1, 5)
        f_recall = pool.submit(_recall, client, "rc1", 10, "water", "L1")
        ship_r, recall_r = f_ship.result(), f_recall.result()
    assert recall_r.status_code == 200
    assert ship_r.status_code in (200, 409)
    if ship_r.status_code == 200:
        # 发运先办理：货已离站，在途召回，仍须点收且不算合格到货
        j = client.get("/supply/transfers/1").json()
        assert j["in_transit_total"] == 5 and j["in_transit_qualified"] == 0
        r = _receive(client, "r1", 20, 1, 5)
        assert r.json()["receipt"]["qualified"] is False
    else:
        # 召回先办理：无预留，库存全部隔离
        view = client.get("/supply/stations/A").json()
        assert view["totals"]["water"]["available"] == 0
        assert view["quarantined"][0]["quantity"] == 5


# ---------- 与既有功能并存 ----------

def test_supply_coexists_with_verification_and_shuttle(client, stations):
    # 计时、离场、接驳接口照常使用
    resp = client.post(
        "/courses",
        json={"name": "RACE", "points": [{"position": 1, "station": "S"}]},
    )
    course_id = resp.json()["id"]
    client.post("/runners", json={"bib": 1, "course_id": course_id, "started_at": 0})
    client.post("/scans", json={"scan_code": "s1", "bib": 1, "station": "S", "ts": 10})
    st = client.get("/runners/1/status").json()
    assert st["completed"] is True
    assert client.post(
        "/departures", json={"bib": 1, "departed_at": 20}
    ).status_code == 201
    r = client.post("/shuttles/trips", json={
        "op_id": "t1", "now": 0, "capacity": 10,
        "stops": [{"position": 1, "station": "A", "planned_ts": 100},
                  {"position": 2, "station": "B", "planned_ts": 200}]})
    assert r.status_code == 201

    # 两套命令流的时间游标相互独立：接驳 now=0 之后，补给仍可从 0 开始
    r = _inbound(client, "i1", 0, "A", "water", "L1", 900, 5)
    assert r.status_code == 201
    # 补给 now 推进不影响接驳
    r = client.post("/shuttles/requests", json={
        "op_id": "r1", "now": 0, "bib": 1, "origin": "A",
        "destination": "B", "earliest_ts": 0})
    assert r.status_code == 201


def test_transfer_list_filter_and_views(client, stations):
    _inbound(client, "i1", 0, "A", "water", "L1", 900, 3)
    _transfer(client, "t1", 0, "A", "B", "water", 3, 0)
    _transfer(client, "t2", 0, "A", "C", "water", 9, 0)
    _ship(client, "sh1", 0, 1, 3)
    _receive(client, "r1", 10, 1, 3)
    _settle(client, "se1", 20, 1)
    all_orders = client.get("/supply/transfers").json()
    assert [o["id"] for o in all_orders] == [1, 2]
    settled = client.get("/supply/transfers", params={"status": "settled"}).json()
    assert [o["id"] for o in settled] == [1]
    open_orders = client.get("/supply/transfers", params={"status": "open"}).json()
    assert [o["id"] for o in open_orders] == [2]
    # 3 件已被单 1 用掉，单 2 所需 9 件全部仍缺
    assert open_orders[0]["gap_after_reservation"] == 9
    assert client.get("/supply/transfers/99").status_code == 404
    assert client.get("/supply/stations/ZZ").status_code == 404
