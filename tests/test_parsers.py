"""Parser tests: real downloaded fixtures plus small synthetic edge cases.

Only files under ``tests/fixtures`` are read; no network/database is touched.
"""
from __future__ import annotations

import html
import json
import sys
from pathlib import Path

import pytest

# Make tests runnable without an editable install, like tests/test_weekly.py.
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from rankwatch.models import (  # noqa: E402
    AsinMismatchError,
    BoardParseError,
    ProductParseError,
)
from rankwatch.parsers import (  # noqa: E402
    parse_board_page,
    parse_price,
    parse_product_page,
)

RAW = Path(__file__).resolve().parent / "fixtures"

PRODUCT_ASIN = "B0GZ497B7Q"
PRODUCT_FILE = "dp-B0GZ497B7Q.html"
SELLER_ID = "A12KZCWMTLXBTR"
BRAND_ID = "BECF0F5E-1F33-4ED1-A026-31F6DEBCAEB2"


def _read(name: str) -> str:
    return (RAW / name).read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Amount parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$31.99", (3199, "USD")),
        ("CNY\u00a0107.27", (10727, "CNY")),
        ("CNY 107.27", (10727, "CNY")),
        ("$1,299.99", (129999, "USD")),
        ("US$ 31.99", (3199, "USD")),
        ("31.99 USD", (3199, "USD")),
        ("  \u00a5 1,299.00  ", (129900, "CNY")),
        ("from $31.99", (3199, "USD")),
        # Bare amounts are still converted to minor units, with unknown currency.
        ("31.99", (3199, None)),
    ],
)
def test_parse_price_variants(raw: str, expected: tuple[int | None, str | None]) -> None:
    assert parse_price(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "not a price", "Save 10%", "$", "31.99.99"])
def test_parse_price_rejects_non_prices(raw: str) -> None:
    assert parse_price(raw) == (None, None)


# ---------------------------------------------------------------------------
# Real board fixtures
# ---------------------------------------------------------------------------

# The nine downloaded files cover eight distinct pages; bestsellers-13159327011
# and bs-sets are the same board's first page and are both checked.
BOARD_FIXTURES = [
    ("bestsellers-13159327011.html", 1, 50),
    ("bs-sets.html", 1, 50),
    ("bs-curtains.html", 1, 50),
    ("nr-sets.html", 1, 50),
    ("nr-curtains.html", 1, 50),
    ("bs-sets-pg2.html", 51, 100),
    ("bs-curtains-pg2.html", 51, 100),
    ("nr-sets-pg2.html", 51, 100),
    ("nr-curtains-pg2.html", 51, 100),
]


@pytest.mark.parametrize(("filename", "start_rank", "end_rank"), BOARD_FIXTURES)
def test_real_board_pages_have_continuous_authoritative_ranks_and_cards(
    filename: str, start_rank: int, end_rank: int
) -> None:
    page_no = 1 if start_rank == 1 else 2
    page = parse_board_page(_read(filename), board_id=filename.removesuffix(".html"), page_no=page_no)

    assert page.board_id == filename.removesuffix(".html")
    assert page.page_no == page_no
    assert page.parser_version == "board-zg-v1"
    # 50 authoritative ranks from embedded JSON, contiguous and ordered.
    assert [entry.rank_no for entry in page.entries] == list(range(start_rank, end_rank + 1))
    assert len({entry.asin for entry in page.entries}) == 50
    # The rich cards are enrichment only; the real pages each carry 30.
    assert len(page.cards) == 30
    assert set(page.cards) <= {entry.asin for entry in page.entries}
    assert page.warnings == []

    cards = list(page.cards.values())
    # Every real card has the title and image URL.
    for card in cards:
        assert card.title
        assert card.image_url and card.image_url.startswith("https://")
    # Newly-created listings genuinely have no rating/count (one New Releases
    # page has only 10 rated cards), and two new-release cards have no price;
    # absence is tolerated and must not drop the remaining card fields.
    assert sum(card.price_minor is not None for card in cards) >= 28
    assert sum(card.rating is not None for card in cards) >= 10
    assert sum(card.ratings_count is not None for card in cards) >= 10
    for card in cards:
        if card.price_minor is not None:
            assert card.currency is not None
        if card.rating is not None:
            assert 0.0 <= card.rating <= 5.0
        if card.ratings_count is not None:
            assert card.ratings_count >= 0


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("bs-sets.html", "bs-sets-pg2.html"),
        ("bs-curtains.html", "bs-curtains-pg2.html"),
        ("nr-sets.html", "nr-sets-pg2.html"),
        ("nr-curtains.html", "nr-curtains-pg2.html"),
    ],
)
def test_each_board_two_pages_merge_to_one_through_one_hundred(first: str, second: str) -> None:
    first_page = parse_board_page(_read(first), board_id="board", page_no=1)
    second_page = parse_board_page(_read(second), board_id="board", page_no=2)
    merged = first_page.entries + second_page.entries
    assert len(merged) == 100
    assert sorted(entry.rank_no for entry in merged) == list(range(1, 101))
    assert len({entry.asin for entry in merged}) == 100


