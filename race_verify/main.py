"""FastAPI 入口：业余路跑赛中核验后端。

启动：uvicorn race_verify.main:app
数据库路径由环境变量 RACE_VERIFY_DB 控制，默认 /workspace/race_verify.db。
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse

from . import services, shuttle, supply
from .database import DEFAULT_DB_PATH, connect, init_db
from .models import (
    CourseCreate,
    CourseOut,
    DepartureOut,
    DepartureRegister,
    RunnerCreate,
    RunnerOut,
    RunnerStatus,
    ScanAck,
    ScanBatchIn,
    ScanIn,
    SupplyInboundIn,
    SupplyIssueIn,
    SupplyReceiveIn,
    SupplyRecallIn,
    SupplySettleIn,
    SupplyShipIn,
    SupplyStationIn,
    SupplyTransferIn,
    ShuttleRearrangeIn,
    ShuttleRequestCreate,
    ShuttleStopCompleteIn,
    ShuttleTripCancelIn,
    ShuttleTripCreate,
    ShuttleTripTruncateIn,
    SwitchActivate,
    SwitchConfigIn,
    SwitchConfigOut,
)

router = APIRouter()


def get_db(request: Request) -> sqlite3.Connection:
    return request.app.state.db


# ---------- 赛道 ----------

@router.post("/courses", response_model=CourseOut, status_code=201)
def create_course(payload: CourseCreate, db: sqlite3.Connection = Depends(get_db)):
    points = [(p.position, p.station) for p in payload.points]
    course_id = services.create_course(db, payload.name, points)
    return {"id": course_id, "name": payload.name, "points": payload.points}


@router.get("/courses", response_model=list[CourseOut])
def list_courses(db: sqlite3.Connection = Depends(get_db)):
    return services.list_courses(db)


# ---------- 备用路线 ----------

@router.put("/courses/{course_id}/switch", response_model=SwitchConfigOut)
def configure_switch(
    course_id: int,
    payload: SwitchConfigIn,
    db: sqlite3.Connection = Depends(get_db),
):
    if payload.course_id != course_id:
        raise services.ServiceError(422, "路径中的 course_id 与请求体不一致")
    services.configure_switch(
        db, course_id, payload.backup_course_id, payload.switch_position
    )
    result = services.get_switch_config(db, course_id)
    assert result is not None
    return result


@router.get("/courses/{course_id}/switch", response_model=SwitchConfigOut)
def get_switch(course_id: int, db: sqlite3.Connection = Depends(get_db)):
    result = services.get_switch_config(db, course_id)
    if result is None:
        raise services.ServiceError(404, "该赛道尚未配置备用路线")
    return result


@router.post("/courses/{course_id}/switch/activate", response_model=SwitchConfigOut)
def activate_switch(
    course_id: int,
    payload: SwitchActivate,
    db: sqlite3.Connection = Depends(get_db),
):
    services.activate_switch(db, course_id, payload.activated_at)
    result = services.get_switch_config(db, course_id)
    assert result is not None
    return result


# ---------- 选手 ----------

@router.post("/runners", response_model=RunnerOut, status_code=201)
def create_runner(payload: RunnerCreate, db: sqlite3.Connection = Depends(get_db)):
    services.create_runner(db, payload.bib, payload.course_id, payload.started_at)
    return payload


@router.get("/runners/{bib}/status", response_model=RunnerStatus)
def runner_status(bib: int, db: sqlite3.Connection = Depends(get_db)):
    return services.get_status(db, bib)


# ---------- 扫描上报 ----------

@router.post("/scans", response_model=ScanAck)
def upload_scan(
    payload: ScanIn,
    response: Response,
    db: sqlite3.Connection = Depends(get_db),
):
    created = services.record_scan(
        db, payload.scan_code, payload.bib, payload.station, payload.ts
    )
    # 新记录 201；同编号原样重送幂等返回 200
    response.status_code = 201 if created else 200
    return ScanAck(scan_code=payload.scan_code, created=created)


@router.post("/scans/batch", response_model=list[ScanAck])
def upload_scan_batch(payload: ScanBatchIn, db: sqlite3.Connection = Depends(get_db)):
    flags = services.record_scan_batch(db, [s.model_dump() for s in payload.scans])
    return [
        ScanAck(scan_code=s.scan_code, created=created)
        for s, created in zip(payload.scans, flags)
    ]


# ---------- 终点离场与复核 ----------

@router.post("/departures", response_model=DepartureOut, status_code=201)
def register_departure(
    payload: DepartureRegister, db: sqlite3.Connection = Depends(get_db)
):
    services.register_departure(db, payload.bib, payload.departed_at)
    row = db.execute(
        "SELECT * FROM departures WHERE bib = ?", (payload.bib,)
    ).fetchone()
    return services._departure_dict(row)


@router.post("/departures/{bib}/review", response_model=DepartureOut)
def resolve_review(bib: int, db: sqlite3.Connection = Depends(get_db)):
    return services.resolve_review(db, bib)


@router.get("/departures/{bib}", response_model=DepartureOut)
def get_departure(bib: int, db: sqlite3.Connection = Depends(get_db)):
    row = db.execute(
        "SELECT * FROM departures WHERE bib = ?", (bib,)
    ).fetchone()
    if row is None:
        raise services.ServiceError(404, f"选手 {bib} 没有离场记录")
    return services._departure_dict(row)


# ---------- 接驳调度 ----------

@router.post("/shuttles/trips")
def create_shuttle_trip(
    payload: ShuttleTripCreate, db: sqlite3.Connection = Depends(get_db)
):
    """调度员录入班次：有序停靠点、各站计划时间（递增整数秒）、载客量。"""
    status, body = shuttle.create_trip(db, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.get("/shuttles/trips")
def list_shuttle_trips(db: sqlite3.Connection = Depends(get_db)):
    return shuttle.list_trips(db)


@router.get("/shuttles/trips/{trip_id}")
def get_shuttle_trip(trip_id: int, db: sqlite3.Connection = Depends(get_db)):
    """查班次：尚未走过的各段占座与各停靠点实际办结情况。"""
    return shuttle.trip_view(db, trip_id)


@router.post("/shuttles/trips/{trip_id}/cancel")
def cancel_shuttle_trip(
    trip_id: int,
    payload: ShuttleTripCancelIn,
    db: sqlite3.Connection = Depends(get_db),
):
    """首站办结前取消班次，受影响预约自动释放并重排。"""
    status, body = shuttle.cancel_trip(db, trip_id, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.post("/shuttles/trips/{trip_id}/truncate")
def truncate_shuttle_trip(
    trip_id: int,
    payload: ShuttleTripTruncateIn,
    db: sqlite3.Connection = Depends(get_db),
):
    """指定一个仍未办结的停靠位置作为新终点，后续各站不再停靠。"""
    status, body = shuttle.truncate_trip(db, trip_id, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.post("/shuttles/trips/{trip_id}/stops/{position}/complete")
def complete_shuttle_stop(
    trip_id: int,
    position: int,
    payload: ShuttleStopCompleteIn,
    db: sqlite3.Connection = Depends(get_db),
):
    """按停靠顺序办结一站：提交实际下车与上车名单（同一站先下后上）。"""
    status, body = shuttle.complete_stop(db, trip_id, position, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.post("/shuttles/requests")
def create_shuttle_request(
    payload: ShuttleRequestCreate, db: sqlite3.Connection = Depends(get_db)
):
    """受理接驳请求并尝试一次订妥整段行程；无可订行程则登记待安排。"""
    status, body = shuttle.create_request(db, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.get("/shuttles/requests")
def list_shuttle_requests(
    bib: Optional[int] = None, db: sqlite3.Connection = Depends(get_db)
):
    return shuttle.list_requests(db, bib)


@router.get("/shuttles/requests/{request_id}")
def get_shuttle_request(request_id: int, db: sqlite3.Connection = Depends(get_db)):
    """查一单：当前预约、已发生的上下车、是否还需安排。"""
    return shuttle.request_view(db, request_id)


@router.post("/shuttles/requests/{request_id}/rearrange")
def rearrange_shuttle_request(
    request_id: int,
    payload: ShuttleRearrangeIn,
    db: sqlite3.Connection = Depends(get_db),
):
    """调度员为待安排的单重新安排。"""
    status, body = shuttle.rearrange_request(db, request_id, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


# ---------- 补给调拨 ----------

@router.post("/supply/stations")
def register_supply_station(
    payload: SupplyStationIn, db: sqlite3.Connection = Depends(get_db)
):
    """登记补给站；入库、发放与调拨均要求站点已登记。"""
    status, body = supply.register_station(db, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.get("/supply/stations")
def list_supply_stations(db: sqlite3.Connection = Depends(get_db)):
    return supply.list_stations(db)


@router.post("/supply/inbound")
def supply_inbound(payload: SupplyInboundIn, db: sqlite3.Connection = Depends(get_db)):
    """按站、品种、批号、到期时刻与数量登记入库（召回/到期货入隔离库存）。"""
    status, body = supply.inbound(db, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.get("/supply/lots")
def list_supply_lots(
    variety: Optional[str] = None, db: sqlite3.Connection = Depends(get_db)
):
    """批号台账：到期时刻、召回状态与当前是否合格（同品种同批号跨站共用）。"""
    return supply.list_lots(db, variety)


@router.get("/supply/stations/{station}")
def get_supply_station(station: str, db: sqlite3.Connection = Depends(get_db)):
    """按站查看各批可用与隔离库存（查询时间取最近一次成功操作时间）。"""
    return supply.station_view(db, station)


@router.post("/supply/transfers")
def create_supply_transfer(
    payload: SupplyTransferIn, db: sqlite3.Connection = Depends(get_db)
):
    """受理调拨单：可分批发运，库存不够也受理，受理即给出预留与缺口。"""
    status, body = supply.create_transfer(db, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.get("/supply/transfers")
def list_supply_transfers(
    status: Optional[str] = None, db: sqlite3.Connection = Depends(get_db)
):
    return supply.list_transfers(db, status)


@router.get("/supply/transfers/{transfer_id}")
def get_supply_transfer(transfer_id: int, db: sqlite3.Connection = Depends(get_db)):
    """合格实收、预计可用在途、预留、扣除预留后的缺口、各批实收与短缺。"""
    return supply.transfer_view(db, transfer_id)


@router.post("/supply/transfers/{transfer_id}/ship")
def ship_supply_transfer(
    transfer_id: int,
    payload: SupplyShipIn,
    db: sqlite3.Connection = Depends(get_db),
):
    """按不超过预留的数量发运，服务 FEFO 选批，发运后立即形成在途批。"""
    status, body = supply.ship_transfer(db, transfer_id, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.post("/supply/shipments/{shipment_id}/receive")
def receive_supply_shipment(
    shipment_id: int,
    payload: SupplyReceiveIn,
    db: sqlite3.Connection = Depends(get_db),
):
    """目的站按发运批次分次点收；召回/到期货照实入隔离库存。"""
    body = {**payload.model_dump(), "shipment_id": shipment_id}
    status, result = supply.receive_shipment(db, body)
    return JSONResponse(status_code=status, content=result)


@router.post("/supply/transfers/{transfer_id}/settle")
def settle_supply_transfer(
    transfer_id: int,
    payload: SupplySettleIn,
    db: sqlite3.Connection = Depends(get_db),
):
    """结清调拨单：未收到的余量记短缺，不退回来源站。"""
    status, body = supply.settle_transfer(db, transfer_id, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.post("/supply/issues")
def issue_supply_stock(
    payload: SupplyIssueIn, db: sqlite3.Connection = Depends(get_db)
):
    """站内按品种、数量直接发放给选手；不能占用任何调拨单的预留。"""
    status, body = supply.issue_stock(db, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@router.post("/supply/recalls")
def recall_supply_lot(
    payload: SupplyRecallIn, db: sqlite3.Connection = Depends(get_db)
):
    """全局召回某品种某批号（不可撤销）；各站尚存货与在途量即刻转隔离。"""
    status, body = supply.recall_lot(db, payload.model_dump())
    return JSONResponse(status_code=status, content=body)


@asynccontextmanager
async def lifespan(app: FastAPI, db_path: Optional[str] = None):
    app.state.db = connect(db_path)
    init_db(app.state.db)
    try:
        yield
    finally:
        app.state.db.close()


def _build_app(db_path: Optional[str]) -> FastAPI:
    application = FastAPI(
        title="业余路跑赛中核验后端",
        version="1.0.0",
        lifespan=lambda app: lifespan(app, db_path),
    )
    application.include_router(router)

    @application.exception_handler(services.ServiceError)
    def _service_error_handler(
        _request: Request, exc: services.ServiceError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code, content={"detail": exc.detail}
        )

    return application


app = _build_app(DEFAULT_DB_PATH)


def create_app(db_path: Optional[str] = None) -> FastAPI:
    """测试工厂：使用独立数据库文件构建应用。"""
    return _build_app(db_path)
