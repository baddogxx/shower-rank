"""Parser for Amazon product detail (dp) pages.

Only data present in the supplied HTML is read. Missing optional fields stay
``None`` / an empty list with a warning; an unidentifiable page raises
:class:`ProductParseError`, a clear ASIN disagreement raises
:class:`AsinMismatchError`, and explicit "Page Not Found" pages return
``outcome="not_found"``.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from lxml import etree, html

from rankwatch.models import (
    AsinMismatchError,
    BsrEntry,
    ParsedProduct,
    ProductParseError,
)

from .common import (
    currency_from_token,
    is_marked_hidden,
    is_valid_asin,
    normalize_text,
    parse_count,
    parse_rating,
    price_from_a_price,
    parse_price,
    visible_text,
)

_BASE_URL = "https://www.amazon.com/"

_NOT_FOUND_RE = re.compile(
    r"(?:page\s+not\s+found|we\s+couldn['’]?t\s+find\s+that\s+page|"
    r"we\s+can['’]?t\s+find\s+that\s+page|the\s+page\s+you\s+(?:were\s+looking\s+for|requested)\s+"
    r"could\s+not\s+be\s+found|sorry!\s*we\s+couldn['’]?t\s+find|"
    r"looking\s+for\s+something\?.*?couldn['’]?t\s+find\s+that\s+page)",
    re.IGNORECASE | re.DOTALL,
)
_CHALLENGE_RE = re.compile(
    r"(?:enter\s+the\s+characters\s+you\s+see\s+below|"
    r"type\s+the\s+characters\s+you\s+see\s+in\s+this\s+image|"
    r"make\s+sure\s+you['’]?re\s+not\s+a\s+robot|robot\s+check|captcha)",
    re.IGNORECASE,
)

_OUT_OF_STOCK_RE = re.compile(
    r"(?:currently\s+unavailable|temporarily\s+out\s+of\s+stock|\bout\s+of\s+stock\b|"
    r"not\s+currently\s+available|not\s+available|temporarily\s+unavailable|"
    r"\bunavailable\b|\bdiscontinued\b|"
    r"we\s+don['’]?t\s+know\s+when\s+or\s+if\s+this\s+item\s+will\s+be\s+back\s+in\s+stock)",
    re.IGNORECASE,
)
_IN_STOCK_RE = re.compile(r"\bin[ -]?stock\b", re.IGNORECASE)

_PROMO_HINT_RE = re.compile(
    r"(?:coupon|save\b|saving|discount|\b\d+%\s*off|\b(?:\$|US\$|CNY|USD)\s?\d|"
    r"limited\s+time\s+deal|deal\s+of\s+the\s+day|promo(?:tion)?\b|rebate|"
    r"special\s+offer|extra\s+\d+%|prime\s+exclusive|get\s+\d+%|"
    r"apply\s+(?:\$|US\$|CNY|USD)|credit\b)",
    re.IGNORECASE,
)

_PRODUCT_MARKER_XPATH = (
    "//*[@id='productTitle' or @id='centerCol' or @id='ppd' or @id='dp' or "
    "@id='add-to-cart-button' or @id='buy-now-button' or @id='availability' or "
    "@id='availability_feature_div' or @id='outOfStock' or @id='title_feature_div' or "
    "@id='imageBlock' or @id='main-image-container' or "
    "@id='bylineInfo' or @id='bylineInfo_feature_div' or @id='prodDetails' or "
    "@id='productDetails_feature_div' or @id='detailBulletsWrapper_feature_div' or "
    "@id='averageCustomerReviews' or @id='averageCustomerReviews_feature_div' or "
    "@id='merchantInfoFeature_feature_div' or @id='desktop_buybox' or @id='buybox' or "
    "@id='corePrice_feature_div' or @id='corePriceDisplay_desktop_feature_div' or "
    "@id='feature-bullets' or "
    "@id='title']"
)


def _decode_document(content: str | bytes | None) -> tuple[str, Any]:
    if content is None:
        raise ProductParseError("empty product page content")
    if isinstance(content, bytes):
        text = content.decode("utf-8", errors="replace")
    elif isinstance(content, str):
        text = content
    else:
        raise ProductParseError(
            f"unsupported product page content type: {type(content).__name__}"
        )
    if not text.strip():
        raise ProductParseError("empty product page content")
    try:
        doc = html.fromstring(text)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError, TypeError) as exc:
        raise ProductParseError(f"cannot parse product HTML: {exc}") from exc
    return text, doc


def _looks_like_page_not_found(doc: Any) -> bool:
    title = normalize_text(" ".join(doc.xpath("//title/text()")))
    body = visible_text(doc)
    return bool(_NOT_FOUND_RE.search(title) or _NOT_FOUND_RE.search(body))


def _looks_like_challenge(doc: Any) -> bool:
    title = normalize_text(" ".join(doc.xpath("//title/text()")))
    # The fixture contains the words captcha/robot only inside scripts/styles;
    # visible_text excludes them. Restrict to title + first part of page copy.
    body = visible_text(doc)[:30000]
    return bool(_CHALLENGE_RE.search(title) or _CHALLENGE_RE.search(body))


def _declared_asin_candidates(doc: Any) -> list[tuple[str, str]]:
    """Return ordered ``(asin, source)`` candidates declared by the page."""
    raw_candidates: list[tuple[str, str]] = []

    def add(value: object | None, source: str) -> None:
        if not isinstance(value, str):
            return
        normalized = value.strip().upper()
        if is_valid_asin(normalized):
            raw_candidates.append((normalized, source))

    for node in doc.xpath(
        "//input[(@id='ASIN' or @id='asin') and @value] | "
        "//form[@id='addToCart' or @name='addToCart' or @id='buybox']//input[@name='ASIN' and @value] | "
        "//input[@name='ASIN' and @id='ASIN' and @value]"
    ):
        add(node.get("value"), f"input#{node.get('id') or node.get('name')}")

    # Production product-detail tables (desktop and some mobile layouts).
    for row in doc.xpath(
        "//*[@id='prodDetails']//tr[th] | //*[@id='productDetails_detailBullets_sections1']//tr[th] | "
        "//*[@id='productDetails_db_sections']//tr[th] | //*[@id='productDetails_feature_div']//tr[th]"
    ):
        header = normalize_text(" ".join(row.xpath("./th//text()[not(ancestor::script)]")))
        if header.rstrip(":").strip().casefold() != "asin":
            continue
        cells = row.xpath("./td")
        if cells:
            add(visible_text(cells[0]), "product-details-ASIN-row")

    # Detail-bullets style: <li><span class="a-text-bold">ASIN:</span> B0...</li>
    for item in doc.xpath(
        "//*[@id='detailBulletsWrapper_feature_div']//li[.//span[contains(@class, 'a-text-bold')]]"
    ):
        label = normalize_text(
            " ".join(item.xpath(".//span[contains(@class, 'a-text-bold')][1]//text()"))
        )
        if label.rstrip(":").strip().casefold() != "asin":
            continue
        match = re.search(r"\bASIN\s*:?\s*([A-Za-z0-9]{10})\b", visible_text(item))
        if match:
            add(match.group(1), "detail-bullets-ASIN")

    for value in doc.xpath(
        "//meta[@name='ASIN' or @property='product:retailer_item_id']/@content"
    ):
        add(value, "meta")

    for href in doc.xpath("//link[@rel='canonical']/@href"):
        match = re.search(r"/(?:dp|gp/product)/([A-Za-z0-9]{10})(?:[/?#]|$)", href)
        if match:
            add(match.group(1), "canonical-url")

    # Deduplicate while preserving priority order.
    seen: set[str] = set()
    ordered: list[tuple[str, str]] = []
    for asin, source in raw_candidates:
        if asin not in seen:
            seen.add(asin)
            ordered.append((asin, source))
    return ordered


def _page_has_product_structure(doc: Any) -> bool:
    if doc.xpath(_PRODUCT_MARKER_XPATH):
        return True
    return bool(_extract_title(doc))


def _extract_title(doc: Any) -> str | None:
    for xpath in (
        "//span[@id='productTitle']",
        "//*[@id='productTitle' and not(self::input)]",
        "//*[@data-testid='product-title']",
        "//h1[@id='title']",
    ):
        for node in doc.xpath(xpath):
            text = visible_text(node)
            if text:
                return text
    for value in doc.xpath(
        "//meta[@property='og:title' or @name='title']/@content"
    ):
        text = normalize_text(value)
        if text:
            return text
    return None


def _price_from_scope(scope: Any) -> tuple[int | None, str | None]:
    # Primary buy-box price classes (current / deal / sale price to pay).
    apex_nodes = scope.xpath(
        ".//*[contains(concat(' ', normalize-space(@class), ' '), ' apex-pricetopay-value ')]"
    )
    for node in apex_nodes:
        price, currency = price_from_a_price(node)
        if price is not None:
            return price, currency

    # Standard a-price markup, excluding struck-through/list prices.
    for node in scope.xpath(
        ".//span[contains(concat(' ', normalize-space(@class), ' '), ' a-price ') "
        "and not(contains(@class, 'a-text-price')) "
        "and not(ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' a-text-price ')])]"
    ):
        price, currency = price_from_a_price(node)
        if price is not None:
            return price, currency
    return None, None


_SIMPLE_PRICE_IDS = (
    "priceblock_ourprice",
    "priceblock_dealprice",
    "priceblock_saleprice",
    "priceblock_pospromoprice",
    "price_inside_buybox",
    "newBuyBoxPrice",
    "current-price",
)


def _extract_price(doc: Any) -> tuple[int | None, str | None]:
    # Ordered primary buy-box scopes. Deliberately excludes recommendation
    # widgets (#value-pick-price-view) and shipping/total wrappers.
    for container_id in (
        "corePrice_feature_div",
        "corePriceDisplay_desktop_feature_div",
        "corePriceDisplay_mobile_feature_div",
        "apex_desktop",
        "desktop_buybox",
        "buyBoxAccordion",
        "buybox",
        "price",
    ):
        scopes = doc.xpath(f"//*[@id='{container_id}']")
        for scope in scopes:
            price, currency = _price_from_scope(scope)
            if price is not None:
                return _with_currency_fallback(doc, price, currency)

    for element_id in _SIMPLE_PRICE_IDS:
        for node in doc.xpath(f"//*[@id='{element_id}']"):
            price, currency = parse_price(visible_text(node))
            if price is not None:
                return _with_currency_fallback(doc, price, currency)

    # Last DOM-document-order fallback: only buy-box price-value nodes.
    for node in doc.xpath(
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' apex-pricetopay-value ')]"
    ):
        price, currency = price_from_a_price(node)
        if price is not None:
            return _with_currency_fallback(doc, price, currency)

    # Structured microdata fallback (amounts here are bare decimals).
    for meta in doc.xpath("//meta[@itemprop='price']/@content"):
        price, currency = parse_price(meta)
        if price is not None:
            currency = currency or currency_from_meta(doc)
            return price, currency
    return None, None


def currency_from_meta(doc: Any) -> str | None:
    for value in doc.xpath(
        "//meta[@itemprop='priceCurrency']/@content | //*[@itemprop='priceCurrency']/@content"
    ):
        code = currency_from_token(value)
        if code:
            return code
    return None


def _with_currency_fallback(
    doc: Any, price: int | None, currency: str | None
) -> tuple[int | None, str | None]:
    if price is not None and currency is None:
        currency = currency_from_meta(doc)
    return price, currency


def _extract_rating(doc: Any) -> float | None:
    for node in doc.xpath(
        "//*[@id='acrPopover' or @id='averageCustomerReviews']/@title"
    ):
        rating = parse_rating(node)
        if rating is not None:
            return rating
    for xpath in (
        "//*[@id='acrPopover']//span[contains(@class, 'a-icon-alt')]",
        "//*[@id='averageCustomerReviews']//span[contains(@class, 'a-icon-alt')]",
        "//*[@id='averageCustomerReviews_feature_div']//span[contains(@class, 'a-icon-alt')]",
        "//*[@id='averageCustomerReviews']//*[@data-hook='rating-out-of-text']",
        "//*[@id='rating-out-of-text']",
    ):
        for node in doc.xpath(xpath):
            rating = parse_rating(visible_text(node))
            if rating is not None:
                return rating
    # Fallback: Customer Reviews row in the product details table.
    for row in doc.xpath(
        "//*[@id='prodDetails']//tr[th] | //*[@id='productDetails_detailBullets_sections1']//tr[th]"
    ):
        label = normalize_text(" ".join(row.xpath("./th//text()")))
        if label.rstrip(":").strip().casefold() != "customer reviews":
            continue
        cells = row.xpath("./td")
        if not cells:
            continue
        # Avoid script text in the td that follows the rating widget.
        visible = " ".join(
            cells[0].xpath(
                ".//text()[not(ancestor::script) and not(ancestor::style)]"
            )
        )
        rating = parse_rating(visible)
        if rating is not None:
            return rating
    return None


def _extract_ratings_count(doc: Any) -> int | None:
    for node in doc.xpath("//*[@id='acrCustomerReviewText']"):
        aria = normalize_text(node.get("aria-label"))
        match = re.search(r"([\d,]+)\s+(?:ratings?|reviews?)\b", aria, re.IGNORECASE)
        count = parse_count(match.group(1)) if match else None
        if count is None:
            count = parse_count(visible_text(node))
        if count is not None:
            return count
    for xpath in (
        "//*[@id='averageCustomerReviews']//*[@data-hook='total-review-count']",
        "//*[@id='reviewsAccordionRow']//*[@id='acrCustomerReviewText']",
    ):
        for node in doc.xpath(xpath):
            count = parse_count(visible_text(node) or node.get("aria-label"))
            if count is not None:
                return count
    return None


def _extract_stock(doc: Any) -> tuple[bool | None, bool]:
    """Return ``(in_stock, explicitly_unavailable)``."""
    availability_texts: list[str] = []
    for node in doc.xpath(
        "//*[@id='availability'] | //*[@id='availability_feature_div'] | "
        "//*[@id='availabilityInsideBuyBox_feature_div'] | //*[@id='outOfStock']"
    ):
        if is_marked_hidden(node):
            continue
        text = visible_text(node)
        if text:
            availability_texts.append(text)
    combined = " ".join(availability_texts)

    if _OUT_OF_STOCK_RE.search(combined):
        return False, True
    if _IN_STOCK_RE.search(combined):
        return True, False

    for node in doc.xpath("//*[@id='outOfStock']"):
        if not is_marked_hidden(node) and visible_text(node):
            return False, True

    if doc.xpath(
        "//*[@id='add-to-cart-button' or @id='buy-now-button'] | "
        "//form[@id='addToCart']//*[@name='submit.add-to-cart']"
    ):
        return True, False
    return None, False


def _extract_promo(doc: Any) -> str | None:
    candidates: list[Any] = []
    # Product-page promo/coupon/deal widgets all carry these id prefixes.
    candidates.extend(
        doc.xpath(
            "//*[@id and (starts-with(@id, 'coupon') or starts-with(@id, 'promo') "
            "or starts-with(@id, 'deal') or starts-with(@id, 'savings') "
            "or starts-with(@id, 'discount') or starts-with(@id, 'rebate') "
            "or starts-with(@id, 'promotion'))]"
        )
    )
    for class_token in (
        "couponBadge",
        "promoPriceBlockMessage",
        "couponLabelText",
        "dealBadge",
        "coupon",
        "promoMessage",
    ):
        candidates.extend(
            doc.xpath(
                f"//*[contains(concat(' ', normalize-space(@class), ' '), ' {class_token} ')]"
            )
        )
    candidates.extend(
        doc.xpath(
            "//*[@class and (contains(@class, 'coupon') or contains(@class, 'promoPrice'))]"
        )
    )

    texts: list[str] = []
    seen: set[str] = set()
    for node in candidates:
        tag = node.tag if isinstance(node.tag, str) else ""
        if tag.lower() in {"script", "style", "noscript", "template", "meta", "link"}:
            continue
        if is_marked_hidden(node):
            continue
        # Never read global navigation/header/footer deal links as product promo.
        if node.xpath("ancestor-or-self::nav or ancestor-or-self::header or ancestor-or-self::footer"):
            continue
        text = visible_text(node)
        if not text or len(text) > 400:
            continue
        if not _PROMO_HINT_RE.search(text):
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        texts.append(text)
    return " | ".join(texts) if texts else None


def _clean_brand_name(raw: str | None) -> str | None:
    text = normalize_text(raw)
    if not text:
        return None
    # Byline copy: "Visit the Dynamene Store" / "Brand: Dynamene".
    was_visit = bool(re.match(r"^(?:visit\s+the|visit)\s+", text, re.IGNORECASE))
    text = re.sub(
        r"^(?:visit\s+the|visit|brand\s*:|brand\s+name\s*:)\s*",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    if was_visit:
        text = re.sub(r"\s+Store$", "", text, flags=re.IGNORECASE).strip()
    return text or None


def _clean_seller_name(raw: str | None) -> str | None:
    text = normalize_text(raw)
    if not text:
        return None
    text = re.sub(
        r"^(?:sold\s+by|ships\s+from\s+and\s+sold\s+by|dispatched\s+from\s+and\s+sold\s+by)\s*:?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip(" :")
    return text or None


def _extract_brand(doc: Any) -> tuple[str | None, str | None]:
    brand_name: str | None = None
    brand_id: str | None = None

    nodes = doc.xpath("//*[@id='bylineInfo']") or doc.xpath(
        "//*[@id='bylineInfo_feature_div']"
    )
    for node in nodes:
        brand_name = _clean_brand_name(visible_text(node))
        if brand_name:
            break

    # The byline anchor is the authoritative brand-store link.
    hrefs = doc.xpath("//*[@id='bylineInfo']/@href")
    if not hrefs:
        hrefs = doc.xpath(
            "//*[@id='bylineInfo_feature_div']//a[@href]/@href | "
            "//*[@id='brandStoreLink']/@href | //a[@id='brand']/@href"
        )
    if not hrefs:
        hrefs = doc.xpath("//*[@id='centerCol']//a[contains(@href, '/stores/')]/@href")
    for href in hrefs:
        m = re.search(r"/stores/(?:[^/?#]+/)?page/([A-Za-z0-9][A-Za-z0-9-]{7,})", href)
        if m:
            brand_id = m.group(1)
            break

    if not brand_name:
        # Product detail table "Brand Name" / "Brand" row.
        for row in doc.xpath(
            "//*[@id='prodDetails']//tr[th] | //*[@id='productDetails_detailBullets_sections1']//tr[th] | "
            "//*[@id='productDetails_feature_div']//tr[th]"
        ):
            label = normalize_text(" ".join(row.xpath("./th//text()")))
            if label.rstrip(":").strip().casefold() not in {"brand", "brand name"}:
                continue
            cells = row.xpath("./td")
            if cells:
                brand_name = _clean_brand_name(visible_text(cells[0]))
                if brand_name:
                    break
    return brand_name, brand_id


def _seller_id_from_href(href: str) -> str | None:
    if not href:
        return None
    try:
        parts = urlsplit(href)
        query = parse_qs(parts.query)
        for key in ("seller", "sellerId", "seller_id", "merchantId", "merchantID"):
            values = query.get(key)
            if values:
                value = normalize_text(values[0])
                if re.fullmatch(r"[A-Za-z0-9_-]{3,}", value):
                    return value
        m = re.search(r"/seller/([A-Za-z0-9_-]{3,})(?:[/?#]|$)", parts.path)
        if m:
            return m.group(1)
    except ValueError:
        pass
    # Relative/odd hrefs still parse with the regex fallback.
    m = re.search(r"[?&](?:seller|sellerId|seller_id|merchantId|merchantID)=([A-Za-z0-9_-]+)", href)
    return m.group(1) if m else None


def _extract_seller(doc: Any, raw_text: str) -> tuple[str | None, str | None]:
    seller_name: str | None = None
    seller_id: str | None = None

    # Visible seller trigger link(s); the first non-empty is the featured seller.
    for node in doc.xpath(
        "//*[@id='sellerProfileTriggerId' or @id='merchantProfileTriggerId']"
    ):
        text = visible_text(node)
        if text:
            seller_name = _clean_seller_name(text)
            if seller_name:
                break
    if not seller_name:
        for node in doc.xpath(
            "//*[@id='merchantInfoFeature_feature_div' or @id='merchant-info' or "
            "@id='merchant-info-wrapper' or @id='tabular-buybox' or @id='desktop_buybox']"
        ):
            text = visible_text(node)
            match = re.search(
                r"(?:Sold\s+by|Ships\s+from\s+and\s+sold\s+by|Dispatched\s+from\s+and\s+sold\s+by)"
                r"\s*:?\s*(.+?)(?=\s+(?:Ships\s+from|Sold\s+by|Gift[- ]?wrap|Add\s+a\s+gift|$))",
                text,
                re.IGNORECASE,
            )
            if match:
                candidate = _clean_seller_name(match.group(1))
                if candidate:
                    seller_name = candidate
                    break
    if not seller_name:
        for row in doc.xpath(
            "//*[@id='prodDetails']//tr[th] | //*[@id='tabular-buybox']//tr"
        ):
            label = normalize_text(" ".join(row.xpath("./th//text()")))
            if label.rstrip(":").strip().casefold() != "seller":
                continue
            cells = row.xpath("./td")
            if cells:
                seller_name = _clean_seller_name(visible_text(cells[0]))
                if seller_name:
                    break

    # Merchant ID: primary add-to-cart form input is the featured seller.
    for node in doc.xpath("//input[@id='merchantID' or @name='merchantID']"):
        value = normalize_text(node.get("value"))
        if re.fullmatch(r"[A-Za-z0-9_-]{3,}", value):
            seller_id = value
            break
    if seller_id is None:
        for href in doc.xpath(
            "//*[@id='sellerProfileTriggerId']/@href | "
            "//*[@id='merchantInfoFeature_feature_div']//a[@href]/@href | "
            "//*[@id='merchant-info']//a[@href]/@href"
        ):
            seller_id = _seller_id_from_href(href)
            if seller_id:
                break
    if seller_id is None:
        # Availability JSON / buybox scripts carry merchantId on many layouts.
        match = re.search(
            r"""["']merchantId["']\s*:\s*["']([A-Za-z0-9_-]{3,})["']""",
            raw_text,
        )
        if match:
            seller_id = match.group(1)
    return seller_name, seller_id


