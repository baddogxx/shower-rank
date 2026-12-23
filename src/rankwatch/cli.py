"""命令行入口：刷新、初始化、查询状态、竞品池维护、备份、数据维护（重分类）。

后台刷新 Worker 由 UI 启动为 `python -m rankwatch.cli refresh --run-id N`，
也可以用同一命令在前台手动执行刷新。所有命令都不依赖 Streamlit。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import AppPaths, Settings, load_settings, resolve_paths
from .db import backup_database, connect, db_size_bytes, init_db
from .refresh import RefreshService
from .repository import Repository
from .timeutil import utc_now_iso
from .worker import (
    claim_worker,
    get_worker_pid,
    launcher_pid_from_env,
    pid_alive,
    release_worker,
)


ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")


def _print_progress(summary: dict[str, Any]) -> None:
    run = summary.get("run") or {}
    counts = summary.get("counts") or {}
    print(
        f"[run {run.get('id')}] {run.get('status')} · "
        f"ok {counts.get('ok', 0)}/{counts.get('total', 0)} · "
        f"failed {counts.get('failed', 0)} · pending {counts.get('pending', 0)} · "
        f"skipped {counts.get('skipped', 0)}",
        flush=True,
    )


def _open_repo(paths: AppPaths) -> tuple[Repository, sqlite3.Connection]:
    paths.ensure_dirs()
    init_db(paths.db_path)
    conn = connect(paths.db_path)
    return Repository(conn), conn


def cmd_init_db(args: argparse.Namespace, paths: AppPaths, settings: Settings) -> int:
    paths.ensure_dirs()
    init_db(paths.db_path)
    print(f"数据库已初始化: {paths.db_path}")
    return 0


def cmd_refresh(args: argparse.Namespace, paths: AppPaths, settings: Settings) -> int:
    repo, conn = _open_repo(paths)
    # Windows venv: UI 启动的 worker 需要识别并接管“启动器 PID”登记，再写回真实 PID。
    launcher_pid = launcher_pid_from_env()
    try:
        claim_worker(repo, launcher_pid=launcher_pid)
        with RefreshService(repo, settings) as svc:
            if args.run_id is not None:
                run = repo.get_run(int(args.run_id))
                if run is None:
                    print(f"找不到刷新轮次: {args.run_id}", file=sys.stderr)
                    return 2
                if run["status"] == "published":
                    summary = svc.get_summary(int(args.run_id))
                else:
                    print(f"开始/继续刷新 run={args.run_id} ...", flush=True)
                    summary = svc.execute_run(int(args.run_id), progress_cb=_print_progress)
            else:
                print("开始新的刷新（若存在未完成轮次则继续该轮）...", flush=True)
                summary = svc.run_refresh(
                    force_new=bool(args.new), progress_cb=_print_progress
                )
        run = summary.get("run") or {}
        status = run.get("status")
        counts = summary.get("counts") or {}
        print(
            f"结束: run={run.get('id')} status={status} "
            f"ok={counts.get('ok', 0)}/{counts.get('total', 0)} failed={counts.get('failed', 0)}"
        )
        if run.get("error_summary"):
            print(f"错误摘要: {run.get('error_summary')}")
        if summary.get("failures"):
            print("未完成目标:")
            for item in summary["failures"]:
                print(
                    f"  - {item.get('target_key')} [{item.get('status')}] "
                    f"{item.get('last_error') or ''}"
                )
        if status == "published" and not args.no_backup:
            try:
                backup_path = backup_database(paths, keep=settings.retention.backup_keep)
                if backup_path:
                    print(f"备份: {backup_path}")
            except Exception as exc:
                print(f"WARN: 发布后备份失败（不影响本轮结果）: {type(exc).__name__}: {exc}")
        return 0 if status == "published" else 1
    finally:
        release_worker(repo, launcher_pid=launcher_pid)
        conn.close()


def cmd_status(args: argparse.Namespace, paths: AppPaths, settings: Settings) -> int:
    repo, conn = _open_repo(paths)
    try:
        runs = repo.list_runs(limit=args.limit)
        print(f"数据库: {paths.db_path} ({db_size_bytes(paths.db_path) / 1024:.1f} KB)")
        print(f"最近 {len(runs)} 轮：")
        for run in runs:
            cov = run.get("coverage_status") or "-"
            print(
                f"  #{run['id']} {run['status']:<11} date={run['report_date']} "
                f"coverage={cov:<10} created={run.get('started_at') or run.get('created_at')}"
            )
            if run.get("error_summary"):
                print(f"      error: {run['error_summary']}")
        latest = next((r for r in runs if r["status"] == "published"), None)
        if latest:
            counts = repo.target_counts(int(latest["id"]))
            print(
                f"最新已发布: #{latest['id']} · {latest['report_date']} · "
                f"目标 {counts.get('ok')}/{counts.get('total')} ok"
            )
        else:
            print("尚无已发布轮次。")
        print(f"竞品池 active: {len(repo.list_pool_asins())} 个")
        pid = get_worker_pid(repo)
        if pid:
            print(f"worker PID: {pid} ({'运行中' if pid_alive(pid) else '已不在运行'})")
        return 0
    finally:
        conn.close()


def cmd_backup(args: argparse.Namespace, paths: AppPaths, settings: Settings) -> int:
    paths.ensure_dirs()
    result = backup_database(paths, keep=args.keep if args.keep is not None else settings.retention.backup_keep)
    if result is None:
        print("数据库尚未创建，未备份。")
        return 1
    print(f"已备份: {result}")
    return 0


def cmd_pool(args: argparse.Namespace, paths: AppPaths, settings: Settings) -> int:
    repo, conn = _open_repo(paths)
    try:
        action = args.pool_action
        if action == "list":
            rows = repo.list_pool()
            if not rows:
                print("竞品池为空。")
                return 0
            print(f"竞品池 active {len(rows)} 个：")
            for row in rows:
                print(
                    f"  {row['asin']}  {row.get('profile_status') or 'pending':<10} "
                    f"{row.get('title') or '（标题待补全）'}"
                )
            return 0
        if action == "add":
            rc = 0
            for raw in args.asins:
                asin = raw.strip().upper()
                if not ASIN_RE.match(asin):
                    print(f"跳过非法 ASIN: {raw}", file=sys.stderr)
                    rc = 2
                    continue
                added = repo.add_to_pool(asin, note=args.note, added_mode="manual")
                print(("已加入竞品池: " if added else "已在竞品池中，已更新备注: ") + asin)
            print("提示：新加入的成员会在下一次成功的刷新中补全画像；请点击刷新。")
            return rc
        if action == "remove":
            rc = 0
            for raw in args.asins:
                asin = raw.strip().upper()
                if repo.remove_from_pool(asin):
                    print(f"已移出竞品池: {asin}")
                else:
                    print(f"未在 active 竞品池中找到: {asin}", file=sys.stderr)
                    rc = 2
            print("提示：移出不会删除历史数据；下一轮刷新起不再抓取该 ASIN。")
            return rc
        return 2
    finally:
        conn.close()


def cmd_export_week(args: argparse.Namespace, paths: AppPaths, settings: Settings) -> int:
    """把某周的新品/回榜导出为 CSV（UTF-8 BOM，Excel 可直接打开）。"""
    import csv
    from datetime import date

    from .queries import week_choices, week_items, weekly_results
    from .taxonomy import load_taxonomy

    repo, conn = _open_repo(paths)
    try:
        try:
            taxonomy = load_taxonomy(paths.taxonomy_file)
        except Exception:
            taxonomy = None
        if args.week:
            week = date.fromisoformat(args.week)
        else:
            weeks = week_choices(repo)
            week = weeks[0]
        results = weekly_results(repo, settings, week)
        rows = week_items(repo, settings, taxonomy, week, results=results)
        wanted = set(args.status.split(",")) if args.status else {"new", "reentry"}
        rows = [r for r in rows if r["status"] in wanted]
        out = Path(args.out) if args.out else paths.exports_dir / f"weekly-{week.isoformat()}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        fields = [
            "board_display", "asin", "title", "status_label", "rank_best", "rank_latest",
            "rank_delta_best", "on_days", "appearances", "price_display", "rating",
            "ratings_count", "is_pool", "boards_all_count",
        ]
        with open(out, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                item = dict(r)
                item["status_label"] = r.get("status_label")
                writer.writerow(item)
        print(f"已导出 {len(rows)} 行: {out}")
        return 0
    finally:
        conn.close()


def _print_reclassify_summary(stats: dict[str, Any]) -> None:
    version = stats.get("taxonomy_version")
    if stats.get("noop"):
        print(
            f"分类版本 {version} 已应用，无需重分类"
            f"（有标题商品 {stats.get('total', 0)} 个，无标题 {stats.get('skipped_no_title', 0)} 个）。"
        )
        return
    reason = {
        "first_run": "首次运行",
        "version_changed": "分类版本变化",
        "forced": "手动全量重分类",
    }.get(str(stats.get("reason")), "全量重分类")
    print(f"重分类完成（{reason} · taxonomy {version}）：")
    print(
        f"  有标题 {stats.get('total', 0)} 个 · 已处理 {stats.get('processed', 0)} · "
        f"跳过 {stats.get('skipped', 0)} · 无标题 {stats.get('skipped_no_title', 0)} · "
        f"写入标签 {stats.get('labels_written', 0)} 行 · "
        f"保留锁定维度 {stats.get('locked_dimensions', 0)} · 失败 {stats.get('failed', 0)}"
    )
    if stats.get("recorded"):
        print(f"  已记录 taxonomy_applied_version = {version}")
    elif int(stats.get("failed", 0)) > 0:
        print("  未记录 taxonomy_applied_version（存在失败商品，下次启动会重试全量重分类）。")


def cmd_reclassify(args: argparse.Namespace, paths: AppPaths, settings: Settings) -> int:
    """按当前 taxonomy 重分类商品标签。

    * 默认：无视版本记录，立即全量重分类（成功后同样记录 taxonomy_applied_version）；
    * ``--if-version-changed``：启动时幂等入口——版本未变且已应用则不做任何事；
    * ``--json``：只向 stdout 打印一个 JSON 对象（统计），便于启动器/脚本解析。
    """
    from .maintenance import (
        TAXONOMY_APPLIED_KEY,
        ensure_taxonomy_applied,
        reclassify_all,
        taxonomy_applied_version,
    )
    from .taxonomy import load_taxonomy

    repo, conn = _open_repo(paths)
    try:
        taxonomy = load_taxonomy(paths.taxonomy_file)
        if args.if_version_changed:
            stats = ensure_taxonomy_applied(repo, taxonomy)
        else:
            previous = taxonomy_applied_version(repo)
            stats = reclassify_all(repo, taxonomy)
            recorded = int(stats.get("failed", 0)) == 0
            if recorded:
                repo.set_state(TAXONOMY_APPLIED_KEY, str(taxonomy.version))
            stats.update(
                {
                    "previous_version": previous,
                    "applied": True,
                    "noop": False,
                    "reason": "forced",
                    "recorded": recorded,
                }
            )
        if args.json:
            print(json.dumps(stats, ensure_ascii=False))
        else:
            _print_reclassify_summary(stats)
            for item in stats.get("errors") or []:
                print(f"  ! {item.get('asin')}: {item.get('error')}", file=sys.stderr)
        return 0 if int(stats.get("failed", 0)) == 0 else 1
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rankwatch",
        description="浴帘榜单研究台 · 命令行（默认数据目录 data/）",
    )
    parser.add_argument("--root", default=None, help="项目根目录（默认当前安装的项目根）")
    parser.add_argument("--data-dir", default=None, help="数据目录（默认 <root>/data）")
    parser.add_argument("--db", default=None, help="SQLite 路径（默认 <data-dir>/rankwatch.db）")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-db", help="创建/补齐数据库")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("refresh", help="执行（或继续）一轮刷新")
    p.add_argument("--new", action="store_true", help="忽略上一轮失败/中断，强制开新一轮")
    p.add_argument("--run-id", type=int, default=None, help="继续指定轮次（供后台 worker 使用）")
    p.add_argument("--no-backup", action="store_true", help="发布后不备份数据库")
    p.set_defaults(func=cmd_refresh)

    p = sub.add_parser("status", help="查看最近刷新轮次/覆盖率/worker")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("backup", help="立即备份数据库")
    p.add_argument("--keep", type=int, default=None)
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("export-week", help="把某周的新品/回榜导出 CSV")
    p.add_argument("--week", default=None, help="周一日期 YYYY-MM-DD；默认最近一个已结束周")
    p.add_argument("--status", default="new,reentry", help="逗号分隔状态，默认 new,reentry")
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_export_week)

    p = sub.add_parser("pool", help="维护竞品池")
    psub = p.add_subparsers(dest="pool_action", required=True)
    pp = psub.add_parser("list")
    pp.add_argument("--note", default=None)
    pp = psub.add_parser("add")
    pp.add_argument("asins", nargs="+")
    pp.add_argument("--note", default=None)
    pp = psub.add_parser("remove")
    pp.add_argument("asins", nargs="+")
    p.set_defaults(func=cmd_pool)

    p = sub.add_parser("reclassify", help="按当前 taxonomy 重新分类商品标签")
    p.add_argument(
        "--if-version-changed",
        action="store_true",
        help="仅当 taxonomy 版本变化或首次运行时才全量重分类；已应用则直接跳过（启动时调用）",
    )
    p.add_argument("--json", action="store_true", help="只向 stdout 输出 JSON 统计")
    p.set_defaults(func=cmd_reclassify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        paths = resolve_paths(root=args.root, data_dir=args.data_dir, db_path=args.db)
        settings = load_settings(paths.root, data_dir=paths.data_dir)
        return int(args.func(args, paths, settings))
    except KeyboardInterrupt:
        print("已中断。本轮标为 interrupted，可继续。", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        if args.command == "refresh":
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
