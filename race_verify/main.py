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

from . import services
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
