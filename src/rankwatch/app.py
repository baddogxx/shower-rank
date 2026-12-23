"""浴帘榜单研究台 · 本地 Streamlit 看板（个人单机版）。

运行：
    .venv\\Scripts\\python.exe -m streamlit run src/rankwatch/app.py

设计要点：
* 没有定时器：只有用户点击「开始刷新」才会启动 `rankwatch.cli refresh` 子进程。
* 刷新中旧数据保持可见；只有完整轮次才会被周度/榜单/候选页读取。
* 竞品池全部成员每轮硬性更新；掉出 Top100 后继续跟踪商品页指标。
* 候选池只读已发布的商品页观察来显示店铺，不会误显示未发布轮次的暂存画像。
"""
from __future__ import annotations

import sys
from pathlib import Path

# `streamlit run src/rankwatch/app.py` executes this file as a top-level script
# (no parent package). Make the package importable and give relative imports a
# package context so the same file also works via `python -m rankwatch.app`.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "rankwatch"

import html
import json
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from . import __version__, queries as q, update_ui, worker
from .config import AppPaths, Settings, load_settings, resolve_paths
from .db import backup_database, connect, db_size_bytes, get_schema_version, init_db
from .refresh import RefreshService
from .repository import Repository
from .taxonomy import Taxonomy, load_taxonomy


PAGE_HOME = "首页 · 刷新"
PAGE_WEEKLY = "周度新品"
PAGE_BOARD = "榜单明细"
PAGE_CANDIDATES = "候选项"
PAGE_POOL = "竞品池"
PAGE_TYPES = "类型分析"
PAGE_DATA = "数据与设置"
PAGES = [PAGE_HOME, PAGE_WEEKLY, PAGE_BOARD, PAGE_CANDIDATES, PAGE_POOL, PAGE_TYPES, PAGE_DATA]

DIM_ORDER = ["form", "material", "style", "features", "size"]
DIM_LABELS = {
    "form": "形态",
    "material": "材质/工艺",
    "style": "风格/主题",
    "features": "功能特性",
    "size": "尺寸",
}
ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
STATUS_ICONS = {"ok": "✅", "failed": "❌", "pending": "⏳", "skipped": "⏭️"}


# --------------------------------------------------------------------------- helpers
def _label_name(taxonomy: Taxonomy | None, dim: str, code: str) -> str:
    if taxonomy is not None:
        try:
            return taxonomy.label_name(dim, code)
        except Exception:
            pass
    return code


def _labels_names(row: dict[str, Any], taxonomy: Taxonomy | None, dim: str) -> list[str]:
    return [_label_name(taxonomy, dim, c) for c in row.get("labels", {}).get(dim, [])]


def _labels_text(row: dict[str, Any], taxonomy: Taxonomy | None, dims: tuple[str, ...] = ("form", "style", "material")) -> str:
    parts: list[str] = []
    for dim in dims:
        names = _labels_names(row, taxonomy, dim)
        if names:
            parts.append("、".join(names))
    return " / ".join(parts) if parts else "—"


def _labels_brief(row: dict[str, Any], taxonomy: Taxonomy | None) -> str:
    parts = []
    for dim in ("form", "style", "material"):
        names = _labels_names(row, taxonomy, dim)
        if names:
            parts.append(f"{DIM_LABELS.get(dim, dim)}:{'、'.join(names)}")
    return "；".join(parts) if parts else "—"


def _link(asin: str) -> str:
    return f"https://www.amazon.com/dp/{asin}"


def _short(text: Any, n: int = 62) -> str:
    value = str(text or "")
    return value if len(value) <= n else value[: n - 1] + "…"


def _rank_delta_text(delta: int | None) -> str:
    if delta is None:
        return "—"
    if delta > 0:
        return f"↑ {delta}"
    if delta < 0:
        return f"↓ {abs(delta)}"
    return "持平"


def _money_delta(delta: int | None) -> str:
    if delta is None:
        return "—"
    if delta == 0:
        return "持平"
    sign = "+" if delta > 0 else "−"
    return f"{sign}{q.format_money(abs(delta), 'USD')}"


def _rating_delta(delta: float | None) -> str:
    if delta is None:
        return "—"
    if abs(delta) < 0.05:
        return "持平"
    return f"{delta:+.1f}"


def _tail(path: Path, n: int = 80) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


def _coverage_status_text(status: str | None) -> str:
    return {"first_week": "首周（积累中）", "building": "积累中", "sufficient": "历史充足"}.get(
        status or "", status or "—"
    )


def _coverage_message(status: str | None, cov: dict[str, Any]) -> tuple[str, str]:
    """返回 (level, text)。level: info/warning/success。"""
    days = int(cov.get("published_days") or 0)
    need = int(cov.get("required_history_days") or 21)
    if status == "sufficient":
        return (
            "success",
            f"历史覆盖已达标：已发布 {days} 个采集日（要求 ≥ {need} 天）。周度新品/回榜判定可用。",
        )
    if status == "first_week":
        return (
            "warning",
            f"历史积累中：已发布 {days} 个采集日。先看新上榜与掉榜；至少 {need} 个不同采集日后，"
            "周度页才给出「新上榜 / 回榜 / 持续在榜」的正式判定（当前全部标为「历史不足」）。",
        )
    return (
        "warning",
        f"历史积累中：已发布 {days} 个采集日，距离 {need} 天门槛还差 {max(need - days, 0)} 天。"
        "周度页当前全部标为「历史不足」，避免误报；采集日按报告时区去重，同一天多点几次只算 1 天。",
    )


def _render_flash() -> None:
    message = st.session_state.pop("_flash", None)
    if message:
        st.success(str(message))


def _flash(message: str) -> None:
    st.session_state["_flash"] = message


def _safe_week_default(repo: Repository, settings: Settings) -> date:
    return q.default_week_start(repo, q.today_in_report_tz(settings))


def _week_selector(repo: Repository, settings: Settings, key: str, label: str = "选择周（周一 → 周日）") -> date:
    today = q.today_in_report_tz(settings)
    weeks = q.week_choices(repo, today)
    default = _safe_week_default(repo, settings)
    if st.session_state.get(key) not in weeks:
        st.session_state[key] = default
    return st.selectbox(
        label,
        options=weeks,
        key=key,
        format_func=lambda d: q.week_label(d, today),
    )


def _dataframe_csv(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False).encode("utf-8-sig")


def _no_data_message() -> None:
    st.info(
        "还没有已发布的完整快照。请先到「首页 · 刷新」点击开始刷新；"
        "第一轮刷新完成前，周度、候选、榜单等页面都保持空白，避免展示不完整数据。"
    )


