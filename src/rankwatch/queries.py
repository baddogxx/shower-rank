"""看板查询层：只读已发布的完整轮次，供周度/榜单/候选/竞品池页面使用。

重要口径：
* 周度、榜单明细只读 `status='published'` 的 run。
* 候选/竞品池的店铺、价格、评分等只读已发布的 `product_observations`，不直接读
  `product_profiles`（画像缓存可能在未完成的 run 中被暂存更新）。
* 同日多轮已发布快照：按运行 id 取最后一次（先按 report_date、run/snapshot id 排序）。
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import BoardConfig, Settings
from .models import BoardWeekResult, WeeklyItem
from .repository import Repository
from .taxonomy import Taxonomy
from .timeutil import from_iso
from .weekly import compute_week, week_start_for


STATUS_LABELS: dict[str, str] = {
    "new": "新上榜",
    "reentry": "回榜",
    "continuing": "持续在榜",
    "limited_history": "历史不足",
    "unknown_transition": "状态未知",
}
STATUS_ORDER: dict[str, int] = {
    "new": 0,
    "reentry": 1,
    "continuing": 2,
    "unknown_transition": 3,
    "limited_history": 4,
}


def _row(row: Any) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _rows(rows: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def _json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def today_in_report_tz(settings: Settings) -> date:
    return datetime.now(ZoneInfo(settings.report_tz)).date()


def format_local(ts: str | None, settings: Settings, *, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not ts:
        return "—"
    try:
        dt = from_iso(ts).astimezone(ZoneInfo(settings.report_tz))
        return dt.strftime(fmt)
    except Exception:
        return str(ts)


def format_money(minor: int | None, currency: str | None = "USD") -> str:
    if minor is None:
        return "—"
    cur = (currency or "USD").upper()
    if cur == "USD":
        return f"${minor / 100:.2f}"
    return f"{cur} {minor / 100:.2f}"


def board_display(settings: Settings, board_id: str) -> str:
    try:
        return settings.board(board_id).display_name
    except KeyError:
        return board_id


# --------------------------------------------------------------------------- runs/days
def latest_published_run(repo: Repository) -> dict[str, Any] | None:
    return _row(
        repo.conn.execute(
            "SELECT * FROM refresh_runs WHERE status = 'published' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    )


def latest_any_run(repo: Repository) -> dict[str, Any] | None:
    return repo.get_latest_run()


def daily_states_for_board(repo: Repository, board_id: str) -> dict[str, dict[str, int]]:
    """ISO date -> {asin: rank_no}；同日多轮取最后发布/最后 snapshot 的值。"""
    rows = repo.conn.execute(
        """
        SELECT s.report_date, s.id AS snapshot_id, ro.asin, ro.rank_no
        FROM snapshots s
        JOIN refresh_runs r ON r.id = s.run_id
        JOIN rank_observations ro ON ro.snapshot_id = s.id
        WHERE s.board_id = ? AND r.status = 'published'
        ORDER BY s.report_date, s.id, ro.rank_no
        """,
        (board_id,),
    ).fetchall()
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        out.setdefault(str(row["report_date"]), {})[str(row["asin"])] = int(row["rank_no"])
    return out


def weekly_results(
    repo: Repository, settings: Settings, week_start: date
) -> dict[str, BoardWeekResult]:
    weekly = settings.weekly
    out: dict[str, BoardWeekResult] = {}
    for board in settings.boards:
        states = daily_states_for_board(repo, board.id)
        out[board.id] = compute_week(
            board.id,
            states,
            week_start,
            lookback_days=weekly.lookback_days,
            history_min_days=weekly.history_min_days,
            prev_week_min_days=weekly.prev_week_min_days,
        )
    return out


def week_choices(repo: Repository, today: date | None = None) -> list[date]:
    dates = []
    for raw in repo.published_report_dates():
        try:
            dates.append(date.fromisoformat(raw))
        except ValueError:
            continue
    weeks = {week_start_for(d) for d in dates}
    if not weeks:
        weeks = {week_start_for(today or date.today())}
    return sorted(weeks, reverse=True)


def default_week_start(repo: Repository, today: date | None = None) -> date:
    today = today or date.today()
    weeks = week_choices(repo, today)
    current = week_start_for(today)
    past = [w for w in weeks if w < current]
    return past[0] if past else weeks[0]


def week_label(week_start: date, today: date | None = None) -> str:
    end = week_start + timedelta(days=6)
    label = f"{week_start.isoformat()} ~ {end.isoformat()}"
    if today is not None and week_start == week_start_for(today):
        label += " · 本周进行中"
    return label


# --------------------------------------------------------------------------- enrichment
def _products_map(repo: Repository) -> dict[str, dict[str, Any]]:
    return {r["asin"]: r for r in _rows(repo.conn.execute("SELECT * FROM products").fetchall())}


def _published_observations(repo: Repository) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """返回 (每个 ASIN 最新已发布观察, 次新已发布观察)。"""
    rows = repo.conn.execute(
        """
        SELECT po.*
        FROM product_observations po
        JOIN refresh_runs r ON r.id = po.run_id
        WHERE r.status = 'published'
        ORDER BY po.observed_at DESC, po.id DESC
        """
    ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    previous: dict[str, dict[str, Any]] = {}
    for raw in rows:
        d = dict(raw)
        d["bsr"] = _json(d.get("bsr_json"), [])
        d["warnings"] = _json(d.get("warnings_json"), [])
        asin = str(d["asin"])
        if asin not in latest:
            latest[asin] = d
        elif asin not in previous:
            previous[asin] = d
    return latest, previous


def _labels_map(repo: Repository, taxonomy: Taxonomy | None) -> dict[str, dict[str, list[dict[str, Any]]]]:
    version = taxonomy.version if taxonomy is not None else None
    if version is not None:
        rows = repo.conn.execute(
            "SELECT * FROM product_labels WHERE taxonomy_version = ? "
            "ORDER BY dimension, is_primary DESC, confidence DESC, label",
            (version,),
        ).fetchall()
    else:
        rows = repo.conn.execute(
            "SELECT * FROM product_labels ORDER BY updated_at DESC, dimension, label"
        ).fetchall()
    out: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    seen: set[tuple[str, str, str]] = set()
    for raw in rows:
        d = dict(raw)
        asin = str(d["asin"])
        dim = str(d["dimension"])
        key = (asin, dim, str(d["label"]))
        if key in seen:
            continue
        seen.add(key)
        label = str(d["label"])
        name = label
        if taxonomy is not None:
            try:
                name = taxonomy.label_name(dim, label)
            except Exception:
                name = label
        out[asin][dim].append(
            {
                "label": label,
                "name": name,
                "is_primary": bool(d.get("is_primary")),
                "confidence": float(d.get("confidence") or 0.0),
                "locked": bool(d.get("locked")),
                "method": d.get("method") or "rule",
                "evidence": json.loads(d["evidence_json"]) if d.get("evidence_json") else [],
            }
        )
    return {asin: dict(dims) for asin, dims in out.items()}


def _flat_labels(label_details: dict[str, list[dict[str, Any]]]) -> dict[str, list[str]]:
    return {dim: [item["label"] for item in items] for dim, items in label_details.items()}


def _rank_map_for_run(repo: Repository, run_id: int) -> dict[str, list[dict[str, Any]]]:
    rows = repo.conn.execute(
        """
        SELECT ro.*, s.board_id, s.id AS snapshot_id, s.report_date
        FROM rank_observations ro
        JOIN snapshots s ON s.id = ro.snapshot_id
        WHERE s.run_id = ?
        ORDER BY s.board_id, ro.rank_no
        """,
        (run_id,),
    ).fetchall()
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in rows:
        d = dict(raw)
        out[str(d["asin"])].append(
            {
                "board_id": d["board_id"],
                "rank_no": int(d["rank_no"]),
                "title": d.get("title"),
                "card_price_minor": d.get("card_price_minor"),
                "card_price_display": d.get("card_price_display"),
                "rating": d.get("rating"),
                "ratings_count": d.get("ratings_count"),
                "image_url": d.get("image_url"),
                "snapshot_id": d["snapshot_id"],
                "report_date": d["report_date"],
            }
        )
    return dict(out)


def _week_board_observations(
    repo: Repository, board_id: str, week_start: date, week_end: date
) -> dict[str, dict[str, Any]]:
    rows = repo.conn.execute(
        """
        SELECT ro.*, s.report_date, s.id AS snapshot_id
        FROM rank_observations ro
        JOIN snapshots s ON s.id = ro.snapshot_id
        JOIN refresh_runs r ON r.id = s.run_id
        WHERE s.board_id = ? AND s.report_date BETWEEN ? AND ? AND r.status = 'published'
        ORDER BY s.report_date, s.id, ro.rank_no
        """,
        (board_id, week_start.isoformat(), week_end.isoformat()),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for raw in rows:
        d = dict(raw)
        out[str(d["asin"])] = d  # later day/snapshot overwrites
    return out


def week_items(
    repo: Repository,
    settings: Settings,
    taxonomy: Taxonomy | None,
    week_start: date,
    *,
    results: dict[str, BoardWeekResult] | None = None,
) -> list[dict[str, Any]]:
    """周度页的一行 = 某个榜单中的某个 ASIN（同一 ASIN 可在多个榜单各一行）。"""
    results = results or weekly_results(repo, settings, week_start)
    week_end = week_start + timedelta(days=6)
    products = _products_map(repo)
    observations, _ = _published_observations(repo)
    label_details_map = _labels_map(repo, taxonomy)
    pool_asins = set(repo.list_pool_asins())

    asin_boards: dict[str, set[str]] = defaultdict(set)
    for board in settings.boards:
        for asin in results[board.id].items:
            asin_boards[asin].add(board.id)

    rows: list[dict[str, Any]] = []
    for board in settings.boards:
        result = results[board.id]
        weekly_obs = _week_board_observations(repo, board.id, week_start, week_end)
        for asin, item in result.items.items():
            obs = observations.get(asin)
            wobs = weekly_obs.get(asin, {})
            product = products.get(asin, {})
            title = (
                (wobs.get("title") if wobs else None)
                or (obs.get("title") if obs else None)
                or product.get("title")
            )
            price_minor = None
            price_display = "—"
            currency = "USD"
            if obs and obs.get("outcome") == "ok" and obs.get("price_minor") is not None:
                price_minor = obs.get("price_minor")
                currency = obs.get("currency") or "USD"
                price_display = format_money(price_minor, currency)
            elif wobs.get("card_price_minor") is not None:
                price_minor = wobs.get("card_price_minor")
                price_display = wobs.get("card_price_display") or format_money(price_minor, "USD")
            rating = (obs.get("rating") if obs else None)
            if rating is None:
                rating = wobs.get("rating")
            ratings_count = (obs.get("ratings_count") if obs else None)
            if ratings_count is None:
                ratings_count = wobs.get("ratings_count")
            details = label_details_map.get(asin, {})
            boards_all = sorted(asin_boards.get(asin, set()))
            rows.append(
                {
                    "asin": asin,
                    "board_id": board.id,
                    "board_display": board.display_name,
                    "board_short": f"{board.category_name} · {board.board_label}",
                    "board_type": board.board_type,
                    "category_key": board.category_key,
                    "category_name": board.category_name,
                    "status": item.status,
                    "status_label": STATUS_LABELS.get(item.status, item.status),
                    "rank_best": item.rank_best,
                    "rank_latest": item.rank_latest,
                    "rank_delta_best": item.rank_delta_best,
                    "on_days": item.on_days,
                    "appearances": item.appearances,
                    "day_ranks": item.day_ranks,
                    "title": title or "（标题待补全）",
                    "price_minor": price_minor,
                    "price_display": price_display,
                    "currency": currency,
                    "rating": rating,
                    "ratings_count": ratings_count,
                    "image_url": (wobs.get("image_url") if wobs else None) or product.get("image_url"),
                    "is_pool": asin in pool_asins,
                    "first_seen_at": product.get("first_seen_at"),
                    "seller_store_name": obs.get("seller_store_name") if obs else None,
                    "brand_store_name": obs.get("brand_store_name") if obs else None,
                    "profile_outcome": obs.get("outcome") if obs else None,
                    "profile_at": obs.get("observed_at") if obs else None,
                    "labels": _flat_labels(details),
                    "label_details": details,
                    "boards_all": boards_all,
                    "boards_all_count": len(boards_all),
                    "is_dual": len(boards_all) > 1,
                    "week_start": week_start.isoformat(),
                    "week_end": week_end.isoformat(),
                }
            )
    rows.sort(key=lambda r: (STATUS_ORDER.get(r["status"], 9), r["rank_latest"], r["asin"], r["board_id"]))
    return rows


def board_detail_rows(
    repo: Repository,
    settings: Settings,
    taxonomy: Taxonomy | None,
    board_id: str,
    week_start: date,
    *,
    all_week_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """所选周/榜的最后一个已发布快照（完整 Top 100），附周度指标。"""
    week_end = week_start + timedelta(days=6)
    snapshot = _row(
        repo.conn.execute(
            """
            SELECT s.*
            FROM snapshots s JOIN refresh_runs r ON r.id = s.run_id
            WHERE s.board_id = ? AND s.report_date BETWEEN ? AND ? AND r.status = 'published'
            ORDER BY s.report_date DESC, s.id DESC LIMIT 1
            """,
            (board_id, week_start.isoformat(), week_end.isoformat()),
        ).fetchone()
    )
    if snapshot is None:
        return []
    weekly = all_week_rows if all_week_rows is not None else week_items(repo, settings, taxonomy, week_start)
    wmap = {r["asin"]: r for r in weekly if r["board_id"] == board_id}
    out: list[dict[str, Any]] = []
    for obs in repo.get_snapshot_observations(int(snapshot["id"])):
        asin = str(obs["asin"])
        base = dict(wmap.get(asin, {}))
        base.update(
            {
                "asin": asin,
                "rank_no": int(obs["rank_no"]),
                "snapshot_id": int(snapshot["id"]),
                "snapshot_title": obs.get("title"),
                "snapshot_price_display": obs.get("card_price_display"),
                "snapshot_price_minor": obs.get("card_price_minor"),
                "snapshot_rating": obs.get("rating"),
                "snapshot_ratings_count": obs.get("ratings_count"),
                "snapshot_captured_at": snapshot.get("captured_at"),
                "report_date": snapshot.get("report_date"),
            }
        )
        if not base.get("title") or base.get("title") == "（标题待补全）":
            base["title"] = obs.get("title") or "（标题待补全）"
        out.append(base)
    out.sort(key=lambda r: r["rank_no"])
    return out


def latest_candidates(
    repo: Repository, settings: Settings, taxonomy: Taxonomy | None
) -> list[dict[str, Any]]:
    latest = latest_published_run(repo)
    if latest is None:
        return []
    observations, _ = _published_observations(repo)
    products = _products_map(repo)
    labels_map = _labels_map(repo, taxonomy)
    pool_asins = set(repo.list_pool_asins())

    entries: dict[str, dict[str, Any]] = {}
    for board in settings.boards:
        snapshot = repo.get_published_snapshot(int(latest["id"]), board.id)
        if snapshot is None:
            continue
        for ro in repo.get_snapshot_observations(int(snapshot["id"])):
            asin = str(ro["asin"])
            entry = entries.setdefault(
                asin,
                {
                    "asin": asin,
                    "source_boards": [],
                    "ranks": {},
                    "card_title": None,
                    "card_price_minor": None,
                    "card_price_display": None,
                    "card_rating": None,
                    "card_ratings_count": None,
                    "card_image_url": None,
                },
            )
            entry["source_boards"].append(board.id)
            entry["ranks"][board.id] = int(ro["rank_no"])
            if ro.get("title"):
                entry["card_title"] = ro.get("title")
            if ro.get("card_price_minor") is not None:
                entry["card_price_minor"] = ro.get("card_price_minor")
                entry["card_price_display"] = ro.get("card_price_display")
            if ro.get("rating") is not None:
                entry["card_rating"] = ro.get("rating")
            if ro.get("ratings_count") is not None:
                entry["card_ratings_count"] = ro.get("ratings_count")
            if ro.get("image_url"):
                entry["card_image_url"] = ro.get("image_url")

    out: list[dict[str, Any]] = []
    for asin, e in entries.items():
        obs = observations.get(asin)
        product = products.get(asin, {})
        detail = labels_map.get(asin, {})
        title = (
            (obs.get("title") if obs else None)
            or e.get("card_title")
            or product.get("title")
            or "（标题待补全）"
        )
        if obs and obs.get("outcome") == "ok" and obs.get("price_minor") is not None:
            price_minor = obs.get("price_minor")
            price_display = format_money(price_minor, obs.get("currency") or "USD")
        else:
            price_minor = e.get("card_price_minor")
            price_display = e.get("card_price_display") or format_money(price_minor, "USD")
        rating = obs.get("rating") if obs else None
        if rating is None:
            rating = e.get("card_rating")
        ratings_count = obs.get("ratings_count") if obs else None
        if ratings_count is None:
            ratings_count = e.get("card_ratings_count")
        e.update(
            {
                "title": title,
                "price_minor": price_minor,
                "price_display": price_display,
                "promo_text": obs.get("promo_text") if obs else None,
                "rating": rating,
                "ratings_count": ratings_count,
                "in_stock": obs.get("in_stock") if obs else None,
                "seller_store_id": obs.get("seller_store_id") if obs else None,
                "seller_store_name": obs.get("seller_store_name") if obs else None,
                "brand_store_id": obs.get("brand_store_id") if obs else None,
                "brand_store_name": obs.get("brand_store_name") if obs else None,
                "profile_outcome": obs.get("outcome") if obs else None,
                "profile_status": (obs.get("outcome") if obs else "pending"),
                "profile_at": obs.get("observed_at") if obs else None,
                "profile_run_id": obs.get("run_id") if obs else None,
                "store_ready": bool(obs and (obs.get("seller_store_name") or obs.get("brand_store_name"))),
                "bsr": obs.get("bsr") if obs else [],
                "image_url": e.get("card_image_url") or (obs.get("image_url") if obs else None) or product.get("image_url"),
                "labels": _flat_labels(detail),
                "label_details": detail,
                "is_pool": asin in pool_asins,
                "best_rank": min(e["ranks"].values()) if e["ranks"] else 9999,
                "source_count": len(e["source_boards"]),
                "source_labels": [board_display(settings, b) for b in e["source_boards"]],
                "first_seen_at": product.get("first_seen_at"),
            }
        )
        out.append(e)
    out.sort(key=lambda r: (r["best_rank"], r["asin"]))
    return out


def pool_rows(
    repo: Repository, settings: Settings, taxonomy: Taxonomy | None
) -> list[dict[str, Any]]:
    """竞品池当前视图（只展示已发布观察；新成员标待刷新）。"""
    latest = latest_published_run(repo)
    active = repo.list_pool()
    products = _products_map(repo)
    observations, previous = _published_observations(repo)
    labels_map = _labels_map(repo, taxonomy)
    current_ranks = _rank_map_for_run(repo, int(latest["id"])) if latest is not None else {}

    out: list[dict[str, Any]] = []
    for p in active:
        asin = str(p["asin"])
        product = products.get(asin, {})
        obs = observations.get(asin)
        current_run_ok = bool(latest is not None and obs is not None and obs.get("run_id") == latest["id"])
        detail = labels_map.get(asin, {})
        base = {
            "asin": asin,
            "added_at": p.get("added_at"),
            "note": p.get("note"),
            "added_mode": p.get("added_mode"),
            "title": (obs.get("title") if obs else None) or product.get("title") or "（标题待补全）",
            "image_url": (obs.get("image_url") if obs else None) or product.get("image_url"),
            "labels": _flat_labels(detail),
            "label_details": detail,
            "is_pool": True,
        }
        if not current_run_ok:
            base.update(
                {
                    "is_pending_refresh": True,
                    "pending_reason": "待下次刷新（本轮尚未刷新）",
                    "profile_outcome": None,
                    "profile_at": None,
                    "price_minor": None,
                    "price_display": None,
                    "promo_text": None,
                    "rating": None,
                    "ratings_count": None,
                    "in_stock": None,
                    "seller_store_id": None,
                    "seller_store_name": None,
                    "brand_store_id": None,
                    "brand_store_name": None,
                    "bsr": [],
                    "current_ranks": [],
                    "price_change_minor": None,
                    "rating_change": None,
                    "ratings_count_change": None,
                    "first_seen_at": product.get("first_seen_at"),
                }
            )
            out.append(base)
            continue

        assert obs is not None
        prev = previous.get(asin)
        ranks = current_ranks.get(asin, [])
        price_current = obs.get("price_minor") if obs.get("outcome") == "ok" else None
        price_prev = prev.get("price_minor") if prev and prev.get("outcome") == "ok" else None
        rating_current = obs.get("rating")
        rating_prev = prev.get("rating") if prev else None
        rc_current = obs.get("ratings_count")
        rc_prev = prev.get("ratings_count") if prev else None
        base.update(
            {
                "is_pending_refresh": False,
                "pending_reason": None,
                "added_at": p.get("added_at"),
                "profile_outcome": obs.get("outcome"),
                "profile_at": obs.get("observed_at"),
                "price_minor": price_current,
                "price_display": format_money(price_current, obs.get("currency") or "USD")
                if price_current is not None
                else None,
                "promo_text": obs.get("promo_text"),
                "rating": rating_current,
                "ratings_count": rc_current,
                "in_stock": obs.get("in_stock"),
                "seller_store_id": obs.get("seller_store_id"),
                "seller_store_name": obs.get("seller_store_name"),
                "brand_store_id": obs.get("brand_store_id"),
                "brand_store_name": obs.get("brand_store_name"),
                "bsr": obs.get("bsr") or [],
                "current_ranks": ranks,
                "price_change_minor": (
                    price_current - price_prev
                    if price_current is not None and price_prev is not None
                    else None
                ),
                "rating_change": (
                    rating_current - rating_prev
                    if rating_current is not None and rating_prev is not None
                    else None
                ),
                "ratings_count_change": (
                    rc_current - rc_prev
                    if rc_current is not None and rc_prev is not None
                    else None
                ),
                "first_seen_at": product.get("first_seen_at"),
            }
        )
        out.append(base)
    return out


def product_history(repo: Repository, asin: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 (已发布商品页观察, 已发布榜单名次历史)。"""
    obs_rows = repo.get_product_observations(asin, limit=180)
    observations = []
    for raw in obs_rows:
        d = dict(raw)
        d["bsr"] = _json(d.get("bsr_json"), [])
        d["warnings"] = _json(d.get("warnings_json"), [])
        observations.append(d)

    rows = repo.conn.execute(
        """
        SELECT s.report_date, s.board_id, s.run_id, s.id AS snapshot_id, s.captured_at, ro.rank_no
        FROM rank_observations ro
        JOIN snapshots s ON s.id = ro.snapshot_id
        JOIN refresh_runs r ON r.id = s.run_id
        WHERE ro.asin = ? AND r.status = 'published'
        ORDER BY s.report_date, s.board_id, s.id
        """,
        (asin,),
    ).fetchall()
    latest_per_key: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in rows:
        d = dict(raw)
        latest_per_key[(str(d["report_date"]), str(d["board_id"]))] = d
    ranks = sorted(latest_per_key.values(), key=lambda x: (x["report_date"], x["board_id"]))
    return observations, ranks


def ranked_row_summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = dict.fromkeys(STATUS_LABELS, 0)
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts


__all__ = [name for name in globals() if not name.startswith("_")]
