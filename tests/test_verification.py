"""verification 纯函数单测：直接对应题目中的核验规则。"""

from __future__ import annotations

from race_verify.verification import (
    Determination,
    Scan,
    SwitchConfig,
    build_determination,
    longest_prefix_match,
)


def s(sid: int, station: str, ts: int) -> Scan:
    return Scan(scan_id=sid, station=station, ts=ts)


# ---------- 基本匹配：严格递增、最长前缀 ----------

def test_strictly_increasing_required():
    stations = ["A", "B", "C"]
    # B 的时刻不晚于 A，不能同时满足；C 也无法接续
    det = build_determination(stations, [s(1, "A", 10), s(2, "B", 10), s(3, "C", 9)])
    assert det.route == "original"
    assert det.verified_up_to == 1
    assert det.completed is False


def test_happy_path_completes():
    stations = ["A", "B", "C"]
    det = build_determination(stations, [s(1, "A", 10), s(2, "B", 20), s(3, "C", 30)])
    assert det.verified_up_to == 3
    assert det.completed is True
    assert det.matched == {1: 1, 2: 2, 3: 3}


def test_out_of_order_report_still_matches():
    """乱序上报不影响判定：匹配只看实测时刻，不看入库顺序。"""
    stations = ["A", "B", "C"]
    det = build_determination(
        stations,
        [s(3, "C", 30), s(1, "A", 10), s(2, "B", 20)],  # 故意乱序给入
    )
    assert det.verified_up_to == 3
    assert det.completed is True


def test_late_report_fills_gap():
    """先缺 B，只核验到 A；迟报一个合法 B 后补足缺口直至终点。"""
    stations = ["A", "B", "C"]
    det1 = build_determination(stations, [s(1, "A", 10), s(3, "C", 30)])
    assert det1.verified_up_to == 1

    det2 = build_determination(
        stations, [s(1, "A", 10), s(3, "C", 30), s(2, "B", 20)]
    )
    assert det2.verified_up_to == 3
    assert det2.completed is True


def test_greedy_picks_earliest_feasible():
    """同站两次扫描时取最早可行的一次，给后续位置留出空间。"""
    stations = ["A", "B"]
    m = longest_prefix_match(
        stations, [s(1, "A", 10), s(2, "A", 5), s(3, "B", 12)]
    )
    assert m.matched[1] == 2  # A 取 ts=5
    assert m.matched[2] == 3


# ---------- 同一次扫描不能满足两个位置 ----------

def test_repeated_station_needs_two_scans():
    """站点 X 在一条赛道的两个位置出现，单次扫描只能满足第一个位置。"""
    stations = ["X", "Y", "X"]
    det = build_determination(stations, [s(1, "X", 10), s(2, "Y", 20)])
    assert det.verified_up_to == 2
    assert det.completed is False
    # 第一次 X 扫描已被位置 1 占用，不能再拿来满足位置 3
    assert det.used_scan_ids == frozenset({1, 2})

    # 再来一次更晚的 X，才能走到第 3 位
    det2 = build_determination(
        stations, [s(1, "X", 10), s(2, "Y", 20), s(3, "X", 30)]
    )
    assert det2.verified_up_to == 3
    assert det2.completed is True
    assert det2.matched[1] == 1 and det2.matched[3] == 3


def test_scan_never_reused_even_with_duplicate_ts_station():
    """两条同站同时刻扫描：各用各的，不存在一条扫描顶两个位置。"""
    stations = ["X", "X"]
    det = build_determination(stations, [s(1, "X", 10), s(2, "X", 10)])
    # 时刻必须严格递增，第二个 X(ts=10) 无法接续 -> 只到第 1 位
    assert det.verified_up_to == 1
    det2 = build_determination(
        stations, [s(1, "X", 10), s(2, "X", 10), s(3, "X", 11)]
    )
    assert det2.verified_up_to == 2
    assert det2.matched == {1: 1, 2: 3}


# ---------- 备用路线判定 ----------

ORIGINAL = ["A", "B", "C", "D"]          # 切换点 B（位置 2）
BACKUP = ["A", "B", "E", "F"]            # 共用前缀 A,B；后缀不同
SW = SwitchConfig(backup_stations=BACKUP, switch_position=2, activated_at=100)