def _start_refresh(
    repo: Repository,
    settings: Settings,
    paths: AppPaths,
    taxonomy: Taxonomy | None,
    *,
    force_new: bool,
) -> None:
    try:
        with RefreshService(repo, settings, taxonomy=taxonomy) as svc:
            run_id = svc.prepare_refresh(force_new=force_new)
        run = repo.get_run(run_id)
        if run is None:
            st.error("无法创建刷新轮次：未找到新轮次记录。")
            return
        if run["status"] == "published":
            st.info(f"轮次 #{run_id} 已经完成并发布，无需重复启动。")
            return
        if worker.is_worker_alive(repo):
            existing = worker.get_worker_pid(repo)
            st.info(f"已有刷新进程在运行（PID {existing}）。请等待它结束。")
            return
        try:
            worker.spawn_refresh_worker(paths, repo, run_id)
        except Exception as exc:
            repo.fail_run(run_id, f"启动刷新进程失败: {type(exc).__name__}: {exc}")
            st.error(f"启动刷新进程失败：{type(exc).__name__}: {exc}")
            return
        _flash(f"已开始刷新轮次 #{run_id}。下方会自动更新进度；可切换到其它页面查看上一轮完整数据。")
        st.rerun()
    except Exception as exc:
        st.error(f"无法开始刷新：{type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- sidebar
def _sidebar(repo: Repository, settings: Settings) -> str:
    with st.sidebar:
        st.markdown("## 🛁 浴帘榜单研究台")
        st.caption("Amazon US · 个人本机版")
        page = st.radio("导航", PAGES, key="nav", label_visibility="collapsed")
        st.markdown("---")
        latest = q.latest_published_run(repo)
        running = repo.get_latest_running_run()
        if running is not None:
            st.markdown(f"⏳ **正在刷新** · 轮次 #{running['id']}")
        if latest is not None:
            cov = {}
            try:
                cov = json.loads(latest.get("coverage_json") or "{}")
            except ValueError:
                cov = {}
            st.caption(
                f"当前完整快照：**{latest['report_date']}**\n\n"
                f"已发布采集日：{cov.get('published_days', '—')} 天 · {_coverage_status_text(latest.get('coverage_status'))}"
            )
        else:
            st.caption("当前尚无完整快照。")
        st.markdown("---")
        st.caption("没有定时任务，只有你点击刷新才会抓取。\n\n数据全部保存在本机 `data/`。")
    return str(page)


# --------------------------------------------------------------------------- home
def _render_running(repo: Repository, settings: Settings, paths: AppPaths, run: dict[str, Any]) -> None:
    run_id = int(run["id"])
    targets = repo.get_targets(run_id)
    board_t = [t for t in targets if t["kind"] == "board"]
    pool_t = [t for t in targets if t["kind"] == "pool_asin"]
    cand_t = [t for t in targets if t["kind"] == "candidate_profile"]
    counts = repo.target_counts(run_id)
    done_terms = {"ok", "failed", "skipped"}
    done = sum(1 for t in targets if t["status"] in done_terms)
    total = len(targets)
    frac = min(1.0, done / total) if total else 0.0

    if any(t["status"] != "ok" for t in board_t):
        stage = "① 抓取 4 个榜单页（每榜 2 页）"
    elif any(t["status"] != "ok" for t in pool_t):
        stage = "② 更新竞品池全部成员的商品页"
    elif cand_t and any(t["status"] == "pending" for t in cand_t):
        stage = "③ 补全候选项店铺画像（不阻塞发布）"
    else:
        stage = "校验硬性目标并发布"

    st.subheader(f"⏳ 刷新进行中 · 轮次 #{run_id}")
    st.caption(f"采集日：{run.get('report_date')} · 开始：{q.format_local(run.get('started_at'), settings)}")
    st.progress(frac)
    st.markdown(f"**当前阶段：{stage}**　已完成 {done}/{total} 个目标")

    board_by_key = {t["target_key"]: t for t in board_t}
    cols = st.columns(4)
    for col, board in zip(cols, settings.boards):
        t = board_by_key.get(f"board:{board.id}")
        status = t["status"] if t else "pending"
        icon = STATUS_ICONS.get(status, "•")
        label = {"ok": "完成", "pending": "等待"}.get(status, status)
        col.metric(board.display_name, f"{icon} {label}")

    by_kind = counts.get("by_kind", {})
    pool_total = len(pool_t)
    pool_done = sum(1 for t in pool_t if t["status"] in done_terms)
    pool_ok = int(by_kind.get("pool_asin:ok", 0))
    cand_total = len(cand_t)
    cand_done = sum(1 for t in cand_t if t["status"] in done_terms)
    cand_ok = int(by_kind.get("candidate_profile:ok", 0))
    k1, k2, k3 = st.columns(3)
    k1.metric("竞品池", f"{pool_done}/{pool_total}", f"已成功 {pool_ok}")
    k2.metric("候选项画像", f"{cand_done}/{cand_total}" if cand_total else "待开始", f"已成功 {cand_ok}")
    k3.metric("失败目标", int(counts.get("failed", 0)))

    if run.get("error_summary"):
        st.error(run["error_summary"])
    st.info(
        "刷新期间，其它页面仍展示**上一轮已发布完整快照**，不会读到本轮半成品。"
        "本页每约 1.5 秒自动刷新进度；请保持启动窗口开启。"
    )
    log_file = worker.log_path_for(paths, run_id)
    with st.expander("查看刷新日志（最后 40 行）", expanded=False):
        tail = _tail(log_file, 40)
        st.code(tail or "（日志尚未写入）", language="text")


def _page_home(repo: Repository, settings: Settings, paths: AppPaths, taxonomy: Taxonomy | None) -> None:
    st.title("首页 · 手动刷新")
    st.caption("个人本机版 · 没有定时任务；只有你点击「开始刷新」才会抓取。数据保存在本机 `data/`。")
    _render_flash()

    running = repo.get_latest_running_run()
    if running is not None:
        alive = worker.is_worker_alive(repo)
        _render_running(repo, settings, paths, running)
        if alive:
            time.sleep(1.5)
        st.rerun()
        return

    latest = q.latest_published_run(repo)
    latest_any = q.latest_any_run(repo)

    if latest is not None:
        cov: dict[str, Any] = {}
        try:
            cov = json.loads(latest.get("coverage_json") or "{}")
        except ValueError:
            cov = {}
        st.markdown(f"### 当前展示：最近一轮完整快照 #{latest['id']}")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("采集日", latest.get("report_date") or "—")
        m2.metric("完成时间", q.format_local(latest.get("finished_at") or latest.get("captured_at"), settings))
        m3.metric("已发布采集日", int(cov.get("published_days") or 0))
        m4.metric("竞品池", len(repo.list_pool_asins()))
        level, msg = _coverage_message(latest.get("coverage_status"), cov)
        {"success": st.success, "warning": st.warning, "info": st.info}[level](msg)
        b = cov.get("board_ok", 0)
        p = cov.get("pool_ok", 0)
        c = cov.get("candidate_ok", 0)
        extra = f"本轮硬目标：榜单 {b}/4 成功，竞品池 {p} 个成功；候选项画像成功 {c} 个"
        if cov.get("warnings"):
            extra += "；" + "；".join(str(w) for w in cov["warnings"])
        st.caption(extra + "。")
    else:
        st.info(
            "还没有已发布的完整快照。点击下方「开始刷新」，首次会抓取 4 个榜单页，"
            "然后补全候选项店铺画像；只有所有硬目标都成功才会发布这一轮。"
        )

    # 上一轮失败/中断（且没有运行中的轮次）
    if latest_any is not None and latest_any["status"] in {"failed", "interrupted"}:
        rid = int(latest_any["id"])
        st.markdown(f"### ⚠️ 上一轮未完成 · 轮次 #{rid}")
        status_text = "失败" if latest_any["status"] == "failed" else "被中断"
        st.warning(f"轮次 #{rid} {status_text}：{latest_any.get('error_summary') or '（无错误摘要）'}")
        counts = repo.target_counts(rid)
        fails = [
            t
            for t in repo.get_targets(rid)
            if t["required"] and t["status"] not in {"ok", "skipped"}
        ]
        if fails:
            with st.expander(f"未完成的硬性目标（{len(fails)} 个）", expanded=False):
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "目标": t["target_key"],
                                "类型": t["kind"],
                                "状态": t["status"],
                                "尝试次数": t.get("attempts"),
                                "最近错误": t.get("last_error") or "",
                            }
                            for t in fails
                        ]
                    ),
                    hide_index=True,
                    width="stretch",
                )
        st.caption(
            f"目标统计：ok {counts.get('ok', 0)} / total {counts.get('total', 0)}，"
            f"failed {counts.get('failed', 0)}，pending {counts.get('pending', 0)}。"
            "本轮尚未发布，当前其它页面仍显示上一轮完整数据。"
        )
        with st.expander("查看本轮日志（最后 60 行）", expanded=False):
            st.code(_tail(worker.log_path_for(paths, rid), 60) or "（无日志）", language="text")
        c1, c2, _ = st.columns([1.4, 1.3, 2])
        if c1.button("▶ 继续本轮（只补未完成）", type="primary", key="home_resume"):
            _start_refresh(repo, settings, paths, taxonomy, force_new=False)
            return
        if c2.button("🔄 重新开始一轮", key="home_restart"):
            _start_refresh(repo, settings, paths, taxonomy, force_new=True)
            return
        st.caption("继续本轮不会重复已完成的榜单/商品；重新开始会新建一轮，丢弃本轮未发布数据。")
        return

    # 正常开始刷新
    pool_count = len(repo.list_pool_asins())
    st.markdown("### 开始新一轮")
    c1, c2 = st.columns([1.1, 2.5])
    if c1.button("🔄 开始刷新（手动）", type="primary", key="home_start"):
        _start_refresh(repo, settings, paths, taxonomy, force_new=False)
        return
    c2.caption(
        f"点击后会在本机后台进程依次抓取：**4 个榜单共 8 页** → **竞品池 {pool_count} 个商品页** → "
        "**候选项店铺画像（首次约 400 个）**。\n\n"
        "首次约 15–25 分钟（候选商品页较多），之后通常约 2–5 分钟（取决于竞品池大小与网络）。"
        "有进度条；失败可只补未完成的目标；"
        "刷新中可继续浏览上一轮数据。"
    )
    with st.expander("刷新规则与口径（先看这里）", expanded=False):
        st.markdown(
            """
- **手动触发**：没有后台定时器；同一天多次刷新只会在周度历史里算 **1 个采集日**，不会虚增在榜天数或错误淘汰新品。
- **严格发布**：4 个榜单页全部成功；榜单发布后进入竞品池更新，**池内全部成员必须更新成功**；候选项画像失败不阻塞发布。任何硬目标失败则不发布本轮，页面继续展示上一轮完整快照。
- **竞品池**：从候选项手动加入；加入/移出在下一轮生效。入池后即使掉出 Top100，也会继续记录价格、促销、评分、评分数、库存、卖家和品牌店、商品页 BSR。
- **店铺**：默认按卖家店铺（Sold by）分组，可切换品牌店铺（Visit the Store）；两者都保存每次观察，店铺变化会反映在新观察里。
- **周度新品**：当已发布采集日历史不足 21 天时，统一显示「历史不足」而不硬报新品；回看窗口按采集日计算，缺采某天不当作掉榜。
- **分类**：按英文标题关键词自动打标（形态 / 材质 / 风格 / 功能 / 尺寸），支持人工校正与锁定；全量规则见「数据与设置 → 分类字典」。
            """
        )
    st.caption("提示：首次使用先点刷新；只有完整发布的轮次才会出现在周度、榜单、候选和竞品池页面。")


