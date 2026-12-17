"""Async web search providers and exact-domain filtering for Faculty Scout."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from ddgs import DDGS
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception, stop_after_attempt, wait_exponential
from tenacity.wait import wait_base

from .config import SearchConfig
from .logging_config import get_logger
from .models import SearchResult

_log = get_logger("search")

_TRANSIENT_HTTP_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})

BLOCKED_DOMAINS: frozenset[str] = frozenset(
    {
        "linkedin.com",
        "facebook.com",
        "twitter.com",
        "x.com",
        "youtube.com",
        "instagram.com",
        "wikipedia.org",
        "scholar.google.com",
        "researchgate.net",
        "semanticscholar.org",
        "orcid.org",
        "github.com",
        "reddit.com",
        "quora.com",
        "zhihu.com",
        "baidu.com",
    }
)


@runtime_checkable
class SearchProvider(Protocol):
    """Unified async web search interface."""

    async def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        """Execute a web search and return normalized results."""
        ...


def is_blocked_domain(url: str) -> bool:
    """Return True if ``url``'s hostname matches or is a subdomain of ``BLOCKED_DOMAINS``."""
    if not url or not isinstance(url, str):
        return False
    candidate = url.strip()
    if not candidate or candidate.startswith(("/", "./", "../", "?", "#")):
        return False
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == domain or host.endswith(f".{domain}") for domain in BLOCKED_DOMAINS)


def _extract_retry_after(exc: BaseException | None) -> float | None:
    if exc is None:
        return None
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return None


class _SearchRetryWait(wait_base):
    def __init__(self, base: float = 1.0, max_wait: float = 30.0) -> None:
        self._exp = wait_exponential(multiplier=base, min=base, max=max_wait)
        self._max_wait = max_wait

    def __call__(self, retry_state: RetryCallState) -> float:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        retry_after = _extract_retry_after(exc)
        if retry_after is not None:
            return min(retry_after, self._max_wait)
        return float(self._exp(retry_state))


def _is_transient_search_error(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (
            RatelimitException,
            TimeoutException,
            DDGSException,
            TimeoutError,
            ConnectionError,
            OSError,
            httpx.TimeoutException,
            httpx.TransportError,
        ),
    ):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _TRANSIENT_HTTP_STATUS_CODES
    return False


async def _sleep_via_asyncio(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _normalize_results(raw_items: list[dict[str, Any]], limit: int) -> list[SearchResult]:
    results: list[SearchResult] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("href") or item.get("link") or "").strip()
        if not url:
            continue
        title = str(item.get("title") or "").strip()
        snippet = str(
            item.get("snippet")
            or item.get("body")
            or item.get("content")
            or item.get("description")
            or ""
        ).strip()
        results.append(SearchResult(title=title, url=url, snippet=snippet))
        if len(results) >= limit:
            break
    return results


