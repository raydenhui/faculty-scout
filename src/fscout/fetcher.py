"""SSRF-safe, rate-limited async HTTP + Playwright page fetcher for Faculty Scout."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from playwright.async_api import Browser, Playwright, Route, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from .config import ScrapingConfig
from .logging_config import get_logger
from .models import FetchResult

_log = get_logger("fetcher")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_BLOCKED_STATUS_CODES = frozenset({401, 403, 429, 503})
_ALLOWED_HTML_MIMES = frozenset({"", "text/html", "application/xhtml+xml"})
_TRACKING_PARAM_EXACT = frozenset({"fbclid", "gclid", "_ga"})

_COUNTRY_SECOND_LEVEL_DOMAINS = frozenset(
    {
        "ac",
        "asn",
        "co",
        "com",
        "edu",
        "go",
        "gob",
        "gouv",
        "gov",
        "id",
        "lg",
        "ltd",
        "mil",
        "mod",
        "ne",
        "net",
        "nhs",
        "or",
        "org",
        "plc",
        "res",
        "sch",
    }
)

_BLOCK_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "access denied",
    "403 forbidden",
    "401 unauthorized",
    "429 too many requests",
    "verify you are human",
    "human verification",
    "checking your browser",
    "ddos-guard",
    "error 1020",
    "error 1015",
)

_NOSCRIPT_JS_MARKERS = (
    "enable javascript",
    "javascript is required",
    "turn on javascript",
    "requires javascript",
    "please enable js",
    "without javascript",
    "javascript must be enabled",
    "browser does not support javascript",
)

_LOAD_MORE_PATTERN = re.compile(
    r"\b(load\s+more|show\s+more|show\s+all|view\s+all|see\s+more|more\s+faculty|more\s+people|load\s+all)\b"
    r"|展开|加载更多|顯示更多",
    re.IGNORECASE,
)

_META_CHARSET_RE = re.compile(rb'<meta[^>]+charset=["\']?\s*([A-Za-z0-9._-]+)', re.IGNORECASE)

_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
_TRACKER_DOMAINS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "connect.facebook.net",
    "facebook.net",
    "hotjar.com",
    "clarity.ms",
    "mixpanel.com",
    "segment.io",
    "segment.com",
    "amplitude.com",
    "sentry.io",
)


class _UnsafeRedirectError(ValueError):
    """Internal sentinel raised when an HTTP redirect targets an unsafe URL."""


@runtime_checkable
class FetcherProtocol(Protocol):
    """Async web fetcher interface."""

    async def fetch(
        self,
        url: str,
        *,
        use_browser: bool = False,
        expand_dynamic: bool = False,
    ) -> FetchResult:
        """Fetch ``url`` via HTTP or Playwright and return a ``FetchResult``."""
        ...

    async def close(self) -> None:
        """Close pooled HTTP and browser resources."""
        ...


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_disallowed_ip(ip.ipv4_mapped)
    return False


def is_safe_url(url: str) -> bool:
    """Allow only public ``http``/``https`` URLs; reject localhost, internal domains, and private IPs."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False

    try:
        parsed = urlsplit(cleaned)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return False
        port = parsed.port
        if port is not None and not (1 <= port <= 65535):
            return False
        raw_host = parsed.hostname
    except ValueError:
        return False

    if not raw_host:
        return False
    if "%" in raw_host:
        return False

    host = raw_host.lower().rstrip(".")
    if not host or ".." in host:
        return False

    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True

    return not _is_disallowed_ip(ip)


def _remove_dot_segments(path: str) -> str:
    """Resolve ``.`` and ``..`` segments according to RFC 3986 section 5.2.4."""
    input_buf = path
    output: list[str] = []
    while input_buf:
        if input_buf.startswith("../"):
            input_buf = input_buf[3:]
        elif input_buf.startswith("./"):
            input_buf = input_buf[2:]
        elif input_buf.startswith("/./"):
            input_buf = "/" + input_buf[3:]
        elif input_buf == "/.":
            input_buf = "/"
        elif input_buf.startswith("/../"):
            input_buf = "/" + input_buf[4:]
            if output:
                output.pop()
        elif input_buf == "/..":
            input_buf = "/"
            if output:
                output.pop()
        elif input_buf in (".", ".."):
            input_buf = ""
        else:
            if input_buf.startswith("/"):
                next_slash = input_buf.find("/", 1)
                if next_slash == -1:
                    output.append(input_buf)
                    input_buf = ""
                else:
                    output.append(input_buf[:next_slash])
                    input_buf = input_buf[next_slash:]
            else:
                next_slash = input_buf.find("/")
                if next_slash == -1:
                    output.append(input_buf)
                    input_buf = ""
                else:
                    output.append(input_buf[:next_slash])
                    input_buf = input_buf[next_slash:]
    return "".join(output)