# --------------------------------------------------------------------------- weekly
def _page_weekly(repo: Repository, settings: Settings, paths: AppPaths, taxonomy: Taxonomy | None) -> None:
    st.title("周度新品")
    st.caption("按采集周查看新上榜、回榜与持续在榜；历史不足时不会误报。所有数据来自已发布完整轮次。")
    _render_flash()
    latest = q.latest_published_run(repo)
    if latest is None:
        _no_data_message()
        return

    today = q.today_in_report_tz(settings)
    week = _week_selector(repo, settings, key="weekly_week")
    results = q.weekly_results(repo, settings, week)
    rows = q.week_items(repo, settings, taxonomy, week, results=results)
    first = next(iter(results.values()), None)
    if first is not None:
        if not first.history_ok:
            st.warning(
                f"历史不足：当前周窗口有 {len(first.week_days)} 个采集日，回看窗口（前 {settings.weekly.lookback_days} 天）"
                f"有 {len(first.hist_days)}/{settings.weekly.history_min_days} 天。"
                "本周所有条目统一标为「历史不足」，不会给新品/回榜/持续在榜的正式判定。"
            )
        elif not first.prev_week_ok:
            st.info(
                f"上周窗口采集日仅 {len(first.prev_days)}/{settings.weekly.prev_week_min_days} 天，"
                "本周缺失/新出现的商品用「状态未知」代替回榜；新增本身仍可参考。"
            )
        else:
            st.success(
                f"周报可用：本周采集日 {len(first.week_days)} 天；回看 {len(first.hist_days)} 天；"
                f"上周窗口 {len(first.prev_days)} 天。"
            )

    counts = q.ranked_row_summary(rows)
    m = st.columns(6)
    m[0].metric("本周行数", len(rows), help="同一 ASIN 同时上两个榜单会各占一行")
    m[1].metric("🆕 新上榜", counts.get("new", 0))
    m[2].metric("↩️ 回榜", counts.get("reentry", 0))
    m[3].metric("➡️ 持续", counts.get("continuing", 0))
    m[4].metric("⚠️ 历史不足", counts.get("limited_history", 0))
    m[5].metric("❔ 状态未知", counts.get("unknown_transition", 0))

    categories = list(dict.fromkeys(r["category_name"] for r in rows))
    all_boards = {b.id: b for b in settings.boards}
    st.markdown("##### 筛选")
    f1, f2, f3 = st.columns([1.2, 1.3, 1.4])
    category = f1.radio(
        "类目",
        ["__all__"] + categories,
        horizontal=True,
        key="wkf_category",
        format_func=lambda c: "全部类目" if c == "__all__" else c,
    )
    scope = f2.radio(
        "榜单类型",
        ["__all__", "new_releases", "bestsellers"],
        horizontal=True,
        key="wkf_scope",
        format_func=lambda s: {"__all__": "全部", "new_releases": "新品榜", "bestsellers": "热销榜"}.get(s, s),
    )
    board_id = f3.selectbox(
        "具体榜单",
        ["__all__"] + list(all_boards),
        key="wkf_board",
        format_func=lambda b: "全部榜单" if b == "__all__" else all_boards[b].display_name,
    )
    f4, f5, f6 = st.columns([1.3, 1.5, 1.5])
    statuses = f4.multiselect(
        "状态（不选=全部）",
        options=list(q.STATUS_LABELS),
        default=["new", "reentry"],
        key="wkf_status",
        format_func=lambda s: q.STATUS_LABELS.get(s, s),
    )
    label_options = {
        dim: sorted({code for r in rows for code in r.get("labels", {}).get(dim, [])})
        for dim in ("form", "style", "material")
    }
    form_sel = f5.multiselect(
        "形态（不选=全部）",
        options=label_options["form"],
        key="wkf_form",
        format_func=lambda c: _label_name(taxonomy, "form", c),
    )
    style_sel = f6.multiselect(
        "风格（不选=全部）",
        options=label_options["style"],
        key="wkf_style",
        format_func=lambda c: _label_name(taxonomy, "style", c),
    )
    f7, f8, f9 = st.columns([1.5, 1.5, 1.2])
    material_sel = f7.multiselect(
        "材质（不选=全部）",
        options=label_options["material"],
        key="wkf_material",
        format_func=lambda c: _label_name(taxonomy, "material", c),
    )
    search = f8.text_input("搜索 ASIN / 标题关键词", key="wkf_search", placeholder="例如 72x72、waffle、B0...")
    only_pool = f9.checkbox("只看已在竞品池", key="wkf_only_pool")

    def _match(row: dict[str, Any]) -> bool:
        if category != "__all__" and row["category_name"] != category:
            return False
        if scope != "__all__" and row["board_type"] != scope:
            return False
        if board_id != "__all__" and row["board_id"] != board_id:
            return False
        if statuses and row["status"] not in statuses:
            return False
        if only_pool and not row["is_pool"]:
            return False
        if search.strip():
            needle = search.strip().lower()
            if needle not in row["asin"].lower() and needle not in str(row["title"]).lower():
                return False
        for dim, selected in (("form", form_sel), ("style", style_sel), ("material", material_sel)):
            if selected:
                row_codes = set(row.get("labels", {}).get(dim, []))
                if not row_codes.intersection(selected):
                    return False
        return True

    filtered = [r for r in rows if _match(r)]
    st.caption(f"显示 {len(filtered)} 条 / 共 {len(rows)} 条。默认只看「新上榜 + 回榜」；可清空状态下拉框看全部。")
    if not filtered:
        if rows:
            st.info("当前筛选条件下没有记录。可以把状态下拉框清空或放宽分类条件；若刚开始用，请查看「历史不足」状态。")
        else:
            st.info("这一周没有榜单记录。")
        return

    df_rows = []
    for r in filtered:
        df_rows.append(
            {
                "状态": r["status_label"],
                "榜单": r["board_short"],
                "ASIN": r["asin"],
                "标题": _short(r["title"], 86),
                "本周最佳": r["rank_best"],
                "较上周最佳": _rank_delta_text(r["rank_delta_best"]),
                "在榜天数": f"{r['on_days']}/7",
                "价格": r["price_display"],
                "评分": r["rating"] if r["rating"] is not None else "—",
                "评价数": r["ratings_count"] if r["ratings_count"] is not None else "—",
                "形态": "、".join(_labels_names(r, taxonomy, "form")) or "—",
                "风格": "、".join(_labels_names(r, taxonomy, "style")) or "—",
                "材质": "、".join(_labels_names(r, taxonomy, "material")) or "—",
                "竞品池": "是" if r["is_pool"] else "",
                "链接": _link(r["asin"]),
            }
        )
    df = pd.DataFrame(df_rows)
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        height=min(720, 42 + 35 * len(df)),
        column_config={"链接": st.column_config.LinkColumn("链接", display_text="打开")},
    )
    st.download_button(
        "⬇️ 下载当前筛选结果为 CSV",
        data=_dataframe_csv(df),
        file_name=f"weekly-{week.isoformat()}-{week.isoformat()}.csv",
        mime="text/csv",
        key="wk_download",
    )

    # 加入竞品池
    with st.expander("➕ 把当前筛选结果加入竞品池（下一轮起持续跟踪，掉榜也不停）", expanded=False):
        unique_asins = list(dict.fromkeys(r["asin"] for r in filtered))
        by_asin = {}
        for r in filtered:
            by_asin.setdefault(r["asin"], r)
        selected = st.multiselect(
            "选择要加入竞品池的 ASIN（可输入 ASIN 或标题搜索）",
            options=unique_asins,
            key=f"wk_pool_sel_{week.isoformat()}",
            format_func=lambda a: f"{a} · {_short(by_asin[a]['title'], 55)}",
        )
        note = st.text_input("备注（可选）", key=f"wk_pool_note_{week.isoformat()}")
        if st.button("加入竞品池", key=f"wk_pool_add_{week.isoformat()}", disabled=not selected):
            added = 0
            for asin in selected:
                info = by_asin[asin]
                if repo.add_to_pool(
                    asin,
                    note=(note or None),
                    added_mode="from_board",
                    title=info.get("title") if info.get("title") != "（标题待补全）" else None,
                ):
                    added += 1
            _flash(f"已处理 {len(selected)} 个 ASIN：新加入 {added} 个，其余已在竞品池。")
            st.rerun()

    # 周度明细
    with st.expander("🔎 查看某条周度明细（日名次轨迹 / 标签）", expanded=False):
        options = list(range(len(filtered)))
        if options:
            idx = st.selectbox(
                "选择一条记录",
                options=options,
                key=f"wk_detail_idx_{week.isoformat()}",
                format_func=lambda i: f"{filtered[i]['board_short']} · #{filtered[i]['rank_best']} · {filtered[i]['asin']} · {_short(filtered[i]['title'], 44)}",
            )
            r = filtered[idx]
            st.markdown(f"**{r['title']}**  ·  [在 Amazon 打开]({_link(r['asin'])})")
            c = st.columns(5)
            c[0].metric("ASIN", r["asin"])
            c[1].metric("本周最佳 / 最新", f"#{r['rank_best']} / #{r['rank_latest']}")
            c[2].metric("在榜天数", f"{r['on_days']}/7")
            c[3].metric("价格", r["price_display"])
            c[4].metric("状态", r["status_label"])
            day_ranks = r.get("day_ranks") or {}
            day_items = sorted(day_ranks.items()) if isinstance(day_ranks, dict) else list(day_ranks)
            day_text = "；".join(f"{d}: #{rk}" for d, rk in day_items)
            st.caption("日名次：" + (day_text or "—"))
            if r.get("label_details"):
                label_lines = []
                for dim in DIM_ORDER:
                    for item in r["label_details"].get(dim, []):
                        tag = "人工锁定" if item.get("locked") else item.get("method", "rule")
                        primary = " · 主标签" if item.get("is_primary") else ""
                        evidence = item.get("evidence") or []
                        hit_text = ""
                        if item.get("method") != "manual" and isinstance(evidence, list) and evidence:
                            hit_text = "，命中 " + " / ".join(f"`{e}`" for e in evidence[:3])
                        label_lines.append(
                            f"- **{DIM_LABELS.get(dim, dim)} / {item['name']}**（`{item['label']}`，{tag}，"
                            f"置信 {item['confidence']:.2f}{primary}{hit_text}）"
                        )
                st.markdown("\n".join(label_lines))
            else:
                st.caption("暂无分类标签。")
    st.caption(
        "口径：`新上榜` = 回看窗口从未出现过；`回榜` = 回看窗口出现过但上周没有；"
        "`持续在榜` = 上周窗口出现过（缺失的采集日不算掉榜）；历史不足/状态未知不会被当作新品结论。"
    )