class DuckDuckGoSearch:
    """Async DuckDuckGo search backend running ``ddgs.DDGS().text`` in a worker thread."""

    def __init__(
        self,
        config: SearchConfig | None = None,
        *,
        max_results: int = 8,
        max_retries: int = 3,
        ddgs_factory: Callable[[], Any] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._default_max_results = config.max_results if config is not None else max_results
        self._max_retries = max(0, max_retries)
        self._ddgs_factory = ddgs_factory or DDGS
        self._sleep = sleep or _sleep_via_asyncio

    async def search(self, query: str, max_results: int | None = None) -> list[SearchResult]:
        cleaned_query = query.strip()
        if not cleaned_query:
            return []
        limit = max(1, self._default_max_results if max_results is None else max_results)

        def _sync_search() -> list[dict[str, Any]]:
            client = self._ddgs_factory()
            try:
                raw = client.text(cleaned_query, max_results=limit)
                return list(raw) if raw else []
            except DDGSException as exc:
                # ddgs raises DDGSException("No results found.") when a search legitimately returns empty.
                if (
                    not isinstance(exc, (RatelimitException, TimeoutException))
                    and str(exc).strip().lower() == "no results found."
                ):
                    return []
                raise

        attempts = 1 + self._max_retries
        async for attempt in AsyncRetrying(
            sleep=self._sleep,
            stop=stop_after_attempt(attempts),
            wait=_SearchRetryWait(base=1.0, max_wait=20.0),
            retry=retry_if_exception(_is_transient_search_error),
            reraise=True,
        ):
            with attempt:
                raw_items = await asyncio.to_thread(_sync_search)
                return _normalize_results(raw_items, limit)

        return []  # pragma: no cover


class _BaseHTTPXSearch:
    """Shared async ``httpx`` execution, API-key guard, and retries for paid search APIs."""

    provider_name: str = "search"

    def __init__(
        self,
        api_key: str | SearchConfig = "",
        *,
        max_results: int = 8,
        timeout: float = 20.0,
        max_retries: int = 2,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if isinstance(api_key, SearchConfig):
            resolved_key = api_key.api_key.strip()
            default_max = api_key.max_results
        else:
            resolved_key = api_key.strip()
            default_max = max_results

        if not resolved_key:
            raise ValueError(f"{self.provider_name} search requires a non-empty api_key")

        self._api_key = resolved_key
        self._default_max_results = default_max
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._external_client = client
        self._transport = transport
        self._sleep = sleep or _sleep_via_asyncio

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async def _once() -> dict[str, Any]:
            if self._external_client is not None:
                resp = await self._external_client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=self._timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else {}

            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
                resp = await client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                )
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else {}

        attempts = 1 + self._max_retries
        async for attempt in AsyncRetrying(
            sleep=self._sleep,
            stop=stop_after_attempt(attempts),
            wait=_SearchRetryWait(base=0.5, max_wait=15.0),
            retry=retry_if_exception(_is_transient_search_error),
            reraise=True,
        ):
            with attempt:
                return await _once()

        return {}  # pragma: no cover


class SerperSearch(_BaseHTTPXSearch):
    """Google search via Serper.dev API (https://google.serper.dev/search)."""

    provider_name = "Serper"
    ENDPOINT = "https://google.serper.dev/search"

    async def search(self, query: str, max_results: int | None = None) -> list[SearchResult]:
        cleaned_query = query.strip()
        if not cleaned_query:
            return []
        limit = max(1, self._default_max_results if max_results is None else max_results)
        payload = await self._request_json(
            "POST",
            self.ENDPOINT,
            headers={"X-API-KEY": self._api_key, "Content-Type": "application/json"},
            json_body={"q": cleaned_query, "num": limit},
        )
        organic = payload.get("organic") or []
        if not isinstance(organic, list):
            return []
        return _normalize_results(organic, limit)


class TavilySearch(_BaseHTTPXSearch):
    """Web search via Tavily Search API (https://api.tavily.com/search)."""

    provider_name = "Tavily"
    ENDPOINT = "https://api.tavily.com/search"

    async def search(self, query: str, max_results: int | None = None) -> list[SearchResult]:
        cleaned_query = query.strip()
        if not cleaned_query:
            return []
        limit = max(1, self._default_max_results if max_results is None else max_results)
        payload = await self._request_json(
            "POST",
            self.ENDPOINT,
            headers={"Content-Type": "application/json"},
            json_body={
                "api_key": self._api_key,
                "query": cleaned_query,
                "max_results": limit,
            },
        )
        raw_results = payload.get("results") or []
        if not isinstance(raw_results, list):
            return []
        return _normalize_results(raw_results, limit)


class BraveSearch(_BaseHTTPXSearch):
    """Web search via Brave Search API (https://api.search.brave.com/res/v1/web/search)."""

    provider_name = "Brave"
    ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

    async def search(self, query: str, max_results: int | None = None) -> list[SearchResult]:
        cleaned_query = query.strip()
        if not cleaned_query:
            return []
        limit = max(1, self._default_max_results if max_results is None else max_results)
        payload = await self._request_json(
            "GET",
            self.ENDPOINT,
            headers={"X-Subscription-Token": self._api_key, "Accept": "application/json"},
            params={"q": cleaned_query, "count": limit},
        )
        web = payload.get("web") or {}
        if not isinstance(web, dict):
            return []
        raw_results = web.get("results") or []
        if not isinstance(raw_results, list):
            return []
        return _normalize_results(raw_results, limit)


def create_search_provider(config: SearchConfig) -> SearchProvider:
    """Instantiate the configured ``SearchProvider`` implementation."""
    if config.provider == "duckduckgo":
        return DuckDuckGoSearch(config)
    if config.provider == "serper":
        return SerperSearch(config)
    if config.provider == "tavily":
        return TavilySearch(config)
    if config.provider == "brave":
        return BraveSearch(config)
    raise ValueError(f"Unsupported search provider: {config.provider!r}")
