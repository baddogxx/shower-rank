"""Shared, side-effect-free helpers for the Amazon page parsers.

The helpers in this module only transform already-downloaded HTML or text.
They never perform I/O or network access.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from lxml import etree

ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_WS_RE = re.compile(r"[\s\u00a0\u2007\u202f\u200b]+")


def normalize_text(value: object | None) -> str:
    """Collapse all whitespace (including NBSP / narrow NBSP) to single spaces."""
    if value is None:
        return ""
    text = str(value).replace("\u200b", "")
    return _WS_RE.sub(" ", text).strip()


def is_valid_asin(value: object | None) -> bool:
    return isinstance(value, str) and ASIN_RE.fullmatch(value.strip().upper()) is not None


def visible_text(element: Any) -> str:
    """Return normalized text of an lxml element, ignoring script/style content.

    ``text_content()`` on real Amazon pages includes huge inline scripts (and the
    JSON payload appended to the availability element). XPath text-node selection
    with ancestor exclusions gives us the human-visible copy only.
    """
    if element is None:
        return ""
    if isinstance(element, str):
        return normalize_text(element)
    try:
        nodes = element.xpath(
            ".//text()[not(ancestor::script) and not(ancestor::style) "
            "and not(ancestor::noscript) and not(ancestor::template) "
            "and not(ancestor::svg)]"
        )
    except (AttributeError, etree.XPathError):
        return normalize_text(getattr(element, "text_content", lambda: "")())
    return normalize_text(" ".join(str(node) for node in nodes))


_HIDDEN_CLASS_TOKENS = {
    "a-hidden",
    "aok-hidden",
    "a-offscreen",
    "aok-offscreen",
}


def is_marked_hidden(element: Any) -> bool:
    """Best-effort test for elements a browser would not display.

    Amazon uses several conventions: ``aok-hidden``/``a-hidden`` classes, the
    inline ``style="display:none"`` attribute, the ``hidden`` attribute, or
    off-screen helper text. This is intentionally conservative and is only
    used for optional human-visible labels (promotions / stock message).
    """
    node = element
    while node is not None:
        cls = (node.get("class") or "").lower().split()
        if any(token in _HIDDEN_CLASS_TOKENS for token in cls):
            return True
        style = (node.get("style") or "").replace(" ", "").lower()
        if "display:none" in style or "visibility:hidden" in style:
            return True
        if node.get("hidden") is not None:
            return True
        node = node.getparent()
    return False


def parse_count(value: object | None) -> int | None:
    """Parse a non-negative integer count such as ``(1,234)`` or ``126 ratings``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    text = normalize_text(value)
    if not text:
        return None
    match = re.search(r"\d[\d,]*", text)
    if not match:
        return None
    digits = match.group(0).replace(",", "")
    if not digits.isdigit():
        return None
    return int(digits)


def parse_rating(value: object | None) -> float | None:
    """Parse an Amazon-style rating such as ``4.5 out of 5 stars``."""
    text = normalize_text(value)
    if not text:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*out\s+of\s+5", text, re.IGNORECASE)
    if not match:
        return None
    try:
        rating = float(match.group(1))
    except ValueError:
        return None
    if not 0.0 <= rating <= 5.0:
        return None
    return rating


# Longest alternatives first so "US$" is not consumed as "$".
_CUR_ALTERNATION = (
    r"US\$|CDN\$|CA\$|AU\$|A\$|C\$|CNY|RMB|CN¥|CN￥|USD|CAD|AUD|GBP|EUR|"
    r"INR|JPY|SGD|AED|SAR|\$|£|€|¥|￥|₹"
)
_AMOUNT_PATTERN = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_PRICE_FULL_RE = re.compile(
    rf"^(?:(?P<prefix>{_CUR_ALTERNATION})\s*)?"
    rf"(?P<amount>{_AMOUNT_PATTERN})"
    rf"(?:\s*(?P<suffix>{_CUR_ALTERNATION}))?$"
)
_PRICE_SEARCH_RE = re.compile(
    rf"(?P<prefix>{_CUR_ALTERNATION})\s*(?P<amount>{_AMOUNT_PATTERN})"
    rf"|(?P<amount_only>{_AMOUNT_PATTERN})\s*(?P<suffix>{_CUR_ALTERNATION})"
)
_CURRENCY_SEARCH_RE = re.compile(
    rf"(?<![A-Za-z])(?:{_CUR_ALTERNATION})(?![A-Za-z])"
)

_CURRENCY_MAP = {
    "$": "USD",
    "US$": "USD",
    "USD": "USD",
    "C$": "CAD",
    "CA$": "CAD",
    "CDN$": "CAD",
    "CAD": "CAD",
    "A$": "AUD",
    "AU$": "AUD",
    "AUD": "AUD",
    "CNY": "CNY",
    "RMB": "CNY",
    "CN¥": "CNY",
    "CN￥": "CNY",
    "¥": "CNY",
    "￥": "CNY",
    "£": "GBP",
    "GBP": "GBP",
    "€": "EUR",
    "EUR": "EUR",
    "₹": "INR",
    "INR": "INR",
    "JPY": "JPY",
    "SGD": "SGD",
    "AED": "AED",
    "SAR": "SAR",
}


