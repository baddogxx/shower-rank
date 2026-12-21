"""周度纯计算引擎的合成测试（不依赖数据库、网络或真实数据）。

所有 fixtures 都在测试里手工构造；日期以架构文档第 6 节口径为准：
- 参考周：2026-12-07（周一）.. 2026-12-13（周日）
- 默认 28 天回看窗口：2026-11-09 .. 2026-12-06
- 默认上周窗口：2026-11-30 .. 2026-12-06
"""
from __future__ import annotations

import copy
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

# 允许在未做 editable 安装时直接从 src 导入 rankwatch（测试可独立运行）。
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from rankwatch.weekly import compute_week, week_start_for  # noqa: E402

BOARD = "us.13159327011.new_releases"
MONDAY = date(2026, 12, 7)  # 参考周周一，周日为 2026-12-13
HIST_START = date(2026, 11, 9)  # MONDAY - 28 天，回看窗口首日
PREV_START = date(2026, 11, 30)  # MONDAY - 7 天，上周窗口首日


def _range(start: date, count: int) -> list[date]:
    """从 start 起的连续 count 个自然日。"""
    return [start + timedelta(days=offset) for offset in range(count)]


def _iso(days: list[date]) -> list[str]:
    return [day.isoformat() for day in days]


def _base_states(
    days: list[date], asin: str = "B0BASE", rank_no: int = 10
) -> dict[str, dict[str, int]]:
    """构造每天只有一条日状态的简单输入。"""
    return {day.isoformat(): {asin: rank_no} for day in days}


def _prev_coverage_states(prev_coverage: int) -> dict[str, dict[str, int]]:
    """上周仅覆盖 prev_coverage 天的场景，用于 3 vs 4 天边界。

    回看窗口内共 21 + prev_coverage 个有效日（足够 history_ok），其中：
    - B0RECENT：回看期 + 上周都出现，上周名次 10；
    - B0HIST：只在回看窗口首日 2026-11-09 出现，上周没有；
    - B0NEW：回看期从未出现。
    """
    states: dict[str, dict[str, int]] = {}
    for day in _range(HIST_START, 21):  # 2026-11-09 .. 2026-11-29
        states[day.isoformat()] = {"B0RECENT": 10}
    states["2026-11-09"]["B0HIST"] = 25
    for day in _range(PREV_START, prev_coverage):  # 2026-11-30 起连续 N 天
        states[day.isoformat()] = {"B0RECENT": 10}
    states[MONDAY.isoformat()] = {"B0HIST": 9, "B0RECENT": 6, "B0NEW": 4}
    return states


# ---------------------------------------------------------------------------
# week_start_for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 12, 28), date(2026, 12, 28)),  # 周一 → 自身
        (date(2026, 12, 29), date(2026, 12, 28)),  # 周二
        (date(2026, 12, 30), date(2026, 12, 28)),  # 周三
        (date(2026, 12, 31), date(2026, 12, 28)),  # 周四
        (date(2027, 1, 1), date(2026, 12, 28)),  # 周五（跨年）
        (date(2027, 1, 2), date(2026, 12, 28)),  # 周六
        (date(2027, 1, 3), date(2026, 12, 28)),  # 周日归上一个周一
        (date(2028, 3, 1), date(2028, 2, 28)),  # 闰年 2 月
    ],
)
def test_week_start_for_returns_monday(day: date, expected: date) -> None:
    result = week_start_for(day)
    assert result == expected
    assert result.weekday() == 0


def test_week_start_for_normalises_datetime_to_plain_date() -> None:
    result = week_start_for(datetime(2027, 1, 3, 23, 59, 59))
    assert result == date(2026, 12, 28)
    assert type(result) is date


# ---------------------------------------------------------------------------
# 空输入、坏日期键与鲁棒性
# ---------------------------------------------------------------------------


def test_empty_daily_states_returns_empty_result() -> None:
    result = compute_week(BOARD, {}, MONDAY)
    assert result.board_id == BOARD
    assert result.week_start == "2026-12-07"
    assert result.week_end == "2026-12-13"
    assert isinstance(result.week_start, str)
    assert isinstance(result.week_end, str)
    assert result.week_days == []
    assert result.hist_days == []
    assert result.prev_days == []
    assert result.history_ok is False
    assert result.prev_week_ok is False
    assert result.items == {}


