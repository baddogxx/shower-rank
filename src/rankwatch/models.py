"""共享数据模型：解析结果、采集结果与基础错误类型。

所有模型都是纯数据对象，不访问网络或数据库。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ParseError(ValueError):
    """页面结构不符合解析契约。"""


class BoardParseError(ParseError):
    """榜单页无法解析出内嵌名次结构。"""


class ProductParseError(ParseError):
    """商品页无法解析为可用的商品观察。"""


class AsinMismatchError(ProductParseError):
    """页面中的主 ASIN 与请求的 ASIN 不一致。"""


class CardFields(BaseModel):
    """榜单卡片上可直接取得的丰富字段；都可能缺失。"""

    title: str | None = None
    price_minor: int | None = None
    currency: str | None = None
    rating: float | None = None
    ratings_count: int | None = None
    image_url: str | None = None


class RankEntry(BaseModel):
    asin: str
    rank_no: int


class ParsedBoardPage(BaseModel):
    board_id: str
    page_no: int
    entries: list[RankEntry] = Field(default_factory=list)
    cards: dict[str, CardFields] = Field(default_factory=dict)
    parser_version: str = "board-zg-v1"
    warnings: list[str] = Field(default_factory=list)


class BsrEntry(BaseModel):
    rank: int
    category: str
    category_node: str | None = None
    category_url: str | None = None


class ParsedProduct(BaseModel):
    asin: str
    outcome: Literal["ok", "unavailable", "not_found"] = "ok"
    title: str | None = None
    brand: str | None = None
    price_minor: int | None = None
    currency: str | None = None
    promo_text: str | None = None
    rating: float | None = None
    ratings_count: int | None = None
    in_stock: bool | None = None
    seller_store_id: str | None = None
    seller_store_name: str | None = None
    brand_store_id: str | None = None
    brand_store_name: str | None = None
    bsr: list[BsrEntry] = Field(default_factory=list)
    parser_version: str = "product-dp-v1"
    warnings: list[str] = Field(default_factory=list)


class WeeklyItem(BaseModel):
    """某榜某周内的一个 ASIN 的周度结果（由 weekly 引擎产出）。"""

    asin: str
    status: Literal[
        "new", "reentry", "continuing", "limited_history", "unknown_transition"
    ]
    rank_best: int
    rank_latest: int
    rank_delta_best: int | None = None
    on_days: int
    appearances: float
    day_ranks: dict[str, int] = Field(default_factory=dict)


class BoardWeekResult(BaseModel):
    board_id: str
    week_start: str  # ISO date (Monday)
    week_end: str  # ISO date (Sunday)
    week_days: list[str] = Field(default_factory=list)
    hist_days: list[str] = Field(default_factory=list)
    prev_days: list[str] = Field(default_factory=list)
    history_ok: bool = False
    prev_week_ok: bool = False
    items: dict[str, WeeklyItem] = Field(default_factory=dict)
