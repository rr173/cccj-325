"""HTTP 层的请求/响应模型。时间均为本地整数秒。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


# ---------- 赛道与计时点 ----------

class TimingPointIn(BaseModel):
    position: int = Field(gt=0, description="赛道内序号，从 1 开始")
    station: str = Field(min_length=1, description="计时点（站点）编号")


class CourseCreate(BaseModel):
    name: str = Field(min_length=1)
    points: list[TimingPointIn] = Field(min_length=1)


class CourseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    points: list[TimingPointIn]


# ---------- 备用路线配置 ----------

class SwitchConfigIn(BaseModel):
    course_id: int = Field(description="原赛道")
    backup_course_id: int = Field(description="备用路线所在赛道")
    switch_position: int = Field(gt=0, description="切换点在原赛道中的位置（共用前缀长度）")


class SwitchActivate(BaseModel):
    activated_at: int


class SwitchConfigOut(BaseModel):
    course_id: int
    backup_course_id: int
    switch_position: int
    activated_at: Optional[int]
    configured: bool


# ---------- 选手 ----------

class RunnerCreate(BaseModel):
    bib: int = Field(gt=0, description="号码牌编号")
    course_id: int
    started_at: int


class RunnerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    bib: int
    course_id: int
    started_at: int


# ---------- 扫描上报 ----------

class ScanIn(BaseModel):
    scan_code: str = Field(min_length=1, description="扫描编号；原样重送视为幂等重发")
    bib: int = Field(gt=0)
    station: str = Field(min_length=1)
    ts: int = Field(description="实测时刻，本地整数秒")


class ScanBatchIn(BaseModel):
    scans: list[ScanIn] = Field(min_length=1)


class ScanAck(BaseModel):
    scan_code: str
    created: bool = Field(description="False 表示该扫描编号已存在且原样重送")


# ---------- 状态查询 ----------

class RunnerStatus(BaseModel):
    bib: int
    course_id: int
    route: str
    station_count: int
    verified_up_to: int
    completed: bool
    switch_position: Optional[int]
    activated_at: Optional[int]
    switch_ts: Optional[int]
    switch_eligible: bool
    matched: dict[int, int]
    used_scan_ids: list[int]
    departure: Optional["DepartureOut"] = None


# ---------- 终点离场与复核 ----------

class DepartureRegister(BaseModel):
    bib: int = Field(gt=0)
    departed_at: int


class DepartureResolve(BaseModel):
    pass  # 复核仅按当前判定处理，无需额外参数；保留模型便于演进


class DepartureOut(BaseModel):
    bib: int
    departed_at: int
    needs_review: bool
    review_reason: Optional[str]
    reviewed_at: Optional[int]
    credential_snapshot: dict


RunnerStatus.model_rebuild()