def test_bestsellers_alias_matches_bs_sets() -> None:
    bestsellers = parse_board_page(
        _read("bestsellers-13159327011.html"), board_id="bestsellers-13159327011", page_no=1
    )
    sets = parse_board_page(_read("bs-sets.html"), board_id="bs-sets", page_no=1)
    assert bestsellers.entries == sets.entries
    # The two captures are from different locale/currency snapshots, so only
    # rank entries are guaranteed identical; the card keys and enrichment other
    # than price still match.
    assert set(bestsellers.cards) == set(sets.cards)
    assert bestsellers.cards["B09CYLLTJL"].price_minor == 10727
    assert bestsellers.cards["B09CYLLTJL"].currency == "CNY"
    assert sets.cards["B09CYLLTJL"].price_minor == 1598
    assert sets.cards["B09CYLLTJL"].currency == "USD"
    for asin in sets.cards:
        left = bestsellers.cards[asin].model_copy(update={"price_minor": None, "currency": None})
        right = sets.cards[asin].model_copy(update={"price_minor": None, "currency": None})
        assert left == right


def test_real_card_fields_sample() -> None:
    page = parse_board_page(_read("bs-sets.html"), board_id="bs-sets", page_no=1)
    first = page.entries[0]
    assert first.asin == "B09CYLLTJL" and first.rank_no == 1
    card = page.cards[first.asin]
    assert card.title is not None and card.title.startswith("Dynamene Waffle Shower Curtain")
    assert card.price_minor == 1598
    assert card.currency == "USD"
    assert card.rating == 4.6
    assert card.ratings_count == 27570
    assert card.image_url is not None
    assert "81Iy4N2AYFL" in card.image_url


def test_offer_card_price_uses_decomposed_spans_and_missing_rating_is_ok() -> None:
    # Real New Releases card: the a-offscreen string is "$899" (decimal lost),
    # while a-price-whole/fraction encode 8.99; rating and count are absent.
    page = parse_board_page(_read("nr-curtains.html"), board_id="nr-curtains", page_no=1)
    card = page.cards["B0HSQYRQF7"]
    assert card.price_minor == 899
    assert card.currency == "USD"
    assert card.rating is None
    assert card.ratings_count is None
    assert card.title is not None and "Custom Shower Curtains" in card.title


def test_real_card_with_missing_price_still_keeps_other_fields() -> None:
    page = parse_board_page(_read("nr-sets-pg2.html"), board_id="nr-sets", page_no=2)
    card = page.cards["B0HCYWSGV2"]
    assert card.price_minor is None
    assert card.currency is None
    assert card.rating == 4.8
    assert card.ratings_count == 6
    assert card.title is not None and card.title.startswith("Nesphy No Hook Shower Curtain")
    assert page.warnings == []


# ---------------------------------------------------------------------------
# Synthetic board edge cases
# ---------------------------------------------------------------------------


def _asin_for(number: int) -> str:
    return f"B0TEST{number:04d}"


def _recs_payload(ranks: list[int]) -> list[dict[str, object]]:
    return [
        {
            "id": _asin_for(index),
            "metadataMap": {"render.zg.rank": str(rank)},
        }
        for index, rank in enumerate(ranks, start=1)
    ]


def _recs_attribute(payload: object) -> str:
    # JSON in a double-quoted HTML attribute needs &quot; escaping.
    return html.escape(json.dumps(payload), quote=True)


