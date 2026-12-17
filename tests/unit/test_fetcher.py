"""Offline unit tests for fscout.fetcher."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fscout.config import ScrapingConfig
from fscout.fetcher import (
    DEFAULT_USER_AGENT,
    Fetcher,
    FetcherProtocol,
    canonicalize_url,
    detect_blocked_page,
    is_safe_url,
    needs_browser_render,
    same_site,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://cs.mit.edu/people",
        "http://www.ox.ac.uk/faculty?dept=cs#top",
        "https://8.8.8.8/public",
    ],
)
def test_is_safe_url_allows_public_http_https(url: str) -> None:
    assert is_safe_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "ftp://example.edu/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,hi",
        "http:///no-host",
        "http://localhost/admin",
        "http://api.localhost:8000",
        "http://printer.local/status",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://service.internal/",
        "http://127.0.0.1/",
        "http://127.0.1.1:8080/secret",
        "http://10.0.0.1/",
        "http://172.16.5.4/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/",
        "http://224.0.0.1/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[fe80::1%25eth0]/",
        "http://[fc00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://100.64.0.1/",
        "http://example.edu:99999/",
    ],
)
def test_is_safe_url_rejects_unsafe_or_non_public_urls(url: str) -> None:
    assert is_safe_url(url) is False


def test_canonicalize_url() -> None:
    assert (
        canonicalize_url("HTTPS://CS.MIT.EDU.:443/a/b/../people/?utm_source=x&b=2&fbclid=1&a=1&gclid=9&_ga=0#bio")
        == "https://cs.mit.edu/a/people/?a=1&b=2"
    )
    assert canonicalize_url("http://example.edu:80") == "http://example.edu/"
    assert canonicalize_url("https://example.edu:8443/x/./y/") == "https://example.edu:8443/x/y/"
    assert canonicalize_url("https://example.edu/a/b/..#frag") == "https://example.edu/a/"
    assert canonicalize_url("https://example.edu/?UTM_CAMPAIGN=fall&z=2&z=1") == "https://example.edu/?z=1&z=2"
    assert canonicalize_url("") == ""


@pytest.mark.parametrize(
    ("url_a", "url_b", "expected"),
    [
        ("https://www.cs.hku.hk/people", "https://engineering.hku.hk/faculty", True),
        ("https://cse.cuhk.edu.hk/people", "https://www.math.cuhk.edu.hk/", True),
        ("https://www.cuhk.edu.hk/", "https://www.polyu.edu.hk/", False),
        ("https://www.cs.ox.ac.uk/people", "https://eng.ox.ac.uk/staff", True),
        ("https://www.ox.ac.uk/", "https://www.cam.ac.uk/", False),
        ("https://iiis.tsinghua.edu.cn/", "https://www.cs.tsinghua.edu.cn/", True),
        ("https://www.tsinghua.edu.cn/", "https://www.pku.edu.cn/", False),
        ("https://cs.sydney.edu.au/", "https://www.sydney.edu.au/", True),
        ("https://www.sydney.edu.au/", "https://www.unimelb.edu.au/", False),
        ("https://www.i.u-tokyo.ac.jp/", "https://www.u-tokyo.ac.jp/", True),
        ("https://www.u-tokyo.ac.jp/", "https://www.kyoto-u.ac.jp/", False),
        ("https://csail.mit.edu/", "https://eecs.mit.edu/", True),
        ("https://cs.mit.edu/", "https://cs.stanford.edu/", False),
        ("/relative/path", "https://mit.edu/", False),
    ],
)
def test_same_site_handles_academic_tlds(url_a: str, url_b: str, expected: bool) -> None:
    assert same_site(url_a, url_b) is expected


def test_detect_blocked_page_status_and_markers_without_false_positives() -> None:
    for code in (401, 403, 429, 503):
        blocked, reason = detect_blocked_page(code, "<html></html>")
        assert blocked is True
        assert str(code) in reason

    for title in (
        "Just a moment...",
        "Attention Required! | Cloudflare",
        "Access Denied",
        "403 Forbidden",
        "Verify you are human",
    ):
        blocked, _ = detect_blocked_page(200, f"<html><head><title>{title}</title></head><body></body></html>")
        assert blocked is True

    assert detect_blocked_page(200, '<div class="cf-browser-verification">checking</div>')[0] is True
    assert detect_blocked_page(200, '<script src="https://challenges.cloudflare.com/turnstile.js"></script>')[0] is True

    normal_html = """
    <html>
      <head>
        <title>CS 403: Compilers — Faculty Directory</title>
        <link rel="stylesheet" href="/static/theme-a403f.css" />
      </head>
      <body>
        <div id="room-403" class="col-403">
          <h1>Faculty</h1>
          <p>Prof. Alice Smith — Office: Room 403, Updated 20240315, Error 403 note in bio</p>
        </div>
      </body>
    </html>
    """
    blocked, reason = detect_blocked_page(200, normal_html)
    assert blocked is False
    assert reason == ""


def test_needs_browser_render_dom_semantics() -> None:
    assert needs_browser_render("") is False

    tiny_static = "<html><body><h1>Faculty</h1><p>John Smith, Professor, jsmith@mit.edu</p></body></html>"
    assert needs_browser_render(tiny_static) is False

    code_bio = (
        "<html><body><h1>Faculty</h1>"
        "<p>Prof. Bob researches {{mustache}} templates and /api/v1/users REST design.</p>"
        "</body></html>"
    )
    assert needs_browser_render(code_bio) is False

    ssr_next = (
        '<html><body><script id="__NEXT_DATA__" type="application/json">{}</script>'
        '<div id="__next"><h1>Faculty Directory</h1>'
        + ("<p>Professor Alice Smith, Computer Science Department, alice@mit.edu</p>" * 4)
        + "</div></body></html>"
    )
    assert needs_browser_render(ssr_next) is False

    empty_root = '<html><body><div id="root"></div><script src="/bundle.js"></script></body></html>'
    assert needs_browser_render(empty_root) is True

    empty_next = (
        '<html><body><script id="__NEXT_DATA__" type="application/json">{}</script>'
        '<div id="__next"></div></body></html>'
    )
    assert needs_browser_render(empty_next) is True

    loading_app = '<html><body><div id="app">Loading...</div></body></html>'
    assert needs_browser_render(loading_app) is True

    noscript_js = "<html><body><noscript>You need to enable JavaScript to run this app.</noscript></body></html>"
    assert needs_browser_render(noscript_js) is True

    heavy_js_shell = (
        "<html><head><script>" + ("x" * 2000) + '</script></head><body><div id="mount"></div></body></html>'
    )
    assert needs_browser_render(heavy_js_shell) is True

    nav_with_empty_root = (
        "<html><body><header>University of Example Computer Science Department Home People News</header>"
        '<div id="root"></div><footer>Copyright 2026 University of Example</footer></body></html>'
    )
    assert needs_browser_render(nav_with_empty_root) is True


async def test_fetcher_http_first_ssrf_content_type_and_size_guards() -> None:
    seen_user_agents: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_user_agents.append(request.headers.get("User-Agent", ""))
        path = request.url.path
        if path == "/faculty":
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                text="<html><body><h1>CS Faculty</h1><p>Prof. Alice, alice@mit.edu</p></body></html>",
            )
        if path == "/gbk":
            gbk_html = '<html><head><meta charset="gbk"></head><body><p>张教授 计算机系</p></body></html>'.encode(
                "gbk"
            )
            return httpx.Response(200, headers={"content-type": "text/html"}, content=gbk_html)
        if path == "/redirect-public":
            return httpx.Response(302, headers={"Location": "https://cs.mit.edu/faculty"})
        if path == "/redirect-ssrf":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        if path == "/cv.pdf":
            return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF-1.4 binary")
        if path == "/too-big-header":
            return httpx.Response(
                200,
                headers={"content-type": "text/html", "content-length": "999999"},
                text="<html><body>ok</body></html>",
            )
        if path == "/too-big-stream":
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text="<html><body>" + ("A" * 25_000) + "</body></html>",
            )
        if path == "/blocked-403":
            return httpx.Response(
                403,
                headers={"content-type": "text/html"},
                text="<html><title>403 Forbidden</title></html>",
            )
        return httpx.Response(404, text="not found")

    cfg = ScrapingConfig(request_delay_sec=0.0, max_html_bytes=12_000)
    async with Fetcher(cfg, transport=httpx.MockTransport(handler)) as fetcher:
        assert isinstance(fetcher, FetcherProtocol)

        ok = await fetcher.fetch("https://cs.mit.edu/faculty")
        assert ok.error is None
        assert ok.status_code == 200
        assert ok.used_browser is False
        assert ok.blocked is False
        assert "Prof. Alice" in ok.html
        assert seen_user_agents[0] == DEFAULT_USER_AGENT

        gbk_res = await fetcher.fetch("https://cs.mit.edu/gbk")
        assert gbk_res.error is None
        assert "张教授" in gbk_res.html

        redir = await fetcher.fetch("https://cs.mit.edu/redirect-public")
        assert redir.error is None
        assert redir.final_url == "https://cs.mit.edu/faculty"

        # Unsafe direct URL never hits transport
        calls_before = len(seen_user_agents)
        ssrf_direct = await fetcher.fetch("http://127.0.0.1/secret")
        assert ssrf_direct.error is not None
        assert len(seen_user_agents) == calls_before

        # Redirect to metadata IP blocked BEFORE making second request
        ssrf_redir = await fetcher.fetch("https://cs.mit.edu/redirect-ssrf")
        assert ssrf_redir.error is not None
        assert "redirect" in ssrf_redir.error.lower()

        # Non-HTML PDF rejected cleanly
        pdf = await fetcher.fetch("https://cs.mit.edu/cv.pdf")
        assert pdf.error is not None
        assert "content type" in pdf.error.lower()

        # Oversized Content-Length and streamed body rejected cleanly
        big1 = await fetcher.fetch("https://cs.mit.edu/too-big-header")
        assert big1.error is not None
        big2 = await fetcher.fetch("https://cs.mit.edu/too-big-stream")
        assert big2.error is not None

        # HTTP 403 returns blocked=True without launching browser
        b403 = await fetcher.fetch("https://cs.mit.edu/blocked-403")
        assert b403.blocked is True
        assert b403.used_browser is False
        assert b403.status_code == 403


async def test_fetcher_http_retries_and_per_domain_rate_limiting() -> None:
    attempts = 0
    sleep_calls: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if request.url.host == "flaky.edu" and attempts == 1:
            raise httpx.ConnectError("transient failure", request=request)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body><p>OK</p></body></html>")

    cfg = ScrapingConfig(request_delay_sec=0.5, max_retries_per_step=2)
    async with Fetcher(cfg, transport=httpx.MockTransport(handler), sleep=fake_sleep) as fetcher:
        res = await fetcher.fetch("https://flaky.edu/people")
        assert res.error is None
        assert attempts == 2
        # 1 rate-limit delay on retry attempt + 1 tenacity retry backoff
        assert any(s > 0 for s in sleep_calls)

        sleep_calls.clear()
        # Same domain twice -> rate limiter sleeps ~0.5s on second call
        await fetcher.fetch("https://a.edu/p1")
        await fetcher.fetch("https://a.edu/p2")
        assert len(sleep_calls) == 1
        assert sleep_calls[0] > 0.0

        # Different domain -> no rate-limit sleep needed
        sleep_calls.clear()
        await fetcher.fetch("https://b.edu/p1")
        assert sleep_calls == []


async def test_fetcher_playwright_upgrade_resource_blocking_expand_and_crash_recovery() -> None:
    aborted_urls: list[str] = []
    continued_urls: list[str] = []
    clicked_buttons: list[str] = []
    browser_close_count = 0
    pw_stop_count = 0
    launch_count = 0

    class _FakeRoute:
        def __init__(self, url: str, resource_type: str) -> None:
            self.request = SimpleNamespace(url=url, resource_type=resource_type)
            self.aborted = False
            self.continued = False

        async def abort(self) -> None:
            self.aborted = True
            aborted_urls.append(self.request.url)

        async def continue_(self) -> None:
            self.continued = True
            continued_urls.append(self.request.url)

    class _FakeButton:
        def __init__(self, text: str, visible: bool, on_click: Any) -> None:
            self._text = text
            self._visible = visible
            self._on_click = on_click

        async def is_visible(self) -> bool:
            return self._visible

        async def inner_text(self) -> str:
            return self._text

        async def click(self, timeout: int = 2000) -> None:
            clicked_buttons.append(self._text)
            self._on_click()

    class _FakeLocator:
        def __init__(self, buttons: list[_FakeButton]) -> None:
            self._buttons = buttons

        async def count(self) -> int:
            return len(self._buttons)

        def nth(self, idx: int) -> _FakeButton:
            return self._buttons[idx]

    class _FakePage:
        def __init__(self, route_handler: Any) -> None:
            self.url = ""
            self._route_handler = route_handler
            self._expanded = 0

        async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 25000) -> Any:
            self.url = url
            # Exercise route handler on blocked & allowed resources
            await self._route_handler(_FakeRoute(url, "document"))
            await self._route_handler(_FakeRoute("https://cdn.example.edu/photo.png", "image"))
            await self._route_handler(_FakeRoute("https://fonts.example.edu/a.woff2", "font"))
            await self._route_handler(_FakeRoute("https://www.google-analytics.com/analytics.js", "script"))
            await self._route_handler(_FakeRoute("https://spa.edu/app.js", "script"))
            await self._route_handler(_FakeRoute("http://127.0.0.1/evil", "document"))
            return SimpleNamespace(status=200)

        async def wait_for_load_state(self, state: str, timeout: int = 5000) -> None:
            return None

        async def evaluate(self, script: str) -> Any:
            if "innerText" in script:
                return 250
            if "scrollHeight" in script:
                return 1000
            return None

        async def wait_for_selector(self, selector: str, timeout: int = 3000) -> None:
            return None

        def locator(self, selector: str) -> _FakeLocator:
            def _bump() -> None:
                self._expanded += 1

            if self._expanded >= 2:
                return _FakeLocator([])
            return _FakeLocator(
                [
                    _FakeButton("Contact Us", True, _bump),
                    _FakeButton("Load More", True, _bump),
                ]
            )

        async def content(self) -> str:
            items = "".join(f"<li>Prof {i}</li>" for i in range(1 + self._expanded))
            return f"<html><body><ul>{items}</ul></body></html>"

    class _FakeContext:
        def __init__(self) -> None:
            self._route_handler: Any = None
            self.closed = False

        async def route(self, pattern: str, handler: Any) -> None:
            self._route_handler = handler

        async def new_page(self) -> _FakePage:
            return _FakePage(self._route_handler)

        async def close(self) -> None:
            self.closed = True

    class _FakeBrowser:
        def __init__(self) -> None:
            self.connected = True

        def is_connected(self) -> bool:
            return self.connected

        async def new_context(self, **kwargs: Any) -> _FakeContext:
            return _FakeContext()

        async def close(self) -> None:
            nonlocal browser_close_count
            browser_close_count += 1

    browsers: list[_FakeBrowser] = []

    async def fake_pw_starter() -> Any:
        async def launch(**kwargs: Any) -> _FakeBrowser:
            nonlocal launch_count
            launch_count += 1
            b = _FakeBrowser()
            browsers.append(b)
            return b

        async def stop() -> None:
            nonlocal pw_stop_count
            pw_stop_count += 1

        return SimpleNamespace(chromium=SimpleNamespace(launch=launch), stop=stop)

    def http_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/spa":
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text='<html><body><div id="root"></div><script src="/app.js"></script></body></html>',
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><body><title>Just a moment...</title></body></html>",
        )

    async def fake_sleep(_s: float) -> None:
        return None

    cfg = ScrapingConfig(request_delay_sec=0.0, max_load_more_clicks=5)
    fetcher = Fetcher(
        cfg,
        transport=httpx.MockTransport(http_handler),
        playwright_starter=fake_pw_starter,
        sleep=fake_sleep,
    )
    async with fetcher:
        # 1) Auto-upgrade on empty #root SPA + expand_dynamic clicks "Load More" twice
        spa_res = await fetcher.fetch("https://spa.edu/spa", expand_dynamic=True)
        assert spa_res.used_browser is True
        assert spa_res.error is None
        assert "Prof 0" in spa_res.html
        assert "Prof 2" in spa_res.html
        assert clicked_buttons == ["Load More", "Load More"]
        assert "https://cdn.example.edu/photo.png" in aborted_urls
        assert "https://fonts.example.edu/a.woff2" in aborted_urls
        assert "https://www.google-analytics.com/analytics.js" in aborted_urls
        assert "http://127.0.0.1/evil" in aborted_urls
        assert "https://spa.edu/app.js" in continued_urls
        assert launch_count == 1

        # 2) Simulate browser crash (is_connected() -> False) and verify automatic restart
        browsers[0].connected = False
        soft_res = await fetcher.fetch("https://spa.edu/soft-block")
        assert soft_res.used_browser is True
        assert launch_count == 2

    # Closing Fetcher cleans up browser + playwright driver
    assert browser_close_count >= 2
    assert pw_stop_count >= 2