def test_switch_not_activated_stays_original():
    cfg = SwitchConfig(backup_stations=BACKUP, switch_position=2, activated_at=None)
    det = build_determination(
        ORIGINAL,
        [s(1, "A", 10), s(2, "B", 50), s(3, "E", 60), s(4, "F", 70)],
        cfg,
    )
    assert det.route == "original"
    assert det.switch_ts == 50


def test_switch_time_before_activation_keeps_original():
    """切换点有效时刻严格早于启用时刻 -> 仍走原路线。"""
    det = build_determination(
        ORIGINAL,
        [s(1, "A", 10), s(2, "B", 50), s(3, "C", 60), s(4, "D", 70)],
        SW,
    )
    assert det.route == "original"
    assert det.completed is True
    assert det.switch_ts == 50


def test_switch_time_equals_activation_takes_backup():
    """时刻相等不算「早于」：ts == activated_at 走备用路线。"""
    det = build_determination(
        ORIGINAL,
        [s(1, "A", 10), s(2, "B", 100), s(3, "E", 110), s(4, "F", 120)],
        SW,
    )
    assert det.route == "backup"
    assert det.station_count == 4
    assert det.completed is True


def test_switch_after_activation_uses_backup_suffix():
    det = build_determination(
        ORIGINAL,
        [
            s(1, "A", 10), s(2, "B", 100),
            s(3, "C", 110),  # 原后缀点，备用路线上用不到
            s(4, "E", 120),
        ],
        SW,
    )
    assert det.route == "backup"
    assert det.verified_up_to == 3  # A,B,E；缺 F
    assert det.completed is False


def test_earliest_switch_time_decides_even_if_backup_suffix_missing():
    """同时支持两种路线：以最早合法切换时刻定路线，不因备用后缀缺点挑更晚切换。

    B 有两次合法扫描：ts=100（>= 启用时刻）与 ts=150。若挑 150 仍可走原路线
    完成；但规则要求按最早切换时刻判定 -> 必须走备用，且备用后缀缺 F。
    """
    scans = [
        s(1, "A", 10),
        s(2, "B", 100),   # 最早合法切换时刻
        s(5, "B", 150),   # 更晚的 B，配合原后缀可走原路线
        s(3, "C", 160),
        s(4, "D", 170),   # 原后缀齐全
    ]
    det = build_determination(ORIGINAL, scans, SW)
    assert det.route == "backup"
    assert det.switch_ts == 100
    assert det.completed is False  # 备用后缀 E/F 全缺，但路线判定不受其影响


def test_switch_prefix_not_completed_stays_original():
    """共用前缀都没走通，无从切换。"""
    det = build_determination(
        ORIGINAL, [s(1, "A", 10), s(2, "C", 160), s(3, "D", 170)], SW
    )
    assert det.route == "original"
    assert det.switch_eligible is False
    assert det.switch_ts is None
    assert det.verified_up_to == 1


def test_backup_matching_does_not_reuse_prefix_scans():
    """备用路线上前缀扫描不得被后缀复用（重复站点场景）。"""
    original = ["A", "B", "C"]
    backup = ["A", "B", "B"]  # 后缀第一个点也是 B
    cfg = SwitchConfig(backup_stations=backup, switch_position=2, activated_at=100)
    det = build_determination(
        original,
        [s(1, "A", 10), s(2, "B", 100), s(3, "C", 110)],
        cfg,
    )
    assert det.route == "backup"
    assert det.verified_up_to == 2  # 第三个点 B 需要新的更晚扫描
    det2 = build_determination(
        original,
        [s(1, "A", 10), s(2, "B", 100), s(3, "C", 110), s(4, "B", 120)],
        cfg,
    )
    assert det2.verified_up_to == 3
    assert det2.completed is True


def test_determination_payload_shape():
    det: Determination = build_determination(
        ORIGINAL, [s(1, "A", 10), s(2, "B", 50)], SW
    )
    payload = det.to_dict()
    assert payload["route"] == "original"
    assert payload["switch_position"] == 2
    assert payload["activated_at"] == 100
    assert payload["switch_ts"] == 50
    assert payload["switch_eligible"] is True
    assert isinstance(payload["used_scan_ids"], list)