def test_history_without_week_states_returns_empty_items() -> None:
    history = _range(HIST_START, 28)
    result = compute_week(BOARD, _base_states(history), MONDAY)

    assert result.week_start == "2026-12-07"
    assert result.week_end == "2026-12-13"
    assert result.week_days == []
    assert result.hist_days == _iso(history)
    assert result.prev_days == _iso(_range(PREV_START, 7))
    assert result.history_ok is True
    assert result.prev_week_ok is True
    assert result.items == {}


def test_invalid_date_keys_are_skipped() -> None:
    states: dict[object, dict[str, int]] = {
        MONDAY.isoformat(): {"B0VALID": 5},
        "not-a-date": {"B0GHOST": 1},
        "2026-13-01": {"B0GHOST": 1},  # 月份越界
        "2026-02-30": {"B0GHOST": 1},  # 不存在的日期
        "2026-12-07T00:00:00": {"B0GHOST": 1},  # 日期时间不是采集日
        " 2026-12-07": {"B0GHOST": 1},  # 前后空白不静默修正
        "": {"B0GHOST": 1},
        "0000-00-00": {"B0GHOST": 1},
        None: {"B0GHOST": 1},  # 非字符串键
        20261207: {"B0GHOST": 1},  # 非字符串键
    }
    result = compute_week(BOARD, states, MONDAY)  # type: ignore[arg-type]

    assert result.week_days == ["2026-12-07"]
    assert result.hist_days == []
    assert result.prev_days == []
    assert result.history_ok is False
    assert result.prev_week_ok is False
    assert list(result.items) == ["B0VALID"]
    item = result.items["B0VALID"]
    assert item.status == "limited_history"
    assert item.rank_best == 5
    assert item.rank_latest == 5
    assert item.on_days == 1
    assert item.appearances == 1.0
    assert item.rank_delta_best is None
    assert item.day_ranks == {"2026-12-07": 5}


def test_only_invalid_date_keys_behaves_like_empty_input() -> None:
    states = {
        "bad": {"B0X": 1},
        "2026-02-30": {"B0X": 2},
        "2026-12-07T12:00:00": {"B0X": 3},
    }
    result = compute_week(BOARD, states, MONDAY)

    assert result.week_days == []
    assert result.hist_days == []
    assert result.prev_days == []
    assert result.history_ok is False
    assert result.prev_week_ok is False
    assert result.items == {}


def test_equivalent_iso_spellings_for_same_day_count_once() -> None:
    # Python 3.11+ 的 date.fromisoformat 接受基本格式 YYYYMMDD。
    # 两个键指向同一自然日时只算一个有效日，按输入迭代顺序后者覆盖前者。
    states = {
        "2026-12-07": {"B0DUP": 9},
        "20261207": {"B0DUP": 4},
        "2026-12-08": {"B0DUP": 6},
    }
    result = compute_week(BOARD, states, MONDAY)

    assert result.week_days == ["2026-12-07", "2026-12-08"]
    item = result.items["B0DUP"]
    assert item.day_ranks == {"2026-12-07": 4, "2026-12-08": 6}
    assert item.rank_best == 4
    assert item.rank_latest == 6
    assert item.on_days == 2
    assert item.appearances == 1.0


def test_date_key_with_empty_state_still_counts_as_valid_collection_day() -> None:
    # 已发布但榜单无条目的快照仍是一个有效采集日（按 D 的日期键计数）。
    states = {
        "2026-12-07": {"B0A": 3},
        "2026-12-08": {},
        "2026-12-10": {"B0A": 5},
    }
    result = compute_week(BOARD, states, MONDAY)

    assert result.week_days == ["2026-12-07", "2026-12-08", "2026-12-10"]
    item = result.items["B0A"]
    assert item.day_ranks == {"2026-12-07": 3, "2026-12-10": 5}
    assert item.on_days == 2
    assert item.appearances == pytest.approx(2 / 3)
    assert item.status == "limited_history"


def test_inputs_are_not_mutated() -> None:
    history = _range(HIST_START, 28)
    states: dict[str, dict[str, int]] = {
        day.isoformat(): {"B0A": 10, "B0B": 20} for day in history
    }
    states["2026-12-07"] = {"B0A": 5, "B0NEW": 3}
    before = copy.deepcopy(states)

    compute_week(BOARD, states, MONDAY)

    assert states == before
    assert before["2026-12-07"] == {"B0A": 5, "B0NEW": 3}


