"""Offline unit tests for fscout.search."""

from __future__ import annotations

import json
import threading
from typing import Any

import httpx
import pytest
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

from fscout.config import SearchConfig
from fscout.search import (
    BraveSearch,
    DuckDuckGoSearch,
    SearchProvider,
    SerperSearch,
    TavilySearch,
    create_search_provider,
    is_blocked_domain,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://linkedin.com/in/alice",
        "https://www.linkedin.com/school/mit",
        "https://facebook.com/page",
        "https://twitter.com/prof",
        "https://mobile.twitter.com/prof",
        "https://x.com/prof",
        "https://sub.x.com/prof",
        "https://youtube.com/watch?v=1",
        "https://www.instagram.com/uni",
        "https://en.wikipedia.org/wiki/MIT",
        "https://scholar.google.com/citations?user=123",
        "https://www.researchgate.net/profile/Alice",
        "https://semanticscholar.org/author/123",
        "https://orcid.org/0000-0001-2345-6789",
        "https://github.com/org",
        "https://gist.github.com/user/123",
        "https://www.reddit.com/r/cs",
        "https://quora.com/topic/CS",
        "https://zhuanlan.zhihu.com/p/1",
        "https://tieba.baidu.com/f?kw=cs",
        "HTTPS://X.COM.:8443/user",
    ],
)
def test_is_blocked_domain_blocks_exact_and_subdomains(url: str) -> None:
    assert is_blocked_domain(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://linux.com/news",
        "https://phoenix.com/careers",
        "https://essex.com/about",
        "https://university.edu/x.com",
        "https://cs.stanford.edu/people/faculty",
        "https://lab.github.io/members",
        "https://sites.google.com/view/prof-smith",
        "https://myx.com/page",
        "https://fake-linkedin.com/profile",
        "https://researchgate.net.example.edu/faculty",
        "",
        "   ",
        "/relative/faculty",
    ],
)
def test_is_blocked_domain_never_false_positives_on_substrings(url: str) -> None:
    assert is_blocked_domain(url) is False


async def test_duckduckgo_search_runs_in_thread_and_retries_ratelimit() -> None:
    caller_thread = threading.get_ident()
    observed_threads: list[int] = []
    sleep_calls: list[float] = []
    attempts = 0

    class _FakeDDGS:
        def text(self, query: str, max_results: int = 8) -> list[dict[str, Any]]:
            nonlocal attempts
            observed_threads.append(threading.get_ident())
            attempts += 1
            if attempts == 1:
                raise RatelimitException("429 ratelimit")
            if attempts == 2:
                raise TimeoutException("timed out")
            assert query == "MIT CS faculty"
            assert max_results == 5
            return [
                {"title": "MIT CSAIL People", "href": "https://www.csail.mit.edu/people", "body": "Directory"},
                {"title": "Empty", "href": ""},
                {
                    "title": "MIT EECS Faculty",
                    "href": "https://www.eecs.mit.edu/people/faculty-advisors/",
                    "body": "Staff",
                },
            ]

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    ddg = DuckDuckGoSearch(
        SearchConfig(provider="duckduckgo", max_results=5),
        max_retries=3,
        ddgs_factory=_FakeDDGS,
        sleep=fake_sleep,
    )
    assert isinstance(ddg, SearchProvider)
    results = await ddg.search("MIT CS faculty")
    assert len(results) == 2
    assert results[0].title == "MIT CSAIL People"
    assert results[0].url == "https://www.csail.mit.edu/people"
    assert results[0].snippet == "Directory"
    assert len(sleep_calls) == 2
    assert all(tid != caller_thread for tid in observed_threads)


async def test_duckduckgo_no_results_found_returns_empty_without_retry() -> None:
    attempts = 0

    class _EmptyDDGS:
        def text(self, query: str, max_results: int = 8) -> list[dict[str, Any]]:
            nonlocal attempts
            attempts += 1
            raise DDGSException("No results found.")

    ddg = DuckDuckGoSearch(max_retries=3, ddgs_factory=_EmptyDDGS)
    assert await ddg.search("obscure query") == []
    assert attempts == 1
    assert await ddg.search("   ") == []


def test_paid_search_providers_require_api_key() -> None:
    for provider in ("serper", "tavily", "brave"):
        with pytest.raises(ValueError, match="api_key"):
            create_search_provider(SearchConfig(provider=provider, api_key="  "))

    with pytest.raises(ValueError, match="Unsupported search provider"):
        create_search_provider(SearchConfig.model_construct(provider="google_cse"))


async def test_serper_search_mock_transport_and_retry() -> None:
    calls = 0
    sleep_calls: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        assert str(request.url) == "https://google.serper.dev/search"
        assert request.headers["X-API-KEY"] == "serper-secret"
        payload = json.loads(request.content.decode("utf-8"))
        assert payload == {"q": "Stanford CS faculty", "num": 4}
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "1.5"}, json={"error": "rate"})
        return httpx.Response(
            200,
            json={
                "organic": [
                    {"title": "Stanford CS Faculty", "link": "https://cs.stanford.edu/people/faculty", "snippet": "CS"},
                ]
            },
        )

    async def fake_sleep(s: float) -> None:
        sleep_calls.append(s)

    provider = SerperSearch(
        "serper-secret",
        max_results=4,
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
    )
    results = await provider.search("Stanford CS faculty")
    assert len(results) == 1
    assert results[0].url == "https://cs.stanford.edu/people/faculty"
    assert results[0].snippet == "CS"
    assert sleep_calls == [pytest.approx(1.5)]


async def test_tavily_and_brave_search_mock_transports_and_non_retry_401() -> None:
    def tavily_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://api.tavily.com/search"
        payload = json.loads(request.content.decode("utf-8"))
        assert payload == {"api_key": "tv-key", "query": "HKU CS", "max_results": 3}
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "HKU CS Academic Staff",
                        "url": "https://www.cs.hku.hk/people/academic-staff",
                        "content": "Staff list",
                    },
                ]
            },
        )

    tavily = TavilySearch(
        SearchConfig(provider="tavily", api_key="tv-key", max_results=3),
        transport=httpx.MockTransport(tavily_handler),
    )
    tv_res = await tavily.search("HKU CS")
    assert len(tv_res) == 1
    assert tv_res[0].title == "HKU CS Academic Staff"
    assert tv_res[0].snippet == "Staff list"

    def brave_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.headers["X-Subscription-Token"] == "br-key"
        assert request.url.params["q"] == "Oxford CS"
        assert request.url.params["count"] == "2"
        return httpx.Response(
            200,
            json={
                "web": {
                    "results": [
                        {"title": "Oxford CS People", "url": "https://www.cs.ox.ac.uk/people/", "description": "People"}
                    ]
                }
            },
        )

    brave = BraveSearch("br-key", max_results=2, transport=httpx.MockTransport(brave_handler))
    br_res = await brave.search("Oxford CS")
    assert len(br_res) == 1
    assert br_res[0].url == "https://www.cs.ox.ac.uk/people/"
    assert br_res[0].snippet == "People"

    # 401 should fail immediately without retries
    auth_calls = 0

    def fail_401(_request: httpx.Request) -> httpx.Response:
        nonlocal auth_calls
        auth_calls += 1
        return httpx.Response(401, json={"error": "unauthorized"})

    bad_brave = BraveSearch("bad-key", max_retries=3, transport=httpx.MockTransport(fail_401))
    with pytest.raises(httpx.HTTPStatusError):
        await bad_brave.search("test")
    assert auth_calls == 1
