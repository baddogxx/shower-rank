"""End-to-end refresh state-machine checks using the downloaded real fixtures.

Covers:
* 4 boards × 2 pages -> 400 rank rows published;
* the pooled product is fetched from a real product-page fixture;
* candidate profile pages are blocked in the test -> non-blocking (skipped);
* a blocked board leaves the previous published run untouched;
* resuming the failed run finishes the unfinished board targets and publishes.

No network access and no real time.sleep (the interval/backoff sleep is stubbed).
"""
from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from rankwatch import config, db, queries as q, repository, taxonomy as tx  # noqa: E402
from rankwatch.refresh import RefreshService  # noqa: E402
from rankwatch.sources import BlockedError, FetchResult  # noqa: E402
from rankwatch.timeutil import utc_now_iso  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PRODUCT_ASIN = "B0GZ497B7Q"
BOARD_MAP = {
    ("us.13749881.bestsellers", 1): "bs-curtains.html",
    ("us.13749881.bestsellers", 2): "bs-curtains-pg2.html",
    ("us.13749881.new_releases", 1): "nr-curtains.html",
    ("us.13749881.new_releases", 2): "nr-curtains-pg2.html",
    ("us.13159327011.bestsellers", 1): "bs-sets.html",
    ("us.13159327011.bestsellers", 2): "bs-sets-pg2.html",
    ("us.13159327011.new_releases", 1): "nr-sets.html",
    ("us.13159327011.new_releases", 2): "nr-sets-pg2.html",
}


class FixtureFetcher:
    """Deterministic Fetcher: real downloaded HTML for boards + one product."""

    def __init__(self) -> None:
        self.block_boards = False

    def fetch(self, url: str, *, purpose: str = "general") -> FetchResult:
        if purpose.startswith("board:"):
            if self.block_boards:
                raise BlockedError("模拟榜单拦截", url=url)
            board_id = purpose.split(":", 1)[1]
            page_no = int(dict(parse_qsl(urlsplit(url).query)).get("pg", "1"))
            filename = BOARD_MAP[(board_id, page_no)]
            return FetchResult(
                url=url,
                status_code=200,
                content=(FIXTURES / filename).read_bytes(),
                content_type="text/html",
                fetched_at=utc_now_iso(),
                source="fixture",
            )
        if purpose.startswith("product:"):
            asin = purpose.split(":", 1)[1]
            if asin == PRODUCT_ASIN:
                return FetchResult(
                    url=url,
                    status_code=200,
                    content=(FIXTURES / "dp-B0GZ497B7Q.html").read_bytes(),
                    content_type="text/html",
                    fetched_at=utc_now_iso(),
                    source="fixture",
                )
            # Every other candidate profile page is "blocked" -> soft failure.
            raise BlockedError("模拟商品页拦截", url=url)
        raise AssertionError(f"unexpected purpose: {purpose}")


def _counts(summary: dict) -> dict:
    return summary.get("counts", {})


def test_fixture_refresh_publish_block_and_resume(tmp_path: Path) -> None:
    paths = config.resolve_paths(data_dir=tmp_path)
    paths.ensure_dirs()
    settings = config.load_settings()
    taxonomy = tx.load_taxonomy(paths.taxonomy_file)
    db.init_db(paths.db_path)
    conn = db.connect(paths.db_path)
    repo = repository.Repository(conn)
    fetcher = FixtureFetcher()
    svc = RefreshService(repo, settings, fetcher=fetcher, taxonomy=taxonomy, sleep_fn=lambda s: None)
    try:
        # Add one real product to the pool before the first run so its product
        # fixture is the pool target; candidates are the remaining board ASINs.
        repo.add_to_pool(PRODUCT_ASIN, added_mode="manual", title="fixture product")
        conn.commit()

        # ---- Run 1: all boards + pool succeed; candidates blocked (non-blocking).
        s1 = svc.run_refresh(force_new=True)
        run1 = int(s1["run"]["id"])
        by_kind1 = _counts(s1).get("by_kind", {})
        assert s1["run"]["status"] == "published"
        assert by_kind1.get("board:ok") == 4
        assert by_kind1.get("pool_asin:ok") == 1
        assert by_kind1.get("candidate_profile:failed", 0) >= 1
        assert by_kind1.get("candidate_profile:skipped", 0) >= 1
        snap = q.latest_published_run(repo)
        assert snap is not None and int(snap["id"]) == run1
        assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE run_id = ?", (run1,)).fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM rank_observations ro JOIN snapshots s ON s.id = ro.snapshot_id WHERE s.run_id = ?", (run1,)).fetchone()[0] == 400
        assert conn.execute("SELECT COUNT(*) FROM product_observations WHERE run_id = ? AND asin = ? AND outcome = 'ok'", (run1, PRODUCT_ASIN)).fetchone()[0] == 1
        # One published capture date is too little history -> all rows are
        # honestly marked limited_history, never "new".
        week = q.week_start_for(q.today_in_report_tz(settings))
        weekly = q.weekly_results(repo, settings, week)
        assert set(weekly) == {b.id for b in settings.boards}
        assert all(not r.history_ok for r in weekly.values())
        rows = q.week_items(repo, settings, taxonomy, week, results=weekly)
        assert len(rows) == 400
        assert {r["status"] for r in rows} == {"limited_history"}

        # ---- Run 2: a new manual run on the same date still publishes.
        s2 = svc.run_refresh(force_new=True)
        run2 = int(s2["run"]["id"])
        assert s2["run"]["status"] == "published"
        assert q.latest_published_run(repo)["id"] == run2

        # ---- Run 3: board blocked -> hard failure, no publish, no snapshot rows.
        fetcher.block_boards = True
        s3 = svc.run_refresh(force_new=True)
        run3 = int(s3["run"]["id"])
        assert s3["run"]["status"] == "failed"
        assert "模拟榜单拦截" in (s3.get("stop_reason") or s3["run"].get("error_summary") or "")
        assert q.latest_published_run(repo)["id"] == run2
        assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE run_id = ?", (run3,)).fetchone()[0] == 0
        # The failed run's snapshots (none) are not visible; weekly still sees
        # only the complete run 2 and one capture date.
        week_dates = repo.published_report_dates()
        assert len(week_dates) == 1

        # ---- Run 4: unblock and resume the SAME failed run (force_new=False).
        fetcher.block_boards = False
        s4 = svc.run_refresh(force_new=False)
        assert int(s4["run"]["id"]) == run3
        assert s4["run"]["status"] == "published"
        assert q.latest_published_run(repo)["id"] == run3
        assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE run_id = ?", (run3,)).fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM rank_observations ro JOIN snapshots s ON s.id = ro.snapshot_id WHERE s.run_id = ?", (run3,)).fetchone()[0] == 400
        # Resuming did not create a fourth run and did not duplicate snapshots.
        assert conn.execute("SELECT COUNT(*) FROM refresh_runs").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 12
        assert [r["id"] for r in repo.list_runs(limit=10)] == [run3, run2, run1]
    finally:
        conn.close()