def _bsr_category_node(href: str | None) -> str | None:
    if not href:
        return None
    try:
        query = parse_qs(urlsplit(href).query)
        for value in query.get("node", []):
            if value.isdigit():
                return value
    except ValueError:
        pass
    match = re.search(r"[?&]node=(\d+)", href)
    if match:
        return match.group(1)
    match = re.search(r"/(?:gp/)?bestsellers/(?:[^/?#]+/)?(\d+)(?:[/?#]|$)", href)
    if match:
        return match.group(1)
    return None


def _breadcrumb_records(doc: Any) -> dict[str, tuple[str | None, str | None]]:
    records: dict[str, tuple[str | None, str | None]] = {}
    for anchor in doc.xpath(
        "//*[@id='wayfinding-breadcrumbs_feature_div']//a[@href] | "
        "//*[@id='desktop-breadcrumbs_feature_div']//a[@href]"
    ):
        name = visible_text(anchor)
        href = (anchor.get("href") or "").strip()
        if not name or not href:
            continue
        key = name.casefold()
        if key not in records:
            records[key] = (
                _bsr_category_node(href),
                urljoin(_BASE_URL, href),
            )
    return records


_BSR_LABEL_XPATH = (
    "//*[(self::th or self::td or self::span or self::b or self::strong or self::p or self::li) "
    "and (normalize-space(.)='Best Sellers Rank' or normalize-space(.)='Best Sellers Rank:')]"
)