# --------------------------------------------------------------------------- board detail
def _page_detail(repo: Repository, settings: Settings, paths: AppPaths, taxonomy: Taxonomy | None) -> None:
    st.title("榜单明细")
    st.caption("查看某个榜单在所选周的最后一个已发布完整快照（Top 100），可切换表格或卡片。")
    _render_flash()
    if q.latest_published_run(repo) is None:
        _no_data_message()
        return
    board_ids = [b.id for b in settings.boards]
    if st.session_state.get("detail_board") not in board_ids:
        st.session_state["detail_board"] = settings.default_board
    c1, c2, c3 = st.columns([1.6, 1.4, 1.0])
    week = _week_selector(repo, settings, key="detail_week")
    board_id = c1.selectbox(
        "榜单",
        options=board_ids,
        key="detail_board",
        format_func=lambda b: settings.board(b).display_name,
    )
    top_n = c2.selectbox("显示范围", options=[50, 100], index=1, key="detail_topn")
    view = c3.radio("视图", ["数据表", "卡片"], horizontal=True, key="detail_view")

    results = q.weekly_results(repo, settings, week)
    all_week = q.week_items(repo, settings, taxonomy, week, results=results)
    rows = q.board_detail_rows(repo, settings, taxonomy, board_id, week, all_week_rows=all_week)
    if not rows:
        st.info("所选周内该榜单没有已发布快照。请换一周，或先在首页完成一次刷新。")
        return
    rows = rows[:top_n]
    snap = rows[0]
    st.caption(
        f"快照：采集日 **{snap.get('report_date')}** · 发布于 {q.format_local(snap.get('snapshot_captured_at'), settings)} · "
        f"显示前 {len(rows)} 条 / 快照 Top {len(repo.get_snapshot_observations(int(snap['snapshot_id'])))}"
    )
    if view == "数据表":
        display = []
        for r in rows:
            display.append(
                {
                    "名次": r["rank_no"],
                    "ASIN": r["asin"],
                    "标题": _short(r.get("title"), 86),
                    "价格": r.get("price_display") or r.get("snapshot_price_display") or "—",
                    "评分": r.get("rating") if r.get("rating") is not None else "—",
                    "评价数": r.get("ratings_count") if r.get("ratings_count") is not None else "—",
                    "卖家店": r.get("seller_store_name") or "—",
                    "品牌店": r.get("brand_store_name") or "—",
                    "形态": "、".join(_labels_names(r, taxonomy, "form")) or "—",
                    "风格": "、".join(_labels_names(r, taxonomy, "style")) or "—",
                    "材质": "、".join(_labels_names(r, taxonomy, "material")) or "—",
                    "本周状态": r.get("status_label") or "—",
                    "本周最佳": r.get("rank_best") if r.get("rank_best") is not None else "—",
                    "在榜天数": f"{r.get('on_days', '—')}/7",
                    "竞品池": "是" if r.get("is_pool") else "",
                    "链接": _link(r["asin"]),
                }
            )
        df = pd.DataFrame(display)
        st.dataframe(
            df,
            hide_index=True,
            width="stretch",
            height=min(760, 42 + 35 * len(df)),
            column_config={"链接": st.column_config.LinkColumn("链接", display_text="打开")},
        )
    else:
        st.caption("卡片图片使用 Amazon 商品图 URL，可能受网络环境影响；点击底部链接打开商品页。")
        cols = st.columns(4)
        for i, r in enumerate(rows):
            with cols[i % 4]:
                title = html.escape(_short(r.get("title"), 78))
                img = r.get("image_url") or ""
                img_html = (
                    f'<img src="{html.escape(img, quote=True)}" style="width:100%;height:150px;object-fit:contain;background:#fafafa;border-radius:6px;">'
                    if img
                    else '<div style="height:150px;display:flex;align-items:center;justify-content:center;background:#fafafa;border-radius:6px;color:#999;">无图片</div>'
                )
                price = html.escape(str(r.get("price_display") or r.get("snapshot_price_display") or "—"))
                rating = html.escape(str(r.get("rating") if r.get("rating") is not None else "—"))
                rc = html.escape(str(r.get("ratings_count") if r.get("ratings_count") is not None else "—"))
                labels = html.escape(_labels_text(r, taxonomy))
                status = html.escape(str(r.get("status_label") or "—"))
                pool_badge = '<span style="background:#dbeafe;color:#1d4ed8;border-radius:999px;padding:1px 6px;font-size:11px;">竞品池</span>' if r.get("is_pool") else ""
                url = html.escape(_link(r["asin"]), quote=True)
                st.markdown(
                    f"""
<div style="border:1px solid #e5e7eb;border-radius:10px;padding:10px;margin-bottom:10px;background:#ffffff;min-height:300px;">
  <div style="display:flex;justify-content:space-between;font-size:12px;color:#6b7280;margin-bottom:6px;"><b style="color:#111827;font-size:14px;">#{r['rank_no']}</b><span>{status} {pool_badge}</span></div>
  {img_html}
  <div style="font-size:13px;font-weight:600;line-height:1.35;margin:8px 0 4px;min-height:52px;color:#111827;">{title}</div>
  <div style="font-size:12px;color:#374151;">💰 {price} · ⭐ {rating} ({rc})</div>
  <div style="font-size:11px;color:#6b7280;line-height:1.35;margin:5px 0;">{labels}</div>
  <div style="font-size:11px;color:#9ca3af;">ASIN: {r['asin']}</div>
  <a href="{url}" target="_blank" rel="noopener" style="font-size:12px;">在 Amazon 打开 →</a>
</div>
""",
                    unsafe_allow_html=True,
                )
    st.caption(
        "榜单名次来自榜单页权威顺序；店铺、商品页 BSR、促销等来自该轮商品页画像。"
        "同一快照内一个 ASIN 只出现一次；若商品页画像缺少，则显示快照卡片里的价格/评分。"
    )