# ---------------------------------------------------------------------------
# 同日已去重输入：一天只算一天
# ---------------------------------------------------------------------------


def test_windows_and_day_ranks_are_sorted_regardless_of_input_order() -> None:
    # 故意乱序插入：回看日按倒序加入，本周日期也打乱加入
    history = _range(HIST_START, 28)
    states: dict[str, dict[str, int]] = {
        day.isoformat(): {"B0BASE": 10} for day in reversed(history)
    }
    week_entries = [
        ("2026-12-13", 5),
        ("2026-12-07", 9),
        ("2026-12-10", 4),
        ("2026-12-08", 7),
    ]
    for iso_day, rank_no in week_entries:
        states[iso_day] = {"B0A": rank_no}

    result = compute_week(BOARD, states, MONDAY)

    assert result.hist_days == _iso(history)  # 升序，而不是输入插入顺序
    assert result.prev_days == _iso(_range(PREV_START, 7))
    assert result.week_days == [
        "2026-12-07",
        "2026-12-08",
        "2026-12-10",
        "2026-12-13",
    ]
    item = result.items["B0A"]
    assert list(item.day_ranks) == result.week_days  # 升序
    assert item.day_ranks == {
        "2026-12-07": 9,
        "2026-12-08": 7,
        "2026-12-10": 4,
        "2026-12-13": 5,
    }
    assert item.rank_best == 4
    assert item.rank_latest == 5  # 按日期而非插入顺序取“最后有效日”
    assert item.status == "new"


def test_daily_states_are_counted_once_per_calendar_day() -> None:
    # 输入契约：同日多轮已由调用方按“最后一份已发布快照”折叠成一条日状态；
    # 4 个日期键只算 4 个有效日，不会被算成 8 个“半天”。
    week_days = _range(MONDAY, 4)  # 12-07 .. 12-10
    states = _base_states(week_days, asin="B0DAILY", rank_no=3)
    result = compute_week(BOARD, states, MONDAY)

    assert result.week_days == _iso(week_days)
    assert len(result.week_days) == 4
    item = result.items["B0DAILY"]
    assert item.on_days == 4
    assert item.appearances == 1.0
    assert item.day_ranks == {day.isoformat(): 3 for day in week_days}


# ---------------------------------------------------------------------------
# history_ok：20 vs 21 天、最早日边界、28 天回看窗口
# ---------------------------------------------------------------------------


def test_first_week_cold_start_marks_all_items_limited_history() -> None:
    week_days = _range(MONDAY, 7)
    states = {day.isoformat(): {"B0A": 1, "B0B": 2} for day in week_days}
    result = compute_week(BOARD, states, MONDAY)

    assert result.week_days == _iso(week_days)
    assert result.hist_days == []
    assert result.prev_days == []
    assert result.history_ok is False
    assert result.prev_week_ok is False
    assert set(result.items) == {"B0A", "B0B"}
    assert {item.status for item in result.items.values()} == {"limited_history"}
    assert result.items["B0A"].appearances == 1.0
    assert result.items["B0A"].rank_delta_best is None


@pytest.mark.parametrize(
    ("hist_count", "expected_history_ok", "expected_status"),
    [
        (20, False, "limited_history"),  # 20 天：差一天，不得判 new
        (21, True, "new"),  # 21 天且覆盖到 W-28：门槛刚好满足
    ],
)
def test_history_min_days_boundary_20_vs_21(
    hist_count: int, expected_history_ok: bool, expected_status: str
) -> None:
    history = _range(HIST_START, hist_count)  # 2026-11-09 起连续 N 天
    states = _base_states(history, asin="B0OLD", rank_no=10)
    states[MONDAY.isoformat()] = {"B0FRESH": 7}
    result = compute_week(BOARD, states, MONDAY)

    assert result.hist_days == _iso(history)
    assert len(result.hist_days) == hist_count
    assert result.prev_days == []
    assert result.prev_week_ok is False
    assert result.history_ok is expected_history_ok

    assert list(result.items) == ["B0FRESH"]
    item = result.items["B0FRESH"]
    assert item.status == expected_status
    # limited_history 只是状态降级，周内名次指标仍照常计算
    assert (item.rank_best, item.rank_latest, item.on_days, item.appearances) == (
        7,
        7,
        1,
        1.0,
    )
    assert item.day_ranks == {"2026-12-07": 7}
    assert item.rank_delta_best is None


