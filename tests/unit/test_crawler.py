"""Offline unit tests for fscout.crawler."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from fscout.config import AppConfig, FilesConfig, ScrapingConfig
from fscout.crawler import (
    check_subtree_unchanged,
    crawl_department,
    discover_departments,
    discover_listing_url,
)
from fscout.extractor import CSSExtractionPlan, CSSFieldRule
from fscout.html_cleaner import clean_html
from fscout.llm import TruncationError
from fscout.models import FacultyRecord, FetchResult, PageSnapshot, ProgressEvent, SearchResult, Target
from fscout.schema import ColumnDef, ColumnValidation, Schema
from fscout.store import StateStore


def _make_schema(*, require_email: bool = True, with_remark: bool = True) -> Schema:
    cols = [
        ColumnDef(name="English Full Name", type="extracted", hint="Full name", required=True),
        ColumnDef(
            name="Email",
            type="extracted",
            hint="Email address",
            required=require_email,
            validation=ColumnValidation(email=True),
        ),
        ColumnDef(name="Position", type="extracted", hint="Rank"),
        ColumnDef(name="Department", type="fallback", value_from="department"),
        ColumnDef(name="Institution", type="static", value_from="university_name"),
        ColumnDef(name="Profile URL", type="static", value_from="profile_url"),
    ]
    if with_remark:
        cols.append(ColumnDef(name="Remark", type="extracted", hint="Optional remark"))
    return Schema(columns=cols, dedup_keys=["Email"])


def _make_config(tmp_path: Path, **scraping_overrides: Any) -> AppConfig:
    return AppConfig(
        config_dir=tmp_path,
        scraping=ScrapingConfig(request_delay_sec=0.0, **scraping_overrides),
        files=FilesConfig(
            data_dir="data",
            db_path="data/fscout.db",
            input_excel="universities.xlsx",
            output_excel="faculty_data.xlsx",
            schema_file="schema.json",
            logs_dir="data/logs",
            cache_enabled=True,
        ),
    )


class FakeLLM:
    def __init__(self, handler: Callable[[str, type[BaseModel], int], Any]) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []
        self.active = 0
        self.peak_active = 0

    @property
    def token_usage(self) -> dict[str, int]:
        return {"prompt_tokens": 0, "completion_tokens": 0, "requests": len(self.calls)}

    async def complete_text(self, prompt: str, *, system: str = "") -> str:
        return ""

    async def complete_json(self, prompt: str, response_model: type[Any], *, system: str = "") -> Any:
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        self.calls.append((response_model.__name__, prompt))
        try:
            await asyncio.sleep(0)
            out = self._handler(prompt, response_model, len(self.calls))
            if isinstance(out, BaseModel):
                return out
            return response_model.model_validate(out)
        finally:
            self.active -= 1


class FakeSearch:
    def __init__(self, results_by_query: dict[str, list[SearchResult]] | list[SearchResult]) -> None:
        self._data = results_by_query
        self.queries: list[str] = []

    async def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        self.queries.append(query)
        if isinstance(self._data, list):
            return list(self._data)[:max_results]
        return list(self._data.get(query, []))[:max_results]


class FakeFetcher:
    def __init__(
        self,
        pages: Mapping[str, FetchResult | Callable[[], FetchResult] | Exception] | None = None,
    ) -> None:
        self.pages: dict[str, FetchResult | Callable[[], FetchResult] | Exception] = dict(pages or {})
        self.calls: list[tuple[str, bool, bool]] = []
        self.closed = False

    async def fetch(
        self,
        url: str,
        *,
        use_browser: bool = False,
        expand_dynamic: bool = False,
    ) -> FetchResult:
        self.calls.append((url, use_browser, expand_dynamic))
        entry = self.pages.get(url)
        if entry is None:
            return FetchResult(url=url, final_url=url, status_code=404, error="Not mocked")
        if isinstance(entry, Exception):
            raise entry
        if callable(entry):
            return entry()
        return entry

    async def close(self) -> None:
        self.closed = True


def _ok_result(url: str, html: str, *, final_url: str | None = None) -> FetchResult:
    return FetchResult(
        url=url,
        final_url=final_url or url,
        status_code=200,
        html=html,
        content_type="text/html",
    )


class TestDiscoverDepartments:
    async def test_search_filters_blocked_and_unsafe_selects_with_snippets_and_paginates(self) -> None:
        search = FakeSearch(
            [
                SearchResult(title="LinkedIn", url="https://www.linkedin.com/school/mit", snippet="Social"),
                SearchResult(title="Local", url="http://127.0.0.1/depts", snippet="Internal"),
                SearchResult(
                    title="MIT Academic Departments",
                    url="https://web.mit.edu/academics/departments",
                    snippet="Official A-Z list of schools and departments at MIT",
                ),
            ]
        )
        fetcher = FakeFetcher(
            {
                "https://web.mit.edu/academics/departments": _ok_result(
                    "https://web.mit.edu/academics/departments",
                    "<html><body><ul><li>Computer Science</li><li>Mathematics</li></ul></body></html>",
                ),
                "https://web.mit.edu/academics/departments?page=2": _ok_result(
                    "https://web.mit.edu/academics/departments?page=2",
                    "<html><body><ul><li>Physics</li></ul></body></html>",
                ),
                "https://web.mit.edu/academics/departments/x": FetchResult(
                    url="https://web.mit.edu/academics/departments/x",
                    final_url="https://web.mit.edu/academics/departments/x",
                    status_code=404,
                    html="",
                ),
                "https://web.mit.edu/academics/departments/z": _ok_result(
                    "https://web.mit.edu/academics/departments/z",
                    "<html><body><ul><li>Zoology</li></ul></body></html>",
                ),
            }
        )

        def _llm(prompt: str, model: type[BaseModel], call_no: int) -> dict[str, Any]:
            if model.__name__ == "_URLSelection":
                assert "Official A-Z list" in prompt
                assert "linkedin.com" not in prompt
                assert "127.0.0.1" not in prompt
                return {"selected_url": "https://web.mit.edu/academics/departments"}
            if "page=2" in prompt:
                return {
                    "departments": ["Physics", "  computer science  "],
                    "next_page_url": "https://web.mit.edu/academics/departments",  # cycle back to root!
                    "sub_page_urls": [],
                }
            if "/departments/z" in prompt:
                return {"departments": ["Zoology •"], "next_page_url": "", "sub_page_urls": []}
            return {
                "departments": ["Computer Science", "Mathematics", "   "],
                "next_page_url": "/academics/departments?page=2",
                "sub_page_urls": [
                    "/academics/departments/x",
                    "/academics/departments/z",
                    "https://evil.com/other",  # off-site must be filtered
                ],
            }

        depts, resolved = await discover_departments(
            "MIT",
            llm=FakeLLM(_llm),
            search=search,
            fetcher=fetcher,
            max_pages=10,
        )

        assert resolved == "https://web.mit.edu/academics/departments"
        assert depts == ["Computer Science", "Mathematics", "Physics", "Zoology"]
        fetched_urls = [u for u, _, _ in fetcher.calls]
        assert "https://evil.com/other" not in fetched_urls
        assert fetched_urls.count("https://web.mit.edu/academics/departments") == 1

    async def test_explicit_link_respects_max_pages_and_rejects_unsafe_link(self) -> None:
        fetcher = FakeFetcher(
            {
                "https://u.edu/depts": _ok_result(
                    "https://u.edu/depts",
                    "<html><body><p>Dept A</p></body></html>",
                ),
                "https://u.edu/depts?p=2": _ok_result(
                    "https://u.edu/depts?p=2",
                    "<html><body><p>Dept B</p></body></html>",
                ),
                "https://u.edu/depts?p=3": _ok_result(
                    "https://u.edu/depts?p=3",
                    "<html><body><p>Dept C</p></body></html>",
                ),
            }
        )
        search = FakeSearch([])

        def _llm(prompt: str, model: type[BaseModel], call_no: int) -> dict[str, Any]:
            if "?p=2" in prompt:
                return {"departments": ["Dept B"], "next_page_url": "?p=3", "sub_page_urls": []}
            return {"departments": ["Dept A"], "next_page_url": "?p=2", "sub_page_urls": []}

        depts, resolved = await discover_departments(
            "U",
            llm=FakeLLM(_llm),
            search=search,
            fetcher=fetcher,
            link="https://u.edu/depts",
            max_pages=2,
        )
        assert resolved == "https://u.edu/depts"
        assert depts == ["Dept A", "Dept B"]
        assert search.queries == []
        assert len(fetcher.calls) == 2

        with pytest.raises(RuntimeError, match="Unsafe"):
            await discover_departments(
                "U",
                llm=FakeLLM(_llm),
                search=search,
                fetcher=fetcher,
                link="http://127.0.0.1/secret",
            )


class TestDiscoverListingUrl:
    async def test_verifies_candidate_set_and_http_200(self) -> None:
        search = FakeSearch(
            [
                SearchResult(title="Wiki", url="https://en.wikipedia.org/wiki/MIT_CS", snippet="Encyclopedia"),
                SearchResult(title="CS Faculty", url="https://cs.mit.edu/faculty", snippet="Faculty directory"),
            ]
        )
        fetcher = FakeFetcher(
            {
                "https://cs.mit.edu/faculty": _ok_result(
                    "https://cs.mit.edu/faculty",
                    "<html><body><h1>Faculty</h1></body></html>",
                )
            }
        )
        llm = FakeLLM(lambda prompt, model, n: {"selected_url": "https://cs.mit.edu/faculty"})

        url = await discover_listing_url("MIT", "CS", llm=llm, search=search, fetcher=fetcher)
        assert url == "https://cs.mit.edu/faculty"

    async def test_rejects_hallucinated_or_blocked_or_404_url(self) -> None:
        search = FakeSearch(
            [SearchResult(title="CS", url="https://cs.mit.edu/faculty", snippet="Dir")]
        )
        fetcher = FakeFetcher(
            {
                "https://cs.mit.edu/faculty": FetchResult(
                    url="https://cs.mit.edu/faculty",
                    final_url="https://cs.mit.edu/faculty",
                    status_code=403,
                    html="Access Denied",
                    blocked=True,
                    block_reason="HTTP 403",
                )
            }
        )

        llm_hallucinated = FakeLLM(lambda *_: {"selected_url": "https://invented.example.edu/people"})
        with pytest.raises(RuntimeError, match="Could not find"):
            await discover_listing_url("MIT", "CS", llm=llm_hallucinated, search=search, fetcher=fetcher)
        assert fetcher.calls == []

        llm_valid = FakeLLM(lambda *_: {"selected_url": "https://cs.mit.edu/faculty"})
        with pytest.raises(RuntimeError, match="Could not find"):
            await discover_listing_url("MIT", "CS", llm=llm_valid, search=search, fetcher=fetcher)


class TestCheckSubtreeUnchanged:
    async def test_recursive_subtree_hash_and_schema_fp_verification(self, tmp_path: Path) -> None:
        root_url = "https://cs.mit.edu/faculty"
        p2_url = "https://cs.mit.edu/faculty?page=2"
        p3_url = "https://cs.mit.edu/faculty?page=3"

        h1 = "<html><body><p>Alice <a href='mailto:a@mit.edu'>a@mit.edu</a></p></body></html>"
        h2 = "<html><body><p>Bob <a href='mailto:b@mit.edu'>b@mit.edu</a></p></body></html>"
        h3 = "<html><body><p>Carol <a href='mailto:c@mit.edu'>c@mit.edu</a></p></body></html>"

        c1 = clean_html(h1, base_url=root_url)
        c2 = clean_html(h2, base_url=p2_url)
        c3 = clean_html(h3, base_url=p3_url)

        schema_fp = "fp-v2"
        with StateStore(tmp_path / "store.db") as store:
            store.commit_target_extraction(
                "r1",
                "MIT",
                "CS",
                [
                    FacultyRecord(
                        record_key="k1",
                        university="MIT",
                        department="CS",
                        data={"English Full Name": "Alice"},
                    )
                ],
                [
                    PageSnapshot(
                        url=root_url,
                        final_url=root_url,
                        content_hash=c1.content_hash,
                        html=h1,
                        subtree_urls=[p2_url],
                        schema_fingerprint=schema_fp,
                    ),
                    PageSnapshot(
                        url=p2_url,
                        final_url=p2_url,
                        content_hash=c2.content_hash,
                        html=h2,
                        subtree_urls=[p3_url],
                        schema_fingerprint=schema_fp,
                    ),
                    PageSnapshot(
                        url=p3_url,
                        final_url=p3_url,
                        content_hash=c3.content_hash,
                        html=h3,
                        subtree_urls=[root_url],  # cycle guard check!
                        schema_fingerprint=schema_fp,
                    ),
                ],
                listing_url=root_url,
            )

            fetcher = FakeFetcher(
                {
                    p2_url: _ok_result(p2_url, h2),
                    p3_url: _ok_result(p3_url, h3),
                }
            )
            assert await check_subtree_unchanged(root_url, c1.content_hash, schema_fp, store, fetcher) is True
            assert len(fetcher.calls) == 2

            # Schema fingerprint change invalidates cache
            assert await check_subtree_unchanged(root_url, c1.content_hash, "fp-new", store, fetcher) is False

            # Grandchild page3 email change invalidates cache
            h3_changed = "<html><body><p>Carol <a href='mailto:carol2@mit.edu'>carol2@mit.edu</a></p></body></html>"
            fetcher.pages[p3_url] = _ok_result(p3_url, h3_changed)
            assert await check_subtree_unchanged(root_url, c1.content_hash, schema_fp, store, fetcher) is False

            # Missing child snapshot invalidates cache
            fetcher.pages[p3_url] = _ok_result(p3_url, h3)
            store.clear_snapshots()
            assert await check_subtree_unchanged(root_url, c1.content_hash, schema_fp, store, fetcher) is False


class TestCrawlDepartment:
    async def test_cache_hit_skips_without_rewriting_snapshots(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        schema = _make_schema()
        root_url = "https://cs.mit.edu/faculty"
        root_html = "<html><body><p>Alice</p></body></html>"
        cleaned = clean_html(root_html, base_url=root_url)

        with StateStore(cfg.db_path) as store:
            store.commit_target_extraction(
                "r1",
                "MIT",
                "CS",
                [
                    FacultyRecord(
                        record_key="k1",
                        university="MIT",
                        department="CS",
                        data={"English Full Name": "Alice"},
                    )
                ],
                [
                    PageSnapshot(
                        url=root_url,
                        final_url=root_url,
                        content_hash=cleaned.content_hash,
                        html=root_html,
                        subtree_urls=[],
                        schema_fingerprint=schema.fingerprint(),
                    )
                ],
                listing_url=root_url,
            )

            fetcher = FakeFetcher({root_url: _ok_result(root_url, root_html)})
            llm = FakeLLM(lambda *_: pytest.fail("LLM should not be called on cache hit"))

            outcome = await crawl_department(
                Target(university="MIT", department="CS", link=root_url),
                config=cfg,
                schema=schema,
                store=store,
                llm=llm,
                search=FakeSearch([]),
                fetcher=fetcher,
                force=False,
            )
            assert outcome.skipped is True
            assert outcome.snapshots == []
            assert llm.calls == []

    async def test_pagination_child_caps_and_skip_children_threshold(self, tmp_path: Path) -> None:
        cfg = _make_config(
            tmp_path,
            max_pagination_pages=3,
            max_child_pages=1,
            skip_children_if_records_ge=2,
        )
        schema = _make_schema(require_email=False, with_remark=False)

        p1 = "https://cs.mit.edu/faculty"
        p2 = "https://cs.mit.edu/faculty?page=2"
        c1 = "https://cs.mit.edu/faculty/adjunct"

        pages = {
            p1: _ok_result(p1, "<html><body><p>Alice</p><p>Bob</p></body></html>"),
            p2: _ok_result(p2, "<html><body><p>Carol</p></body></html>"),
            c1: _ok_result(c1, "<html><body><p>Adjunct</p></body></html>"),
        }
        fetcher = FakeFetcher(pages)

        def _llm(prompt: str, model: type[BaseModel], call_no: int) -> dict[str, Any]:
            if "page=2" in prompt:
                return {
                    "records": [{"English Full Name": "Carol", "Email": "carol@mit.edu", "Position": "Prof"}],
                    "next_page_url": "",
                    "child_page_urls": [],
                }
            return {
                "records": [
                    {"English Full Name": "Alice", "Email": "alice@mit.edu", "Position": "Prof"},
                    {"English Full Name": "Bob", "Email": "bob@mit.edu", "Position": "Prof"},
                ],
                "next_page_url": p2,
                "child_page_urls": [c1],  # skipped because len(records) == 2 >= skip_children_if_records_ge
            }

        outcome = await crawl_department(
            Target(university="MIT", department="CS", link=p1),
            config=cfg,
            schema=schema,
            store=StateStore(cfg.db_path),
            llm=FakeLLM(_llm),
            search=FakeSearch([]),
            fetcher=fetcher,
        )
        assert outcome.error is None
        assert outcome.pages_crawled == 2
        assert len(outcome.records) == 3
        fetched = [u for u, _, _ in fetcher.calls]
        assert p2 in fetched
        assert c1 not in fetched
        assert len(outcome.snapshots) == 2
        root_snap = next(s for s in outcome.snapshots if s.url == p1)
        assert root_snap.subtree_urls == [p2]

    async def test_targeted_detail_visitor_only_visits_missing_or_invalid_same_site(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path, max_detail_concurrency=2)
        schema = _make_schema(require_email=True, with_remark=True)
        listing_url = "https://cs.mit.edu/faculty"

        # Alice is complete with Remark="" -> must NOT visit
        # Bob has invalid email -> normalize(none_on_invalid=True) -> None -> MUST visit ONLY Email
        # Eve has missing email and off-site LinkedIn profile -> must NOT visit
        listing_html = "<html><body><div>Alice, Bob, Eve</div></body></html>"
        bob_prof = "https://cs.mit.edu/people/bob"
        alice_prof = "https://cs.mit.edu/people/alice"
        eve_prof = "https://www.linkedin.com/in/eve"

        fetcher = FakeFetcher(
            {
                listing_url: _ok_result(listing_url, listing_html),
                bob_prof: _ok_result(bob_prof, "<html><body><p>Bob email: bob@mit.edu</p></body></html>"),
                alice_prof: _ok_result(alice_prof, "<html><body>Should not fetch</body></html>"),
            }
        )

        detail_prompts: list[str] = []

        def _llm(prompt: str, model: type[BaseModel], call_no: int) -> dict[str, Any]:
            if model.__name__ == "ListingChunkResponse":
                return {
                    "records": [
                        {
                            "English Full Name": "Alice",
                            "Email": "alice@mit.edu",
                            "Position": "Professor",
                            "Department": "CS",
                            "Remark": "",
                            "profile_url": alice_prof,
                        },
                        {
                            "English Full Name": "Bob",
                            "Email": "email protected",  # invalid -> triggers detail visit!
                            "Position": "Associate Professor",
                            "Department": "CS",
                            "Remark": "",
                            "profile_url": "/people/bob",
                        },
                        {
                            "English Full Name": "Eve",
                            "Email": None,
                            "Position": "Lecturer",
                            "Department": "CS",
                            "Remark": "",
                            "profile_url": eve_prof,
                        },
                    ],
                    "next_page_url": "",
                    "child_page_urls": [],
                }
            detail_prompts.append(prompt)
            return {"Email": "bob@mit.edu"}

        events: list[ProgressEvent] = []
        with StateStore(cfg.db_path) as store:
            outcome = await crawl_department(
                Target(university="MIT", department="CS", link=listing_url),
                config=cfg,
                schema=schema,
                store=store,
                llm=FakeLLM(_llm),
                search=FakeSearch([]),
                fetcher=fetcher,
                on_progress=events.append,
            )

        assert outcome.detail_pages_visited == 1
        fetched = [u for u, _, _ in fetcher.calls]
        assert bob_prof in fetched
        assert alice_prof not in fetched
        assert eve_prof not in fetched
        assert len(detail_prompts) == 1
        assert "Email" in detail_prompts[0]
        assert "Remark" not in detail_prompts[0]

        by_name = {r.data["English Full Name"]: r for r in outcome.records}
        assert by_name["Bob"].data["Email"] == "bob@mit.edu"
        assert any(ev.stage == "detail" for ev in events)

    async def test_detail_circuit_breaker_aborts_after_five_consecutive_errors_and_resets(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path, max_detail_concurrency=1)
        schema = _make_schema(require_email=True, with_remark=False)
        listing_url = "https://cs.mit.edu/faculty"

        records_payload = [
            {
                "English Full Name": f"Prof {i}",
                "Email": None,
                "Position": "Professor",
                "Department": "CS",
                "profile_url": f"https://cs.mit.edu/people/{i}",
            }
            for i in range(9)
        ]

        # 0,1 fail -> 2 succeeds (resets!) -> 3,4,5,6,7 fail (5 consecutive -> trips!) -> 8 skipped!
        pages: dict[str, FetchResult | Exception] = {
            listing_url: _ok_result(listing_url, "<html><body><p>List</p></body></html>"),
            "https://cs.mit.edu/people/2": _ok_result(
                "https://cs.mit.edu/people/2",
                "<html><body>p2@mit.edu</body></html>",
            ),
        }
        for idx in (0, 1, 3, 4, 5, 6, 7, 8):
            pages[f"https://cs.mit.edu/people/{idx}"] = FetchResult(
                url=f"https://cs.mit.edu/people/{idx}",
                final_url=f"https://cs.mit.edu/people/{idx}",
                status_code=500,
                error="Server error",
            )
        fetcher = FakeFetcher(pages)

        def _llm(prompt: str, model: type[BaseModel], call_no: int) -> dict[str, Any]:
            if model.__name__ == "ListingChunkResponse":
                return {"records": records_payload, "next_page_url": "", "child_page_urls": []}
            return {"Email": "p2@mit.edu"}

        with StateStore(cfg.db_path) as store:
            outcome = await crawl_department(
                Target(university="MIT", department="CS", link=listing_url),
                config=cfg,
                schema=schema,
                store=store,
                llm=FakeLLM(_llm),
                search=FakeSearch([]),
                fetcher=fetcher,
            )

        assert outcome.detail_pages_visited == 8  # 0..7 attempted, 8 aborted!
        assert "https://cs.mit.edu/people/8" not in [u for u, _, _ in fetcher.calls]
        assert any("circuit breaker" in w.lower() for w in outcome.warnings)

    async def test_confirmed_empty_flag_vs_page_error(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        schema = _make_schema()
        listing_url = "https://cs.mit.edu/faculty"

        # Case 1: valid page legitimately yields 0 records -> confirmed_empty=True
        fetcher_ok = FakeFetcher({listing_url: _ok_result(listing_url, "<html><body><p>No faculty</p></body></html>")})
        llm_empty = FakeLLM(lambda *_: {"records": [], "next_page_url": "", "child_page_urls": []})
        with StateStore(cfg.db_path) as store:
            out_ok = await crawl_department(
                Target(university="MIT", department="CS", link=listing_url),
                config=cfg,
                schema=schema,
                store=store,
                llm=llm_empty,
                search=FakeSearch([]),
                fetcher=fetcher_ok,
            )
        assert out_ok.error is None
        assert out_ok.confirmed_empty is True

        # Case 2: extraction fails with TruncationError on tiny indivisible HTML -> page_error -> confirmed_empty=False
        def _fail_llm(prompt: str, model: type[BaseModel], call_no: int) -> Any:
            raise TruncationError("truncated")

        with StateStore(cfg.db_path) as store:
            out_err = await crawl_department(
                Target(university="MIT", department="CS", link=listing_url),
                config=cfg,
                schema=schema,
                store=store,
                llm=FakeLLM(_fail_llm),
                search=FakeSearch([]),
                fetcher=fetcher_ok,
            )
        assert out_err.error is not None
        assert out_err.confirmed_empty is False

    async def test_tier1_css_plan_used_on_repeating_container(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        schema = _make_schema(require_email=True, with_remark=False)
        listing_url = "https://cs.mit.edu/faculty"
        cards = "\n".join(
            f'<div class="card"><span class="name">Prof {i}</span>'
            f'<a class="mail" href="mailto:p{i}@mit.edu">Email</a>'
            f'<span class="pos">Professor</span></div>'
            for i in range(6)
        )
        html = f"<html><body><div class='list'>{cards}</div></body></html>"
        fetcher = FakeFetcher({listing_url: _ok_result(listing_url, html)})

        def _llm(prompt: str, model: type[BaseModel], call_no: int) -> Any:
            assert model is CSSExtractionPlan
            return CSSExtractionPlan(
                item_selector=".list > .card",
                fields={
                    "English Full Name": CSSFieldRule(selector=".name", attr="text"),
                    "Email": CSSFieldRule(selector=".mail", attr="mailto"),
                    "Position": CSSFieldRule(selector=".pos", attr="text"),
                },
            )

        with StateStore(cfg.db_path) as store:
            outcome = await crawl_department(
                Target(university="MIT", department="CS", link=listing_url),
                config=cfg,
                schema=schema,
                store=store,
                llm=FakeLLM(_llm),
                search=FakeSearch([]),
                fetcher=fetcher,
            )
        assert outcome.error is None
        assert len(outcome.records) == 6
        assert outcome.detail_pages_visited == 0

    async def test_lazy_child_bfs_cap_and_offsite_redirect_filtering(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path, max_pagination_pages=5, max_child_pages=2)
        schema = _make_schema(require_email=False, with_remark=False)
        root = "https://cs.mit.edu/faculty"
        c1 = "https://cs.mit.edu/faculty/group-a"
        c2 = "https://cs.mit.edu/faculty/group-b"
        c3 = "https://cs.mit.edu/faculty/group-c"
        c4 = "https://cs.mit.edu/faculty/redirect-offsite"

        fetcher = FakeFetcher(
            {
                root: _ok_result(root, "<html><body><p>Root</p></body></html>"),
                c1: _ok_result(c1, "<html><body><p>Alice</p></body></html>"),
                c2: _ok_result(c2, "<html><body><p>Bob</p></body></html>"),
                c3: _ok_result(c3, "<html><body><p>Should not fetch</p></body></html>"),
                c4: _ok_result(c4, "<html><body>Redirected</body></html>", final_url="https://external.org/x"),
            }
        )

        def _llm(prompt: str, model: type[BaseModel], call_no: int) -> dict[str, Any]:
            if "Root" in prompt:
                return {
                    "records": [],
                    "next_page_url": "",
                    "child_page_urls": [c1, c2, c3, c4],
                }
            if "Alice" in prompt:
                return {
                    "records": [{"English Full Name": "Alice", "Email": "alice@mit.edu"}],
                    "next_page_url": "",
                    "child_page_urls": [],
                }
            return {
                "records": [{"English Full Name": "Bob", "Email": "bob@mit.edu"}],
                "next_page_url": "",
                "child_page_urls": [],
            }

        with StateStore(cfg.db_path) as store:
            outcome = await crawl_department(
                Target(university="MIT", department="CS", link=root),
                config=cfg,
                schema=schema,
                store=store,
                llm=FakeLLM(_llm),
                search=FakeSearch([]),
                fetcher=fetcher,
            )

        assert outcome.error is None
        assert outcome.pages_crawled == 3  # root + 2 child pages max
        fetched = [u for u, _, _ in fetcher.calls]
        assert c1 in fetched
        assert c2 in fetched
        assert c3 not in fetched
        assert c4 not in fetched
        assert len(outcome.records) == 2

    async def test_discover_departments_truncation_split_retry_and_candidate_fallback(self) -> None:
        search = FakeSearch(
            [
                SearchResult(title="Dead link", url="https://u.edu/dead", snippet="404"),
                SearchResult(title="Live dir", url="https://u.edu/depts", snippet="Departments"),
            ]
        )
        big_html = "<html><body><div><p>Computer Science</p></div>\n<div><p>Biology</p></div></body></html>"
        fetcher = FakeFetcher(
            {
                "https://u.edu/dead": FetchResult(
                    url="https://u.edu/dead",
                    final_url="https://u.edu/dead",
                    status_code=404,
                ),
                "https://u.edu/depts": _ok_result("https://u.edu/depts", big_html),
            }
        )

        url_picks = iter(["https://u.edu/dead", "https://u.edu/depts"])

        def _llm(prompt: str, model: type[BaseModel], call_no: int) -> dict[str, Any]:
            if model.__name__ == "_URLSelection":
                return {"selected_url": next(url_picks, "")}
            if "Computer Science" in prompt and "Biology" in prompt:
                raise TruncationError("too long")
            if "Computer Science" in prompt:
                return {"departments": ["Computer Science"], "next_page_url": "", "sub_page_urls": []}
            return {"departments": ["Biology"], "next_page_url": "", "sub_page_urls": []}

        depts, resolved = await discover_departments(
            "U",
            llm=FakeLLM(_llm),
            search=search,
            fetcher=fetcher,
        )
        assert resolved == "https://u.edu/depts"
        assert depts == ["Computer Science", "Biology"]