# --------------------------------------------------------------------------- candidates
def _profile_outcome_text(outcome: str | None, store_ready: bool = False) -> str:
    if outcome is None:
        return "待下轮补全"
    if outcome == "ok":
        return "已补全" if store_ready else "已抓取·店铺未知"
    if outcome == "not_found":
        return "未找到"
    if outcome == "unavailable":
        return "不可用"
    return outcome


def _page_candidates(repo: Repository, settings: Settings, paths: AppPaths, taxonomy: Taxonomy | None) -> None:
    st.title("候选项")
    st.caption("最近一轮完整快照的 4 个 Top 100 并集（≈400 个 ASIN）。先浏览筛选，再手动把想跟踪的加入竞品池。")
    _render_flash()
    latest = q.latest_published_run(repo)
    if latest is None:
        _no_data_message()
        return
    rid = int(latest["id"])
    cands = q.latest_candidates(repo, settings, taxonomy)
    if not cands:
        st.info("最近已发布轮次没有候选项记录。")
        return

    in_pool = sum(1 for c in cands if c["is_pool"])
    ready = sum(1 for c in cands if c["store_ready"])
    m = st.columns(5)
    m[0].metric("候选项总数", len(cands), help="4 个榜单的 ASIN 去重并集")
    m[1].metric("尚未入池", len(cands) - in_pool)
    m[2].metric("已在竞品池", in_pool)
    m[3].metric("店铺已补全", ready)
    m[4].metric("待补画像", len(cands) - ready, help="首次刷新候选画像可能仍在后台补全；不阻塞榜单发布")

    key_prefix = f"cand_{rid}_"
    c1, c2, c3 = st.columns([1.4, 1.1, 1.1])
    search = c1.text_input("搜索标题 / ASIN", key=key_prefix + "search", placeholder="waffle、ringless、B0...")
    scope = c2.selectbox(
        "池状态",
        ["all", "not_in_pool", "in_pool"],
        key=key_prefix + "scope",
        format_func=lambda s: {"all": "全部候选", "not_in_pool": "尚未入池", "in_pool": "已在竞品池"}[s],
    )
    store_scope = c3.selectbox(
        "店铺画像",
        ["all", "ready", "not_ready"],
        key=key_prefix + "store",
        format_func=lambda s: {"all": "全部", "ready": "店铺已补全", "not_ready": "店铺未补全"}[s],
    )
    c4, c5, c6 = st.columns(3)
    label_options = {
        dim: sorted({code for c in cands for code in c.get("labels", {}).get(dim, [])})
        for dim in ("form", "style", "material")
    }
    form_sel = c4.multiselect(
        "形态", options=label_options["form"], key=key_prefix + "form",
        format_func=lambda c: _label_name(taxonomy, "form", c),
    )
    style_sel = c5.multiselect(
        "风格", options=label_options["style"], key=key_prefix + "style",
        format_func=lambda c: _label_name(taxonomy, "style", c),
    )
    material_sel = c6.multiselect(
        "材质", options=label_options["material"], key=key_prefix + "material",
        format_func=lambda c: _label_name(taxonomy, "material", c),
    )

    filtered: list[dict[str, Any]] = []
    for c in cands:
        if search.strip():
            needle = search.strip().lower()
            if needle not in c["asin"].lower() and needle not in str(c["title"]).lower():
                continue
        if scope == "not_in_pool" and c["is_pool"]:
            continue
        if scope == "in_pool" and not c["is_pool"]:
            continue
        if store_scope == "ready" and not c["store_ready"]:
            continue
        if store_scope == "not_ready" and c["store_ready"]:
            continue
        ok = True
        for dim, selected in (("form", form_sel), ("style", style_sel), ("material", material_sel)):
            if selected:
                codes = set(c.get("labels", {}).get(dim, []))
                if not codes.intersection(selected):
                    ok = False
                    break
        if ok:
            filtered.append(c)
    st.caption(f"显示 {len(filtered)} / {len(cands)} 个候选。候选项只有在你点击加入后才进入竞品池；不会自动入池。")
    if not filtered:
        st.info("当前筛选条件下没有候选项，请放宽条件。")
        return

    display = []
    for c in filtered:
        display.append(
            {
                "标题": _short(c["title"], 84),
                "ASIN": c["asin"],
                "池": "已在池" if c["is_pool"] else "",
                "最佳名次": c["best_rank"],
                "来源榜单": " / ".join(c["source_labels"]),
                "价格": c["price_display"],
                "评分": c["rating"] if c["rating"] is not None else "—",
                "评价数": c["ratings_count"] if c["ratings_count"] is not None else "—",
                "促销": _short(c.get("promo_text") or "", 24) or "—",
                "卖家店": c.get("seller_store_name") or "—",
                "品牌店": c.get("brand_store_name") or "—",
                "画像": _profile_outcome_text(c.get("profile_outcome"), c["store_ready"]),
                "形态": "、".join(_labels_names(c, taxonomy, "form")) or "—",
                "风格": "、".join(_labels_names(c, taxonomy, "style")) or "—",
                "材质": "、".join(_labels_names(c, taxonomy, "material")) or "—",
                "链接": _link(c["asin"]),
            }
        )
    df = pd.DataFrame(display)
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        height=min(700, 42 + 35 * len(df)),
        column_config={"链接": st.column_config.LinkColumn("链接", display_text="打开")},
    )
    st.download_button(
        "⬇️ 下载当前候选筛选结果为 CSV",
        data=_dataframe_csv(df),
        file_name=f"candidates-{latest['report_date']}.csv",
        mime="text/csv",
        key=key_prefix + "download",
    )

    with st.expander("➕ 将选中的候选项加入竞品池", expanded=False):
        not_in = [c for c in filtered if not c["is_pool"]]
        if not not_in:
            st.info("当前筛选结果都已加入竞品池。")
            return
        cmap = {c["asin"]: c for c in not_in}
        selected = st.multiselect(
            "选择要加入竞品池的 ASIN（可输入 ASIN 或标题搜索）",
            options=list(cmap),
            key=key_prefix + "pool_sel",
            format_func=lambda a: f"{a} · {_short(cmap[a]['title'], 50)} · 最佳 #{cmap[a]['best_rank']}",
        )
        note = st.text_input("备注（可选）", key=key_prefix + "pool_note")
        if st.button("加入竞品池（下一轮刷新起跟踪）", key=key_prefix + "pool_add", disabled=not selected):
            added = 0
            for asin in selected:
                info = cmap[asin]
                if repo.add_to_pool(
                    asin,
                    note=(note or None),
                    added_mode="from_candidates",
                    title=info.get("title") if info.get("title") != "（标题待补全）" else None,
                ):
                    added += 1
            _flash(f"已加入竞品池 {added} 个 ASIN（所选中其余已在池）。新成员将在下一次成功刷新中补全画像。")
            st.rerun()
    st.caption(
        "说明：候选项的店铺/价格/评分来自它们作为候选项的「已发布商品页观察」；"
        "本轮尚未补全画像的候选会显示「待下轮补全」，不影响榜单与竞品池发布。"
        "首次 4 榜并集约 400 个候选，补画像可能需要数分钟。"
    )