def test_history_ok_requires_earliest_day_not_later_than_lookback_start() -> None:
    # 21 个回看日，但最早一天是 11-10，晚于 W-28=11-09 一天 → 仍不满足
    history = _range(HIST_START + timedelta(days=1), 21)  # 11-10 .. 11-30
    states = _base_states(history, asin="B0OLD", rank_no=10)
    states[MONDAY.isoformat()] = {"B0FRESH": 3}
    result = compute_week(BOARD, states, MONDAY)

    assert len(result.hist_days) == 21
    assert result.hist_days[0] == "2026-11-10"
    assert "2026-11-09" not in result.hist_days
    # 11-30 属于上周窗口，因此 prev_days 有 1 天（但不足 4 天）
    assert result.prev_days == ["2026-11-30"]
    assert result.prev_week_ok is False
    assert result.history_ok is False
    assert result.items["B0FRESH"].status == "limited_history"


def test_earlier_state_cannot_compensate_for_too_few_hist_days() -> None:
    history = _range(HIST_START, 20)  # 11-09 .. 11-28
    states = _base_states(history, asin="B0OLD", rank_no=10)
    states["2026-10-01"] = {"B0OLD": 10}  # 最早日远早于 W-28，但窗口内仍只有 20 天
    states[MONDAY.isoformat()] = {"B0FRESH": 2}
    result = compute_week(BOARD, states, MONDAY)

    assert len(result.hist_days) == 20
    assert result.history_ok is False
    assert result.items["B0FRESH"].status == "limited_history"


def test_28_day_lookback_window_boundaries() -> None:
    hist_days = _range(HIST_START, 28)  # 2026-11-09 .. 2026-12-06
    states: dict[str, dict[str, int]] = {}
    # 11-08 .. 12-07：同时包含回看/上周窗口的前后边界日
    for day in _range(date(2026, 11, 8), 30):
        if HIST_START <= day < MONDAY:
            states[day.isoformat()] = {"B0COVER": 10}
        else:
            states[day.isoformat()] = {}
    # 窗口首日前一天（11-08）才出现的 ASIN 不属于 28 天回看集合
    states["2026-11-08"] = {"B0ANCIENT": 1, "B0COVER": 10}
    # 窗口首日（11-09）出现的 ASIN 属于 hist，但不在 prev
    states["2026-11-09"]["B0FIRSTDAY"] = 20
    states["2026-12-07"] = {
        "B0ANCIENT": 5,
        "B0COVER": 10,
        "B0FIRSTDAY": 6,
        "B0NEW": 7,
    }
    states["2026-12-14"] = {"B0NEXTWEEK": 2}  # 下周一，不属于本周
    result = compute_week(BOARD, states, MONDAY)

    # 回看 = [W-28, W-1]，恰好 28 天，含 11-09 与 12-06，不含 11-08
    assert result.hist_days == _iso(hist_days)
    assert len(result.hist_days) == 28
    assert result.hist_days[0] == "2026-11-09"
    assert result.hist_days[-1] == "2026-12-06"
    assert "2026-11-08" not in result.hist_days
    # 上周 = [W-7, W-1] = 11-30 .. 12-06，含 7 天，不含 11-29 与 12-07
    assert result.prev_days == _iso(_range(PREV_START, 7))
    assert result.prev_days[0] == "2026-11-30"
    assert result.prev_days[-1] == "2026-12-06"
    # 本周只含 12-07 .. 12-13
    assert result.week_days == ["2026-12-07"]
    assert result.history_ok is True  # 最早有效日 11-08 ≤ W-28，且回看 28 天
    assert result.prev_week_ok is True

    assert list(result.items) == ["B0ANCIENT", "B0COVER", "B0FIRSTDAY", "B0NEW"]
    # 11-08 在回看窗口之外：该 ASIN 不算 hist → new
    assert result.items["B0ANCIENT"].status == "new"
    assert result.items["B0ANCIENT"].rank_delta_best is None
    # 11-09 是回看窗口首日：算 hist，不在 prev → reentry
    assert result.items["B0FIRSTDAY"].status == "reentry"
    assert result.items["B0FIRSTDAY"].rank_delta_best is None
    assert result.items["B0NEW"].status == "new"
    assert result.items["B0COVER"].status == "continuing"