def currency_from_token(token: object | None) -> str | None:
    """Map a currency symbol/code to an ISO-style code."""
    text = normalize_text(token)
    if not text:
        return None
    upper = text.upper()
    if upper in _CURRENCY_MAP:
        return _CURRENCY_MAP[upper]
    if re.fullmatch(r"[A-Z]{3}", upper):
        return upper
    return None


def currency_from_text(text: object | None) -> str | None:
    """Find a currency symbol/code in free text."""
    normalized = normalize_text(text)
    if not normalized:
        return None
    match = _CURRENCY_SEARCH_RE.search(normalized)
    if not match:
        return None
    return currency_from_token(match.group(0))


def parse_price(value: object | None) -> tuple[int | None, str | None]:
    """Parse one price string into ``(price_minor, currency)``.

    Examples: ``"$31.99"`` -> ``(3199, "USD")``; ``"CNY 107.27"`` (including
    NBSP) -> ``(10727, "CNY")``; ``"$1,299.99"`` -> ``(129999, "USD")``.
    Non-price / empty strings return ``(None, None)``. Amounts without any
    currency marker still return their minor-unit amount with ``None`` currency.
    """
    text = normalize_text(value)
    if not text:
        return None, None
    # Amazon sometimes prefixes a starting price with "from".
    text = re.sub(r"^(?:from|starting\s+at|only)\s+", "", text, flags=re.IGNORECASE)
    match = _PRICE_FULL_RE.match(text)
    if not match:
        return None, None
    amount = match.group("amount").replace(",", "")
    try:
        decimal_amount = Decimal(amount)
    except InvalidOperation:
        return None, None
    minor_decimal = (decimal_amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if minor_decimal < 0:
        return None, None
    token = match.group("prefix") or match.group("suffix")
    currency = currency_from_token(token) if token else None
    return int(minor_decimal), currency


def find_price_in_text(text: object | None) -> tuple[int | None, str | None]:
    """Find and parse the first currency-anchored amount in a text snippet."""
    normalized = normalize_text(text)
    if not normalized:
        return None, None
    price, currency = parse_price(normalized)
    if price is not None:
        return price, currency
    for match in _PRICE_SEARCH_RE.finditer(normalized):
        price, currency = parse_price(match.group(0))
        if price is not None:
            return price, currency
    return None, None


def price_from_a_price(node: Any) -> tuple[int | None, str | None]:
    """Extract a price from an Amazon ``span.a-price`` node.

    The decomposition (symbol + a-price-whole + a-price-fraction) is tried
    before the off-screen string: on search-result cards the off-screen copy
    can omit the decimal point (``$1999`` for ``$19.99``), while the decomposed
    spans stay unambiguous. The off-screen / accessibility-label text is used
    only as a fallback when the decomposition is unavailable or incomplete.
    """
    if node is None:
        return None, None
    whole_nodes = node.xpath(
        ".//span[contains(concat(' ', normalize-space(@class), ' '), ' a-price-whole ')]"
    )
    if whole_nodes:
        whole_digits = re.sub(r"\D", "", visible_text(whole_nodes[0]))
        if whole_digits:
            frac_nodes = node.xpath(
                ".//span[contains(concat(' ', normalize-space(@class), ' '), ' a-price-fraction ')]"
            )
            frac_digits = (
                re.sub(r"\D", "", visible_text(frac_nodes[0])) if frac_nodes else ""
            )
            frac_digits = frac_digits.ljust(2, "0")[:2] if frac_digits else "00"
            try:
                minor = int(whole_digits) * 100 + int(frac_digits)
            except ValueError:
                minor = None
            if minor is not None:
                currency: str | None = None
                for symbol_node in node.xpath(
                    ".//span[contains(concat(' ', normalize-space(@class), ' '), ' a-price-symbol ')]"
                ):
                    symbol = normalize_text(visible_text(symbol_node))
                    currency = currency_from_token(symbol) or currency_from_text(symbol)
                    if currency:
                        break
                if currency is None:
                    for hidden_node in node.xpath(
                        ".//*[contains(@class, 'a-offscreen') or contains(@class, 'aok-offscreen')]"
                    ):
                        _, hidden_currency = parse_price(visible_text(hidden_node))
                        if hidden_currency:
                            currency = hidden_currency
                            break
                if currency is None:
                    currency = currency_from_text(visible_text(node))
                return minor, currency

    # Fallback 1: off-screen / accessibility text (may be the only copy).
    for offscreen in node.xpath(
        ".//*[contains(@class, 'a-offscreen') or contains(@class, 'aok-offscreen')]"
    ):
        price, currency = parse_price(visible_text(offscreen))
        if price is not None:
            return price, currency

    # Fallback 2: aria-label / title on the price node itself.
    for attr in ("aria-label", "title"):
        price, currency = parse_price(node.get(attr))
        if price is not None:
            return price, currency

    # Fallback 3: first currency-anchored token anywhere in the price node.
    return find_price_in_text(visible_text(node))
