"""Offline unit tests for fscout.service and fscout.agent_api."""

from __future__ import annotations

import asyncio
import csv
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import openpyxl
import pytest
import yaml
from pydantic import BaseModel

from fscout import agent_api
from fscout.excel import write_template_universities_excel
from fscout.models import FacultyRecord, FetchResult, PageSnapshot, RunRecord, SearchResult
from fscout.service import ConflictError, FScoutService, NotFoundError, ValidationError
from fscout.store import StateStore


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
    def __init__(self, hits: list[SearchResult] | None = None) -> None:
        self._hits = hits or []

    async def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        return list(self._hits)[:max_results]


class FakeFetcher:
    def __init__(self, pages: dict[str, FetchResult], *, delay_sec: float = 0.0) -> None:
        self._pages = pages
        self._delay_sec = delay_sec
        self.closed = False

    async def fetch(
        self,
        url: str,
        *,
        use_browser: bool = False,
        expand_dynamic: bool = False,
    ) -> FetchResult:
        if self._delay_sec > 0:
            await asyncio.sleep(self._delay_sec)
        return self._pages.get(url, FetchResult(url=url, final_url=url, status_code=404, error="Missing"))

    async def close(self) -> None:
        self.closed = True


def _ok(url: str, html: str) -> FetchResult:
    return FetchResult(url=url, final_url=url, status_code=200, html=html, content_type="text/html")


def _write_workspace(
    tmp_path: Path,
    *,
    api_key: str = "sk-test-1234567890",
    custom_schema: dict[str, Any] | None = None,
) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_data = {
        "version": 2,
        "llm": {
            "provider": "openai",
            "model": "gpt-4o-mini",
            "base_url": "https://user:secretpass@proxy.example.edu/v1",
            "api_key": api_key,
        },
        "search": {"provider": "duckduckgo"},
        "scraping": {"request_delay_sec": 0.0, "max_concurrent_jobs": 1},
        "files": {
            "data_dir": "data",
            "db_path": "data/fscout.db",
            "input_excel": "universities.xlsx",
            "output_excel": "faculty_data.xlsx",
            "schema_file": "schema.json",
            "logs_dir": "data/logs",
            "cache_enabled": True,
        },
    }
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")

    schema_data = custom_schema or {
        "columns": [
            {"name": "English Full Name", "type": "extracted", "required": True},
            {"name": "Email", "type": "extracted", "required": True, "validation": {"email": True}},
            {"name": "Department", "type": "fallback", "value_from": "department"},
            {"name": "Institution", "type": "static", "value_from": "university_name"},
            {"name": "Profile URL", "type": "static", "value_from": "profile_url"},
        ],
        "dedup_keys": ["Email"],
    }
    (tmp_path / "schema.json").write_text(json.dumps(schema_data), encoding="utf-8")
    return cfg_path


