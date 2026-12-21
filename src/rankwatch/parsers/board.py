"""Parser for Amazon Best Sellers / New Releases (zg) board pages.

The authoritative ranking is the ``data-client-recs-list`` JSON attribute on
the desktop grid. Result cards (``p13n-sc-uncoverable-faceout``) are parsed
only as best-effort enrichment: a missing price/rating/image/title or an
unrecognised card never fails the page. Missing or structurally broken recs
JSON *does* raise :class:`BoardParseError`.
"""
from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any

from lxml import etree, html

from rankwatch.models import BoardParseError, CardFields, ParsedBoardPage, RankEntry

from .common import (
    find_price_in_text,
    is_valid_asin,
    normalize_text,
    parse_count,
    parse_price,
    parse_rating,
    price_from_a_price,
    visible_text,
)

_CARD_CLASS = "p13n-sc-uncoverable-faceout"
_A_PRICE_TOKEN = " a-price "
_RANK_RE = re.compile(r"^\s*\d+\s*$")


def _decode_content(content: str | bytes | None) -> str:
    if content is None:
        raise BoardParseError("empty board page content")
    if isinstance(content, bytes):
        text = content.decode("utf-8", errors="replace")
    elif isinstance(content, str):
        text = content
    else:
        raise BoardParseError(
            f"unsupported board page content type: {type(content).__name__}"
        )
    if not text.strip():
        raise BoardParseError("empty board page content")
    return text


def _parse_document(text: str) -> Any:
    try:
        return html.fromstring(text)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError, TypeError) as exc:
        raise BoardParseError(f"cannot parse board HTML: {exc}") from exc


def _parse_rank_value(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str):
        stripped = raw.strip().replace(",", "")
        if not _RANK_RE.match(stripped):
            return None
        value = int(stripped)
    else:
        return None
    return value if value > 0 else None


def _entries_from_payload(
    payload: list[Any],
) -> tuple[list[RankEntry], list[str]]:
    warnings: list[str] = []
    entries: list[RankEntry] = []
    seen_asins: set[str] = set()
    seen_ranks: set[int] = set()

    if not payload:
        raise BoardParseError("data-client-recs-list is an empty JSON list")

    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise BoardParseError(
                f"data-client-recs-list item {index} is not a JSON object"
            )
        raw_asin = item.get("id", item.get("asin"))
        asin = raw_asin.strip().upper() if isinstance(raw_asin, str) else ""
        if not is_valid_asin(asin):
            raise BoardParseError(
                f"data-client-recs-list item {index} has missing/invalid ASIN: {raw_asin!r}"
            )
        metadata = item.get("metadataMap")
        if not isinstance(metadata, dict):
            raise BoardParseError(
                f"data-client-recs-list item {index} ({asin}) has no metadataMap object"
            )
        rank_raw = metadata.get("render.zg.rank")
        rank = _parse_rank_value(rank_raw)
        if rank is None:
            raise BoardParseError(
                f"data-client-recs-list item {index} ({asin}) has missing/invalid "
                f"render.zg.rank: {rank_raw!r}"
            )
        if asin in seen_asins:
            raise BoardParseError(
                f"data-client-recs-list contains duplicate ASIN {asin}"
            )
        if rank in seen_ranks:
            raise BoardParseError(
                f"data-client-recs-list contains duplicate rank {rank}"
            )
        seen_asins.add(asin)
        seen_ranks.add(rank)
        entries.append(RankEntry(asin=asin, rank_no=rank))

    original_ranks = [entry.rank_no for entry in entries]
    entries.sort(key=lambda entry: entry.rank_no)
    sorted_ranks = [entry.rank_no for entry in entries]
    if original_ranks != sorted_ranks:
        warnings.append("recs JSON was not ordered by rank; entries were sorted")

    missing_ranks: list[int] = []
    for previous, current in zip(sorted_ranks, sorted_ranks[1:]):
        if current - previous > 1:
            missing_ranks.extend(range(previous + 1, current))
    if missing_ranks:
        preview = ", ".join(str(rank) for rank in missing_ranks[:10])
        suffix = " ..." if len(missing_ranks) > 10 else ""
        warnings.append(
            f"non-contiguous rank sequence; missing rank(s): {preview}{suffix}"
        )
    return entries, warnings