def _synthetic_board(payload: object, body: str = "") -> str:
    return (
        "<html><body>"
        f'<div id="grid" data-client-recs-list="{_recs_attribute(payload)}">{body}</div>'
        "</body></html>"
    )


def _rich_card_html(asin: str, title: str = "Test Shower Curtain") -> str:
    return (
        f'<div data-asin="{asin}">'
        f'<div id="{asin}" class="p13n-sc-uncoverable-faceout">'
        f'<a href="/dp/{asin}/ref=test"><img src="https://images.example/{asin}.jpg" alt=""></a>'
        f'<a href="/dp/{asin}/ref=test"><div class="p13n-sc-css-line-clamp-3">{title}</div></a>'
        '<div class="a-icon-row">'
        '<a class="a-link-normal" aria-label="4.5 out of 5 stars, 1,234 ratings" href="/product-reviews/">'
        '<span class="a-icon-alt">4.5 out of 5 stars</span> '
        '<span class="a-size-small" aria-hidden="true">1,234</span>'
        "</a></div>"
        '<span class="p13n-sc-price">CNY\u00a0107.27</span>'
        "</div></div>"
    )


def test_recs_json_is_authoritative_and_entries_are_sorted_by_rank() -> None:
    # JSON lists rank 2 before rank 1, and there are no result cards at all.
    payload = [
        {"id": _asin_for(2), "metadataMap": {"render.zg.rank": "2"}},
        {"id": _asin_for(1), "metadataMap": {"render.zg.rank": "1"}},
    ]
    page = parse_board_page(_synthetic_board(payload).encode("utf-8"), board_id="synthetic", page_no=1)
    assert [(entry.asin, entry.rank_no) for entry in page.entries] == [
        (_asin_for(1), 1),
        (_asin_for(2), 2),
    ]
    assert page.cards == {}
    assert any("not ordered" in warning for warning in page.warnings)
    assert any("no p13n-sc-uncoverable-faceout cards" in warning for warning in page.warnings)


def test_card_fields_are_best_effort_and_unknown_card_is_ignored() -> None:
    payload = _recs_payload([1, 2])
    cards = (
        _rich_card_html(_asin_for(1))
        # A card with a valid ASIN but no optional fields at all.
        + f'<div class="p13n-sc-uncoverable-faceout" id="{_asin_for(2)}"></div>'
        # A card whose ASIN is not in the authoritative rank list.
        + _rich_card_html("B0OTHER001", title="Unranked card")
    )
    page = parse_board_page(_synthetic_board(payload, cards), board_id="synthetic", page_no=1)

    assert [entry.asin for entry in page.entries] == [_asin_for(1), _asin_for(2)]
    assert list(page.cards) == [_asin_for(1), _asin_for(2)]
    rich = page.cards[_asin_for(1)]
    assert rich.title == "Test Shower Curtain"
    assert rich.price_minor == 10727
    assert rich.currency == "CNY"
    assert rich.rating == 4.5
    assert rich.ratings_count == 1234
    assert rich.image_url == f"https://images.example/{_asin_for(1)}.jpg"
    # Missing fields stay None and do not fail the page or the card.
    empty = page.cards[_asin_for(2)]
    assert empty.model_dump() == {
        "title": None,
        "price_minor": None,
        "currency": None,
        "rating": None,
        "ratings_count": None,
        "image_url": None,
    }
    assert any("not in authoritative rank entries" in warning for warning in page.warnings)


def test_card_with_bad_price_only_loses_price() -> None:
    payload = _recs_payload([1])
    card = _rich_card_html(_asin_for(1)).replace("CNY\u00a0107.27", "See offers")
    page = parse_board_page(_synthetic_board(payload, card), board_id="synthetic", page_no=1)
    assert len(page.cards) == 1
    parsed = page.cards[_asin_for(1)]
    assert parsed.price_minor is None
    assert parsed.currency is None
    assert parsed.title == "Test Shower Curtain"
    assert parsed.rating == 4.5


def test_non_contiguous_ranks_warn_but_do_not_fail() -> None:
    page = parse_board_page(_synthetic_board(_recs_payload([1, 3])), board_id="synthetic", page_no=1)
    assert [entry.rank_no for entry in page.entries] == [1, 3]
    assert any("missing rank(s): 2" in warning for warning in page.warnings)