# --------------------------------------------------------------------------- pool
def _pool_status_text(row: dict[str, Any]) -> str:
    if row.get("is_pending_refresh"):
        return "待刷新"
    if row.get("current_ranks"):
        return "在榜"
    outcome = row.get("profile_outcome")
    if outcome == "ok":
        return "掉出 Top100"
    if outcome == "not_found":
        return "未找到"
    if outcome == "unavailable":
        return "不可用"
    return "未知"


def _pool_store_name(row: dict[str, Any], mode: str) -> str:
    if row.get("is_pending_refresh"):
        return "⏳ 待刷新"
    if mode == "seller":
        return row.get("seller_store_name") or "店铺未知"
    if mode == "brand":
        return row.get("brand_store_name") or "店铺未知"
    return "全部竞品"


def _pool_display_frame(group_rows: list[dict[str, Any]], settings: Settings, taxonomy: Taxonomy | None) -> pd.DataFrame:
    out = []
    for r in group_rows:
        ranks = "；".join(
            f"{q.board_display(settings, x['board_id'])} #{x['rank_no']}" for x in (r.get("current_ranks") or [])
        ) or "—"
        bsr = "；".join(
            f"{str(b.get('category') or 'BSR')} #{b.get('rank')}" for b in (r.get("bsr") or []) if isinstance(b, dict)
        ) or "—"
        out.append(
            {
                "状态": _pool_status_text(r),
                "ASIN": r["asin"],
                "标题": _short(r.get("title"), 78),
                "当前榜单/名次": ranks,
                "价格": r.get("price_display") or "—",
                "价差": _money_delta(r.get("price_change_minor")),
                "评分": r.get("rating") if r.get("rating") is not None else "—",
                "评价数": r.get("ratings_count") if r.get("ratings_count") is not None else "—",
                "商品页 BSR": bsr,
                "卖家店": r.get("seller_store_name") or "—",
                "品牌店": r.get("brand_store_name") or "—",
                "标签": _labels_brief(r, taxonomy),
                "备注": r.get("note") or "",
                "更新时间": q.format_local(r.get("profile_at"), settings),
                "链接": _link(r["asin"]),
            }
        )
    return pd.DataFrame(out)


def _page_pool(repo: Repository, settings: Settings, paths: AppPaths, taxonomy: Taxonomy | None) -> None:
    st.title("竞品池")
    st.caption("固定跟踪的竞品列表：每轮全量更新；即使掉出 Top100 也继续记录价格、评分、BSR 与店铺。")
    _render_flash()
    rows = q.pool_rows(repo, settings, taxonomy)
    latest = q.latest_published_run(repo)
    if not rows:
        st.info("竞品池目前为空。可在「候选项」或「周度新品」页面把 ASIN 加入竞品池，也可在下方手动添加。")

    in_top = sum(1 for r in rows if r.get("current_ranks"))
    pending = sum(1 for r in rows if r.get("is_pending_refresh"))
    ok_out = sum(
        1
        for r in rows
        if not r.get("is_pending_refresh") and not r.get("current_ranks") and r.get("profile_outcome") == "ok"
    )
    bad = sum(1 for r in rows if r.get("profile_outcome") in {"not_found", "unavailable"} or not r.get("current_ranks") and not r.get("is_pending_refresh") and r.get("profile_outcome") not in {"ok", None})
    m = st.columns(5)
    m[0].metric("竞品总数", len(rows))
    m[1].metric("在榜", in_top)
    m[2].metric("掉出 Top100", ok_out)
    m[3].metric("待刷新", pending)
    m[4].metric("未找到/不可用", bad)
    if latest is not None:
        st.caption(f"展示的是最近完整快照 #{latest['id']}（{latest.get('report_date')}）对应的已发布观察；新加入但未参与该轮的成员标为「待刷新」。")
        if pending:
            st.warning("有 {0} 个竞品尚未参与最近一轮发布，下一次成功刷新后会补全并纳入硬目标。".format(pending))
    else:
        st.info("尚无已发布快照：当前竞品池成员都处于待刷新状态。")

    if rows:
        mode = st.radio(
            "分组方式",
            ["seller", "brand", "none"],
            horizontal=True,
            key="pool_group",
            format_func=lambda m: {"seller": "按卖家店铺（Sold by）", "brand": "按品牌店铺（Visit the Store）", "none": "不分组"}[m],
        )
        f1, f2, f3 = st.columns([1.5, 1.2, 1.2])
        search = f1.text_input("搜索标题 / ASIN / 备注", key=f"pool_search_{latest['id'] if latest else 0}", placeholder="例如 ringless、B0...")
        state = f2.selectbox(
            "在榜状态",
            ["all", "in_top", "out", "pending", "bad"],
            key=f"pool_state_{latest['id'] if latest else 0}",
            format_func=lambda s: {"all": "全部", "in_top": "在榜", "out": "掉出 Top100", "pending": "待刷新", "bad": "未找到/不可用"}[s],
        )
        stores = sorted({_pool_store_name(r, mode) for r in rows if _pool_store_name(r, mode) not in {"全部竞品"}})
        store_sel = f3.multiselect(
            "店铺筛选（不选=全部）",
            options=stores,
            key=f"pool_stores_{mode}_{latest['id'] if latest else 0}",
        )

        def _pool_match(r: dict[str, Any]) -> bool:
            if search.strip():
                needle = search.strip().lower()
                hay = " ".join(
                    [
                        r["asin"],
                        str(r.get("title") or ""),
                        str(r.get("note") or ""),
                        str(r.get("seller_store_name") or ""),
                        str(r.get("brand_store_name") or ""),
                    ]
                ).lower()
                if needle not in hay:
                    return False
            stt = _pool_status_text(r)
            if state == "in_top" and stt != "在榜":
                return False
            if state == "out" and stt != "掉出 Top100":
                return False
            if state == "pending" and stt != "待刷新":
                return False
            if state == "bad" and stt not in {"未找到", "不可用"}:
                return False
            if store_sel and _pool_store_name(r, mode) not in store_sel:
                return False
            return True

        shown = [r for r in rows if _pool_match(r)]
        st.caption(f"显示 {len(shown)} / {len(rows)} 个竞品。默认按卖家店铺分组，可切换为品牌店或不分组。")
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in shown:
            groups.setdefault(_pool_store_name(r, mode), []).append(r)
        ordered = sorted(groups.items(), key=lambda kv: (kv[0] in {"⏳ 待刷新", "店铺未知"}, -len(kv[1]), kv[0]))
        if not ordered:
            st.info("当前筛选条件下没有竞品。")
        for i, (gname, grows) in enumerate(ordered):
            title = f"{gname} · {len(grows)} 个" if mode != "none" else f"全部竞品 · {len(grows)} 个"
            with st.expander(title, expanded=(len(ordered) <= 8 or i < 2)):
                gdf = _pool_display_frame(grows, settings, taxonomy)
                st.dataframe(
                    gdf,
                    hide_index=True,
                    width="stretch",
                    height=min(620, 42 + 35 * len(gdf)),
                    column_config={"链接": st.column_config.LinkColumn("链接", display_text="打开")},
                )

    with st.expander("🆕 手动添加竞品（任意 ASIN，不要求在榜单中）", expanded=not rows):
        a1, a2, a3 = st.columns([1.2, 1.2, 1.0])
        new_asin = a1.text_input("ASIN（10 位字母数字）", key="pool_add_asin", placeholder="例如 B0GZ497B7Q")
        new_note = a2.text_input("备注（可选）", key="pool_add_note", placeholder="重点盯防 / 新品测试")
        if a3.button("加入竞品池", key="pool_add_btn"):
            asin = new_asin.strip().upper()
            if not ASIN_RE.match(asin):
                st.error("ASIN 格式应为 10 位大写字母或数字。")
            elif repo.is_in_pool(asin):
                st.info(f"{asin} 已在竞品池中。")
            else:
                repo.add_to_pool(asin, note=(new_note.strip() or None), added_mode="manual")
                _flash(f"已加入竞品池：{asin}。下一次成功刷新会补全其店铺与商品页指标。")
                st.rerun()

    if rows:
        with st.expander("✏️ 编辑备注 / 移出竞品池（历史数据保留）", expanded=False):
            amap = {r["asin"]: r for r in rows}
            edit_asin = st.selectbox(
                "选择竞品",
                options=list(amap),
                key="pool_edit_asin",
                format_func=lambda a: f"{a} · {_short(amap[a].get('title'), 55)} · {_pool_status_text(amap[a])}",
            )
            cur_note = str(amap[edit_asin].get("note") or "")
            note_val = st.text_input("备注", value=cur_note, key=f"pool_note_{edit_asin}")
            s1, s2 = st.columns([1, 1.4])
            if s1.button("保存备注", key=f"pool_save_note_{edit_asin}"):
                repo.add_to_pool(edit_asin, note=(note_val.strip() or None))
                _flash(f"已保存 {edit_asin} 的备注。")
                st.rerun()
            confirm = s2.checkbox("确认移出所选竞品（下一轮起不再抓取，历史保留）", key=f"pool_confirm_{edit_asin}")
            if s2.button("移出竞品池", key=f"pool_remove_{edit_asin}", disabled=not confirm):
                if repo.remove_from_pool(edit_asin):
                    _flash(f"已移出竞品池：{edit_asin}。历史观察仍保留；重新加入可恢复跟踪。")
                    st.rerun()
    st.caption(
        "字段口径：价格/促销/评分/评价数/库存/店铺/商品页 BSR 来自商品页观察；当前榜单名次来自最近已发布快照。"
        "商品页 BSR 是商品详情页给出的类目排名（可能为 50 左右等，与 Top100 榜单名次不同）。"
        "「掉出 Top100」仅表示最近完整快照中未上榜，不等于滞销。"
    )