def _load_entries(doc: Any) -> tuple[list[RankEntry], list[str]]:
    nodes = doc.xpath("//*[@data-client-recs-list]")
    if not nodes:
        raise BoardParseError(
            "missing data-client-recs-list attribute; cannot derive authoritative ranks"
        )

    problems: list[str] = []
    for node in nodes:
        raw = node.get("data-client-recs-list")
        if raw is None or not raw.strip():
            problems.append("data-client-recs-list attribute is empty")
            continue
        payload: Any = None
        parsed = False
        # lxml normally decodes HTML entities in attributes already. Try the
        # raw JSON first, then one html.unescape pass for double-escaped pages.
        for candidate in (raw, html_lib.unescape(raw)):
            try:
                payload = json.loads(candidate)
            except (TypeError, ValueError):
                continue
            parsed = True
            break
        if not parsed:
            problems.append("data-client-recs-list is not valid JSON")
            continue
        if not isinstance(payload, list):
            problems.append(
                f"data-client-recs-list JSON is {type(payload).__name__}, expected list"
            )
            continue
        try:
            entries, warnings = _entries_from_payload(payload)
        except BoardParseError as exc:
            problems.append(str(exc))
            continue
        return entries, warnings

    detail = "; ".join(dict.fromkeys(problems)) or "no usable recs payload"
    raise BoardParseError(
        f"unable to parse authoritative ranks from data-client-recs-list: {detail}"
    )


def _card_asin(card: Any) -> str | None:
    candidates: list[str] = []
    for attr in ("id", "data-asin"):
        value = card.get(attr)
        if isinstance(value, str):
            candidates.append(value)
    for value in card.xpath(".//*[@data-asin]/@data-asin"):
        candidates.append(value)
    # The data-asin wrapper normally sits just above the faceout card.
    for depth, ancestor in enumerate(card.iterancestors()):
        if depth > 6:
            break
        value = ancestor.get("data-asin")
        if isinstance(value, str):
            candidates.append(value)
    for href in card.xpath(".//a[@href]/@href"):
        for pattern in (
            r"/(?:dp|gp/product)/([A-Za-z0-9]{10})(?:[/?#]|$)",
            r"/product/([A-Za-z0-9]{10})(?:[/?#]|$)",
        ):
            match = re.search(pattern, href)
            if match:
                candidates.append(match.group(1))
    for candidate in candidates:
        asin = candidate.strip().upper()
        if is_valid_asin(asin):
            return asin
    return None


def _card_title(card: Any) -> str | None:
    for node in card.xpath(
        ".//div[contains(@class, 'p13n-sc-css-line-clamp') "
        "or contains(@class, 'p13n-sc-truncate')]"
    ):
        text = visible_text(node)
        if text:
            return text
    for node in card.xpath(
        ".//a[contains(@href, '/dp/') or contains(@href, '/gp/product/')]"
    ):
        text = visible_text(node)
        if text:
            return text
    for node in card.xpath(".//img[@alt]"):
        text = normalize_text(node.get("alt"))
        if text:
            return text
    return None


def _card_image_url(card: Any) -> str | None:
    for image in card.xpath(".//img"):
        for attr in ("src", "data-src", "data-lazy-src"):
            value = image.get(attr)
            if isinstance(value, str):
                value = value.strip()
                if value and not value.startswith("data:"):
                    return value
        dynamic = image.get("data-a-dynamic-image")
        if dynamic:
            try:
                mapping = json.loads(html_lib.unescape(dynamic))
            except (TypeError, ValueError):
                mapping = None
            if isinstance(mapping, dict):
                for url in mapping:
                    if isinstance(url, str) and url:
                        return url
    return None


def _card_rating_count(card: Any) -> tuple[float | None, int | None]:
    rows = card.xpath(
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' a-icon-row ')]"
    )
    scopes = rows or [card]
    for scope in scopes:
        rating: float | None = None
        count: int | None = None
        for node in scope.xpath(".//span[contains(@class, 'a-icon-alt')]"):
            rating = parse_rating(visible_text(node))
            if rating is not None:
                break
        for anchor in scope.xpath(".//a[@aria-label]"):
            label = normalize_text(anchor.get("aria-label"))
            if rating is None:
                rating = parse_rating(label)
            if count is None:
                match = re.search(
                    r"([\d,]+)\s+(?:ratings?|reviews?)\b", label, re.IGNORECASE
                )
                if match:
                    count = parse_count(match.group(1))
            if rating is not None and count is not None:
                break
        if count is None:
            for node in scope.xpath(".//span[contains(@class, 'a-size-small')]"):
                text = visible_text(node)
                if re.fullmatch(r"\(?[\d,]+\)?", text):
                    count = parse_count(text)
                    if count is not None:
                        break
        if rating is not None or count is not None:
            return rating, count
    return None, None