def _extract_bsr(doc: Any, warnings: list[str]) -> list[BsrEntry]:
    breadcrumbs = _breadcrumb_records(doc)
    entries: list[BsrEntry] = []
    seen_keys: set[tuple[int, str]] = set()
    seen_scopes: set[str] = set()
    tree = doc.getroottree()

    for label in doc.xpath(_BSR_LABEL_XPATH):
        trs = label.xpath("ancestor-or-self::tr[1]")
        if trs:
            scope = trs[0]
        else:
            lis = label.xpath("ancestor-or-self::li[1]")
            scope = lis[0] if lis else label.getparent()
        if scope is None:
            continue
        try:
            scope_path = tree.getpath(scope)
        except Exception:
            scope_path = ""
        if scope_path and scope_path in seen_scopes:
            continue
        if scope_path:
            seen_scopes.add(scope_path)

        text = visible_text(scope)
        # Remove label and the "See Top 100 in ..." helper phrase.
        text = re.sub(r"Best\s+Sellers\s+Rank\s*:?", " ", text, flags=re.IGNORECASE)
        text = re.sub(
            r"\(\s*See\s+Top\s+100\b[^)]*\)", " ", text, flags=re.IGNORECASE
        )
        text = re.sub(r"\s*\(\s*See\s+Top\s+100\b.*$", "", text, flags=re.IGNORECASE)
        text = normalize_text(text)

        anchors = []
        for anchor in scope.xpath(".//a[@href]"):
            anchor_text = visible_text(anchor)
            href = (anchor.get("href") or "").strip()
            if anchor_text and href:
                anchors.append((anchor_text, href))

        for match in re.finditer(
            r"#\s*([\d,]+)\s+in\s+(.+?)(?=\s*#\s*\d[\d,]*\s+in\s+|$)",
            text,
            flags=re.IGNORECASE,
        ):
            rank_digits = match.group(1).replace(",", "")
            if not rank_digits.isdigit():
                continue
            rank = int(rank_digits)
            category = normalize_text(match.group(2)).strip(" ;,|")
            if rank <= 0 or not category:
                continue
            key = (rank, category.casefold())
            if key in seen_keys:
                continue
            seen_keys.add(key)

            direct_href: str | None = None
            for anchor_text, href in anchors:
                if anchor_text.casefold() == category.casefold():
                    direct_href = href
                    break

            node = _bsr_category_node(direct_href) if direct_href else None
            breadcrumb = breadcrumbs.get(category.casefold())
            if breadcrumb:
                if node is None:
                    node = breadcrumb[0]
                if direct_href is None:
                    url = breadcrumb[1]
                else:
                    url = urljoin(_BASE_URL, direct_href)
            else:
                url = urljoin(_BASE_URL, direct_href) if direct_href else None
            entries.append(
                BsrEntry(
                    rank=rank,
                    category=category,
                    category_node=node,
                    category_url=url,
                )
            )

    if not entries:
        warnings.append("Best Sellers Rank information not found")
    return entries