# ---------------------------------------------------------------------------
# 状态：limited_history 优先、new / reentry / continuing / unknown_transition
# ---------------------------------------------------------------------------


def test_limited_history_takes_priority_over_new_reentry_and_continuing() -> None:
    # 回看窗口内共 20 个有效日：11-09..11-24（16 天）+ 上周 11-30..12-03（4 天）
    states: dict[str, dict[str, int]] = {
        day.isoformat(): {"B0RECENT": 10} for day in _range(HIST_START, 16)
    }
    states["2026-11-10"]["B0OLD"] = 20
    for day in _range(PREV_START, 4):
        states[day.isoformat()] = {"B0RECENT": 8}
    states[MONDAY.isoformat()] = {"B0RECENT": 6, "B0OLD": 9, "B0NEW": 4}
    result = compute_week(BOARD, states, MONDAY)

    assert result.hist_days == _iso([*_range(HIST_START, 16), *_range(PREV_START, 4)])
    assert len(result.hist_days) == 20
    assert result.history_ok is False  # 只差 1 天，仍未达 21 天门槛
    assert result.prev_week_ok is True  # 上周 4 天达标，但状态仍优先 limited_history
    assert result.prev_days == _iso(_range(PREV_START, 4))

    # 即使本应分别落入 new / reentry / continuing，history_ok=False 一律降级
    assert {asin: item.status for asin, item in result.items.items()} == {
        "B0NEW": "limited_history",  # 本应 new
        "B0OLD": "limited_history",  # 本应 reentry
        "B0RECENT": "limited_history",  # 本应 continuing
    }

    # 状态降级不影响已能计算的周内指标；delta 只看 prev_week_ok 与上周是否出现
    old = result.items["B0OLD"]
    assert (old.rank_best, old.rank_latest, old.on_days, old.appearances) == (
        9,
        9,
        1,
        1.0,
    )
    assert old.rank_delta_best is None
    recent = result.items["B0RECENT"]
    assert recent.rank_delta_best == 8 - 6
    assert result.items["B0NEW"].rank_delta_best is None


def test_prev_week_coverage_3_days_is_unknown_transition() -> None:
    result = compute_week(BOARD, _prev_coverage_states(3), MONDAY)

    assert result.history_ok is True
    assert result.prev_days == ["2026-11-30", "2026-12-01", "2026-12-02"]
    assert result.prev_week_ok is False  # 3 天 < 4 天门槛

    assert {asin: item.status for asin, item in result.items.items()} == {
        "B0HIST": "unknown_transition",  # 历史有、上周没有，但上周覆盖不足 → 不冒充回榜
        "B0NEW": "new",  # 历史上从未出现 → 仍是 new（不依赖上周覆盖）
        "B0RECENT": "continuing",  # 确实在上周集合里 → continuing
    }
    # 上周确实见过 B0RECENT（名次 10），但 prev_week_ok=False 时一律不给 delta
    assert all(item.rank_delta_best is None for item in result.items.values())
    recent = result.items["B0RECENT"]
    assert recent.rank_best == 6
    assert recent.rank_latest == 6
    assert recent.on_days == 1
    assert recent.appearances == 1.0


def test_prev_week_coverage_4_days_is_reentry() -> None:
    result = compute_week(BOARD, _prev_coverage_states(4), MONDAY)

    assert result.history_ok is True
    assert result.prev_days == [
        "2026-11-30",
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
    ]
    assert result.prev_week_ok is True  # 4 天刚好达标

    assert {asin: item.status for asin, item in result.items.items()} == {
        "B0HIST": "reentry",  # 回看早期有、上周没有、本周又出现
        "B0NEW": "new",
        "B0RECENT": "continuing",
    }
    # 上周最佳（10） - 本周最佳（6） = +4
    assert result.items["B0RECENT"].rank_delta_best == 10 - 6
    assert result.items["B0HIST"].rank_delta_best is None  # 上周没有它
    assert result.items["B0NEW"].rank_delta_best is None


