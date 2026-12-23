"""数据维护任务：按当前 taxonomy 重分类已存商品（v0.3.0 数据兼容）。

背景
----
v0.2 的分类标签是在“刷新时”写入 ``product_labels`` 的。升级后 taxonomy 规则可能
变化（版本号变化），但旧商品不会重新上榜单，标签就会停留在旧口径；只补缺失标签
也不足以让旧标签跟上新规则。本模块提供两个维护入口：

* :func:`reclassify_all` —— 按当前 taxonomy 重新分类**所有有标题的商品**
  （``products`` 是全部已知 ASIN 的全集，含候选/竞品），替换其自动标签。
  已有手动锁定（``locked=1``）的维度原样保留，由
  :meth:`Repository.save_auto_labels` 在事务内跳过；旧 taxonomy 版本的标签行
  不会被删除（按版本保留历史）。
* :func:`ensure_taxonomy_applied` —— 启动时调用的幂等包装：读取 ``app_state`` 的
  ``taxonomy_applied_version``；与当前 ``taxonomy.version`` 相同则什么都不做，
  否则（首次运行或版本变化）全量重分类，成功后把版本写入 ``app_state``。

两个函数都**不自行开启外层事务**：每个商品的替换由 ``save_auto_labels`` 各自
一个事务完成；单个商品分类/落库失败只记入 ``failed``/``errors`` 并继续处理其余
商品，不中断整批（与刷新流程对分类异常的处理口径一致）。``ensure_taxonomy_applied``
仅在 ``failed == 0`` 时记录 ``taxonomy_applied_version``，因此部分失败时下次启动
会再次全量重分类，不会把未完成的迁移标记为完成。

返回的统计 dict（``reclassify_all`` / ``ensure_taxonomy_applied`` 共有键）
----------------------------------------------------------------------------
``taxonomy_version``   本次使用的分类版本
``total``              有非空标题、纳入遍历的商品数（products.title 缺失时回退 product_profiles.title）
``processed``          本次实际重分类并写入的商品数
``skipped``            only_missing=True 时因“已有自动标签”而跳过的商品数
``skipped_no_title``   products 中没有任何可用标题（未被遍历）的商品数
``labels_written``     本次写入的自动标签行数
``locked_dimensions``  本次处理商品中被锁定并保留的维度数（跨商品累计）
``failed``             分类或落库失败的商品数
``errors``             失败明细 ``[{"asin": ..., "error": "Type: message"}]``（最多 :data:`MAX_ERRORS` 条）
``errors_truncated``   是否还有未列出的失败明细
``only_missing``       是否只补缺失
``updated_at``         本次写入标签使用的 UTC 时间

``ensure_taxonomy_applied`` 额外返回：
``previous_version``   迁移前记录的版本（从未记录为 None）
``applied``            本次是否执行了全量重分类
``noop``               True 表示版本已是最新、本次什么都没做
``reason``             ``"first_run"`` / ``"version_changed"`` / ``"up_to_date"``
``recorded``           是否已把当前版本写入 ``app_state.taxonomy_applied_version``
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .repository import Repository
from .taxonomy import Taxonomy
from .timeutil import to_iso, utc_now_iso

__all__ = [
    "MAX_ERRORS",
    "TAXONOMY_APPLIED_KEY",
    "ensure_taxonomy_applied",
    "reclassify_all",
    "taxonomy_applied_version",
]

#: ``app_state`` 中记录“已按哪个 taxonomy 版本完成全量重分类”的键。
TAXONOMY_APPLIED_KEY = "taxonomy_applied_version"

#: 统计里最多保留的失败明细条数（``failed`` 仍为完整计数）。
MAX_ERRORS = 20


def _timestamp(now: str | datetime | None) -> str:
    if now is None:
        return utc_now_iso()
    if isinstance(now, datetime):
        return to_iso(now)
    return str(now)


def _taxonomy_hits(taxonomy: Taxonomy, title: str) -> list[dict[str, Any]]:
    """把 taxonomy 命中转成 ``Repository.save_auto_labels`` 需要的 dict 列表。

    口径与 ``RefreshService._taxonomy_hits`` 一致：method 固定 ``rule``，
    evidence 保留原标题中的实际匹配文本（unknown 兜底为 None，落库为 ``[]``）。
    """
    hits: list[dict[str, Any]] = []
    for dimension, dim_hits in (taxonomy.classify(title) or {}).items():
        for hit in dim_hits:
            hits.append(
                {
                    "dimension": dimension,
                    "label": hit.label,
                    "is_primary": bool(hit.is_primary),
                    "confidence": float(hit.confidence),
                    "method": "rule",
                    "evidence": hit.evidence,
                }
            )
    return hits


def _base_stats(
    taxonomy_version: str,
    *,
    total: int,
    skipped_no_title: int,
    only_missing: bool,
    updated_at: str,
) -> dict[str, Any]:
    return {
        "taxonomy_version": taxonomy_version,
        "total": total,
        "processed": 0,
        "skipped": 0,
        "skipped_no_title": skipped_no_title,
        "labels_written": 0,
        "locked_dimensions": 0,
        "failed": 0,
        "errors": [],
        "errors_truncated": False,
        "only_missing": bool(only_missing),
        "updated_at": updated_at,
    }


def reclassify_all(
    repo: Repository,
    taxonomy: Taxonomy,
    *,
    only_missing: bool = False,
    now: str | datetime | None = None,
) -> dict[str, Any]:
    """按当前 taxonomy 重新分类所有有标题的商品，返回统计 dict。

    Args:
        repo: 已初始化的仓储（只使用其公开方法）。
        taxonomy: 当前分类规则；标签写入 ``taxonomy.version`` 对应的版本行。
        only_missing: ``False``（默认）重写全部有标题商品的自动标签；
            ``True`` 只处理“当前版本没有任何自动标签（locked=0）”的商品，
            已有自动标签的商品整条跳过（哪怕其标签是旧口径，也不在补齐范围内）。
            手动锁定不视为“已有自动标签”：只有锁定维度的商品仍会被补上其余维度的自动标签。
        now: 写入标签使用的 UTC 时间字符串（测试可注入）；None 用当前时间。

    Returns:
        统计 dict，键见模块 docstring。单个商品失败不抛出，计入 ``failed``/``errors``。
    """
    ts = _timestamp(now)
    version = str(taxonomy.version)
    titled = repo.list_titled_products()
    total_products = repo.count_products()
    stats = _base_stats(
        version,
        total=len(titled),
        skipped_no_title=max(0, total_products - len(titled)),
        only_missing=only_missing,
        updated_at=ts,
    )
    existing_auto: set[str] = (
        repo.list_labeled_asins(version, auto_only=True) if only_missing else set()
    )

    for item in titled:
        asin = str(item["asin"])
        title = str(item["title"])
        if only_missing and asin in existing_auto:
            stats["skipped"] += 1
            continue
        try:
            locked = repo.list_locked_dimensions(asin, version)
            hits = _taxonomy_hits(taxonomy, title)
            written = repo.save_auto_labels(asin, version, hits, updated_at=ts)
        except Exception as exc:  # noqa: BLE001 - 单个商品失败不阻断整批维护
            stats["failed"] += 1
            if len(stats["errors"]) < MAX_ERRORS:
                stats["errors"].append({"asin": asin, "error": f"{type(exc).__name__}: {exc}"})
            else:
                stats["errors_truncated"] = True
            continue
        stats["processed"] += 1
        stats["labels_written"] += int(written)
        stats["locked_dimensions"] += len(locked)
    return stats


def taxonomy_applied_version(repo: Repository) -> str | None:
    """读取 ``app_state.taxonomy_applied_version``；未记录（或为空）返回 None。"""
    raw = repo.get_state(TAXONOMY_APPLIED_KEY)
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def ensure_taxonomy_applied(
    repo: Repository,
    taxonomy: Taxonomy,
    *,
    now: str | datetime | None = None,
) -> dict[str, Any]:
    """确保当前 taxonomy 版本已应用到全部有标题商品（启动时幂等调用）。

    * ``app_state.taxonomy_applied_version == taxonomy.version``：什么都不做
      （``noop=True``、``applied=False``），不会改写任何标签或时间戳；
    * 否则：执行一次全量 :func:`reclassify_all`（``only_missing=False``），
      成功后记录版本（``recorded=True``）。全部商品成功才记录；有失败时
      ``recorded=False``，下次调用会重新全量重分类。

    Returns:
        统计 dict，键见模块 docstring（含 ``previous_version`` / ``applied`` /
        ``noop`` / ``reason`` / ``recorded`` 及 reclassify 的全部统计键）。
    """
    version = str(taxonomy.version).strip()
    if not version:
        raise ValueError("taxonomy.version 不能为空")
    ts = _timestamp(now)
    previous = taxonomy_applied_version(repo)
    result: dict[str, Any] = {
        "taxonomy_version": version,
        "previous_version": previous,
        "applied": False,
        "noop": True,
        "reason": "up_to_date",
        "recorded": False,
    }
    if previous == version:
        titled = repo.list_titled_products()
        total_products = repo.count_products()
        result.update(
            _base_stats(
                version,
                total=len(titled),
                skipped_no_title=max(0, total_products - len(titled)),
                only_missing=False,
                updated_at=ts,
            )
        )
        return result

    stats = reclassify_all(repo, taxonomy, only_missing=False, now=ts)
    recorded = int(stats.get("failed", 0)) == 0
    if recorded:
        repo.set_state(TAXONOMY_APPLIED_KEY, version)
    result.update(stats)
    result.update(
        {
            "applied": True,
            "noop": False,
            "reason": "first_run" if previous is None else "version_changed",
            "recorded": recorded,
        }
    )
    return result