def canonicalize_url(url: str) -> str:
    """Normalize scheme/host, strip default ports and fragments, resolve dot segments, and sort query params."""
    if not url or not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned:
        return ""

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")

    if host:
        formatted_host = f"[{host}]" if ":" in host else host
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
            host_port = f"{formatted_host}:{port}"
        else:
            host_port = formatted_host

        if parsed.username is not None:
            userinfo = (
                f"{parsed.username}:{parsed.password}"
                if parsed.password is not None
                else parsed.username
            )
            netloc = f"{userinfo}@{host_port}"
        else:
            netloc = host_port
    else:
        netloc = parsed.netloc

    path = _remove_dot_segments(parsed.path)
    if scheme and netloc and path == "":
        path = "/"

    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_PARAM_EXACT)
    ]
    filtered_params.sort(key=lambda kv: (kv[0], kv[1]))
    query = urlencode(filtered_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def _extract_hostname(url: str) -> str:
    if not url or not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned or cleaned.startswith(("/", ".", "?", "#")):
        return ""
    candidate = cleaned if "://" in cleaned else f"https://{cleaned}"
    try:
        host = urlsplit(candidate).hostname
    except ValueError:
        return ""
    return (host or "").lower().rstrip(".")


def _registrable_domain(host: str) -> str:
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    labels = [label for label in host.split(".") if label]
    if len(labels) <= 2:
        return ".".join(labels)
    if len(labels[-1]) == 2 and labels[-2] in _COUNTRY_SECOND_LEVEL_DOMAINS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def same_site(url_a: str, url_b: str) -> bool:
    """Return True if ``url_a`` and ``url_b`` share the same registrable site domain."""
    dom_a = _registrable_domain(_extract_hostname(url_a))
    dom_b = _registrable_domain(_extract_hostname(url_b))
    return bool(dom_a and dom_b and dom_a == dom_b)


def detect_blocked_page(status_code: int, html: str) -> tuple[bool, str]:
    """Detect HTTP block statuses or Cloudflare/bot-challenge pages without false-positiving on '403' in content."""
    if status_code in _BLOCKED_STATUS_CODES:
        return True, f"HTTP {status_code}"
    if not html or not html.strip():
        return False, ""

    soup = BeautifulSoup(html, "lxml")
    title_tag = soup.find("title")
    if title_tag is not None:
        title_text = " ".join(title_tag.get_text(" ", strip=True).split()).lower()
        for marker in _BLOCK_TITLE_MARKERS:
            if marker in title_text:
                return True, f"Blocked page title: {title_text[:80]}"

    lower_html = html.lower()
    if "cf-browser-verification" in lower_html:
        return True, "Cloudflare cf-browser-verification challenge"
    if "challenges.cloudflare.com" in lower_html:
        return True, "Cloudflare challenge endpoint detected"
    if soup.find(id="cf-challenge-running") is not None or soup.find(id="challenge-form") is not None:
        return True, "Cloudflare challenge DOM element detected"

    return False, ""


def needs_browser_render(html: str) -> bool:
    """Return True when DOM analysis indicates client-side JS rendering is required."""
    if not html or not html.strip():
        return False

    soup = BeautifulSoup(html, "lxml")

    has_js_noscript = False
    for noscript in soup.find_all("noscript"):
        ns_text = " ".join(noscript.get_text(" ", strip=True).split()).lower()
        if any(marker in ns_text for marker in _NOSCRIPT_JS_MARKERS):
            has_js_noscript = True
            break

    has_next_data = soup.find("script", id="__NEXT_DATA__") is not None
    mount_nodes = soup.select("#root, #app, #__next, #__nuxt, [data-reactroot], [ng-app]")
    has_mount_marker = has_next_data or len(mount_nodes) > 0
    script_count = len(soup.find_all("script"))

    mount_texts = [" ".join(node.get_text(" ", strip=True).split()) for node in mount_nodes]

    for tag in soup.find_all(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()

    visible_text = " ".join(soup.stripped_strings)
    visible_len = len(visible_text)

    if has_js_noscript and visible_len < 200:
        return True

    if has_mount_marker and visible_len < 150:
        return True

    if mount_nodes and all(len(t) < 30 for t in mount_texts) and visible_len < 500:
        return True

    if visible_len == 0 and (script_count > 0 or len(html) > 200):
        return True

    return len(html) > 1500 and visible_len < 80


def _decode_html_bytes(raw_bytes: bytes, declared_encoding: str | None) -> str:
    if raw_bytes.startswith(b"\xef\xbb\xbf") and not declared_encoding:
        return raw_bytes.decode("utf-8-sig", errors="replace")
    candidates: list[str] = []
    if declared_encoding:
        candidates.append(declared_encoding)
    match = _META_CHARSET_RE.search(raw_bytes[:4096])
    if match:
        candidates.append(match.group(1).decode("ascii", errors="ignore"))
    candidates.append("utf-8")

    for enc in candidates:
        try:
            return raw_bytes.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw_bytes.decode("utf-8", errors="replace")


async def _sleep_via_asyncio(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _is_transient_fetch_error(exc: BaseException) -> bool:
    if isinstance(exc, _UnsafeRedirectError):
        return False
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


class Fetcher:
    """Async HTTP-first web fetcher with pooled ``httpx`` client and lazy Playwright upgrade."""

    def __init__(
        self,
        config: ScrapingConfig | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        playwright_starter: Callable[[], Awaitable[Playwright]] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config or ScrapingConfig()
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self._transport = transport
        self._playwright_starter = playwright_starter
        self._sleep = sleep or _sleep_via_asyncio

        self._http_lock = asyncio.Lock()
        self._browser_lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None

        self._domain_locks: dict[str, asyncio.Lock] = {}
        self._domain_last_request: dict[str, float] = {}

    async def __aenter__(self) -> Fetcher:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def _close_browser_locked(self) -> None:
        browser = self._browser
        playwright = self._playwright
        self._browser = None
        self._playwright = None

        if browser is not None:
            try:
                await browser.close()
            except Exception as exc:
                _log.debug("Error closing Playwright browser: %s", exc)
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception as exc:
                _log.debug("Error stopping Playwright driver: %s", exc)

    async def close(self) -> None:
        """Close owned Playwright browser/driver and pooled HTTP client."""
        async with self._browser_lock:
            await self._close_browser_locked()
        if self._http_client is not None and self._owns_http_client:
            client = self._http_client
            self._http_client = None
            await client.aclose()

    async def _rate_limit(self, url: str) -> None:
        delay = self._config.request_delay_sec
        if delay <= 0.0:
            return
        host = _extract_hostname(url) or "_default"
        lock = self._domain_locks.setdefault(host, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            last = self._domain_last_request.get(host)
            if last is not None:
                wait_for = delay - (now - last)
                if wait_for > 0.0:
                    await self._sleep(wait_for)
            self._domain_last_request[host] = time.monotonic()

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        async with self._http_lock:
            if self._http_client is None:
                async def _ssrf_request_hook(request: httpx.Request) -> None:
                    if not is_safe_url(str(request.url)):
                        raise _UnsafeRedirectError(f"Blocked unsafe redirect target: {request.url}")

                self._http_client = httpx.AsyncClient(
                    headers={
                        "User-Agent": DEFAULT_USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                    follow_redirects=True,
                    timeout=float(self._config.browser_timeout),
                    transport=self._transport,
                    event_hooks={"request": [_ssrf_request_hook]},
                    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                )
            return self._http_client

    async def _fetch_http_once(self, url: str) -> FetchResult:
        await self._rate_limit(url)
        client = await self._get_http_client()

        async with client.stream("GET", url) as response:
            final_url = str(response.url)
            if not is_safe_url(final_url):
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status_code=response.status_code,
                    error=f"Blocked unsafe redirect target: {final_url}",
                )

            status_code = response.status_code
            raw_content_type = response.headers.get("content-type", "")
            mime = raw_content_type.split(";", 1)[0].strip().lower()

            if status_code not in _BLOCKED_STATUS_CODES and mime not in _ALLOWED_HTML_MIMES:
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status_code=status_code,
                    content_type=raw_content_type,
                    error=f"Unsupported non-HTML content type: {mime}",
                )

            content_length_raw = response.headers.get("content-length")
            if content_length_raw is not None:
                try:
                    content_length = int(content_length_raw)
                except ValueError:
                    content_length = -1
                if content_length > self._config.max_html_bytes:
                    return FetchResult(
                        url=url,
                        final_url=final_url,
                        status_code=status_code,
                        content_type=raw_content_type,
                        error=(
                            f"Response Content-Length ({content_length}) exceeds "
                            f"max_html_bytes ({self._config.max_html_bytes})"
                        ),
                    )

            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > self._config.max_html_bytes:
                    return FetchResult(
                        url=url,
                        final_url=final_url,
                        status_code=status_code,
                        content_type=raw_content_type,
                        error=f"Response body exceeds max_html_bytes ({self._config.max_html_bytes})",
                    )
                chunks.append(chunk)

            html = _decode_html_bytes(b"".join(chunks), response.encoding)
            blocked, block_reason = detect_blocked_page(status_code, html)
            return FetchResult(
                url=url,
                final_url=final_url,
                status_code=status_code,
                html=html,
                content_type=raw_content_type,
                used_browser=False,
                blocked=blocked,
                block_reason=block_reason,
            )

    async def _fetch_http(self, url: str) -> FetchResult:
        attempts = 1 + max(0, self._config.max_retries_per_step)
        try:
            async for attempt in AsyncRetrying(
                sleep=self._sleep,
                stop=stop_after_attempt(attempts),
                wait=wait_exponential(multiplier=0.5, min=0.5, max=8.0),
                retry=retry_if_exception(_is_transient_fetch_error),
                reraise=True,
            ):
                with attempt:
                    return await self._fetch_http_once(url)
        except _UnsafeRedirectError as exc:
            return FetchResult(url=url, final_url=url, status_code=0, error=str(exc))
        except Exception as exc:
            return FetchResult(url=url, final_url=url, status_code=0, error=f"HTTP fetch failed: {exc}")
        return FetchResult(url=url, final_url=url, status_code=0, error="HTTP fetch failed")  # pragma: no cover

    async def _ensure_browser(self) -> Browser:
        async with self._browser_lock:
            if self._browser is not None:
                try:
                    if self._browser.is_connected():
                        return self._browser
                except Exception:
                    pass
                _log.warning("Playwright browser disconnected; restarting Chromium")
                await self._close_browser_locked()

            if self._playwright_starter is not None:
                self._playwright = await self._playwright_starter()
            else:
                self._playwright = await async_playwright().start()

            try:
                self._browser = await self._playwright.chromium.launch(
                    headless=self._config.headless,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                    ],
                )
            except Exception:
                await self._close_browser_locked()
                raise
            return self._browser

    @staticmethod
    def _is_tracker_url(url: str) -> bool:
        host = _extract_hostname(url)
        if not host:
            return False
        return any(host == d or host.endswith(f".{d}") for d in _TRACKER_DOMAINS)

    async def _expand_dynamic_content(self, page: Any) -> None:
        # Scroll a bounded number of passes to trigger lazy-rendered lists.
        prev_height = 0
        for _ in range(3):
            try:
                curr_height = int(await page.evaluate("document.body ? document.body.scrollHeight : 0"))
                await page.evaluate("window.scrollTo(0, document.body ? document.body.scrollHeight : 0)")
                await self._sleep(0.3)
                new_height = int(await page.evaluate("document.body ? document.body.scrollHeight : 0"))
                if new_height <= curr_height and curr_height <= prev_height:
                    break
                prev_height = new_height
            except Exception:
                break

        max_clicks = self._config.max_load_more_clicks
        if max_clicks <= 0:
            return

        selector = 'button, [role="button"], a[href="#"], a[href^="javascript:"], a:not([href])'
        for _ in range(max_clicks):
            try:
                locator = page.locator(selector)
                count = await locator.count()
            except Exception:
                break

            clicked = False
            before_len = len(await page.content())
            for idx in range(min(count, 40)):
                candidate = locator.nth(idx)
                try:
                    if not await candidate.is_visible():
                        continue
                    text = (await candidate.inner_text()).strip()
                    if not text or not _LOAD_MORE_PATTERN.search(text):
                        continue
                    await candidate.click(timeout=2000)
                    clicked = True
                    await self._sleep(0.4)
                    break
                except Exception:
                    continue

            if not clicked:
                break
            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state("networkidle", timeout=1500)
            after_len = len(await page.content())
            if after_len <= before_len:
                break

    async def _fetch_browser(self, url: str, *, expand_dynamic: bool = False) -> FetchResult:
        await self._rate_limit(url)
        timeout_ms = int(self._config.browser_timeout * 1000)
        try:
            browser = await self._ensure_browser()
            context = await browser.new_context(
                user_agent=DEFAULT_USER_AGENT,
                viewport={"width": 1280, "height": 800},
            )
        except Exception as exc:
            return FetchResult(
                url=url,
                final_url=url,
                status_code=0,
                used_browser=True,
                error=f"Playwright initialization failed: {exc}",
            )

        try:
            async def _route_handler(route: Route) -> None:
                req = route.request
                if req.resource_type in _BLOCKED_RESOURCE_TYPES:
                    await route.abort()
                    return
                if req.resource_type == "document" and not is_safe_url(req.url):
                    await route.abort()
                    return
                if self._is_tracker_url(req.url):
                    await route.abort()
                    return
                await route.continue_()

            await context.route("**/*", _route_handler)
            page = await context.new_page()

            response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            status_code = response.status if response is not None else 0
            final_url = page.url or url

            if not is_safe_url(final_url):
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status_code=status_code,
                    used_browser=True,
                    error=f"Blocked unsafe redirect target: {final_url}",
                )

            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state("networkidle", timeout=min(5000, timeout_ms))

            # Single combined content selector check if text is still tiny.
            try:
                body_len = int(await page.evaluate("document.body ? document.body.innerText.trim().length : 0"))
                if body_len < 120:
                    await page.wait_for_selector(
                        'main, article, table, [class*="faculty"], [class*="people"], [class*="staff"]',
                        timeout=min(3000, timeout_ms),
                    )
            except Exception:
                pass

            if expand_dynamic:
                await self._expand_dynamic_content(page)

            final_url = page.url or final_url
            if not is_safe_url(final_url):
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status_code=status_code,
                    used_browser=True,
                    error=f"Blocked unsafe navigation target: {final_url}",
                )

            html = await page.content()
            if len(html.encode("utf-8", errors="ignore")) > self._config.max_html_bytes:
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status_code=status_code,
                    used_browser=True,
                    error=f"Rendered page exceeds max_html_bytes ({self._config.max_html_bytes})",
                )

            blocked, block_reason = detect_blocked_page(status_code, html)
            return FetchResult(
                url=url,
                final_url=final_url,
                status_code=status_code,
                html=html,
                content_type="text/html",
                used_browser=True,
                blocked=blocked,
                block_reason=block_reason,
            )
        except Exception as exc:
            return FetchResult(
                url=url,
                final_url=url,
                status_code=0,
                used_browser=True,
                error=f"Playwright fetch failed: {exc}",
            )
        finally:
            try:
                await context.close()
            except Exception as exc:
                _log.debug("Error closing Playwright context: %s", exc)

    async def fetch(
        self,
        url: str,
        *,
        use_browser: bool = False,
        expand_dynamic: bool = False,
    ) -> FetchResult:
        """Fetch ``url`` HTTP-first unless ``use_browser=True`` or DOM needs JS rendering."""
        if not is_safe_url(url):
            return FetchResult(
                url=url,
                final_url=url,
                status_code=0,
                error=f"Blocked unsafe URL: {url}",
            )

        if use_browser:
            return await self._fetch_browser(url, expand_dynamic=expand_dynamic)

        http_result = await self._fetch_http(url)
        if http_result.error is not None:
            return http_result
        if http_result.status_code in _BLOCKED_STATUS_CODES:
            return http_result

        if http_result.blocked or needs_browser_render(http_result.html):
            _log.debug("Upgrading %s to Playwright (blocked=%s)", url, http_result.blocked)
            return await self._fetch_browser(http_result.final_url or url, expand_dynamic=expand_dynamic)

        return http_result