def test_lookback_days_and_thresholds_are_configurable() -> None:
    lookback_start = MONDAY - timedelta(days=14)  # 2026-11-23
    states: dict[str, dict[str, int]] = {
        "2026-11-22": {"B0OUTSIDE": 1},  # 自定义 14 天回看窗口之外
    }
    for day in _range(lookback_start, 5):  # 11-23 .. 11-27
        states[day.isoformat()] = {"B0HIST": 20}
    for day in _range(PREV_START, 2):  # 11-30, 12-01
        states[day.isoformat()] = {"B0PREV": 8}
    states[MONDAY.isoformat()] = {"B0HIST": 4, "B0PREV": 6, "B0NEW": 3}

    result = compute_week(
        BOARD,
        states,
        MONDAY,
        lookback_days=14,
        history_min_days=7,
        prev_week_min_days=2,
    )

    # 回看 = [11-23, 12-06]；其中实际有状态的是 11-23..27 + 11-30 + 12-01 共 7 天
    assert result.hist_days == _iso([*_range(lookback_start, 5), *_range(PREV_START, 2)])
    assert len(result.hist_days) == 7
    assert "2026-11-22" not in result.hist_days
    # 上周窗口固定 7 天，不随 lookback_days 改变
    assert result.prev_days == _iso(_range(PREV_START, 2))
    assert result.prev_week_ok is True  # 2 天 ≥ 自定义门槛 2
    assert result.history_ok is True  # 7 天 ≥ 自定义门槛 7，且 11-22 ≤ 11-23

    assert {asin: item.status for asin, item in result.items.items()} == {
        "B0HIST": "reentry",
        "B0NEW": "new",
        "B0PREV": "continuing",
    }
    assert result.items["B0PREV"].rank_delta_best == 8 - 6
    assert result.items["B0HIST"].rank_delta_best is None
    assert result.items["B0NEW"].rank_delta_best is None

    # 同一份数据用默认参数：回看 7 天 < 21、上周 2 天 < 4 → 全部 limited_history
    default = compute_week(BOARD, states, MONDAY)
    assert default.history_ok is False
    assert default.prev_week_ok is False
    assert {item.status for item in default.items.values()} == {"limited_history"}


# ---------------------------------------------------------------------------
# 周内名次指标、appearances 与缺日
# ---------------------------------------------------------------------------


def test_rank_latest_uses_last_valid_day_with_asin_present() -> None:
    # 12-09 与 12-13 是本周有效日，但 B0A 不在榜 → 不改变 rank_latest，也不算掉榜日
    states = {
        "2026-12-07": {"B0A": 4},
        "2026-12-08": {"B0A": 9},
        "2026-12-09": {"B0OTHER": 1},
        "2026-12-13": {"B0OTHER": 2},
    }
    result = compute_week(BOARD, states, MONDAY)

    assert result.week_days == [
        "2026-12-07",
        "2026-12-08",
        "2026-12-09",
        "2026-12-13",
    ]
    item = result.items["B0A"]
    assert item.rank_best == 4
    assert item.rank_latest == 9  # 该 ASIN 最后在榜的有效日 12-08 的名次
    assert item.on_days == 2
    assert item.appearances == pytest.approx(2 / 4)
    assert item.day_ranks == {"2026-12-07": 4, "2026-12-08": 9}


