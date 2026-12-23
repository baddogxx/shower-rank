"""Streamlit AppTest smoke runner (manual dev utility).

Usage:
    .venv\\Scripts\\python.exe scripts\\app_smoke.py

It creates a temporary data directory, runs every page with an empty database,
then seeds a synthetic published history and runs every page again.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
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
from rankwatch import worker as worker_mod  # noqa: E402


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


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _update_state(**overrides: Any) -> dict[str, Any]:
    """One update state snapshot following the .update/state.json contract."""
    state: dict[str, Any] = {
        "schema": 1,
        "state": "available",
        "last_checked_at": "2026-12-23T02:00:31Z",
        "last_check_ok": True,
        "last_error": None,
        "current_version": "0.3.0",
        "latest_version": "9.9.9",
        "latest_notes": "本次更新：\n- 新增软件更新\n- 修复若干问题",
        "update_available": True,
        "app_size": 152523,
        "runtime_size": 113903402,
        "needs_runtime": True,
        "requires_full_package": False,
        "download": {"status": "idle", "percent": 0, "message": "", "error": None},
        "last_apply": {"ok": None, "rolled_back": False, "version": None, "error": None, "at": None},
    }
    state.update(overrides)
    return state


def _update_pending(version: str) -> dict[str, Any]:
    return {
        "schema": 1,
        "version": version,
        "needs_runtime": True,
        "staged_at": "2026-12-23T02:01:00Z",
    }


def _page_text(at: AppTest) -> str:
    parts: list[str] = []
    for kind in ("markdown", "caption", "info", "success", "warning", "error"):
        for element in getattr(at, kind):
            parts.append(str(getattr(element, "value", "") or ""))
            parts.append(str(getattr(getattr(element, "proto", None), "title", "") or ""))
    return "\n".join(parts)


def _page_button(at: AppTest, key: str):
    for button in at.button:
        if getattr(button, "key", "") == key:
            return button
    return None


def run_update_scenarios(root: Path) -> list[str]:
    """Exercise the v0.3.0 软件更新 UI with pre-seeded JSON only (no network, no real updater).

    Writes only under ``root / "update-home"``; never touches the repository's own
    ``.update/`` directory or the real worker/database. Returns the list of problems.
    """
    home = root / "update-home"
    shutil.copytree(ROOT / "config", home / "config", dirs_exist_ok=True)
    data_dir = home / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    update_dir = home / ".update"
    state_file = update_dir / "state.json"
    pending_file = update_dir / "pending.json"
    request_file = update_dir / "restart.request"
    latest_version = "9.9.9"
    pending_version = "9.9.8"

    env_keys = ("RANKWATCH_HOME", "RANKWATCH_DATA_DIR", "RANKWATCH_LAUNCHED_BY", "RANKWATCH_UPDATE_URL")
    saved_env = {key: os.environ.get(key) for key in env_keys}
    saved_worker_alive = worker_mod.is_worker_alive
    problems: list[str] = []

    def check(cond: bool, message: str) -> bool:
        if not cond:
            problems.append(message)
            print(f"[update] FAIL: {message}")
            return False
        print(f"[update] ok: {message}")
        return True

    def open_page(tag: str) -> AppTest:
        at = AppTest.from_file(str(SRC / "rankwatch" / "app.py"), default_timeout=60)
        at.run()
        at.sidebar.radio[0].set_value("数据与设置").run()
        for exc in at.exception:
            print(f"[update:{tag}] EXCEPTION: {getattr(exc, 'value', exc)}")
        print(
            f"[update:{tag}] exceptions={len(at.exception)} "
            f"buttons={[getattr(b, 'key', '') for b in at.button]}"
        )
        check(not at.exception, f"{tag}: no page exception")
        return at

    def reset_update_files() -> None:
        for path in (state_file, pending_file, request_file):
            if path.exists():
                path.unlink()

    def configure(manifest_url: str) -> None:
        _write_json(
            home / "config" / "update.json",
            {"schema": 1, "manifest_url": manifest_url, "channel": "stable", "auto_check": True},
        )

    try:
        os.environ["RANKWATCH_HOME"] = str(home)
        os.environ["RANKWATCH_DATA_DIR"] = str(data_dir)
        os.environ.pop("RANKWATCH_LAUNCHED_BY", None)
        os.environ.pop("RANKWATCH_UPDATE_URL", None)
        worker_mod.is_worker_alive = lambda repo: False

        # 1) 更新源未配置：只给出友好提示，检查按钮禁用。
        configure("")
        reset_update_files()
        at = open_page("unconfigured")
        text = _page_text(at)
        check("尚未配置更新源" in text, "unconfigured: friendly notice shown")
        check_btn = _page_button(at, "update_check_btn")
        check(check_btn is not None and bool(check_btn.disabled), "unconfigured: check button disabled")
        check(_page_button(at, "update_download_btn") is None, "unconfigured: no download button")

        # 2) 已配置但尚未检查：显示初始提示。
        configure("https://updates.example.test/manifest.json")
        reset_update_files()
        at = open_page("unknown")
        check("尚未检查更新" in _page_text(at), "unknown: initial hint shown")
        check_btn = _page_button(at, "update_check_btn")
        check(check_btn is not None and not check_btn.disabled, "unknown: check button enabled")

        # 3) 有可用更新：版本、说明、体积与下载按钮。
        _write_json(state_file, _update_state(latest_version=latest_version))
        at = open_page("available")
        text = _page_text(at)
        check(f"发现新版本 v{latest_version}" in text, "available: latest version heading")
        check("新增软件更新" in text, "available: release notes shown")
        check("应用更新包约" in text, "available: package size shown")
        check_btn = _page_button(at, "update_check_btn")
        download_btn = _page_button(at, "update_download_btn")
        check(check_btn is not None and not check_btn.disabled, "available: check button enabled")
        check(
            download_btn is not None and not download_btn.disabled,
            "available: download button enabled",
        )

        # 4) 下载中：进度条由 fragment 渲染，检查与重复下载均被禁用/隐藏。
        _write_json(
            state_file,
            _update_state(
                latest_version=latest_version,
                download={"status": "downloading", "percent": 42, "message": "正在下载更新包…", "error": None},
            ),
        )
        at = open_page("downloading")
        progress = list(at.get("progress"))
        check(len(progress) == 1, "downloading: one progress bar rendered")
        check(bool(progress) and int(progress[0].value) == 42, "downloading: percent 42 rendered")
        text = _page_text(at)
        check("正在下载更新" in text, "downloading: progress caption shown")
        check_btn = _page_button(at, "update_check_btn")
        check(check_btn is not None and bool(check_btn.disabled), "downloading: check button disabled")
        check(_page_button(at, "update_download_btn") is None, "downloading: no download button")
        check(_page_button(at, "update_restart_btn") is None, "downloading: no restart button")

        # 5) 已暂存且由启动器启动：按钮显示 pending.version（旧于 latest 也先装 pending），点击只写重启请求。
        _write_json(
            state_file,
            _update_state(
                latest_version=latest_version,
                download={"status": "done", "percent": 100, "message": "更新已下载完成，等待重启安装", "error": None},
            ),
        )
        _write_json(pending_file, _update_pending(pending_version))
        os.environ["RANKWATCH_LAUNCHED_BY"] = "launcher"
        at = open_page("staged")
        text = _page_text(at)
        check(f"更新已就绪：v{pending_version}" in text, "staged: pending version heading")
        check("有更新的版本可用" in text, "staged: newer-latest hint shown")
        restart_btn = _page_button(at, "update_restart_btn")
        check(
            restart_btn is not None and not restart_btn.disabled,
            "staged: restart button enabled (launcher + worker idle)",
        )
        check(
            restart_btn is not None and restart_btn.label == f"重启并更新 v{pending_version}",
            "staged: restart button uses pending version",
        )
        check(_page_button(at, "update_download_btn") is None, "staged: no download button")
        state_bytes = state_file.read_bytes()
        pending_bytes = pending_file.read_bytes()
        check(not request_file.exists(), "staged: no restart.request before click")
        if restart_btn is not None and not restart_btn.disabled:
            restart_btn.click().run()
            for exc in at.exception:
                print(f"[update:staged] EXCEPTION after restart click: {getattr(exc, 'value', exc)}")
            check(not at.exception, "staged: restart click does not raise")
            check(request_file.exists(), "staged: restart.request written after click")
            if request_file.exists():
                payload = json.loads(request_file.read_text(encoding="utf-8"))
                check(set(payload) == {"requested_at", "version"}, "staged: request has only requested_at+version")
                check(payload.get("version") == pending_version, "staged: request version is pending version")
                check(
                    str(payload.get("requested_at", "")).endswith("Z")
                    and len(str(payload.get("requested_at", ""))) == 20,
                    "staged: requested_at is UTC ISO",
                )
            check(state_file.read_bytes() == state_bytes, "staged: state.json untouched by restart")
            check(pending_file.read_bytes() == pending_bytes, "staged: pending.json untouched by restart")
        reset_update_files()
        _write_json(
            state_file,
            _update_state(
                latest_version=latest_version,
                download={"status": "done", "percent": 100, "message": "更新已下载完成，等待重启安装", "error": None},
            ),
        )
        _write_json(pending_file, _update_pending(pending_version))

        # 6) 非启动器启动：重启按钮禁用并解释原因。
        os.environ.pop("RANKWATCH_LAUNCHED_BY", None)
        at = open_page("staged-not-launcher")
        text = _page_text(at)
        restart_btn = _page_button(at, "update_restart_btn")
        check(restart_btn is not None and bool(restart_btn.disabled), "not-launcher: restart button disabled")
        check("无法在应用内重启" in text, "not-launcher: reason shown")
        check(not request_file.exists(), "not-launcher: no restart.request written")

        # 7) 刷新任务仍在运行：重启按钮禁用并提示等待。
        os.environ["RANKWATCH_LAUNCHED_BY"] = "launcher"
        worker_mod.is_worker_alive = lambda repo: True
        at = open_page("staged-worker-alive")
        text = _page_text(at)
        restart_btn = _page_button(at, "update_restart_btn")
        check(restart_btn is not None and bool(restart_btn.disabled), "worker-alive: restart button disabled")
        check("暂时无法重启更新" in text, "worker-alive: waiting hint shown")
        check(not request_file.exists(), "worker-alive: no restart.request written")
    finally:
        worker_mod.is_worker_alive = saved_worker_alive
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print(f"[update] scenarios finished: problems={len(problems)}")
    return problems


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="rankwatch-smoke-"))
    run_pages("empty", root)
    seed_history(root)
    run_pages("seeded", root)
    problems = run_update_scenarios(root)
    print("SMOKE_DONE", root)
    if problems:
        print(f"SMOKE_FAILED: {len(problems)} problem(s)")
        return 1
    print("SMOKE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