# --------------------------------------------------------------------------- types
def _page_types(repo: Repository, settings: Settings, paths: AppPaths, taxonomy: Taxonomy | None) -> None:
    st.title("类型分析")
    st.caption("把周内上榜商品按形态、材质、风格、功能、尺寸分组，观察哪些浴帘类型正在进场。")
    _render_flash()
    if q.latest_published_run(repo) is None:
        _no_data_message()
        return
    week = _week_selector(repo, settings, key="types_week")
    rows = q.week_items(repo, settings, taxonomy, week)
    categories = list(dict.fromkeys(r["category_name"] for r in rows))
    f1, f2, f3 = st.columns([1.2, 1.4, 1.4])
    category = f1.radio(
        "类目",
        ["__all__"] + categories,
        horizontal=True,
        key="types_category",
        format_func=lambda c: "全部类目" if c == "__all__" else c,
    )
    scope = f2.radio(
        "榜单类型",
        ["__all__", "new_releases", "bestsellers"],
        horizontal=True,
        key="types_scope",
        format_func=lambda s: {"__all__": "全部", "new_releases": "新品榜", "bestsellers": "热销榜"}.get(s, s),
    )
    dedupe = f3.checkbox("按 ASIN 去重（同一商品跨双榜只算一次）", value=True, key="types_dedupe")
    scoped = [
        r
        for r in rows
        if (category == "__all__" or r["category_name"] == category)
        and (scope == "__all__" or r["board_type"] == scope)
    ]
    if dedupe:
        seen = set()
        unique = []
        for r in scoped:
            if r["asin"] in seen:
                continue
            seen.add(r["asin"])
            unique.append(r)
    else:
        unique = scoped
    if not unique:
        st.info("所选范围内没有上榜商品。")
        return
    k = st.columns(4)
    k[0].metric("商品数", len(unique), help="按当前去重设置")
    labeled = sum(1 for r in unique if any(r.get("labels", {}).get(d) for d in DIM_ORDER))
    k[1].metric("已打标商品", labeled)
    k[2].metric("新品 + 回榜", sum(1 for r in unique if r["status"] in {"new", "reentry"}))
    k[3].metric("跨双榜商品", sum(1 for r in unique if r.get("boards_all_count", 0) > 1))
    if labeled == 0:
        st.info("这一周的商品还没有分类标签（可能商品页画像尚未抓到标题，或规则尚未生效）。")

    dim = st.radio(
        "分析维度（标签可多选时一个商品会计入多个标签）",
        options=DIM_ORDER,
        horizontal=True,
        key="types_dim",
        format_func=lambda d: DIM_LABELS.get(d, d),
    )
    stats: dict[str, dict[str, Any]] = {}
    unlabeled_key = f"（未标注）"
    for r in unique:
        codes = r.get("labels", {}).get(dim) or []
        if not codes:
            codes = [unlabeled_key]
        for code in codes:
            name = unlabeled_key if code == unlabeled_key else _label_name(taxonomy, dim, code)
            ent = stats.setdefault(
                name,
                {"标签": name, "商品数": 0, "新品": 0, "回榜": 0, "其他状态": 0, "价格合计": 0, "有价数": 0, "示例": ""},
            )
            ent["商品数"] += 1
            if r["status"] == "new":
                ent["新品"] += 1
            elif r["status"] == "reentry":
                ent["回榜"] += 1
            else:
                ent["其他状态"] += 1
            if r.get("price_minor") is not None:
                ent["价格合计"] += int(r["price_minor"])
                ent["有价数"] += 1
            if not ent["示例"]:
                ent["示例"] = r["asin"]
    records = []
    total = len(unique)
    for ent in sorted(stats.values(), key=lambda e: (-e["商品数"], e["标签"])):
        records.append(
            {
                "标签": ent["标签"],
                "商品数": ent["商品数"],
                "占比": round(ent["商品数"] / total * 100, 1) if total else 0.0,
                "新品": ent["新品"],
                "回榜": ent["回榜"],
                "其他状态": ent["其他状态"],
                "平均价格": round(ent["价格合计"] / ent["有价数"] / 100, 2) if ent["有价数"] else None,
                "示例 ASIN": ent["示例"],
            }
        )
    stats_df = pd.DataFrame(records)
    try:
        st.bar_chart(stats_df.set_index("标签")["商品数"], width="stretch")
    except Exception as exc:
        st.caption(f"图表暂不可用：{type(exc).__name__}: {exc}")
    show_df = stats_df.copy()
    show_df["占比"] = show_df["占比"].map(lambda x: f"{x:.1f}%")
    show_df["平均价格"] = show_df["平均价格"].map(lambda x: "—" if pd.isna(x) else f"${x:.2f}")
    st.dataframe(show_df, hide_index=True, width="stretch", height=min(600, 42 + 35 * len(show_df)))
    st.caption(
        f"统计口径：{DIM_LABELS.get(dim, dim)}，范围 {len(unique)} 个商品（{'按 ASIN 去重' if dedupe else '按榜单行计数'}）；"
        "形态/材质/尺寸为单选，风格/功能可多选，因此多选标签的商品数之和可能大于商品总数。"
        "新品/回榜数量在历史不足时会是 0，不会被误当成正式新品。"
    )

    if dim == "form":
        st.markdown("##### 形态 × 风格交叉（各取商品首个标签；仅作类型结构参考）")
        pair_counts: dict[tuple[str, str], int] = {}
        for r in unique:
            f_names = _labels_names(r, taxonomy, "form") or ["（未标注）"]
            s_names = _labels_names(r, taxonomy, "style") or ["（未标注）"]
            pair = (f_names[0], s_names[0])
            pair_counts[pair] = pair_counts.get(pair, 0) + 1
        forms = sorted({p[0] for p in pair_counts})
        styles = sorted({p[1] for p in pair_counts})
        ctab = pd.DataFrame(0, index=forms, columns=styles, dtype=int)
        for (fname, sname), n in pair_counts.items():
            ctab.loc[fname, sname] = n
        st.dataframe(ctab, width="stretch")
    with st.expander("查看本周分类规则与标签含义", expanded=False):
        st.markdown(
            "- **形态**：单帘 / 帘+衬里套装 / 仅衬里 / 浴室多件套 / 挂钩配件 / 未知。\n"
            "- **材质/工艺**：华夫格、绗缝、雪尼尔、竹、缎面、亚麻、纱、网、PEVA、棉、涤纶、PVC/TPU 等。\n"
            "- **风格/主题**：纯色、条纹几何、花卉植物、海岸热带、卡通儿童、波西米亚农舍、复古、轻奢现代、节日等。\n"
            "- **功能**：免挂钩/无环、按扣衬里、网眼窗、加重下摆磁铁、防水拒水、速干、可洗、含挂钩、透明窗、收纳袋、防霉等。\n"
            "- **尺寸**：72x72 标准、72x75 宽、72x78 长、72x84 加长、108x72 加宽、48x72 小窗等。\n\n"
            "规则是英文标题关键词启发式；无法识别的会标「未知 / 未标注」，建议结合人工校正。"
        )


