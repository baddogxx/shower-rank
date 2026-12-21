"""周度新品与排名变化纯计算引擎（架构文档第 6 节）。

输入契约（由调用方/存储层保证）：
- ``daily_states`` 的键是 ``date.isoformat()`` 形式的采集日；
- 每个值是该榜该日**最后一个已发布轮次**的日状态 ``{asin: rank_no}``；
  同日多轮已由上游折叠，本模块只按日期计数。

本模块是确定性的纯函数：不读数据库、不访问网络或文件、不读取当前时间；
所有窗口边界只由 ``week_start`` 与阈值参数决定，且不修改传入的映射。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta

from rankwatch.models import BoardWeekResult, WeeklyItem

__all__ = ["week_start_for", "compute_week"]

_WEEK_DAYS = 7
_WEEK_END_OFFSET = 6
_PREV_WEEK_OFFSET = 7


def week_start_for(d: date) -> date:
    """返回 ``d`` 所在自然周的周一（周一为一周第一天）。

    ``datetime`` 是 ``date`` 的子类；传入时按其所处日期归一化，返回值始终
    是纯 ``date``（不含时间）。
    """
    if isinstance(d, datetime):
        d = d.date()
    return d - timedelta(days=d.weekday())


def _parse_iso_date_key(key: object) -> date | None:
    """解析日期键；非字符串或不是合法 ISO 日期（如 ``2026-02-30``）时返回 None。"""
    if not isinstance(key, str):
        return None
    try:
        return date.fromisoformat(key)
    except ValueError:
        return None


def _valid_days(
    daily_states: Mapping[str, Mapping[str, int]],
) -> list[tuple[date, Mapping[str, int]]]:
    """返回按日期升序排列的合法 ``(date, 当日状态)`` 列表。

    - 无法解析为 ISO 日期的键被跳过（不会让整个计算失败）；
    - 多个键解析到同一自然日时（如 ``"2026-12-07"`` 与 ``"20261207"``），
      按输入迭代顺序后者覆盖前者，只算一个有效日；
    - 合法日期键对应空映射时，该日期仍算“存在日状态”（已发布但榜单无条目
      的快照也是一个有效采集日）。
    """
    by_date: dict[date, Mapping[str, int]] = {}
    for raw_key, states in daily_states.items():
        parsed = _parse_iso_date_key(raw_key)
        if parsed is None:
            continue
        by_date[parsed] = states
    return sorted(by_date.items(), key=lambda pair: pair[0])


def _best_ranks(states_by_day: list[tuple[date, Mapping[str, int]]]) -> dict[str, int]:
    """各 ASIN 在给定多个日状态里的最小名次（即最佳名次）。"""
    best: dict[str, int] = {}
    for _, states in states_by_day:
        for asin, rank_no in states.items():
            current = best.get(asin)
            if current is None or rank_no < current:
                best[asin] = rank_no
    return best


def compute_week(
    board_id: str,
    daily_states: Mapping[str, Mapping[str, int]],
    week_start: date,
    *,
    lookback_days: int = 28,
    history_min_days: int = 21,
    prev_week_min_days: int = 4,
) -> BoardWeekResult:
    """计算某榜在 ``week_start`` 所在自然周（周一至周日）的周度结果。

    窗口（均含首尾）：
    - 本周 ``[week_start, week_start + 6]``，``week_end = week_start + 6``；
    - 回看 ``[week_start - lookback_days, week_start - 1]``；
    - 上周 ``[week_start - 7, week_start - 1]``（固定 7 天，不随
      ``lookback_days`` 改变；默认回看 28 天时上周是回看的子集）。

    口径：
    - ``week_days`` / ``hist_days`` / ``prev_days`` 是各自窗口内实际存在日状态
      的日期（升序 ISO 字符串）；缺日不进入任何集合，不算掉榜。
    - ``history_ok`` = 存在日状态，且最早日状态日期 ≤ ``week_start - lookback_days``，
      且 ``len(hist_days) >= history_min_days``；无完整回看数据不得判 new。
    - ``prev_week_ok`` = ``len(prev_days) >= prev_week_min_days``。
    - 仅输出本周出现过的 ASIN；状态判定顺序：``limited_history`` 最优先，
      其次 ``new``，再按上周覆盖区分 ``reentry`` / ``unknown_transition``，
      在上周集合内为 ``continuing``。
    - ``rank_best`` 为本周最小名次；``rank_latest`` 为本周最后一个**该 ASIN
      在榜的**有效日名次（不是全榜最后一个有效日）；``on_days`` 为本周在榜
      有效日数；``appearances = on_days / len(week_days)``。
    - ``rank_delta_best = 上周最佳名次 - 本周最佳名次``（正数=排名上升）；
      仅当 ``prev_week_ok`` 且该 ASIN 上周出现过时有值，否则 ``None``。

    ``week_start`` 应为周一（可用 :func:`week_start_for` 求得）；函数不重新
    对齐传入的日期，始终以它作为 7 天窗口起点。
    """
    if isinstance(week_start, datetime):
        week_start = week_start.date()

    week_end = week_start + timedelta(days=_WEEK_END_OFFSET)
    next_week_start = week_start + timedelta(days=_WEEK_DAYS)
    hist_window_start = week_start - timedelta(days=lookback_days)
    prev_window_start = week_start - timedelta(days=_PREV_WEEK_OFFSET)

    valid_days = _valid_days(daily_states)

    week_entries = [
        (day, states)
        for day, states in valid_days
        if week_start <= day < next_week_start
    ]
    hist_entries = [
        (day, states)
        for day, states in valid_days
        if hist_window_start <= day < week_start
    ]
    prev_entries = [
        (day, states)
        for day, states in valid_days
        if prev_window_start <= day < week_start
    ]

    week_days = [day.isoformat() for day, _ in week_entries]
    hist_days = [day.isoformat() for day, _ in hist_entries]
    prev_days = [day.isoformat() for day, _ in prev_entries]

    history_ok = (
        bool(valid_days)
        and valid_days[0][0] <= hist_window_start
        and len(hist_days) >= history_min_days
    )
    prev_week_ok = len(prev_days) >= prev_week_min_days

    hist_asins: set[str] = set()
    for _, states in hist_entries:
        hist_asins.update(states)

    prev_best = _best_ranks(prev_entries)
    prev_asins = set(prev_best)

    cur_asins: set[str] = set()
    for _, states in week_entries:
        cur_asins.update(states)

    items: dict[str, WeeklyItem] = {}
    for asin in sorted(cur_asins):
        day_ranks: dict[str, int] = {}
        for day, states in week_entries:
            if asin in states:
                day_ranks[day.isoformat()] = states[asin]

        ranks = list(day_ranks.values())
        rank_best = min(ranks)
        # week_entries 已按日期升序；最后一条即该 ASIN 本周最后在榜的有效日。
        rank_latest = ranks[-1]
        on_days = len(ranks)
        appearances = on_days / len(week_days) if week_days else 0.0

        if not history_ok:
            status = "limited_history"
        elif asin not in hist_asins:
            status = "new"
        elif asin not in prev_asins:
            status = "reentry" if prev_week_ok else "unknown_transition"
        else:
            status = "continuing"

        rank_delta_best: int | None = None
        if prev_week_ok and asin in prev_best:
            rank_delta_best = prev_best[asin] - rank_best

        items[asin] = WeeklyItem(
            asin=asin,
            status=status,
            rank_best=rank_best,
            rank_latest=rank_latest,
            rank_delta_best=rank_delta_best,
            on_days=on_days,
            appearances=appearances,
            day_ranks=day_ranks,
        )

    return BoardWeekResult(
        board_id=board_id,
        week_start=week_start.isoformat(),
        week_end=week_end.isoformat(),
        week_days=week_days,
        hist_days=hist_days,
        prev_days=prev_days,
        history_ok=history_ok,
        prev_week_ok=prev_week_ok,
        items=items,
    )
