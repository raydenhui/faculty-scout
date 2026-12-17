"""Offline unit tests for fscout.pipeline."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from pydantic import BaseModel

from fscout.config import AppConfig, DepartmentConfig, FilesConfig, ScrapingConfig
from fscout.excel import read_universities_excel, sync_universities_excel
from fscout.models import (
    FacultyRecord,
    FetchResult,
    ProgressEvent,
    SearchResult,
    Target,
    TargetStatus,
)
from fscout.pipeline import run_discover, run_pipeline, run_url_discovery
from fscout.schema import ColumnDef, ColumnValidation, Schema
from fscout.store import StateStore


def _make_schema() -> Schema:
    return Schema(
        columns=[
            ColumnDef(name="English Full Name", type="extracted", hint="Full name", required=True),
            ColumnDef(
                name="Email",
                type="extracted",
                hint="Email address",
                required=True,
                validation=ColumnValidation(email=True),
            ),
            ColumnDef(name="Department", type="fallback", value_from="department"),
            ColumnDef(name="Institution", type="static", value_from="university_name"),
            ColumnDef(name="Profile URL", type="static", value_from="profile_url"),
        ],
        dedup_keys=["Email"],
    )


def _make_config(tmp_path: Path, *, discovery_enabled: bool = True, max_concurrent_jobs: int = 2) -> AppConfig:
    return AppConfig(
        config_dir=tmp_path,
        scraping=ScrapingConfig(request_delay_sec=0.0, max_concurrent_jobs=max_concurrent_jobs),
        files=FilesConfig(
            data_dir="data",
            db_path="data/fscout.db",
            input_excel="universities.xlsx",
            output_excel="faculty_data.xlsx",
            schema_file="schema.json",
            logs_dir="data/logs",
            cache_enabled=True,
        ),
        department=DepartmentConfig(discovery_enabled=discovery_enabled),
    )


class FakeLLM:
    def __init__(self, handler: Callable[[str, type[BaseModel]], Any]) -> None:
        self._handler = handler

    @property
    def token_usage(self) -> dict[str, int]:
        return {"prompt_tokens": 0, "completion_tokens": 0, "requests": 0}

    async def complete_text(self, prompt: str, *, system: str = "") -> str:
        return ""

    async def complete_json(self, prompt: str, response_model: type[Any], *, system: str = "") -> Any:
        await asyncio.sleep(0)
        out = self._handler(prompt, response_model)
        if isinstance(out, BaseModel):
            return out
        return response_model.model_validate(out)


class FakeSearch:
    def __init__(self, mapping: dict[str, list[SearchResult]]) -> None:
        self._mapping = mapping

    async def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        for needle, hits in self._mapping.items():
            if needle.lower() in query.lower():
                return hits[:max_results]
        return []


class FakeFetcher:
    def __init__(self, pages: dict[str, FetchResult], *, delay_sec: float = 0.0) -> None:
        self._pages = pages
        self._delay_sec = delay_sec
        self.closed = False
        self.calls: list[str] = []

    async def fetch(
        self,
        url: str,
        *,
        use_browser: bool = False,
        expand_dynamic: bool = False,
    ) -> FetchResult:
        self.calls.append(url)
        if self._delay_sec > 0:
            await asyncio.sleep(self._delay_sec)
        return self._pages.get(url, FetchResult(url=url, final_url=url, status_code=404, error="Missing"))

    async def close(self) -> None:
        self.closed = True


def _ok(url: str, html: str) -> FetchResult:
    return FetchResult(url=url, final_url=url, status_code=200, html=html, content_type="text/html")


class TestRunPipelineEndToEnd:
    async def test_phase1_discovery_phase2_scrape_excel_sync_and_zero_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(tmp_path)
        schema = _make_schema()

        sync_universities_excel(
            cfg.input_excel_path,
            [
                Target(university="MIT", department="", link="https://mit.edu/depts"),
                Target(university="MIT", department="Physics", link="https://physics.mit.edu/faculty"),
            ],
        )

        fetcher = FakeFetcher(
            {
                "https://mit.edu/depts": _ok("https://mit.edu/depts", "<html><body><p>CS</p></body></html>"),
                "https://cs.mit.edu/faculty": _ok(
                    "https://cs.mit.edu/faculty",
                    "<html><body><p>Alice</p></body></html>",
                ),
                "https://physics.mit.edu/faculty": _ok(
                    "https://physics.mit.edu/faculty",
                    "<html><body><p>Bob</p></body></html>",
                ),
            }
        )
        search = FakeSearch(
            {
                "CS": [SearchResult(title="MIT CS", url="https://cs.mit.edu/faculty", snippet="CS faculty")],
            }
        )

        def _llm(prompt: str, model: type[BaseModel]) -> dict[str, Any]:
            if model.__name__ == "_DepartmentPageExtraction":
                return {"departments": ["CS"], "next_page_url": "", "sub_page_urls": []}
            if model.__name__ == "_URLSelection":
                return {"selected_url": "https://cs.mit.edu/faculty"}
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

        events: list[ProgressEvent] = []
        with StateStore(cfg.db_path) as store:
            summary = await run_pipeline(
                cfg,
                schema,
                store,
                on_progress=events.append,
                llm=FakeLLM(_llm),
                search=search,
                fetcher=fetcher,
            )

            assert summary["total"] == 2
            assert summary["successful"] == 2
            assert summary["failed"] == 0
            assert summary["skipped"] == 0
            assert summary["cancelled"] is False
            assert summary["changes"]["added"] == 2
            assert summary["failures_log"] is None

            uni_target = store.get_target("MIT", "")
            assert uni_target is not None
            assert uni_target.status == TargetStatus.COMPLETED
            assert uni_target.discovered_url == "https://mit.edu/depts"

            cs_target = store.get_target("MIT", "CS")
            assert cs_target is not None
            assert cs_target.status == TargetStatus.COMPLETED
            assert cs_target.discovered_url == "https://cs.mit.edu/faculty"

        # Caller-provided fetcher must NOT be closed by run_pipeline
        assert fetcher.closed is False

        # Output Excel created with both records and zero _source_key
        wb = openpyxl.load_workbook(cfg.output_excel_path)
        try:
            ws = wb["Faculty"]
            headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
            assert "_source_key" not in headers
            names = {ws.cell(r, 1).value for r in range(2, ws.max_row + 1)}
            assert names == {"Alice", "Bob"}
        finally:
            wb.close()

        # Input Excel synced with discovered department and completed statuses
        synced_rows = read_universities_excel(cfg.input_excel_path)
        by_dept = {(r["university"], r["department"]): r for r in synced_rows}
        assert by_dept[("MIT", "CS")]["status"] == "completed"
        assert by_dept[("MIT", "CS")]["link"] == "https://cs.mit.edu/faculty"

        assert any(ev.stage == "done" for ev in events)
        assert capsys.readouterr().out == ""

    async def test_zero_record_wipe_guard_preserves_prior_records_and_logs_failure(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path)
        schema = _make_schema()
        url = "https://cs.mit.edu/faculty"

        with StateStore(cfg.db_path) as store:
            store.upsert_target("MIT", "CS", link=url)
            store.commit_target_extraction(
                "r0",
                "MIT",
                "CS",
                [
                    FacultyRecord(
                        record_key="k:alice",
                        university="MIT",
                        department="CS",
                        data={"English Full Name": "Alice", "Email": "alice@mit.edu"},
                        source_url=url,
                    )
                ],
                [],
                listing_url=url,
            )
            # Clear status so target is runnable again
            store.clear_all_statuses()

            # Page 1 has 0 records and page 2 fails to fetch -> confirmed_empty=False!
            fetcher = FakeFetcher(
                {
                    url: _ok(url, "<html><body><p>Page 1</p></body></html>"),
                    f"{url}?page=2": FetchResult(
                        url=f"{url}?page=2",
                        final_url=f"{url}?page=2",
                        status_code=503,
                        blocked=True,
                        block_reason="HTTP 503",
                    ),
                }
            )
            llm = FakeLLM(
                lambda *_: {"records": [], "next_page_url": f"{url}?page=2", "child_page_urls": []}
            )

            summary = await run_pipeline(
                cfg,
                schema,
                store,
                force=True,
                sync_excel=False,
                llm=llm,
                search=FakeSearch({}),
                fetcher=fetcher,
            )

            assert summary["failed"] == 1
            assert summary["successful"] == 0
            assert summary["failures_log"] is not None

            target = store.get_target("MIT", "CS")
            assert target is not None
            assert target.status == TargetStatus.FAILED
            assert "0 records extracted" in target.status_detail

            # Active record must still be intact!
            active = store.query_records("MIT", "CS")
            assert len(active) == 1
            assert active[0].data["Email"] == "alice@mit.edu"

            failures_path = Path(summary["failures_log"])
            assert failures_path.is_file()
            entries = [json.loads(line) for line in failures_path.read_text(encoding="utf-8").splitlines()]
            assert len(entries) == 1
            assert entries[0]["reason"] == "0 records extracted while active records exist"

    async def test_clear_status_and_retry_failed_flags(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        schema = _make_schema()
        u1 = "https://cs.mit.edu/faculty"
        u2 = "https://math.mit.edu/faculty"

        fetcher = FakeFetcher(
            {
                u1: _ok(u1, "<html><body><p>Alice</p></body></html>"),
                u2: _ok(u2, "<html><body><p>Bob</p></body></html>"),
            }
        )
        llm = FakeLLM(
            lambda p, m: {
                "records": [
                    {
                        "English Full Name": "Alice" if "Alice" in p else "Bob",
                        "Email": "alice@mit.edu" if "Alice" in p else "bob@mit.edu",
                    }
                ],
                "next_page_url": "",
                "child_page_urls": [],
            }
        )

        with StateStore(cfg.db_path) as store:
            store.upsert_target("MIT", "CS", link=u1, status=TargetStatus.COMPLETED)
            store.upsert_target("MIT", "Math", link=u2, status=TargetStatus.FAILED, status_detail="prev err")

            # Without flags -> 0 runnable targets
            s0 = await run_pipeline(
                cfg, schema, store, sync_excel=False, llm=llm, search=FakeSearch({}), fetcher=fetcher
            )
            assert s0["total"] == 0

            # retry_failed=True -> runs only Math
            s1 = await run_pipeline(
                cfg, schema, store, retry_failed=True, sync_excel=False, llm=llm, search=FakeSearch({}), fetcher=fetcher
            )
            assert s1["total"] == 1
            assert s1["successful"] == 1

            # clear_status=True (force=False) -> resets both to pending; CS runs, unchanged Math skips
            s2 = await run_pipeline(
                cfg, schema, store, clear_status=True, sync_excel=False, llm=llm, search=FakeSearch({}), fetcher=fetcher
            )
            assert s2["total"] == 2
            assert s2["successful"] == 1
            assert s2["skipped"] == 1

            # clear_status=True with force=True -> re-scrapes both
            s3 = await run_pipeline(
                cfg,
                schema,
                store,
                clear_status=True,
                force=True,
                sync_excel=False,
                llm=llm,
                search=FakeSearch({}),
                fetcher=fetcher,
            )
            assert s3["total"] == 2
            assert s3["successful"] == 2

    async def test_cancellation_preserves_committed_targets_and_closes_created_fetcher(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _make_config(tmp_path, max_concurrent_jobs=1)
        schema = _make_schema()
        u1 = "https://cs.mit.edu/faculty"
        u2 = "https://math.mit.edu/faculty"

        created_fetchers: list[FakeFetcher] = []

        def _fake_fetcher_cls(*args: Any, **kwargs: Any) -> FakeFetcher:
            ff = FakeFetcher(
                {
                    u1: _ok(u1, "<html><body><p>Alice</p></body></html>"),
                    u2: _ok(u2, "<html><body><p>Bob</p></body></html>"),
                }
            )
            created_fetchers.append(ff)
            return ff

        monkeypatch.setattr("fscout.pipeline.Fetcher", _fake_fetcher_cls)

        cancel_now = False

        def _llm(prompt: str, model: type[BaseModel]) -> dict[str, Any]:
            nonlocal cancel_now
            cancel_now = True
            return {
                "records": [{"English Full Name": "Alice", "Email": "alice@mit.edu"}],
                "next_page_url": "",
                "child_page_urls": [],
            }

        with StateStore(cfg.db_path) as store:
            store.upsert_target("MIT", "CS", link=u1)
            store.upsert_target("MIT", "Math", link=u2)

            summary = await run_pipeline(
                cfg,
                schema,
                store,
                sync_excel=False,
                llm=FakeLLM(_llm),
                search=FakeSearch({}),
                cancel_check=lambda: cancel_now,
            )

            assert summary["cancelled"] is True
            assert summary["successful"] == 1
            assert summary["total"] == 2

            assert store.get_target("MIT", "CS").status == TargetStatus.COMPLETED  # type: ignore[union-attr]
            assert store.get_target("MIT", "Math").status == TargetStatus.PENDING  # type: ignore[union-attr]
            assert len(store.query_records("MIT", "CS")) == 1
            run = store.get_run(summary["run_id"])
            assert run is not None
            assert run.status == "stopped"

        assert len(created_fetchers) == 1
        assert created_fetchers[0].closed is True

    async def test_asyncio_cancelled_error_restores_in_flight_target(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path, max_concurrent_jobs=1)
        schema = _make_schema()
        u1 = "https://cs.mit.edu/faculty"

        fetcher = FakeFetcher({u1: _ok(u1, "<html><body><p>Alice</p></body></html>")}, delay_sec=0.5)
        llm = FakeLLM(lambda *_: {"records": [], "next_page_url": "", "child_page_urls": []})

        with StateStore(cfg.db_path) as store:
            store.upsert_target("MIT", "CS", link=u1, status=TargetStatus.URL_FOUND)
            task = asyncio.create_task(
                run_pipeline(
                    cfg,
                    schema,
                    store,
                    run_id="run-cancel-1",
                    sync_excel=False,
                    llm=llm,
                    search=FakeSearch({}),
                    fetcher=fetcher,
                )
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            target = store.get_target("MIT", "CS")
            assert target is not None
            assert target.status == TargetStatus.URL_FOUND
            run = store.get_run("run-cancel-1")
            assert run is not None
            assert run.status == "stopped"


class TestDiscoverAndUrlOnlyHelpers:
    async def test_run_discover_and_run_url_discovery(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg = _make_config(tmp_path)
        sync_universities_excel(
            cfg.input_excel_path,
            [
                Target(university="MIT", department="", link="https://mit.edu/depts"),
                Target(university="MIT", department="Math", link=""),
                Target(university="MIT", department="Physics", link="https://physics.mit.edu/faculty"),
            ],
        )

        fetcher = FakeFetcher(
            {
                "https://mit.edu/depts": _ok("https://mit.edu/depts", "<html><body>CS</body></html>"),
                "https://cs.mit.edu/faculty": _ok("https://cs.mit.edu/faculty", "<html><body>CS Fac</body></html>"),
                "https://math.mit.edu/faculty": _ok(
                    "https://math.mit.edu/faculty",
                    "<html><body>Math Fac</body></html>",
                ),
            }
        )
        search = FakeSearch(
            {
                "CS": [SearchResult(title="CS", url="https://cs.mit.edu/faculty", snippet="CS")],
                "Math": [SearchResult(title="Math", url="https://math.mit.edu/faculty", snippet="Math")],
            }
        )

        def _llm(prompt: str, model: type[BaseModel]) -> dict[str, Any]:
            if model.__name__ == "_DepartmentPageExtraction":
                return {"departments": ["CS"], "next_page_url": "", "sub_page_urls": []}
            if "CS" in prompt:
                return {"selected_url": "https://cs.mit.edu/faculty"}
            return {"selected_url": "https://math.mit.edu/faculty"}

        with StateStore(cfg.db_path) as store:
            disc_res = await run_discover(cfg, store, llm=FakeLLM(_llm), search=search, fetcher=fetcher)
            assert disc_res["successful"] == 1
            assert store.get_target("MIT", "CS") is not None

            url_res = await run_url_discovery(cfg, store, llm=FakeLLM(_llm), search=search, fetcher=fetcher)
            assert url_res["total"] == 2  # CS and Math (Physics already had link)
            assert url_res["successful"] == 2

            math_t = store.get_target("MIT", "Math")
            assert math_t is not None
            assert math_t.status == TargetStatus.URL_FOUND
            assert math_t.discovered_url == "https://math.mit.edu/faculty"

        rows = read_universities_excel(cfg.input_excel_path)
        by_dept = {r["department"]: r for r in rows}
        assert by_dept["Math"]["status"] == "url-found"
        assert by_dept["Math"]["link"] == "https://math.mit.edu/faculty"
        assert capsys.readouterr().out == ""

    async def test_phase1_empty_discovery_and_confirmed_empty_removal(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        schema = _make_schema()
        u1 = "https://cs.mit.edu/faculty"

        fetcher = FakeFetcher(
            {
                "https://emptyu.edu/depts": _ok("https://emptyu.edu/depts", "<html><body>None</body></html>"),
                u1: _ok(u1, "<html><body>No faculty anymore</body></html>"),
            }
        )

        def _llm(prompt: str, model: type[BaseModel]) -> dict[str, Any]:
            if model.__name__ == "_DepartmentPageExtraction":
                return {"departments": [], "next_page_url": "", "sub_page_urls": []}
            return {"records": [], "next_page_url": "", "child_page_urls": []}

        with StateStore(cfg.db_path) as store:
            # Existing active record in MIT/CS should become 'removed' when confirmed_empty=True
            store.upsert_target("MIT", "CS", link=u1)
            store.commit_target_extraction(
                "r0",
                "MIT",
                "CS",
                [
                    FacultyRecord(
                        record_key="k:alice",
                        university="MIT",
                        department="CS",
                        data={"English Full Name": "Alice", "Email": "alice@mit.edu"},
                        source_url=u1,
                    )
                ],
                [],
                listing_url=u1,
            )
            store.clear_all_statuses()
            # University-only target producing 0 depts must be marked FAILED
            store.upsert_target("EmptyU", "", link="https://emptyu.edu/depts")

            summary = await run_pipeline(
                cfg,
                schema,
                store,
                force=True,
                sync_excel=False,
                llm=FakeLLM(_llm),
                search=FakeSearch({}),
                fetcher=fetcher,
            )

            assert summary["successful"] == 1
            assert summary["changes"]["removed"] == 1
            assert summary["failures_log"] is not None

            empty_u = store.get_target("EmptyU", "")
            assert empty_u is not None
            assert empty_u.status == TargetStatus.FAILED
            assert store.query_records("MIT", "CS") == []
            assert len(store.query_records("MIT", "CS", include_removed=True)) == 1