# --------------------------------------------------------------------------- data & settings
def _page_data(repo: Repository, settings: Settings, paths: AppPaths, taxonomy: Taxonomy | None, taxonomy_error: str | None) -> None:
    st.title("数据与设置")
    st.caption("本机数据位置、备份、刷新历史、后台日志、分类字典与软件更新。")
    _render_flash()
    tab1, tab2, tab3, tab4 = st.tabs(["🗂 数据与备份", "📜 刷新历史与日志", "📚 分类字典", "软件更新"])
    with tab1:
        latest = q.latest_published_run(repo)
        raw_count = repo.conn.execute("SELECT COUNT(*) AS n FROM raw_pages").fetchone()["n"]
        pub_dates = repo.published_report_dates()
        m = st.columns(4)
        m[0].metric("数据库大小", f"{db_size_bytes(paths.db_path) / 1024 / 1024:.2f} MB")
        m[1].metric("已发布采集日", len(pub_dates))
        m[2].metric("原始页面记录", int(raw_count))
        m[3].metric("竞品池", len(repo.list_pool_asins()))
        st.markdown("##### 文件位置")
        st.code(
            f"项目根目录: {paths.root}\n数据库: {paths.db_path}\n原始页面: {paths.raw_dir}\n"
            f"备份: {paths.backups_dir}\n日志: {paths.logs_dir}\n导出: {paths.exports_dir}\n"
            f"分类规则: {paths.taxonomy_file}",
            language="text",
        )
        st.markdown("##### 当前配置（只读；修改请编辑 `config/settings.yaml` / `config/boards.yaml` 后重启页面）")
        cfg_rows = []
        for b in settings.boards:
            cfg_rows.append(
                {
                    "榜单": b.display_name,
                    "id": b.id,
                    "类目": b.category_name,
                    "榜单类型": b.board_label,
                    "节点": b.category_node,
                    "每页/总条数": f"{b.expected_pages} 页 / {b.expected_items} 条",
                }
            )
        st.dataframe(pd.DataFrame(cfg_rows), hide_index=True, width="stretch")
        st.caption(
            f"服务站点 {settings.marketplace} · 报告时区 {settings.report_tz}（采集日按此划分）· "
            f"周度：回看 {settings.weekly.lookback_days} 天 / 历史门槛 {settings.weekly.history_min_days} 天 / 上周门槛 {settings.weekly.prev_week_min_days} 天 · "
            f"刷新：榜单间隔 {settings.refresh.board_min_interval_ms} ms，商品间隔 {settings.refresh.product_min_interval_ms} ms，重试 {settings.refresh.board_retries}/{settings.refresh.product_retries}。"
        )
        st.markdown("##### 备份")
        if st.button("立即备份数据库", key="data_backup_btn"):
            try:
                result = backup_database(paths, keep=settings.retention.backup_keep)
                _flash(f"已生成备份：{result}" if result else "数据库文件不存在，未备份。")
                st.rerun()
            except Exception as exc:
                st.error(f"备份失败：{type(exc).__name__}: {exc}")
        backups = sorted(paths.backups_dir.glob("rankwatch-*.db"), key=lambda p: p.stat().st_mtime, reverse=True) if paths.backups_dir.exists() else []
        if backups:
            bdf = pd.DataFrame(
                [
                    {
                        "文件": p.name,
                        "大小": f"{p.stat().st_size / 1024 / 1024:.2f} MB",
                        "备份时间": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    for p in backups
                ]
            )
            st.dataframe(bdf, hide_index=True, width="stretch")
        else:
            st.caption("还没有备份。每次成功发布后会自动备份；保留最近 " + str(settings.retention.backup_keep) + " 份。")
        st.caption("备份为 SQLite 在线一致性快照；恢复时关闭页面与刷新进程，用备份文件替换 data/rankwatch.db 后重新启动。")

    with tab2:
        runs = repo.list_runs(limit=30)
        if runs:
            run_rows = []
            for r in runs:
                run_rows.append(
                    {
                        "轮次": f"#{r['id']}",
                        "状态": {"published": "已发布", "failed": "失败", "running": "进行中", "interrupted": "已中断"}.get(r["status"], r["status"]),
                        "采集日": r.get("report_date"),
                        "覆盖": _coverage_status_text(r.get("coverage_status")),
                        "开始": q.format_local(r.get("started_at") or r.get("created_at"), settings),
                        "结束": q.format_local(r.get("finished_at"), settings),
                        "错误摘要": _short(r.get("error_summary") or "", 80),
                    }
                )
            st.dataframe(pd.DataFrame(run_rows), hide_index=True, width="stretch")
        else:
            st.info("尚无刷新记录。")
        st.markdown("##### 后台刷新日志")
        log_files = sorted(paths.logs_dir.glob("refresh-run-*.log"), key=lambda p: p.stat().st_mtime, reverse=True) if paths.logs_dir.exists() else []
        if log_files:
            log_names = [p.name for p in log_files]
            sel_name = st.selectbox("选择日志文件", options=log_names, key="log_file_select")
            log_path = paths.logs_dir / sel_name
            text = _tail(log_path, 120)
            st.code(text or "（日志为空）", language="text")
            st.download_button(
                "⬇️ 下载该日志",
                data=log_path.read_bytes(),
                file_name=sel_name,
                mime="text/plain",
                key="log_download",
            )
        else:
            st.caption("还没有日志文件。日志位于 `data/logs/`，文件名 refresh-run-<轮次>.log。")
        st.caption("日志由后台刷新子进程写入；包含抓取阶段和轮次摘要，不包含 cookie 或账号信息。")

    with tab3:
        if taxonomy_error:
            st.error(f"分类规则加载失败：{taxonomy_error}")
        if taxonomy is not None:
            st.markdown(f"**分类词典版本 {taxonomy.version}** · 来源 `{taxonomy.source}`")
            dim_rows = []
            for ddef in taxonomy.dimensions():
                for spec in ddef.labels:
                    dim_rows.append(
                        {
                            "维度": ddef.name,
                            "key": ddef.key,
                            "标签": spec.name,
                            "label": spec.key,
                            "规则数": len(spec.patterns),
                        }
                    )
            tdf = pd.DataFrame(dim_rows)
            st.dataframe(tdf, hide_index=True, width="stretch", height=520)
            st.caption(
                "规则在 `config/taxonomy.yaml` 中维护；新增关键词或改标签后重启页面生效。"
                "所有规则为英文标题正则匹配；同一维度有顺序优先级（单选取首个命中，多选保留全部命中）。"
                "标签为「未知」「未标注」时表示标题无足够关键词，并非抓取失败。"
            )
        else:
            st.caption("分类规则未加载，无法展示。")

    with tab4:
        update_ui.render_update_panel(repo=repo, current_version=__version__)


# --------------------------------------------------------------------------- app
def _open_ui_connection(paths: AppPaths):
    if not paths.db_path.exists():
        init_db(paths.db_path)
    conn = connect(paths.db_path)
    if get_schema_version(conn) == 0:
        conn.close()
        init_db(paths.db_path)
        conn = connect(paths.db_path)
    return conn


def main() -> None:
    st.set_page_config(page_title="浴帘榜单研究台", page_icon="🛁", layout="wide", initial_sidebar_state="expanded")
    paths = resolve_paths()
    settings = load_settings(paths.root)
    paths.ensure_dirs()
    conn = _open_ui_connection(paths)
    repo = Repository(conn)
    taxonomy: Taxonomy | None = None
    taxonomy_error: str | None = None
    try:
        try:
            taxonomy = load_taxonomy(paths.taxonomy_file)
        except Exception as exc:
            taxonomy_error = f"{type(exc).__name__}: {exc}"
        worker.reconcile_stale_runs(repo)
        page = _sidebar(repo, settings)
        if taxonomy is None:
            st.warning("分类规则未加载，自动打标不可用；请检查 config/taxonomy.yaml。" + (f"（{taxonomy_error}）" if taxonomy_error else ""))
        if page == PAGE_HOME:
            _page_home(repo, settings, paths, taxonomy)
        elif page == PAGE_WEEKLY:
            _page_weekly(repo, settings, paths, taxonomy)
        elif page == PAGE_BOARD:
            _page_detail(repo, settings, paths, taxonomy)
        elif page == PAGE_CANDIDATES:
            _page_candidates(repo, settings, paths, taxonomy)
        elif page == PAGE_POOL:
            _page_pool(repo, settings, paths, taxonomy)
        elif page == PAGE_TYPES:
            _page_types(repo, settings, paths, taxonomy)
        elif page == PAGE_DATA:
            _page_data(repo, settings, paths, taxonomy, taxonomy_error)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
