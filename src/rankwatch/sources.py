"""Fetcher 适配器：默认低频 HTTP 直连；刷新状态机只依赖 Fetcher.fetch 接口。

合规边界：不登录、不使用代理轮换、不破解验证码。检测到验证码/机器人拦截页
时抛出 BlockedError，由刷新引擎停止后续请求并提示用户。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol

import httpx

from .timeutil import utc_now_iso


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
}

BLOCK_MARKERS = (
    "enter the characters you see below",
    "sorry, we just need to make sure you're not a robot",
    "to discuss automated access to amazon data please contact api-services-support@amazon.com",
    "/errors/validatecaptcha",
    "opfcaptcha",
)


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int
    content: bytes
    content_type: str | None
    fetched_at: str
    source: str = "http"

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


class FetchError(Exception):
    def __init__(self, message: str, *, url: str | None = None, status_code: int | None = None):
        self.url = url
        self.status_code = status_code
        super().__init__(message)


class RetryableFetchError(FetchError):
    """网络超时、5xx、429 等可重试错误。"""


class BlockedError(FetchError):
    """验证码/机器人拦截页；不应重试或视为掉榜。"""


class NotFoundFetchError(FetchError):
    """商品页 404/410，可作为 terminal not_found；榜单页 404 按普通失败处理。"""


class Fetcher(Protocol):
    def fetch(self, url: str, *, purpose: str = "general") -> FetchResult:
        """获取一个 URL。失败抛出 FetchError 子类。"""
        ...


def looks_blocked(content: bytes) -> bool:
    """识别 Amazon 验证码/机器人拦截页。保守：仅在明确标志出现时返回 True。"""
    head = content[:300_000].decode("utf-8", errors="ignore").lower()
    if any(marker in head for marker in BLOCK_MARKERS):
        return True
    # 某些拦截页只有简短 title；避免把正常页面 footer 里的 captcha 字样误判
    if "<title>" in head:
        title = head.split("<title>", 1)[1].split("</title>", 1)[0]
        if "robot check" in title or "captcha" in title:
            return True
    return False


class HttpFetcher:
    """httpx 同步 GET。每次请求独立超时；不自动重试（重试由刷新引擎控制）。"""

    def __init__(
        self,
        *,
        timeout_s: float = 30.0,
        client: httpx.Client | None = None,
        headers: dict[str, str] | None = None,
    ):
        self.timeout_s = timeout_s
        self._owns_client = client is None
        self._client = client or httpx.Client(
            follow_redirects=True,
            timeout=httpx.Timeout(timeout_s),
            headers=headers or DEFAULT_HEADERS,
        )

    def fetch(self, url: str, *, purpose: str = "general") -> FetchResult:
        try:
            response = self._client.get(url)
        except httpx.TimeoutException as exc:
            raise RetryableFetchError(f"请求超时: {url}", url=url) from exc
        except httpx.HTTPError as exc:
            raise RetryableFetchError(f"网络错误: {exc}", url=url) from exc
        fetched_at = utc_now_iso()
        content = response.content
        content_type = response.headers.get("content-type")
        if response.status_code in (404, 410) and purpose.startswith("product"):
            raise NotFoundFetchError(f"HTTP {response.status_code}: {url}", url=url, status_code=response.status_code)
        if response.status_code == 429:
            raise RetryableFetchError("HTTP 429 请求被限流", url=url, status_code=429)
        if response.status_code >= 500:
            raise RetryableFetchError(f"HTTP {response.status_code}", url=url, status_code=response.status_code)
        if response.status_code >= 400:
            if looks_blocked(content):
                raise BlockedError(f"HTTP {response.status_code} 并识别到拦截页", url=url, status_code=response.status_code)
            raise RetryableFetchError(f"HTTP {response.status_code}", url=url, status_code=response.status_code)
        if looks_blocked(content):
            raise BlockedError("识别到验证码/机器人拦截页，已停止后续请求", url=url, status_code=response.status_code)
        return FetchResult(
            url=str(response.url),
            status_code=response.status_code,
            content=content,
            content_type=content_type,
            fetched_at=fetched_at,
            source="http",
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "HttpFetcher":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def polite_sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)
