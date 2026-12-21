"""榜单完整性门禁（硬规则）。

依据定稿 §5.5：两页成功；每页恰好 50 条；第 1 页名次 1–50、第 2 页 51–100；
合并后 100 个唯一 ASIN、100 个唯一名次；ASIN 匹配 ^[A-Z0-9]{10}$。
价格/评分/评论数等可空字段不参与门禁，只记录覆盖率。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .config import BoardConfig
from .models import ParsedBoardPage


ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")


@dataclass(frozen=True)
class GateIssue:
    code: str
    message: str
    page_no: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "page_no": self.page_no}


class GateError(Exception):
    """门禁错误的基类。"""


class BoardGateError(GateError):
    def __init__(self, board_id: str, issues: Sequence[GateIssue]):
        self.board_id = board_id
        self.issues = list(issues)
        super().__init__(self.summary())

    def summary(self) -> str:
        return f"榜单 {self.board_id} 未通过完整性门禁: " + "；".join(
            f"[{issue.code}] {issue.message}" for issue in self.issues
        )


@dataclass
class BoardValidation:
    board_id: str
    issues: list[GateIssue] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    field_coverage: dict[str, Any] = field(default_factory=dict)
    per_page_counts: dict[int, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.issues


def _page_rank_range(board: BoardConfig, page_no: int) -> range:
    per_page = board.expected_items // board.expected_pages
    start = (page_no - 1) * per_page + 1
    end = page_no * per_page
    return range(start, end + 1)


def compute_field_coverage(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total = len(items)
    fields = {
        "title": lambda x: bool(x.get("title")),
        "card_price": lambda x: x.get("card_price_minor") is not None,
        "rating": lambda x: x.get("rating") is not None,
        "ratings_count": lambda x: x.get("ratings_count") is not None,
        "image": lambda x: bool(x.get("image_url")),
        "badge": lambda x: bool(x.get("badge")),
    }
    out: dict[str, Any] = {"total": total, "fields": {}}
    for name, pred in fields.items():
        present = sum(1 for item in items if pred(item))
        out["fields"][name] = {
            "present": present,
            "ratio": round(present / total, 4) if total else 0.0,
        }
    return out


def validate_board_pages(
    board: BoardConfig,
    pages: Mapping[int, ParsedBoardPage] | Sequence[ParsedBoardPage],
) -> BoardValidation:
    """校验一个榜单的解析结果；返回问题列表、合并后的 items 和覆盖率（不抛异常）。"""
    result = BoardValidation(board_id=board.id)
    if board.expected_pages <= 0 or board.expected_items <= 0:
        result.issues.append(GateIssue("config", "榜单配置 expected_pages/expected_items 必须为正"))
        return result
    if board.expected_items % board.expected_pages != 0:
        result.issues.append(GateIssue("config", "expected_items 必须能被 expected_pages 整除"))
        return result
    per_page = board.expected_items // board.expected_pages

    page_map: dict[int, ParsedBoardPage] = {}
    if isinstance(pages, Mapping):
        page_map = {int(k): v for k, v in pages.items()}
    else:
        for p in pages:
            page_map.setdefault(p.page_no, p)

    expected_page_numbers = set(range(1, board.expected_pages + 1))
    for page_no in sorted(expected_page_numbers - set(page_map)):
        result.issues.append(GateIssue("missing_page", f"缺少第 {page_no} 页", page_no))
    for page_no in sorted(set(page_map) - expected_page_numbers):
        result.issues.append(GateIssue("extra_page", f"出现多余的第 {page_no} 页", page_no))

    all_entries: list[dict[str, Any]] = []
    seen_asins: dict[str, int | None] = {}
    duplicates: list[str] = []
    for page_no in range(1, board.expected_pages + 1):
        parsed = page_map.get(page_no)
        if parsed is None:
            continue
        result.warnings.extend(f"p{page_no}: {w}" for w in parsed.warnings)
        if parsed.board_id != board.id:
            result.issues.append(
                GateIssue("board_id", f"第 {page_no} 页 board_id={parsed.board_id!r} 与预期 {board.id!r} 不符", page_no)
            )
        if parsed.page_no != page_no:
            result.issues.append(
                GateIssue("page_no", f"第 {page_no} 页解析结果 page_no={parsed.page_no} 不一致", page_no)
            )
        entries = list(parsed.entries)
        result.per_page_counts[page_no] = len(entries)
        if len(entries) != per_page:
            result.issues.append(
                GateIssue("page_count", f"第 {page_no} 页应为 {per_page} 条，实际 {len(entries)} 条", page_no)
            )
        wanted_ranks = _page_rank_range(board, page_no)
        ranks = [e.rank_no for e in entries]
        if len(ranks) != len(set(ranks)):
            result.issues.append(GateIssue("duplicate_rank", f"第 {page_no} 页存在重复名次", page_no))
        missing_ranks = sorted(set(wanted_ranks) - set(ranks))
        extra_ranks = sorted(set(ranks) - set(wanted_ranks))
        if missing_ranks:
            result.issues.append(
                GateIssue("missing_rank", f"第 {page_no} 页缺少名次 {missing_ranks}", page_no)
            )
        if extra_ranks:
            result.issues.append(
                GateIssue("unexpected_rank", f"第 {page_no} 页出现范围外名次 {extra_ranks}", page_no)
            )
        for entry in entries:
            asin = entry.asin
            if not isinstance(asin, str) or not ASIN_RE.match(asin):
                result.issues.append(GateIssue("bad_asin", f"第 {page_no} 页名次 {entry.rank_no} 的 ASIN 非法: {asin!r}", page_no))
                continue
            if asin in seen_asins:
                duplicates.append(asin)
                result.issues.append(
                    GateIssue(
                        "duplicate_asin",
                        f"ASIN {asin} 重复出现（第 {seen_asins[asin]} 页与第 {page_no} 页）",
                        page_no,
                    )
                )
            else:
                seen_asins[asin] = page_no
            card = parsed.cards.get(asin)
            item: dict[str, Any] = {
                "asin": asin,
                "rank_no": entry.rank_no,
                "title": card.title if card else None,
                "card_price_minor": card.price_minor if card else None,
                "card_price_display": None,
                "rating": card.rating if card else None,
                "ratings_count": card.ratings_count if card else None,
                "is_sponsored": False,
                "badge": None,
                "image_url": card.image_url if card else None,
            }
            all_entries.append(item)

    all_entries.sort(key=lambda item: item["rank_no"])
    result.items = all_entries
    result.field_coverage = compute_field_coverage(all_entries)
    if len(all_entries) != board.expected_items:
        result.issues.append(
            GateIssue("total_count", f"合并后应有 {board.expected_items} 条，实际 {len(all_entries)} 条")
        )
    all_ranks = [item["rank_no"] for item in all_entries]
    expected_all = set(range(1, board.expected_items + 1))
    if len(all_ranks) != len(set(all_ranks)):
        result.issues.append(GateIssue("duplicate_rank_total", "合并后存在重复名次"))
    if set(all_ranks) != expected_all:
        missing = sorted(expected_all - set(all_ranks))
        extra = sorted(set(all_ranks) - expected_all)
        if missing:
            result.issues.append(GateIssue("rank_gap", f"合并后缺少名次: {missing}"))
        if extra:
            result.issues.append(GateIssue("rank_out_of_range", f"合并后出现越界名次: {extra}"))
    if len(seen_asins) != board.expected_items:
        result.issues.append(
            GateIssue("unique_count", f"合并后应有 {board.expected_items} 个唯一 ASIN，实际 {len(seen_asins)} 个")
        )
    # 去重问题可能已多次加入，最终只保留一条 duplicate_asin 汇总，便于展示
    if duplicates:
        unique_dups = sorted(set(duplicates))
        result.issues = [
            issue for issue in result.issues if issue.code != "duplicate_asin"
        ] + [GateIssue("duplicate_asin", f"存在跨页/页内重复 ASIN: {', '.join(unique_dups)}")]
    return result


def assert_board_complete(
    board: BoardConfig,
    pages: Mapping[int, ParsedBoardPage] | Sequence[ParsedBoardPage],
) -> BoardValidation:
    validation = validate_board_pages(board, pages)
    if not validation.ok:
        raise BoardGateError(board.id, validation.issues)
    return validation