@pytest.mark.parametrize(
    "content",
    [
        "<html><body><p>No embedded ranking data here.</p></body></html>",
        '<html><body><div data-client-recs-list="not json"></div></body></html>',
        _synthetic_board({"not": "a list"}),
        _synthetic_board([]),
        _synthetic_board([{"id": _asin_for(1), "metadataMap": {}}]),
        _synthetic_board([{"id": "BAD", "metadataMap": {"render.zg.rank": "1"}}]),
        _synthetic_board([{"id": _asin_for(1), "metadataMap": "oops"}]),
        _synthetic_board([{"id": _asin_for(1), "metadataMap": {"render.zg.rank": "abc"}}]),
        _synthetic_board(
            [
                {"id": _asin_for(1), "metadataMap": {"render.zg.rank": "1"}},
                {"id": _asin_for(1), "metadataMap": {"render.zg.rank": "2"}},
            ]
        ),
    ],
    ids=[
        "missing-recs-attribute",
        "invalid-json",
        "json-not-list",
        "empty-list",
        "missing-rank",
        "invalid-asin",
        "metadata-not-object",
        "invalid-rank",
        "duplicate-asin",
    ],
)
def test_structural_board_problems_raise_board_parse_error(content: str) -> None:
    with pytest.raises(BoardParseError):
        parse_board_page(content, board_id="synthetic", page_no=1)


@pytest.mark.parametrize("content", [None, "", "   ", b"  "])
def test_empty_board_content_raises_board_parse_error(content: object) -> None:
    with pytest.raises(BoardParseError):
        parse_board_page(content, board_id="synthetic", page_no=1)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Product fixture and synthetic product pages
# ---------------------------------------------------------------------------


def test_real_product_fixture_expected_values() -> None:
    raw = _read(PRODUCT_FILE)
    product = parse_product_page(raw)

    assert product.asin == PRODUCT_ASIN
    assert product.outcome == "ok"
    assert product.parser_version == "product-dp-v1"
    assert product.warnings == []
    assert product.title == 'Ringless Chevron Tufted Fabric Shower Curtain Set, White, Boho, 72"x75"'
    assert product.brand == "Dynamene"
    # Current selling price (not a struck-through/list price, shipping, or add-on).
    assert product.price_minor == 3199
    assert product.currency == "USD"
    # No visible coupon/deal promotion exists on this fixture.
    assert product.promo_text is None
    assert product.rating == 4.5
    assert product.ratings_count == 126
    assert product.in_stock is True

    assert product.seller_store_name == "Dynamene"
    assert product.seller_store_id == SELLER_ID
    assert product.brand_store_name == "Dynamene"
    assert product.brand_store_id == BRAND_ID

    assert [(entry.rank, entry.category) for entry in product.bsr] == [
        (32380, "Home & Kitchen"),
        (51, "Shower Curtain Sets"),
    ]
    home, sets = product.bsr
    assert home.category_node == "1055398"
    assert home.category_url is not None and "node=1055398" in home.category_url
    assert sets.category_node == "13159327011"
    assert sets.category_url is not None and "13159327011" in sets.category_url


def test_matching_requested_asin_is_accepted() -> None:
    raw = _read(PRODUCT_FILE)
    product = parse_product_page(raw, requested_asin=PRODUCT_ASIN)
    assert product.asin == PRODUCT_ASIN
    assert product.outcome == "ok"
    assert product.price_minor == 3199


def test_requested_asin_is_validated_when_page_has_a_different_asin() -> None:
    raw = _read(PRODUCT_FILE)
    with pytest.raises(AsinMismatchError) as excinfo:
        parse_product_page(raw, requested_asin="B000000000")
    message = str(excinfo.value)
    assert PRODUCT_ASIN in message
    assert "B000000000" in message
    # The specific error remains a ProductParseError for callers catching that.
    assert isinstance(excinfo.value, ProductParseError)


@pytest.mark.parametrize(
    "page",
    [
        "<html><head><title>Amazon.com: Page Not Found</title></head>"
        "<body><h1>Sorry! We couldn't find that page.</h1></body></html>",
        "<html><head><title>Amazon.com</title></head>"
        "<body><h1>Looking for something?</h1><p>We couldn't find that page.</p></body></html>",
    ],
    ids=["page-not-found-title", "could-not-find-copy"],
)
def test_explicit_page_not_found_returns_not_found_outcome(page: str) -> None:
    requested = parse_product_page(page, requested_asin=PRODUCT_ASIN)
    assert requested.outcome == "not_found"
    assert requested.asin == PRODUCT_ASIN
    assert requested.title is None
    assert requested.price_minor is None
    assert requested.in_stock is None
    assert requested.bsr == []
    assert requested.warnings

    anonymous = parse_product_page(page)
    assert anonymous.outcome == "not_found"
    assert anonymous.asin == ""


