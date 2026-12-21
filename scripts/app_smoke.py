"""Streamlit AppTest smoke runner (manual dev utility).

Usage:
    .venv\\Scripts\\python.exe scripts\\app_smoke.py

It creates a temporary data directory, runs every page with an empty database,
then seeds a synthetic published history and runs every page again.
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from streamlit.testing.v1 import AppTest  # noqa: E402

from rankwatch import queries as q  # noqa: E402
from rankwatch.config import load_settings, resolve_paths  # noqa: E402
from rankwatch.db import connect, init_db  # noqa: E402
from rankwatch.repository import Repository  # noqa: E402
from rankwatch.taxonomy import load_taxonomy  # noqa: E402


PAGES = ["首页 · 刷新", "周度新品", "榜单明细", "候选项", "竞品池", "类型分析", "数据与设置"]


def run_pages(tag: str, data_dir: Path) -> None:
    os.environ["RANKWATCH_DATA_DIR"] = str(data_dir)
    at = AppTest.from_file(str(SRC / "rankwatch" / "app.py"), default_timeout=60)
    at.run()
    print(f"[{tag}] default page: exceptions={len(at.exception)}")
    for exc in at.exception:
        print(exc.value)
    for page in PAGES:
        at.sidebar.radio[0].set_value(page).run()
        print(f"[{tag}] {page}: exceptions={len(at.exception)} buttons={len(at.button)} dataframes={len(at.dataframe)}")
        for exc in at.exception:
            print(exc.value)


def seed_history(data_dir: Path) -> None:
    paths = resolve_paths(data_dir=data_dir)
    paths.ensure_dirs()
    settings = load_settings()
    taxonomy = load_taxonomy(paths.taxonomy_file)
    init_db(paths.db_path)
    conn = connect(paths.db_path)
    repo = Repository(conn)
    today = datetime.now(ZoneInfo(settings.report_tz)).date()
    week_start = today - timedelta(days=today.weekday())
    # Build enough history for the default (previous complete) week to be fully valid too.
    # Previous week's lookback starts 35 days before this week's Monday.
    dates: list[date] = []
    cursor = week_start - timedelta(days=35)
    end = today
    while cursor <= end:
        if cursor >= week_start - timedelta(days=28) or cursor <= week_start - timedelta(days=1):
            if cursor <= end:
                dates.append(cursor)
        cursor += timedelta(days=1)
    # dates includes the full lookback window to today.
    boards = list(settings.boards)

    # ASINs: continuing all days, new in previous/current week, re-entry this week, pool-only tracked.
    cont = "B0SMK00001"
    new = "B0SMK00002"
    reentry = "B0SMK00003"
    offpool = "B0SMK00004"
    pending_pool = "B0SMK00005"
    prev_new = "B0SMK00006"
    titles = {
        cont: "Waffle Weave Shower Curtain with Snap in Liner, White, 72x72",
        new: "Boho Floral Fabric Shower Curtain, 72x84, Waterproof",
        reentry: "Chenille Shower Curtain Set with Mesh Top Window and Hooks, 72x78",
        offpool: "Shower Curtain Ringless with Liner, Striped, 72x72",
        pending_pool: "Kids Cartoon Shower Curtain, Blue, 48x72",
        prev_new: "Minimalist Geometric Fabric Shower Curtain, 72x72",
    }
    pool_asins = [cont, offpool]
    for asin in pool_asins:
        repo.add_to_pool(asin, note="smoke", added_mode="manual", title=titles[asin])
    conn.commit()

    for d in dates:
        report_date = d.isoformat()
        run_id = repo.create_run(report_date, started_at=f"{report_date}T00:10:00+00:00")
        # targets (not required by pages but useful for home/backup)
        targets = [
            {"kind": "board", "board_id": b.id, "required": True, "target_key": f"board:{b.id}"}
            for b in boards
        ] + [
            {"kind": "pool_asin", "asin": a, "required": True, "target_key": f"pool:{a}"}
            for a in pool_asins
        ]
        repo.add_targets(run_id, targets)
        for t in repo.get_targets(run_id):
            repo.mark_target(run_id, t["target_key"], "ok", attempts=1)

        # choose ASINs per board
        current_week = d >= week_start
        prev_week = week_start - timedelta(days=7) <= d < week_start
        for bi, b in enumerate(boards):
            items: list[dict] = []
            # continuing is always present
            items.append({"asin": cont, "title": titles[cont], "card_price_minor": 2599 + bi * 100, "card_price_display": f"${25.99 + bi:.2f}", "rating": 4.5, "ratings_count": 1200 + d.day, "image_url": f"https://example.com/{cont}.jpg"})
            if current_week and d >= week_start + timedelta(days=1):
                items.append({"asin": new, "title": titles[new], "card_price_minor": 3199, "card_price_display": "$31.99", "rating": 4.6, "ratings_count": 50 + d.day})
            if current_week and d >= week_start + timedelta(days=2):
                items.append({"asin": reentry, "title": titles[reentry], "card_price_minor": 2899, "card_price_display": "$28.99", "rating": 4.4, "ratings_count": 800})
            # reentry appears earlier in lookback
            if d == week_start - timedelta(days=15) or d == week_start - timedelta(days=10):
                items.append({"asin": reentry, "title": titles[reentry], "card_price_minor": 2899, "card_price_display": "$28.99", "rating": 4.4, "ratings_count": 790})
            if not current_week:
                items.append({"asin": offpool, "title": titles[offpool], "card_price_minor": 1899, "card_price_display": "$18.99", "rating": 4.1, "ratings_count": 300})
            if prev_week:
                items.append({"asin": prev_new, "title": titles[prev_new], "card_price_minor": 2999, "card_price_display": "$29.99", "rating": 4.3, "ratings_count": 120})
            # assign unique ranks
            for i, it in enumerate(items, start=1):
                it["rank_no"] = i + bi * 10
            repo.save_snapshot(
                run_id, b.id, captured_at=f"{report_date}T00:20:00+00:00", report_date=report_date,
                pages_ok=2, items=items, parser_version="smoke",
            )
        # product observations: one per ASIN per run
        for asin in [cont, new, reentry, offpool, prev_new]:
            repo.save_product_observation(
                run_id, asin, observed_at=f"{report_date}T00:30:00+00:00", report_date=report_date,
                outcome="ok", title=titles[asin],
                price_minor=2599 + (asin[-1] == "4") * 400 + 100,
                currency="USD", rating=4.4, ratings_count=1000, in_stock=True,
                seller_store_name="Smoke Supply", seller_store_id="SELLER123",
                brand_store_name="Smoke Brand Store", brand_store_id="BRAND123",
                bsr=[{"category": "Home & Kitchen", "rank": 1234}, {"category": "Shower Curtain Sets", "rank": 31 if asin == cont else 71}],
                promo_text="5% off coupon",
            )
            hits = []
            for dim, items_hits in taxonomy.classify(titles[asin]).items():
                for hit in items_hits:
                    hits.append({"dimension": dim, "label": hit.label, "is_primary": hit.is_primary, "confidence": hit.confidence, "method": "rule", "evidence": hit.evidence})
            repo.save_auto_labels(asin, taxonomy.version, hits, updated_at=f"{report_date}T00:30:00+00:00")
        # coverage
        cov = {
            "board_ok": 4, "pool_ok": len(pool_asins), "candidate_ok": 5,
            "published_days": 0, "required_history_days": settings.weekly.history_min_days,
            "warnings": [],
        }
        repo.publish_run(run_id, coverage_status="building", coverage=cov)
        repo.conn.execute("UPDATE refresh_runs SET finished_at = ?, published_at = ? WHERE id = ?", (f"{report_date}T00:40:00+00:00", f"{report_date}T00:40:00+00:00", run_id))
        conn.commit()

    # add a pending pool member after final publish
    repo.add_to_pool(pending_pool, note="new after last publish", added_mode="manual", title=titles[pending_pool])
    conn.commit()
    # update coverage on published run for home page display
    latest = q.latest_published_run(repo)
    pub_days = len(repo.published_report_dates())
    cov = {
        "board_ok": 4, "pool_ok": len(pool_asins), "candidate_ok": 5,
        "published_days": pub_days, "required_history_days": settings.weekly.history_min_days,
        "warnings": ["smoke warning"],
    }
    repo.set_run_status(int(latest["id"]), "published", coverage_status="sufficient", coverage=cov)
    conn.commit()
    conn.close()
    print(f"seeded {len(dates)} days through {today}, latest run {latest['id']}, published days {pub_days}")


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="rankwatch-smoke-"))
    run_pages("empty", root)
    seed_history(root)
    run_pages("seeded", root)
    print("SMOKE_DONE", root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