def test_statuses_metrics_and_missing_days() -> None:
    hist_days = _range(HIST_START, 28)  # 11-09 .. 12-06，回看 28 天
    prev_days = _range(PREV_START, 7)  # 11-30 .. 12-06，上周 7 天

    # 历史基础数据：B0CONT / B0GONE 在回看期每天出现
    states: dict[str, dict[str, int]] = {
        day.isoformat(): {"B0CONT": 10, "B0GONE": 30} for day in hist_days
    }
    # B0RETURN 仅在回看早期（上周之前）出现一次 → 老面孔，不是新品
    states["2026-11-12"]["B0RETURN"] = 25
    # B0HISTONLY 仅在回看期出现、本周完全不再出现 → 不应进入 items
    states["2026-11-20"]["B0HISTONLY"] = 15

    # 上周名次：B0CONT 上周最佳是 12-01 的 5（不是最后一天的 11）
    prev_cont_ranks = [8, 5, 7, 6, 9, 10, 11]
    for day, rank_no in zip(prev_days, prev_cont_ranks):
        states[day.isoformat()]["B0CONT"] = rank_no
    # B0DOWN 上周最佳=4（11-30），最后一天=12；B0SAME 上周最佳=7
    states["2026-11-30"]["B0DOWN"] = 4
    states["2026-12-06"]["B0DOWN"] = 12
    states["2026-11-30"]["B0SAME"] = 7
    states["2026-12-06"]["B0SAME"] = 8

    # 本周有效日：周一、周二、周四、周五、周日；缺周三 12-09 与周六 12-12
    states["2026-12-07"] = {"B0CONT": 20, "B0RETURN": 18, "B0NEW": 30, "B0SAME": 7}
    states["2026-12-08"] = {"B0CONT": 4, "B0NEW": 22, "B0DOWN": 9}
    states["2026-12-10"] = {"B0CONT": 9, "B0RETURN": 15, "B0NEW": 8, "B0DOWN": 14}
    states["2026-12-11"] = {"B0CONT": 6, "B0RETURN": 25, "B0NEW": 12}
    states["2026-12-13"] = {"B0CONT": 12, "B0NEW": 9, "B0DOWN": 11, "B0SAME": 7}

    result = compute_week(BOARD, states, MONDAY)

    assert result.board_id == BOARD
    assert result.week_start == "2026-12-07"
    assert result.week_end == "2026-12-13"
    assert result.week_days == [
        "2026-12-07",
        "2026-12-08",
        "2026-12-10",
        "2026-12-11",
        "2026-12-13",
    ]
    assert "2026-12-09" not in result.week_days  # 缺刷日不是有效日
    assert "2026-12-12" not in result.week_days
    assert len(result.week_days) == 5
    assert result.hist_days == _iso(hist_days)
    assert len(result.hist_days) == 28
    assert result.prev_days == _iso(prev_days)
    assert len(result.prev_days) == 7
    assert result.history_ok is True
    assert result.prev_week_ok is True

    # 只输出本周出现过的 ASIN，且按 ASIN 升序稳定输出
    assert list(result.items) == ["B0CONT", "B0DOWN", "B0NEW", "B0RETURN", "B0SAME"]
    assert "B0GONE" not in result.items  # 仅在历史/上周出现
    assert "B0HISTONLY" not in result.items  # 仅在历史出现

    cont = result.items["B0CONT"]
    assert cont.status == "continuing"
    assert cont.rank_best == 4
    assert cont.rank_latest == 12
    assert cont.rank_delta_best == 5 - 4  # 上周最佳 5（不是最后一天的 11）
    assert cont.on_days == 5
    assert cont.appearances == 1.0  # 5/5：缺刷日不进分母，也不算它掉榜
    assert cont.day_ranks == {
        "2026-12-07": 20,
        "2026-12-08": 4,
        "2026-12-10": 9,
        "2026-12-11": 6,
        "2026-12-13": 12,
    }
    assert list(cont.day_ranks) == result.week_days  # 按日期升序

    back = result.items["B0RETURN"]
    assert back.status == "reentry"
    assert back.rank_best == 15
    assert back.rank_latest == 25  # 12-13 是有效日但该 ASIN 不在榜
    assert back.rank_delta_best is None  # 上周没有它
    assert back.on_days == 3
    assert back.appearances == pytest.approx(3 / 5)
    assert back.day_ranks == {
        "2026-12-07": 18,
        "2026-12-10": 15,
        "2026-12-11": 25,
    }

    new = result.items["B0NEW"]
    assert new.status == "new"
    assert new.rank_best == 8
    assert new.rank_latest == 9
    assert new.rank_delta_best is None
    assert new.on_days == 5
    assert new.appearances == 1.0
    assert new.day_ranks == {
        "2026-12-07": 30,
        "2026-12-08": 22,
        "2026-12-10": 8,
        "2026-12-11": 12,
        "2026-12-13": 9,
    }

    down = result.items["B0DOWN"]
    assert down.status == "continuing"
    assert down.rank_best == 9
    assert down.rank_latest == 11
    assert down.rank_delta_best == 4 - 9  # 负数=排名下降
    assert down.on_days == 3
    assert down.appearances == pytest.approx(3 / 5)
    assert down.day_ranks == {
        "2026-12-08": 9,
        "2026-12-10": 14,
        "2026-12-13": 11,
    }

    same = result.items["B0SAME"]
    assert same.status == "continuing"
    assert same.rank_best == 7
    assert same.rank_latest == 7
    assert same.rank_delta_best == 0  # 持平也有值：7-7
    assert same.on_days == 2
    assert same.appearances == pytest.approx(2 / 5)
    assert same.day_ranks == {"2026-12-07": 7, "2026-12-13": 7}