def parse_product_page(
    content: str | bytes | None,
    requested_asin: str | None = None,
) -> ParsedProduct:
    """Parse one downloaded Amazon product detail page.

    If ``requested_asin`` is supplied and the page clearly declares a different
    main ASIN, :class:`AsinMismatchError` is raised. Calling without
    ``requested_asin`` skips that comparison entirely.
    """
    raw_text, doc = _decode_document(content)
    warnings: list[str] = []

    requested: str | None = None
    if requested_asin is not None:
        requested = normalize_text(requested_asin).upper()
        if not is_valid_asin(requested):
            raise AsinMismatchError(
                f"requested ASIN {requested_asin!r} is not a valid 10-character ASIN"
            )

    candidates = _declared_asin_candidates(doc)
    declared_asin = candidates[0][0] if candidates else None
    if len(candidates) > 1:
        warnings.append(
            "multiple ASIN candidates on page: "
            + ", ".join(f"{asin} ({source})" for asin, source in candidates)
            + f"; using {declared_asin}"
        )

    if declared_asin is not None and requested is not None and declared_asin != requested:
        raise AsinMismatchError(
            f"page ASIN {declared_asin} does not match requested ASIN {requested}"
        )

    if declared_asin is None:
        if _looks_like_page_not_found(doc):
            warnings.append("explicit Page Not Found page; no product ASIN present")
            return ParsedProduct(
                asin=requested or "",
                outcome="not_found",
                warnings=warnings,
            )
        if _looks_like_challenge(doc):
            raise ProductParseError(
                "Amazon challenge/captcha page encountered; cannot parse product structure"
            )
        raise ProductParseError(
            "no product ASIN or recognisable product page structure found"
        )

    if not _page_has_product_structure(doc):
        raise ProductParseError(
            f"page declares ASIN {declared_asin} but has no recognisable product structure"
        )

    title = _extract_title(doc)
    brand_name, brand_id = _extract_brand(doc)
    price_minor, currency = _extract_price(doc)
    rating = _extract_rating(doc)
    ratings_count = _extract_ratings_count(doc)
    promo_text = _extract_promo(doc)
    in_stock, unavailable = _extract_stock(doc)
    seller_name, seller_id = _extract_seller(doc, raw_text)
    bsr = _extract_bsr(doc, warnings)

    if price_minor is None:
        warnings.append("current price not found")
    if rating is None:
        warnings.append("rating not found")
    if ratings_count is None:
        warnings.append("ratings count not found")
    if in_stock is None:
        warnings.append("stock state not found")
    if seller_name is None or seller_id is None:
        warnings.append("seller store name or id not found")
    if brand_name is None or brand_id is None:
        warnings.append("brand store name or id not found")

    outcome = "unavailable" if unavailable else "ok"
    return ParsedProduct(
        asin=declared_asin,
        outcome=outcome,
        title=title,
        brand=brand_name,
        price_minor=price_minor,
        currency=currency if price_minor is not None else None,
        promo_text=promo_text,
        rating=rating,
        ratings_count=ratings_count,
        in_stock=in_stock,
        seller_store_id=seller_id,
        seller_store_name=seller_name,
        brand_store_id=brand_id,
        brand_store_name=brand_name,
        bsr=bsr,
        warnings=warnings,
    )