def _product_html(body: str, asin: str | None = PRODUCT_ASIN) -> str:
    asin_input = f'<input id="ASIN" name="ASIN" value="{asin}">' if asin is not None else ""
    return (
        "<html><head><title>Amazon.com: Test</title></head><body>"
        f"{asin_input}{body}</body></html>"
    )


@pytest.mark.parametrize(
    "body",
    [
        '<span id="productTitle">Unavailable Curtain</span>'
        '<div id="availability"><span class="a-color-price">Currently unavailable.</span></div>',
        '<span id="productTitle">Out of Stock Curtain</span>'
        '<div id="outOfStock"><span class="a-color-price">Out of stock</span></div>',
        '<span id="productTitle">Temporarily Out Curtain</span>'
        '<div id="availability"><span>Temporarily out of stock</span></div>',
    ],
    ids=["currently-unavailable", "out-of-stock-element", "temporarily-out-of-stock"],
)
def test_unavailable_product_sets_outcome_and_in_stock_false(body: str) -> None:
    product = parse_product_page(_product_html(body))
    assert product.asin == PRODUCT_ASIN
    assert product.outcome == "unavailable"
    assert product.in_stock is False
    assert product.title is not None


def test_hidden_out_of_stock_template_does_not_override_in_stock() -> None:
    body = (
        '<span id="productTitle">Available Curtain</span>'
        '<div id="availability"><span>In Stock</span></div>'
        '<div id="outOfStock" class="aok-hidden">Currently unavailable.</div>'
        '<input id="add-to-cart-button" type="submit" value="Add to Cart">'
    )
    product = parse_product_page(_product_html(body))
    assert product.outcome == "ok"
    assert product.in_stock is True


@pytest.mark.parametrize(
    "content",
    [
        "<html><body><h1>Hello world</h1><p>Nothing product-like here.</p></body></html>",
        "<html><head><title>Amazon.com</title></head><body><div id='content'>Empty</div></body></html>",
        None,
        "",
    ],
    ids=["unrecognised-page", "no-asin-or-product-markers", "none-content", "empty-content"],
)
def test_missing_or_unrecognisable_product_structure_raises_product_parse_error(
    content: str | None,
) -> None:
    with pytest.raises(ProductParseError):
        parse_product_page(content)


def test_challenge_page_raises_product_parse_error_not_not_found() -> None:
    page = (
        "<html><head><title>Amazon.com</title></head><body>"
        "<h1>Enter the characters you see below</h1>"
        "<p>Sorry, we just need to make sure you're not a robot.</p>"
        "</body></html>"
    )
    with pytest.raises(ProductParseError, match="challenge|captcha"):
        parse_product_page(page, requested_asin=PRODUCT_ASIN)