class TestWorkspaceDoctorConfig:
    async def test_init_workspace_validate_show_and_doctor(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "ws" / "config.yaml"
        svc = FScoutService(cfg_path)

        res1 = await svc.init_workspace()
        assert len(res1["created"]) == 3
        assert (tmp_path / "ws" / "config.yaml").is_file()
        assert (tmp_path / "ws" / "schema.json").is_file()
        assert (tmp_path / "ws" / "universities.xlsx").is_file()
        assert (tmp_path / "ws" / "data" / "fscout.db").is_file()

        res2 = await svc.init_workspace(force=False)
        assert res2["created"] == []
        assert len(res2["skipped"]) == 3

        res3 = await svc.init_workspace(force=True)
        assert len(res3["created"]) == 3

        # Replace with explicit valid config + secret URL for show/validate/doctor
        pinned = _write_workspace(tmp_path / "ws2")
        svc2 = FScoutService(pinned)
        valid = await svc2.validate_config()
        assert valid["valid"] is True
        assert valid["schema_columns"] == 5

        shown = await svc2.show_config()
        assert shown["llm"]["api_key"].startswith("sk")
        assert "12345678" not in shown["llm"]["api_key"]
        assert "secretpass" not in shown["llm"]["base_url"]

        doc = await svc2.doctor()
        assert doc["healthy"] is True
        assert all(c["ok"] for c in doc["checks"] if c["required"])

        # Missing API key -> doctor reports unhealthy without raising
        no_key_cfg = _write_workspace(tmp_path / "ws3", api_key="")
        doc_no_key = await FScoutService(no_key_cfg).doctor()
        # Only fail if OPENAI_API_KEY isn't exported in environment; check explicitly when env cleared
        if not any(
            k in ("OPENAI_API_KEY",) and bool(__import__("os").environ.get(k, "").strip())
            for k in ("OPENAI_API_KEY",)
        ):
            assert doc_no_key["healthy"] is False


class TestTargetsAndLifecycle:
    async def test_startup_marks_stale_runs_stopped_and_target_crud(self, tmp_path: Path) -> None:
        cfg_path = _write_workspace(tmp_path)
        svc = FScoutService(cfg_path)

        with StateStore(tmp_path / "data" / "fscout.db") as store:
            store.create_run("stale-1", "run", status="running")

        stale_count = await svc.startup()
        try:
            assert stale_count == 1
            stale = await svc.get_job("stale-1")
            assert stale["status"] == "stopped"

            with pytest.raises(ValidationError):
                await svc.add_target("  ")
            with pytest.raises(ValidationError):
                await svc.add_target("MIT", "CS", link="http://127.0.0.1/internal")

            write_template_universities_excel(tmp_path / "universities.xlsx")
            t = await svc.add_target("MIT", "CS", link="https://cs.mit.edu/faculty")
            assert t["university"] == "MIT"
            assert t["department"] == "CS"

            listed = await svc.list_targets(status="pending")
            assert listed["total"] == 1

            with pytest.raises(ValidationError):
                await svc.list_targets(status="nonexistent_status")

            exported_t = await svc.export_targets_excel(tmp_path / "exported_targets.xlsx")
            assert exported_t["count"] == 1
            assert (tmp_path / "exported_targets.xlsx").is_file()

            removed = await svc.remove_target("MIT", "CS")
            assert removed["removed"] is True
            with pytest.raises(NotFoundError):
                await svc.remove_target("MIT", "CS")

            imported = await svc.import_targets_excel(tmp_path / "exported_targets.xlsx")
            assert imported["inserted"] == 1

            with pytest.raises(NotFoundError):
                await svc.import_targets_excel(tmp_path / "missing.xlsx")
        finally:
            await svc.shutdown()


class TestJobsConflictStopAndExports:
    async def test_conflict_guard_and_graceful_stop_preserves_partial_commits(
        self, tmp_path: Path
    ) -> None:
        cfg_path = _write_workspace(tmp_path)
        svc = FScoutService(cfg_path)
        await svc.startup()
        try:
            u1 = "https://cs.mit.edu/faculty"
            u2 = "https://math.mit.edu/faculty"
            u3 = "https://phys.mit.edu/faculty"
            await svc.add_target("MIT", "CS", link=u1)
            await svc.add_target("MIT", "Math", link=u2)
            await svc.add_target("MIT", "Physics", link=u3)

            u2_started = asyncio.Event()
            release_u2 = asyncio.Event()

            class GatedFetcher(FakeFetcher):
                async def fetch(
                    self,
                    url: str,
                    *,
                    use_browser: bool = False,
                    expand_dynamic: bool = False,
                ) -> FetchResult:
                    if url == u2:
                        u2_started.set()
                        await release_u2.wait()
                    return await super().fetch(
                        url,
                        use_browser=use_browser,
                        expand_dynamic=expand_dynamic,
                    )

            fetcher = GatedFetcher(
                {
                    u1: _ok(u1, "<html><body><p>Alice</p></body></html>"),
                    u2: _ok(u2, "<html><body><p>Bob</p></body></html>"),
                    u3: _ok(u3, "<html><body><p>Carol</p></body></html>"),
                },
            )

            def _llm(prompt: str, model: type[BaseModel]) -> dict[str, Any]:
                if "Alice" in prompt:
                    return {
                        "records": [{"English Full Name": "Alice", "Email": "alice@mit.edu"}],
                        "next_page_url": "",
                        "child_page_urls": [],
                    }
                if "Bob" in prompt:
                    return {
                        "records": [{"English Full Name": "Bob", "Email": "bob@mit.edu"}],
                        "next_page_url": "",
                        "child_page_urls": [],
                    }
                return {
                    "records": [{"English Full Name": "Carol", "Email": "carol@mit.edu"}],
                    "next_page_url": "",
                    "child_page_urls": [],
                }

            started = await svc.start_background_run(
                sync_excel=False,
                llm=FakeLLM(_llm),
                search=FakeSearch([]),
                fetcher=fetcher,
            )
            job_id = started["job_id"]

            # Second overlapping run MUST raise ConflictError
            with pytest.raises(ConflictError):
                await svc.start_background_run(sync_excel=False)
            with pytest.raises(ConflictError):
                await svc.run_foreground(sync_excel=False)

            # Wait until target 1 (CS) has committed and target 2 (Math) has started waiting
            await asyncio.wait_for(u2_started.wait(), timeout=2.0)

            async def _release_soon() -> None:
                await asyncio.sleep(0.05)
                release_u2.set()

            releaser = asyncio.create_task(_release_soon())
            stopped = await svc.stop_job(job_id, stop_timeout=2.0)
            await releaser
            assert stopped["status"] == "stopped"

            job = await svc.get_job(job_id)
            assert job["status"] == "stopped"

            # Partial commit from target 1 (and target 2 which finished gracefully) is intact; target 3 skipped!
            results = await svc.get_results(university="MIT", department="CS")
            assert results["total"] == 1
            assert results["records"][0]["Email"] == "alice@mit.edu"
            phys_results = await svc.get_results(university="MIT", department="Physics")
            assert phys_results["total"] == 0

            jobs = await svc.list_jobs()
            assert jobs["total"] >= 1
        finally:
            await svc.shutdown()

    async def test_export_formats_validation_changes_and_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Ensure tests never write into repo root even if CWD is different
        monkeypatch.chdir(tmp_path)
        custom_schema = {
            "columns": [
                {"name": "Scholar Name", "type": "extracted", "required": True},
                {"name": "Mail", "type": "extracted", "required": True, "validation": {"email": True}},
            ],
            "dedup_keys": ["Mail"],
        }
        cfg_path = _write_workspace(tmp_path, custom_schema=custom_schema)
        svc = FScoutService(cfg_path)

        with StateStore(tmp_path / "data" / "fscout.db") as store:
            store.create_run(RunRecord(id="r1", run_type="run", status="completed"))
            store.commit_target_extraction(
                "r1",
                "HKU",
                "CS",
                [
                    FacultyRecord(
                        record_key="k1",
                        university="HKU",
                        department="CS",
                        data={
                            "Scholar Name": "Alice Chan",
                            "Mail": "alice@hku.hk",
                            "_source_key": "CS/HKU",
                            "_internal": "hidden",
                        },
                        source_url="https://cs.hku.hk/people",
                    )
                ],
                [
                    PageSnapshot(
                        url="https://cs.hku.hk/people",
                        final_url="https://cs.hku.hk/people",
                        content_hash="h1",
                        html="<html></html>",
                        schema_fingerprint="fp1",
                    )
                ],
                listing_url="https://cs.hku.hk/people",
            )

        # Custom schema filtering works via SQLite university/department columns (no hardcoded 'Institution')
        res = await svc.get_results(university="HKU", department="CS")
        assert res["total"] == 1
        assert res["records"][0] == {"Scholar Name": "Alice Chan", "Mail": "alice@hku.hk"}

        changes = await svc.get_changes(run_id="r1")
        assert changes["counts"]["added"] == 1

        with pytest.raises(ValidationError, match="Unsupported export format"):
            await svc.export_results(fmt="xml")

        # Default JSON/CSV paths land under config.data_dir, stripping internal metadata
        json_out = await svc.export_results(fmt="json")
        assert Path(json_out["path"]).parent == tmp_path / "data"
        parsed_json = json.loads(Path(json_out["path"]).read_text(encoding="utf-8"))
        assert parsed_json == [{"Scholar Name": "Alice Chan", "Mail": "alice@hku.hk"}]

        csv_out = await svc.export_results(fmt="csv")
        assert Path(csv_out["path"]).parent == tmp_path / "data"
        with Path(csv_out["path"]).open("r", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert rows == [{"Scholar Name": "Alice Chan", "Mail": "alice@hku.hk"}]

        xlsx_out = await svc.export_results(fmt="excel", include_changes=True)
        wb = openpyxl.load_workbook(xlsx_out["path"])
        try:
            assert "Faculty" in wb.sheetnames
            assert "Changes" in wb.sheetnames
            assert wb["Changes"].cell(2, 5).value == "added"
        finally:
            wb.close()

        cstats = await svc.cache_stats()
        assert cstats["snapshots"] == 1
        cleared = await svc.clear_cache()
        assert cleared["cleared"] == 1
        assert (await svc.cache_stats())["snapshots"] == 0

    async def test_service_discover_helpers(self, tmp_path: Path) -> None:
        cfg_path = _write_workspace(tmp_path)
        svc = FScoutService(cfg_path)

        fetcher = FakeFetcher(
            {
                "https://mit.edu/depts": _ok("https://mit.edu/depts", "<html><body>CS</body></html>"),
                "https://cs.mit.edu/faculty": _ok("https://cs.mit.edu/faculty", "<html><body>Alice</body></html>"),
            }
        )
        search = FakeSearch([SearchResult(title="CS", url="https://cs.mit.edu/faculty", snippet="CS faculty")])

        def _llm(prompt: str, model: type[BaseModel]) -> dict[str, Any]:
            if model.__name__ == "_DepartmentPageExtraction":
                return {"departments": ["CS"], "next_page_url": "", "sub_page_urls": []}
            return {"selected_url": "https://cs.mit.edu/faculty"}

        disc = await svc.discover_departments(
            "MIT",
            link="https://mit.edu/depts",
            sync_excel=False,
            llm=FakeLLM(_llm),
            search=search,
            fetcher=fetcher,
        )
        assert disc["departments"] == ["CS"]
        assert disc["count"] == 1

        urls = await svc.discover_urls(
            sync_excel=False,
            llm=FakeLLM(_llm),
            search=search,
            fetcher=fetcher,
        )
        assert urls["successful"] == 1

        # Single university failure raises rather than silently returning count=0
        with pytest.raises(RuntimeError):
            await svc.discover_departments(
                "BrokenU",
                link="https://broken.example.edu/404",
                sync_excel=False,
                llm=FakeLLM(_llm),
                search=search,
                fetcher=fetcher,
            )


class TestAgentApiEnvelope:
    async def test_envelope_catches_missing_config_schema_and_validation_errors(
        self, tmp_path: Path
    ) -> None:
        missing_cfg = str(tmp_path / "does_not_exist.yaml")

        for coro in (
            agent_api.run(missing_cfg),
            agent_api.clear_and_run(missing_cfg),
            agent_api.list_targets(missing_cfg),
            agent_api.get_status(missing_cfg),
            agent_api.get_results(missing_cfg),
            agent_api.export(missing_cfg, fmt="json"),
            agent_api.validate_config(missing_cfg),
            agent_api.show_config(missing_cfg),
        ):
            res = await coro
            assert res["success"] is False
            assert res["error"]["code"] == "NOT_FOUND"

        cfg_path = _write_workspace(tmp_path)
        (tmp_path / "schema.json").unlink()
        missing_schema_res = await agent_api.run(str(cfg_path))
        assert missing_schema_res["success"] is False
        assert missing_schema_res["error"]["code"] == "NOT_FOUND"

        # Recreate valid schema and verify normal CRUD + export + conflict mapping
        _write_workspace(tmp_path)
        added = await agent_api.add_target("MIT", "CS", link="https://cs.mit.edu/faculty", config_path=str(cfg_path))
        assert added["success"] is True
        assert added["data"]["department"] == "CS"

        bad_fmt = await agent_api.export(str(cfg_path), fmt="parquet")
        assert bad_fmt["success"] is False
        assert bad_fmt["error"]["code"] == "VALIDATION_ERROR"

        bad_job = await agent_api.get_job("missing-id", config_path=str(cfg_path))
        assert bad_job["success"] is False
        assert bad_job["error"]["code"] == "NOT_FOUND"

        with StateStore(tmp_path / "data" / "fscout.db") as store:
            store.create_run("active-run", "run", status="running")

        conflict = await agent_api.run(str(cfg_path))
        assert conflict["success"] is False
        assert conflict["error"]["code"] == "CONFLICT"

        # Clean up active run marker
        with StateStore(tmp_path / "data" / "fscout.db") as store:
            store.mark_stale_runs_stopped()

        exp_ok = await agent_api.export(str(cfg_path), fmt="json")
        assert exp_ok["success"] is True
        assert Path(exp_ok["data"]["path"]).is_file()

        # Cover full agent_api facade operations cleanly
        ws_init = await agent_api.init_workspace(str(tmp_path / "init_sub" / "config.yaml"))
        assert ws_init["success"] is True

        doc = await agent_api.doctor(str(cfg_path))
        assert doc["success"] is True

        val = await agent_api.validate_config(str(cfg_path))
        assert val["success"] is True
        assert val["data"]["valid"] is True

        shown = await agent_api.show_config(str(cfg_path))
        assert shown["success"] is True
        assert "api_key" in shown["data"]["llm"]

        listed = await agent_api.list_targets(str(cfg_path))
        assert listed["success"] is True
        assert listed["data"]["total"] == 1

        exp_t = await agent_api.export_targets(config_path=str(cfg_path))
        assert exp_t["success"] is True

        imp_t = await agent_api.import_targets(config_path=str(cfg_path))
        assert imp_t["success"] is True

        status = await agent_api.get_status(str(cfg_path))
        assert status["success"] is True

        changes = await agent_api.get_changes(str(cfg_path))
        assert changes["success"] is True

        jobs = await agent_api.list_jobs(str(cfg_path))
        assert jobs["success"] is True

        cstats = await agent_api.cache_stats(str(cfg_path))
        assert cstats["success"] is True

        cclear = await agent_api.clear_cache(str(cfg_path))
        assert cclear["success"] is True

        reset = await agent_api.reset_targets(str(cfg_path))
        assert reset["success"] is True

        rem = await agent_api.remove_target("MIT", "CS", config_path=str(cfg_path))
        assert rem["success"] is True

        rem_missing = await agent_api.remove_target("MIT", "CS", config_path=str(cfg_path))
        assert rem_missing["success"] is False
        assert rem_missing["error"]["code"] == "NOT_FOUND"

    async def test_service_run_foreground_forced_stop_and_pagination(self, tmp_path: Path) -> None:
        cfg_path = _write_workspace(tmp_path)
        svc = FScoutService(cfg_path)
        u1 = "https://cs.mit.edu/faculty"
        await svc.add_target("MIT", "CS", link=u1)

        # Foreground run happy path
        fetcher = FakeFetcher({u1: _ok(u1, "<html><body><p>Alice, Bob</p></body></html>")})
        llm = FakeLLM(
            lambda *_: {
                "records": [
                    {"English Full Name": "Alice", "Email": "alice@mit.edu"},
                    {"English Full Name": "Bob", "Email": "bob@mit.edu"},
                ],
                "next_page_url": "",
                "child_page_urls": [],
            }
        )
        summary = await svc.run_foreground(sync_excel=False, llm=llm, search=FakeSearch([]), fetcher=fetcher)
        assert summary["successful"] == 1

        page1 = await svc.get_results(limit=1, offset=0)
        page2 = await svc.get_results(limit=1, offset=1)
        assert page1["total"] == 2
        assert len(page1["records"]) == 1
        assert len(page2["records"]) == 1
        assert page1["records"][0]["Email"] != page2["records"][0]["Email"]

        # Stopping an already-completed job is idempotent
        already = await svc.stop_job(summary["run_id"])
        assert already["status"] == "completed"

        # Forced stop timeout escalates cleanly without hanging
        await svc.reset_targets(sync_excel=False)
        started_hanging = asyncio.Event()

        class HangingFetcher(FakeFetcher):
            async def fetch(
                self,
                url: str,
                *,
                use_browser: bool = False,
                expand_dynamic: bool = False,
            ) -> FetchResult:
                started_hanging.set()
                await asyncio.sleep(10.0)
                return _ok(url, "")

        bg = await svc.start_background_run(
            force=True,
            sync_excel=False,
            llm=llm,
            search=FakeSearch([]),
            fetcher=HangingFetcher({}),
        )
        await asyncio.wait_for(started_hanging.wait(), timeout=2.0)
        forced = await svc.stop_job(bg["job_id"], stop_timeout=0.05)
        assert forced["status"] == "stopped"


class TestSetupAndBrowserInstall:
    async def test_init_workspace_with_provider_and_api_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("LLM_MODEL", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

        cfg_path = tmp_path / "ds" / "config.yaml"
        svc = FScoutService(cfg_path)
        data = await svc.init_workspace(
            provider="deepseek",
            model="deepseek-reasoner",
            api_key="sk-deepseek-test-123456",
        )
        assert data["provider"] == "deepseek"
        assert data["api_key_env"] == "DEEPSEEK_API_KEY"
        assert data["env_updated"] is True
        assert (tmp_path / "ds" / ".env").is_file()
        assert "DEEPSEEK_API_KEY=sk-deepseek-test-123456" in (tmp_path / "ds" / ".env").read_text(encoding="utf-8")

        doc = await svc.doctor()
        assert doc["healthy"] is True

        with pytest.raises(ValidationError):
            await svc.init_workspace(provider="unknown-provider")

    async def test_install_browser_invokes_playwright_subprocess(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        seen: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        monkeypatch.setattr("fscout.service.subprocess.run", fake_run)
        monkeypatch.setattr("fscout.service._check_playwright_available", lambda: (True, "Chromium installed"))

        svc = FScoutService(tmp_path / "config.yaml")
        res = await svc.install_browser(with_deps=True)
        assert res["installed"] is True
        assert res["detail"] == "Chromium installed"
        assert seen[0][-3:] == ["install", "--with-deps", "chromium"]

        def fake_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="download failed")

        monkeypatch.setattr("fscout.service.subprocess.run", fake_fail)
        with pytest.raises(RuntimeError, match="download failed"):
            await svc.install_browser()