# ---------------------------------------------------------------------------
# 跨年周：2026-12-28（周一）.. 2027-01-03（周日）
# ---------------------------------------------------------------------------


def test_cross_year_week_2026_12_28_to_2027_01_03() -> None:
    week_start = date(2026, 12, 28)
    hist_days = _range(date(2026, 11, 30), 28)  # 11-30 .. 12-27
    prev_days = _range(date(2026, 12, 21), 7)  # 12-21 .. 12-27

    states: dict[str, dict[str, int]] = {
        day.isoformat(): {"B0CONT": 10, "B0GONE": 50} for day in hist_days
    }
    # 回看窗口首日 11-30 出现、上周没有 → 回榜候选
    states["2026-11-30"]["B0OLD"] = 25
    # 回看窗口前一日 11-29 存在状态：不进入 hist_days，但最早有效日仍是 11-29
    states["2026-11-29"] = {"B0BEFORE": 1, "B0CONT": 10}

    # 上周 B0CONT 名次：最佳=7（12-23），不是最后一天的 13
    prev_cont_ranks = [9, 8, 7, 11, 12, 10, 13]
    for day, rank_no in zip(prev_days, prev_cont_ranks):
        states[day.isoformat()]["B0CONT"] = rank_no

    # 本周：周一 12-28、周四 12-31、周五 2027-01-01、周日 2027-01-03
    states["2026-12-28"] = {"B0CONT": 6}
    states["2026-12-31"] = {"B0CONT": 3, "B0OLD": 15}
    states["2027-01-01"] = {"B0CONT": 8, "B0NEW": 4}
    states["2027-01-03"] = {"B0CONT": 5, "B0OLD": 9}
    # 下周一（2027-01-04）的状态不属于本周
    states["2027-01-04"] = {"B0CONT": 1, "B0NEXT": 2}

    result = compute_week(BOARD, states, week_start)

    assert result.week_start == "2026-12-28"
    assert result.week_end == "2027-01-03"
    assert result.week_days == [
        "2026-12-28",
        "2026-12-31",
        "2027-01-01",
        "2027-01-03",
    ]
    assert "2027-01-04" not in result.week_days
    assert result.hist_days == _iso(hist_days)
    assert len(result.hist_days) == 28
    assert result.hist_days[0] == "2026-11-30"
    assert result.hist_days[-1] == "2026-12-27"
    assert "2026-11-29" not in result.hist_days
    assert result.prev_days == _iso(prev_days)
    assert len(result.prev_days) == 7
    assert result.history_ok is True
    assert result.prev_week_ok is True

    assert list(result.items) == ["B0CONT", "B0NEW", "B0OLD"]
    assert "B0GONE" not in result.items
    assert "B0BEFORE" not in result.items
    assert "B0NEXT" not in result.items

    cont = result.items["B0CONT"]
    assert cont.status == "continuing"
    assert cont.rank_best == 3
    assert cont.rank_latest == 5
    assert cont.rank_delta_best == 7 - 3  # 上周最佳 7 - 本周最佳 3 = +4
    assert cont.on_days == 4
    assert cont.appearances == 1.0
    assert cont.day_ranks == {
        "2026-12-28": 6,
        "2026-12-31": 3,
        "2027-01-01": 8,
        "2027-01-03": 5,
    }

    back = result.items["B0OLD"]
    assert back.status == "reentry"
    assert back.rank_best == 9
    assert back.rank_latest == 9
    assert back.rank_delta_best is None
    assert back.on_days == 2
    assert back.appearances == 0.5
    assert back.day_ranks == {"2026-12-31": 15, "2027-01-03": 9}

    new = result.items["B0NEW"]
    assert new.status == "new"
    assert new.rank_best == 4
    assert new.rank_latest == 4
    assert new.rank_delta_best is None
    assert new.on_days == 1
    assert new.appearances == 0.25
    assert new.day_ranks == {"2027-01-01": 4}
