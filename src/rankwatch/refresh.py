"""手动刷新状态机。

核心规则（见架构文档 §5）：

1. 用户点击是唯一触发方式；没有后台调度。
2. 第一段：4 个榜单（每个 2 页）。任一榜单失败/被拦截 → 本轮 failed，不发布。
3. 榜单全部通过后，补候选画像（软目标），并刷新本轮开始时落在竞品池快照中的
   全部 ASIN（硬目标）。任一竞品池目标失败/被拦截 → 本轮 failed，不发布。
4. 候选画像失败不阻塞发布；因拦截提前结束时，剩余候选标记 skipped，下一轮重试。
5. 所有目标成功项直接按 run_id 落在 staging 表；只有 publish_run 成功那一刻，
   app_state.published_run_id 才切换，因此未完成的尝试不会污染对外视图。
6. 失败/中断后可继续本轮：已 ok 的目标永不重抓，只补 pending/failed 目标；
   候选目标在第一段榜单全部通过后按本轮 staging 快照补建，续跑时不会重复补建。

约束：同一时刻只允许一个刷新 worker（由 prepare_refresh / 启动时
interrupt_stale_runs + UI 轮询保证）；每次 HTTP 请求前按配置等待礼貌间隔；
遇到验证码/机器人拦截页立即停止后续请求并留待用户继续。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Protocol

from .config import BoardConfig, Settings
from .gate import BoardGateError, validate_board_pages
from .models import ParseError, ParsedBoardPage, ParsedProduct
from .parsers import parse_board_page, parse_product_page
from .repository import Repository
from .sources import (
    BlockedError,
    Fetcher,
    FetchError,
    FetchResult,
    HttpFetcher,
    NotFoundFetchError,
)
from .taxonomy import Taxonomy
from .timeutil import report_date_for, utc_now, utc_now_iso


PRODUCT_URL = "https://www.amazon.com/dp/{asin}"
ProgressCallback = Callable[[dict[str, Any]], None]
SleepFn = Callable[[float], None]


class RefreshError(RuntimeError):
    """刷新流程的配置/结构性错误（不是单目标网络失败）。"""


class RefreshService:
    """单进程串行刷新服务；CLI 与 UI worker 都通过它驱动同一状态机。"""

    def __init__(
        self,
        repo: Repository,
        settings: Settings,
        *,
        fetcher: Fetcher | None = None,
        taxonomy: Taxonomy | None = None,
        taxonomy_path: Any | None = None,
        sleep_fn: SleepFn = time.sleep,
    ):
        self.repo = repo
        self.settings = settings
        self._owns_fetcher = fetcher is None
        self.fetcher = fetcher or HttpFetcher(timeout_s=settings.refresh.http_timeout_s)
        self.taxonomy = taxonomy if taxonomy is not None else Taxonomy.from_file(taxonomy_path)
        self._sleep_fn = sleep_fn
        self._stop_reason: str | None = None
        self._progress_cb: ProgressCallback | None = None

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        if self._owns_fetcher and hasattr(self.fetcher, "close"):
            self.fetcher.close()

    def __enter__(self) -> "RefreshService":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------ planning
    def prepare_refresh(self, *, force_new: bool = False) -> int:
        """准备一次刷新，返回 run_id。

        * 已有 running 轮次：直接返回（不重复启动 worker）。
        * 最近一轮为 failed/interrupted 且未强制重开：返回原 run_id（继续本轮）。
        * 最近一轮已发布或强制重开：新建 run + 固定本轮榜单目标与竞品池目标快照。

        注意：池成员在运行中变更不会影响本轮目标集；题述“加入/移出下一轮生效”
        由这里的创建时快照保证。
        """
        repo = self.repo
        running = repo.get_latest_running_run()
        if running is not None:
            return int(running["id"])
        latest = repo.get_latest_run()
        if latest is not None and latest["status"] in {"failed", "interrupted"} and not force_new:
            return int(latest["id"])

        now = utc_now()
        started_at = (
            now.isoformat(timespec="seconds").replace("+00:00", "Z")
            if now.tzinfo is not None
            else utc_now_iso()
        )
        report_date = report_date_for(now, self.settings.report_tz)
        run_id = repo.create_run(report_date, trigger_kind="manual", started_at=started_at)
        targets: list[dict[str, Any]] = [
            {"kind": "board", "board_id": board.id, "required": True}
            for board in self.settings.boards
        ]
        targets.extend(
            {"kind": "pool_asin", "asin": asin, "required": True}
            for asin in repo.list_pool_asins()
        )
        repo.add_targets(run_id, targets)
        return run_id

    def run_refresh(
        self,
        *,
        force_new: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        run_id = self.prepare_refresh(force_new=force_new)
        return self.execute_run(run_id, progress_cb=progress_cb)

    # ------------------------------------------------------------------ execution
    def execute_run(
        self, run_id: int, *, progress_cb: ProgressCallback | None = None
    ) -> dict[str, Any]:
        """执行（或继续）一轮刷新并返回 summary。"""
        repo = self.repo
        run = repo.get_run(run_id)
        if run is None:
            raise KeyError(f"run 不存在: {run_id}")
        if run["status"] == "published":
            return self.get_summary(run_id)
        if run["status"] not in {"running", "failed", "interrupted"}:
            raise RefreshError(f"当前 run 状态不可执行: {run['status']}")

        self._stop_reason = None
        self._progress_cb = progress_cb
        repo.resume_run(run_id)
        try:
            return self._execute(run_id)
        except KeyboardInterrupt:
            repo.set_run_status(run_id, "interrupted", error_summary="用户中断，本轮可继续")
            raise
        except Exception as exc:
            # 结构性异常（DB 错误、配置不一致等）：显式失败，避免留下假 running。
            repo.fail_run(run_id, _short_error(exc, 1800))
            raise
        finally:
            self._progress_cb = None
            self._stop_reason = None

    def _execute(self, run_id: int) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise RefreshError(f"run 不存在: {run_id}")

        # 第一段：四榜。只有全部 ok 才进入第二段。
        self._run_boards(run)
        if any(t["status"] != "ok" for t in self.repo.get_targets(run_id, kind="board")):
            return self._finalize_failed(run_id)

        # 榜单全部 ok 后：补建候选画像软目标（幂等；续跑时不会重复补建）。
        self._ensure_stage2_targets(run)

        # 第二段：竞品池全量（硬目标）→ 候选画像（软目标）。
        # 顺序先池后候选：即使候选阶段很长/被拦截，核心竞品数据已先完成。
        self._run_products(run, self.repo.get_targets(run_id, kind="pool_asin"))
        if any(t["status"] != "ok" for t in self.repo.get_targets(run_id, kind="pool_asin")):
            return self._finalize_failed(run_id)

        self._run_products(run, self.repo.get_targets(run_id, kind="candidate_profile"))
        return self._finalize_published(run_id)

    # ------------------------------------------------------------------ boards
    def _run_boards(self, run: dict[str, Any]) -> None:
        run_id = int(run["id"])
        for target in self.repo.get_targets(run_id, kind="board"):
            if target["status"] not in {"pending", "failed"}:
                continue
            if self._stop_reason:
                break
            attempts = int(target["attempts"]) + 1
            try:
                board = self.settings.board(target["board_id"])
                self._attempt_board(run, board)
            except BlockedError as exc:
                self._mark_failed(target, attempts, exc)
                self._stop_reason = _stop_message(exc)
                self._emit()
                break
            except Exception as exc:  # 单榜失败：记录后继续其它榜（拦截除外）
                self._mark_failed(target, attempts, exc)
                self._emit()
                continue
            self.repo.mark_target(
                run_id, target["target_key"], "ok", attempts=attempts, error=None
            )
            self._emit()

    def _attempt_board(self, run: dict[str, Any], board: BoardConfig) -> None:
        run_id = int(run["id"])
        refresh = self.settings.refresh
        pages: dict[int, ParsedBoardPage] = {}
        for page_no in range(1, board.expected_pages + 1):
            url = board.page_url_for(page_no)
            result = self._fetch_with_retries(
                url,
                purpose=f"board:{board.id}",
                retries=refresh.board_retries,
                min_interval_s=refresh.board_min_interval_ms / 1000.0,
            )
            self.repo.save_raw_page(
                run_id,
                source_url=url,
                page_type="board",
                body=result.content,
                fetched_at=result.fetched_at or utc_now_iso(),
                board_id=board.id,
                page_no=page_no,
                http_status=result.status_code,
                content_type=result.content_type,
                fetch_source=result.source or "http",
            )
            page = parse_board_page(result.content, board_id=board.id, page_no=page_no)
            if page.page_no != page_no:
                raise RefreshError(
                    f"榜单 {board.id} 第 {page_no} 页解析结果页码为 {page.page_no}"
                )
            pages[page_no] = page

        validation = validate_board_pages(board, pages)
        if not validation.ok:
            raise BoardGateError(board.id, validation.issues)

        parser_version = next(iter(pages.values())).parser_version if pages else "board-zg-v1"
        captured_at = utc_now_iso()
        snapshot_id = self.repo.save_snapshot(
            run_id,
            board.id,
            captured_at=captured_at,
            report_date=run["report_date"],
            pages_ok=len(pages),
            items=validation.items,
            parser_version=parser_version,
            field_coverage=validation.field_coverage,
            warnings=validation.warnings,
        )
        # 卡片标题只用于“尚无任何自动标签”的商品兜底；商品页完整标题才是权威。
        for item in validation.items:
            title = item.get("title")
            asin = str(item["asin"])
            if title:
                self._apply_labels_if_missing(asin, str(title), at=captured_at)
        _ = snapshot_id

    # ------------------------------------------------------------------ products
    def _run_products(self, run: dict[str, Any], targets: list[dict[str, Any]]) -> None:
        run_id = int(run["id"])
        for target in targets:
            if target["status"] not in {"pending", "failed"}:
                continue
            if self._stop_reason:
                break
            asin = str(target["asin"])
            attempts = int(target["attempts"]) + 1
            try:
                self._attempt_product(run, asin)
            except BlockedError as exc:
                self._mark_failed(target, attempts, exc)
                self._stop_reason = _stop_message(exc)
                self._emit()
                break
            except Exception as exc:
                error = _short_error(exc, 800)
                self._mark_failed(target, attempts, exc)
                try:
                    self.repo.record_profile_failure(
                        asin, run_id=run_id, error=error, at=utc_now_iso()
                    )
                except Exception:
                    # 画像失败记录不掩盖目标失败本身；目标 last_error 已保存。
                    pass
                self._emit()
                continue
            self.repo.mark_target(
                run_id, target["target_key"], "ok", attempts=attempts, error=None
            )
            self._emit()

    def _attempt_product(self, run: dict[str, Any], asin: str) -> None:
        """抓取一个商品页并落库。可重试失败抛异常；404/页面不存在是 terminal 成功。"""
        run_id = int(run["id"])
        fetched = self._fetch_and_parse_product(asin)
        now = utc_now_iso()
        report_date = run["report_date"]
        if fetched is None:
            # HTTP 404/410：没有原始页面，但这是可确认的 terminal 观察。
            self.repo.save_product_observation(
                run_id,
                asin,
                observed_at=now,
                report_date=report_date,
                outcome="not_found",
                raw_page_id=None,
                parser_version="http-404",
                warnings=["HTTP 404/410 (NotFoundFetchError)"],
            )
            return

        result, parsed = fetched
        if parsed.asin != asin:
            raise RefreshError(f"商品页 ASIN 不一致: 请求 {asin}, 解析 {parsed.asin}")
        url = result.url or PRODUCT_URL.format(asin=asin)
        raw_page_id = self.repo.save_raw_page(
            run_id,
            source_url=url,
            page_type="product",
            body=result.content,
            fetched_at=result.fetched_at or now,
            asin=asin,
            http_status=result.status_code,
            content_type=result.content_type,
            fetch_source=result.source or "http",
        )
        bsr = [entry.model_dump() for entry in parsed.bsr]
        self.repo.save_product_observation(
            run_id,
            asin,
            observed_at=now,
            report_date=report_date,
            outcome=parsed.outcome,
            raw_page_id=raw_page_id,
            title=parsed.title,
            brand=parsed.brand,
            price_minor=parsed.price_minor,
            currency=parsed.currency,
            promo_text=parsed.promo_text,
            rating=parsed.rating,
            ratings_count=parsed.ratings_count,
            in_stock=parsed.in_stock,
            seller_store_id=parsed.seller_store_id,
            seller_store_name=parsed.seller_store_name,
            brand_store_id=parsed.brand_store_id,
            brand_store_name=parsed.brand_store_name,
            bsr=bsr,
            parser_version=parsed.parser_version,
            warnings=list(parsed.warnings),
        )
        # 商品页标题是权威来源；即使本次 unavailable，只要拿到标题也刷新标签。
        if parsed.title and parsed.outcome != "not_found":
            self._apply_labels_fresh(asin, parsed.title, at=now)

    def _fetch_and_parse_product(
        self, asin: str
    ) -> tuple[FetchResult, ParsedProduct] | None:
        """返回 (FetchResult, ParsedProduct)；HTTP 404 → None；耗尽重试则抛异常。"""
        refresh = self.settings.refresh
        url = PRODUCT_URL.format(asin=asin)
        retries = int(refresh.product_retries)
        min_interval_s = refresh.product_min_interval_ms / 1000.0
        last_exc: Exception | None = None
        for i in range(retries + 1):
            self._sleep(min_interval_s)
            try:
                result = self.fetcher.fetch(url, purpose=f"product:{asin}")
            except BlockedError:
                raise
            except NotFoundFetchError:
                return None
            except FetchError as exc:
                last_exc = exc
                if i < retries:
                    self._sleep(self._backoff(i))
                    continue
                raise
            try:
                parsed = parse_product_page(result.content, requested_asin=asin)
            except ParseError as exc:
                last_exc = exc
                if i < retries:
                    self._sleep(self._backoff(i))
                    continue
                raise
            return result, parsed
        if last_exc is not None:
            raise last_exc
        raise RefreshError(f"商品 {asin} 抓取失败且没有异常信息")

    # ------------------------------------------------------------------ fetching
    def _fetch_with_retries(
        self,
        url: str,
        *,
        purpose: str,
        retries: int,
        min_interval_s: float,
    ) -> FetchResult:
        last_exc: Exception | None = None
        for i in range(retries + 1):
            self._sleep(min_interval_s)
            try:
                return self.fetcher.fetch(url, purpose=purpose)
            except BlockedError:
                raise
            except NotFoundFetchError:
                raise
            except FetchError as exc:
                last_exc = exc
                if i < retries:
                    self._sleep(self._backoff(i))
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise RefreshError(f"请求失败且没有异常信息: {url}")

    def _backoff(self, retry_index: int) -> float:
        base = self.settings.refresh.retry_backoff_base_ms / 1000.0
        cap = self.settings.refresh.retry_backoff_max_ms / 1000.0
        return max(0.0, min(base * (2 ** retry_index), cap))

    def _sleep(self, seconds: float) -> None:
        if seconds > 0:
            self._sleep_fn(seconds)

    # ------------------------------------------------------------------ stage 2 targets
    def _ensure_stage2_targets(self, run: dict[str, Any]) -> None:
        """榜单全 ok 后，按本轮 staging 快照补建候选画像目标（排除本轮池 ASIN）。"""
        run_id = int(run["id"])
        existing = self.repo.get_targets(run_id)
        board_targets = [t for t in existing if t["kind"] == "board"]
        pool_asins = {str(t["asin"]) for t in existing if t["kind"] == "pool_asin" and t["asin"]}

        new_targets: list[dict[str, Any]] = []
        seen: set[str] = set()
        for target in board_targets:
            snapshot = self.repo.get_run_snapshot(run_id, target["board_id"])
            if snapshot is None:
                raise RefreshError(f"缺少本轮榜单 staging 快照: {target['board_id']}")
            for row in self.repo.get_snapshot_observations(int(snapshot["id"])):
                asin = str(row["asin"])
                if asin in pool_asins or asin in seen:
                    continue
                seen.add(asin)
                profile = self.repo.get_profile(asin)
                if profile is not None and profile.get("status") in {"ok", "terminal"}:
                    continue
                new_targets.append(
                    {"kind": "candidate_profile", "asin": asin, "required": False}
                )
        if new_targets:
            self.repo.add_targets(run_id, new_targets)
            self._emit()

    # ------------------------------------------------------------------ finalize
    def _finalize_failed(self, run_id: int) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise RefreshError(f"run 不存在: {run_id}")
        targets = self.repo.get_targets(run_id)
        required_bad = [
            t for t in targets if t["required"] and t["status"] not in {"ok", "skipped"}
        ]
        failed = [t for t in targets if t["status"] == "failed"]

        parts: list[str] = []
        if self._stop_reason:
            parts.append(self._stop_reason)
        if required_bad:
            names = "、".join(str(t["target_key"]) for t in required_bad[:6])
            suffix = f" 等共 {len(required_bad)} 个" if len(required_bad) > 6 else ""
            parts.append(f"未完成硬目标：{names}{suffix}")
        if failed and not required_bad:
            first = failed[0]
            parts.append(f"有 {len(failed)} 个目标失败，例如 {first['target_key']}")
        if not failed and not required_bad and not self._stop_reason:
            parts.append("本轮未能完成：仍有未处理目标")
        summary = "；".join(parts)
        summary = summary[:2000] if summary else "刷新失败，请查看目标错误"
        self.repo.fail_run(run_id, summary)
        self._emit()
        return self.get_summary(run_id)

    def _finalize_published(self, run_id: int) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise RefreshError(f"run 不存在: {run_id}")
        # 若在候选阶段被拦截：剩余 pending 候选标 skipped（published 轮不再可续跑）。
        for target in self.repo.get_targets(run_id, kind="candidate_profile"):
            if target["status"] == "pending":
                self.repo.mark_target(
                    run_id,
                    target["target_key"],
                    "skipped",
                    error="本轮因拦截提前结束，候选画像下一轮自动重试",
                )

        # 二次确认硬目标全部 ok（防止 *_run_products 漏掉异常状态）。
        required_bad = [
            t
            for t in self.repo.get_targets(run_id)
            if t["required"] and t["status"] != "ok"
        ]
        if required_bad:
            return self._finalize_failed(run_id)

        weekly = self.settings.weekly
        old_dates = set(self.repo.published_report_dates())
        new_dates = old_dates | {str(run["report_date"])}
        published_days = len(new_dates)
        if published_days < 7:
            coverage_status = "first_week"
        elif published_days < weekly.history_min_days:
            coverage_status = "building"
        else:
            coverage_status = "sufficient"

        counts = self.repo.target_counts(run_id)
        by_kind = counts.get("by_kind", {})
        warnings: list[str] = []
        if self._stop_reason:
            warnings.append(f"候选画像阶段提前结束：{self._stop_reason}")
        candidate_bad = by_kind.get("candidate_profile:failed", 0) + by_kind.get(
            "candidate_profile:skipped", 0
        )
        if candidate_bad:
            warnings.append(f"候选店铺画像有 {candidate_bad} 个待补全（不阻塞发布），下一轮自动重试")

        coverage = {
            "published_days": published_days,
            "first_published_date": min(new_dates) if new_dates else str(run["report_date"]),
            "required_history_days": weekly.history_min_days,
            "lookback_days": weekly.lookback_days,
            "prev_week_min_days": weekly.prev_week_min_days,
            "board_ok": by_kind.get("board:ok", 0),
            "pool_ok": by_kind.get("pool_asin:ok", 0),
            "candidate_ok": by_kind.get("candidate_profile:ok", 0),
            "candidate_failed": by_kind.get("candidate_profile:failed", 0),
            "candidate_skipped": by_kind.get("candidate_profile:skipped", 0),
            "warnings": warnings,
            "method": "manual_refresh_by_capture_date",
            "note": "周度历史门槛按去重后的已发布采集日计算；手动刷新不保证每日有数据",
        }
        self.repo.publish_run(run_id, coverage_status=coverage_status, coverage=coverage)
        self._emit()
        return self.get_summary(run_id)

    # ------------------------------------------------------------------ labels
    def _taxonomy_hits(self, title: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for dimension, hits in self.taxonomy.classify(title).items():
            for hit in hits:
                out.append(
                    {
                        "dimension": hit.dimension,
                        "label": hit.label,
                        "is_primary": bool(hit.is_primary),
                        "confidence": float(hit.confidence),
                        "method": "rule",
                        "evidence": hit.evidence,
                    }
                )
        return out

    def _apply_labels_fresh(self, asin: str, title: str, *, at: str) -> None:
        try:
            hits = self._taxonomy_hits(title)
            if hits:
                self.repo.save_auto_labels(
                    asin, self.taxonomy.version, hits, updated_at=at
                )
        except Exception:
            # 分类是榜单/竞品核心数据之外的派生信息；分类器异常不应让刷新目标失败。
            # 未成功分类的商品在下一轮商品页观察成功时会自动重试。
            return

    def _apply_labels_if_missing(self, asin: str, title: str, *, at: str) -> None:
        try:
            if self.repo.get_labels(asin, self.taxonomy.version):
                return
            self._apply_labels_fresh(asin, title, at=at)
        except Exception:
            return

    # ------------------------------------------------------------------ summary/progress
    def get_summary(self, run_id: int) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise KeyError(f"run 不存在: {run_id}")
        targets = self.repo.get_targets(run_id)
        pending_or_failed = [
            {
                "target_key": t["target_key"],
                "kind": t["kind"],
                "status": t["status"],
                "required": bool(t["required"]),
                "last_error": t.get("last_error"),
            }
            for t in targets
            if t["status"] in {"failed", "pending"}
        ]
        return {
            "run": run,
            "counts": self.repo.target_counts(run_id),
            "failures": pending_or_failed,
            "stop_reason": self._stop_reason,
        }

    def _emit(self) -> None:
        cb = self._progress_cb
        if cb is None:
            return
        try:
            cb(self.get_summary(int(self.repo.get_latest_run()["id"])))
        except Exception:
            return

    # ------------------------------------------------------------------ target bookkeeping
    def _mark_failed(
        self, target: dict[str, Any], attempts: int, exc: BaseException
    ) -> None:
        self.repo.mark_target(
            int(target["run_id"]),
            str(target["target_key"]),
            "failed",
            attempts=attempts,
            error=_short_error(exc, 800),
        )


def _short_error(exc: BaseException, limit: int = 800) -> str:
    text = f"{type(exc).__name__}: {exc}"
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _stop_message(exc: BaseException) -> str:
    text = _short_error(exc, 500)
    return f"检测到验证码/机器人拦截页，已停止后续请求：{text}"


__all__ = ["RefreshService", "RefreshError", "PRODUCT_URL"]
