"""赛中核验的纯函数核心。

规则（与存储/HTTP 无关，可独立单测）：

1. 一条赛道是计时点的有序序列；只有能按赛道顺序找到「严格递增」的实测
   时刻时，才算完成至对应位置。匹配采用贪心：对每个位置取满足条件的最早
   一次扫描，从而得到最长可完成前缀。
2. 同一次扫描（按 scan_id 计）至多满足一个位置；重复站点可能出现在一条
   赛道的不同位置，需要不同的扫描来满足。
3. 乱序或迟报的旧点会被一并参与匹配，因此能够补足原有缺口。
4. 备用路线：配置给出共用前缀（原赛道 1..switch_position）与各自后缀
   （原/备两条赛道在切换位置之后的点），全场只切换一次。
     - 已出发选手在切换点的有效实测时刻早于启用时刻 -> 仍走原路线；
     - 否则按备用路线的余下点核验。
     - 切换点在路线中出现多次时，配置中的 switch_position 指明的是路线
       里的具体位置（共用前缀长度），不依赖站点名做歧义判断。
     - 某人的扫描同时支持两种路线时，以「能合法走完共用前缀的最早切换
       时刻」与启用时刻比较来定路线，不因备用后缀缺点而改挑更晚的切换。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Sequence


@dataclass(frozen=True)
class Scan:
    scan_id: int
    station: str
    ts: int


@dataclass(frozen=True)
class Match:
    """对一条候选路线的贪心匹配结果。"""

    station_count: int
    matched: dict[int, int] = field(default_factory=dict)  # position -> scan_id
    used_scan_ids: frozenset[int] = frozenset()

    @property
    def verified_up_to(self) -> int:
        """已核验到的连续位置数（0 表示一个点都未能匹配）。"""
        return len(self.matched)

    @property
    def completed(self) -> bool:
        return self.verified_up_to >= self.station_count and self.station_count > 0

    def switch_ts(self, switch_position: int) -> Optional[int]:
        """共用前缀最后一个点（切换点）的实测时刻；前缀未走通时为 None。"""
        return self.timestamp_at(switch_position)

    def timestamp_at(self, position: int) -> Optional[int]:
        scan_id = self.matched.get(position)
        return None if scan_id is None else self._ts_by_scan[scan_id]

    # 由 build_determination 内部填充，便于按 scan_id 反查时刻
    _ts_by_scan: dict[int, int] = field(default_factory=dict, compare=False)


def longest_prefix_match(stations: Sequence[str], scans: Sequence[Scan]) -> Match:
    """在扫描记录中为计时点序列找最长可合法完成的前缀。

    贪心策略（正确性论证）：按位置顺序处理，每个位置选取站点相符、时刻
    严格大于上一已选时刻、且未被使用的最早一次扫描。取最早可行扫描不会
    损害后续位置——任何用更晚扫描可行的方案，把它替换成更早的扫描后约束
    只会更松。因此该贪心给出最长前缀，且同一次扫描不会被两个位置复用。
    乱序/迟报数据与实时数据走同一条路径，天然支持缺口补足。
    """
    # 时刻相同按 scan_id 排序，保证结果确定
    ordered = sorted(scans, key=lambda s: (s.ts, s.scan_id))
    used: set[int] = set()
    matched: dict[int, int] = {}
    ts_by_scan: dict[int, int] = {}
    prev_ts: Optional[int] = None

    for position, station in enumerate(stations, start=1):
        chosen: Optional[Scan] = None
        for scan in ordered:
            if scan.scan_id in used or scan.station != station:
                continue
            if prev_ts is not None and scan.ts <= prev_ts:
                continue
            chosen = scan
            break
        if chosen is None:
            break  # 前缀在此中断，后面的位置不再连续可核验
        used.add(chosen.scan_id)
        matched[position] = chosen.scan_id
        ts_by_scan[chosen.scan_id] = chosen.ts
        prev_ts = chosen.ts

    return Match(
        station_count=len(stations),
        matched=matched,
        used_scan_ids=frozenset(used),
        _ts_by_scan=ts_by_scan,
    )


@dataclass(frozen=True)
class SwitchConfig:
    backup_stations: Sequence[str]
    switch_position: int
    activated_at: Optional[int]


@dataclass(frozen=True)
class Determination:
    """某选手在当前全部扫描下的路线判定。"""

    route: str                       # "original" | "backup"
    station_count: int
    verified_up_to: int
    completed: bool
    matched: dict[int, int]          # position -> scan_id
    used_scan_ids: frozenset[int]
    switch_position: Optional[int]   # 仅在存在切换配置时非空
    activated_at: Optional[int]
    switch_ts: Optional[int]         # 合法走完共用前缀的最早切换时刻
    switch_eligible: bool            # 共用前缀是否已合法走通

    def to_dict(self) -> dict:
        return {
            "route": self.route,
            "station_count": self.station_count,
            "verified_up_to": self.verified_up_to,
            "completed": self.completed,
            "matched": self.matched,
            "used_scan_ids": sorted(self.used_scan_ids),
            "switch_position": self.switch_position,
            "activated_at": self.activated_at,
            "switch_ts": self.switch_ts,
            "switch_eligible": self.switch_eligible,
        }


def build_determination(
    original_stations: Sequence[str],
    scans: Sequence[Scan],
    switch: Optional[SwitchConfig] = None,
) -> Determination:
    """依据当前全部扫描给出选手的路线与完成位置判定。

    无切换配置：直接在原路线上做最长前缀匹配。
    有切换配置：
      - 先在原路线上匹配，取得「合法走完共用前缀的最早切换时刻」；
      - 未启用、前缀未走通、或切换时刻严格早于启用时刻 -> 原路线；
      - 否则（切换时刻 >= 启用时刻）-> 备用路线，在备用完整点序上重跑
        贪心（共用前缀的匹配结果与原路线一致，后缀使用尚未被占用的扫描，
        同一次扫描不会重复满足两个位置）。
    """
    original_match = longest_prefix_match(original_stations, scans)

    if switch is None:
        return Determination(
            route="original",
            station_count=original_match.station_count,
            verified_up_to=original_match.verified_up_to,
            completed=original_match.completed,
            matched=dict(original_match.matched),
            used_scan_ids=original_match.used_scan_ids,
            switch_position=None,
            activated_at=None,
            switch_ts=None,
            switch_eligible=False,
        )

    sp = switch.switch_position
    switch_ts = original_match.switch_ts(sp)
    switch_eligible = switch_ts is not None

    # 早于启用时刻（严格小于）仍走原路线；未启用或前缀未走通同样留在原路线
    take_backup = (
        switch_eligible
        and switch.activated_at is not None
        and switch_ts is not None  # 类型收窄，逻辑上由 switch_eligible 保证
        and switch_ts >= switch.activated_at
    )

    if not take_backup:
        return Determination(
            route="original",
            station_count=original_match.station_count,
            verified_up_to=original_match.verified_up_to,
            completed=original_match.completed,
            matched=dict(original_match.matched),
            used_scan_ids=original_match.used_scan_ids,
            switch_position=sp,
            activated_at=switch.activated_at,
            switch_ts=switch_ts,
            switch_eligible=switch_eligible,
        )

    backup_match = longest_prefix_match(switch.backup_stations, scans)
    # 能进入备用分支说明共用前缀必然可走通；防御性断言，防止配置/数据异常
    assert backup_match.switch_ts(sp) is not None
    return Determination(
        route="backup",
        station_count=backup_match.station_count,
        verified_up_to=backup_match.verified_up_to,
        completed=backup_match.completed,
        matched=dict(backup_match.matched),
        used_scan_ids=backup_match.used_scan_ids,
        switch_position=sp,
        activated_at=switch.activated_at,
        switch_ts=backup_match.switch_ts(sp),
        switch_eligible=True,
    )