def _card_price(card: Any) -> tuple[int | None, str | None]:
    # Normal result card: a direct price in span.p13n-sc-price_*.
    for node in card.xpath(".//span[contains(@class, 'p13n-sc-price')]"):
        text = visible_text(node)
        price, currency = parse_price(text)
        if price is not None:
            return price, currency

    # "N offers from ..." card: span.a-price with whole/fraction spans. The
    # off-screen copy on these cards omits the decimal point, so use the
    # decomposed spans first (price_from_a_price handles this).
    for node in card.xpath(
        ".//span[contains(concat(' ', normalize-space(@class), ' '), ' a-price ')]"
    ):
        price, currency = price_from_a_price(node)
        if price is not None:
            return price, currency

    # Last resort for an offers line with no recognisable a-price structure.
    text = visible_text(card)
    offers_match = re.search(r"\b\d+\s+offers?\s+from\b", text, re.IGNORECASE)
    if offers_match:
        price, currency = find_price_in_text(text[offers_match.start():])
        if price is not None:
            return price, currency
    return None, None


def _parse_card(card: Any) -> CardFields:
    rating, ratings_count = _card_rating_count(card)
    price_minor, currency = _card_price(card)
    return CardFields(
        title=_card_title(card),
        price_minor=price_minor,
        currency=currency if price_minor is not None else None,
        rating=rating,
        ratings_count=ratings_count,
        image_url=_card_image_url(card),
    )


def _merge_card_fields(existing: CardFields, incoming: CardFields) -> CardFields:
    merged = existing.model_dump()
    for key, value in incoming.model_dump().items():
        if merged.get(key) is None and value is not None:
            merged[key] = value
    return CardFields(**merged)


def _extract_cards(
    doc: Any, entries: list[RankEntry], warnings: list[str]
) -> dict[str, CardFields]:
    card_nodes = doc.xpath(
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' p13n-sc-uncoverable-faceout ')]"
    )
    ranked_asins = {entry.asin for entry in entries}
    cards: dict[str, CardFields] = {}

    for index, card in enumerate(card_nodes):
        try:
            asin = _card_asin(card)
            if not asin:
                warnings.append(
                    f"card {index}: no valid ASIN found; card skipped (rank data unaffected)"
                )
                continue
            if asin not in ranked_asins:
                warnings.append(
                    f"card {index}: ASIN {asin} is not in authoritative rank entries; ignored"
                )
                continue
            fields = _parse_card(card)
            if asin in cards:
                warnings.append(
                    f"duplicate card for ASIN {asin}; merged missing fields from later card"
                )
                cards[asin] = _merge_card_fields(cards[asin], fields)
            else:
                cards[asin] = fields
        except Exception as exc:  # defensive: one bad card must never fail the page
            warnings.append(
                f"card {index}: skipped after unexpected {type(exc).__name__}: {exc}"
            )

    if not card_nodes:
        warnings.append(
            "no p13n-sc-uncoverable-faceout cards found; rank entries are still authoritative"
        )
    elif not cards:
        warnings.append("no usable result cards were parsed; rank entries are intact")

    # Present cards in authoritative rank order for deterministic callers.
    ordered: dict[str, CardFields] = {}
    for entry in entries:
        if entry.asin in cards:
            ordered[entry.asin] = cards[entry.asin]
    return ordered


def parse_board_page(
    content: str | bytes | None,
    board_id: str,
    page_no: int,
) -> ParsedBoardPage:
    """Parse one Amazon zg board page into authoritative ranks + card fields.

    ``entries`` come exclusively from the embedded ``data-client-recs-list``
    JSON and are sorted by their authoritative rank. ``cards`` is a best-effort
    ASIN-keyed map for the result cards actually present on the page.
    """
    text = _decode_content(content)
    doc = _parse_document(text)
    entries, warnings = _load_entries(doc)
    cards = _extract_cards(doc, entries, warnings)
    return ParsedBoardPage(
        board_id=str(board_id),
        page_no=page_no,
        entries=entries,
        cards=cards,
        warnings=warnings,
    )