def test_product_price_prefers_current_over_struck_through_and_extracts_store_info() -> None:
    body = """
      <span id="productTitle">Synthetic Shower Curtain</span>
      <div id="corePrice_feature_div">
        <span class="a-price a-text-price"><span class="a-offscreen">$49.99</span></span>
        <span class="a-price">
          <span aria-hidden="true">
            <span class="a-price-symbol">$</span>
            <span class="a-price-whole">31<span class="a-price-decimal"></span></span>
            <span class="a-price-fraction">99</span>
          </span>
        </span>
      </div>
      <span id="acrPopover" title="4.5 out of 5 stars">
        <span class="a-icon-alt">4.5 out of 5 stars</span>
      </span>
      <span id="acrCustomerReviewText" aria-label="1,234 ratings">(1,234)</span>
      <div id="availability"><span class="a-color-success">In Stock</span></div>
      <div id="bylineInfo_feature_div">
        <a id="bylineInfo" href="/stores/Acme/page/12345678-1234-1234-1234-123456789012?ref=test">Visit the Acme Store</a>
      </div>
      <div id="merchantInfoFeature_feature_div">
        <span>Sold by</span>
        <a id="sellerProfileTriggerId" href="/gp/help/seller/at-a-glance.html?ie=UTF8&amp;seller=A1TESTSELLER">Acme</a>
      </div>
      <input type="hidden" id="merchantID" name="merchantID" value="A1TESTSELLER">
      <table id="prodDetails"><tr><th>Best Sellers Rank</th><td>
        <ul>
          <li>#1,234 in Home &amp; Kitchen (See Top 100 in Home &amp; Kitchen)</li>
          <li>#7 in Shower Curtains</li>
        </ul>
      </td></tr></table>
    """
    product = parse_product_page(_product_html(body))

    assert product.outcome == "ok"
    assert product.asin == PRODUCT_ASIN
    assert product.title == "Synthetic Shower Curtain"
    assert product.price_minor == 3199
    assert product.currency == "USD"
    assert product.rating == 4.5
    assert product.ratings_count == 1234
    assert product.in_stock is True
    assert product.promo_text is None
    assert product.seller_store_name == "Acme"
    assert product.seller_store_id == "A1TESTSELLER"
    assert product.brand == "Acme"
    assert product.brand_store_name == "Acme"
    assert product.brand_store_id == "12345678-1234-1234-1234-123456789012"
    assert [(entry.rank, entry.category) for entry in product.bsr] == [
        (1234, "Home & Kitchen"),
        (7, "Shower Curtains"),
    ]
    assert product.warnings == []


def test_product_price_supports_cny_with_nbsp() -> None:
    body = (
        '<span id="productTitle">CNY-priced Curtain</span>'
        '<div id="corePrice_feature_div"><span class="a-price">'
        '<span class="a-offscreen">CNY\u00a0107.27</span></span></div>'
    )
    product = parse_product_page(_product_html(body))
    assert product.outcome == "ok"
    assert product.price_minor == 10727
    assert product.currency == "CNY"


def test_optional_product_fields_may_all_be_missing_without_failure() -> None:
    product = parse_product_page(_product_html('<span id="productTitle">Bare Curtain</span>'))
    assert product.outcome == "ok"
    assert product.asin == PRODUCT_ASIN
    assert product.title == "Bare Curtain"
    assert product.price_minor is None
    assert product.currency is None
    assert product.rating is None
    assert product.ratings_count is None
    assert product.in_stock is None
    assert product.promo_text is None
    assert product.seller_store_id is None
    assert product.brand_store_id is None
    assert product.bsr == []
    assert product.warnings


def test_promo_widget_extracted_while_global_navigation_is_ignored() -> None:
    body = (
        '<span id="productTitle">Coupon Curtain</span>'
        '<nav id="nav-xshop"><a class="coupon" href="/deals">Today\'s Deals</a></nav>'
        '<div id="couponBadgeRegularVpc"><span>Save $3.00 with coupon</span></div>'
    )
    product = parse_product_page(_product_html(body))
    assert product.promo_text == "Save $3.00 with coupon"
    assert product.outcome == "ok"


def test_bsr_also_parsed_from_detail_bullets_layout() -> None:
    body = """
      <span id="productTitle">Detail Bullets Curtain</span>
      <div id="detailBulletsWrapper_feature_div">
        <ul>
          <li>
            <span class="a-list-item">
              <span class="a-text-bold">Best Sellers Rank: </span>
              #1,234 in Home &amp; Kitchen (See Top 100 in Home &amp; Kitchen)
              <ul><li>#7 in Shower Curtains</li></ul>
            </span>
          </li>
        </ul>
      </div>
    """
    product = parse_product_page(_product_html(body))
    assert [(entry.rank, entry.category) for entry in product.bsr] == [
        (1234, "Home & Kitchen"),
        (7, "Shower Curtains"),
    ]
    # No category links/breadcrumbs in this minimal synthetic page.
    assert all(entry.category_node is None for entry in product.bsr)
    assert all(entry.category_url is None for entry in product.bsr)


def test_product_accepts_bytes_content() -> None:
    raw = _read(PRODUCT_FILE).encode("utf-8")
    product = parse_product_page(raw, requested_asin=PRODUCT_ASIN)
    assert product.asin == PRODUCT_ASIN
    assert product.price_minor == 3199
    assert product.rating == 4.5
    assert product.ratings_count == 126
