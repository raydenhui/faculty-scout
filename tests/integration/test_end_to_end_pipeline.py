"""Offline end-to-end integration tests wiring fixtures, crawler, pipeline, store, Excel, and service."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from openpyxl.utils import get_column_letter
from pydantic import BaseModel

from fscout.config import load_config
from fscout.excel import read_universities_excel
from fscout.llm import TruncationError
from fscout.models import FetchResult, RunRecord, SearchResult, TargetStatus
from fscout.service import ConflictError, FScoutService
from fscout.store import StateStore
from tests.conftest import FakeFetcher, FakeLLMClient, FakeSearchProvider, workspace_dir

pytestmark = pytest.mark.integration

_FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


def _load_html(filename: str) -> str:
    return (_FIXTURES_DIR / "html" / filename).read_text(encoding="utf-8")


def _load_manifest() -> dict[str, Any]:
    return json.loads((_FIXTURES_DIR / "manifest.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _load_schema_dict(filename: str) -> dict[str, Any]:
    return json.loads((_FIXTURES_DIR / "schemas" / filename).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _select_manifest_chunk(prompt: str, specs: list[dict[str, Any]]) -> dict[str, Any]:
    for spec in specs:
        when_all = spec.get("when_contains_all")
        if isinstance(when_all, list) and when_all and all(str(needle) in prompt for needle in when_all):
            if spec.get("simulate_truncation"):
                raise TruncationError("Simulated truncation on multi-card chunk")
            return {
                "records": spec.get("records") or [],
                "next_page_url": spec.get("next_page_url") or "",
                "child_page_urls": spec.get("child_page_urls") or [],
            }
    for spec in specs:
        if spec.get("when_contains_all"):
            continue
        match_text = spec.get("match_text")
        if isinstance(match_text, str) and match_text in prompt:
            if spec.get("simulate_truncation"):
                raise TruncationError("Simulated truncation on matched chunk")
            return {
                "records": spec.get("records") or [],
                "next_page_url": spec.get("next_page_url") or "",
                "child_page_urls": spec.get("child_page_urls") or [],
            }
    return {"records": [], "next_page_url": "", "child_page_urls": []}


def _make_manifest_llm(manifest: dict[str, Any]) -> FakeLLMClient:
    cases = {str(c["name"]): c for c in manifest["cases"]}
    case1_plan = cases["uniform_table"]["mock_plan"]
    case2_chunks = cases["bilingual_cards_tier2"]["mock_chunks"]
    case3_chunks = cases["truncation_split_retry"]["mock_chunks"]

    def _handler(prompt: str, model: type[BaseModel]) -> dict[str, Any]:
        if model.__name__ == "_DepartmentPageExtraction":
            assert "Schools and Departments" in prompt
            return {"departments": ["Computer Science"], "next_page_url": "", "sub_page_urls": []}

        if model.__name__ == "_URLSelection":
            assert "linkedin.com" not in prompt
            assert "127.0.0.1" not in prompt
            return {"selected_url": "https://cs.metro.edu/faculty"}

        if model.__name__ == "CSSExtractionPlan":
            return dict(case1_plan)

        if model.__name__ == "ExtractedFacultyRecord":
            assert "Dr. Mei-Ling Wong" in prompt
            assert "Email" in prompt
            assert "Remark" not in prompt
            return {"Email": "mlwong@cs.hku-demo.edu.hk"}

        if "Irene Wu" in prompt and "Jack Miller" in prompt:
            return {
                "records": [
                    {
                        "Title": "Prof.",
                        "English Full Name": "Irene Wu",
                        "Chinese Full Name": "",
                        "Position": "Professor",
                        "Email": "irene.wu@cs.metro.edu",
                        "Remark": "",
                        "profile_url": "/people/irene-wu",
                    },
                    {
                        "Title": "Dr.",
                        "English Full Name": "Jack Miller",
                        "Chinese Full Name": "",
                        "Position": "Assistant Professor",
                        "Email": "jack.miller@cs.metro.edu",
                        "Remark": "",
                        "profile_url": "/people/jack-miller",
                    },
                ],
                "next_page_url": "",
                "child_page_urls": [],
            }

        if "Kevin Brown" in prompt:
            return {
                "records": [
                    {
                        "Title": "Dr.",
                        "English Full Name": "Kevin Brown",
                        "Chinese Full Name": "",
                        "Position": "Adjunct Associate Professor",
                        "Email": "kevin.brown@cs.metro.edu",
                        "Remark": "",
                        "profile_url": "/people/kevin-brown",
                    }
                ],
                "next_page_url": "",
                "child_page_urls": [
                    "https://evil.org/outside",
                    "http://127.0.0.1/internal",
                ],
            }

        if any(
            marker in prompt
            for marker in ("Tai-Man Chan", "Hing-Wah Lam", "Mei-Ling Wong", "Ka-Ho Cheung", "Amy Ng")
        ):
            return _select_manifest_chunk(prompt, case2_chunks)

        if any(
            marker in prompt
            for marker in ("Arthur Pendelton", "Beatrice Vance", "Charles Darwin", "Diana Prince")
        ):
            return _select_manifest_chunk(prompt, case3_chunks)

        return {"records": [], "next_page_url": "", "child_page_urls": []}

    return FakeLLMClient(_handler)


def _make_month1_fetcher() -> FakeFetcher:
    return FakeFetcher(
        {
            "https://metro.edu/departments": _load_html("metro_depts.html"),
            "https://cs.metro.edu/faculty": _load_html("uniform_table.html"),
            "https://cs.metro.edu/faculty?page=2": _load_html("uniform_table_page2.html"),
            "https://cs.metro.edu/faculty/adjunct": _load_html("uniform_table_adjunct.html"),
            "https://www.cs.hku-demo.edu.hk/people": _load_html("bilingual_cards_tier2.html"),
            "https://www.cs.hku-demo.edu.hk/faculty/mlwong": _load_html("detail_mlwong.html"),
            "https://ece.cambridge-demo.ac.uk/staff": _load_html("truncation_split_retry.html"),
        }
    )


def _make_search_provider() -> FakeSearchProvider:
    return FakeSearchProvider(
        {
            "Computer Science": [
                SearchResult(
                    title="Blocked Social",
                    url="https://www.linkedin.com/school/metro",
                    snippet="LinkedIn",
                ),
                SearchResult(
                    title="Unsafe Local",
                    url="http://127.0.0.1/bad",
                    snippet="Local",
                ),
                SearchResult(
                    title="Metro University CS Faculty",
                    url="https://cs.metro.edu/faculty",
                    snippet="Official Computer Science faculty directory",
                ),
            ]
        }
    )


def _write_initial_universities_excel(path: Path) -> None:
    wb = openpyxl.Workbook()
    try:
        ws = wb.active
        assert ws is not None
        ws.title = "Universities"
        ws.append(["University Name", "Department Name", "Link", "Status"])
        ws.append(["Metro University", "", "https://metro.edu/departments", ""])
        ws.append(
            [
                "HKU Demo",
                "Electrical / Computer Engineering",
                "https://www.cs.hku-demo.edu.hk/people",
                "",
            ]
        )
        ws.append(
            [
                "Cambridge Demo",
                "Electrical / Computer Engineering",
                "https://ece.cambridge-demo.ac.uk/staff",
                "",
            ]
        )
        notes = wb.create_sheet("Notes")
        notes["A1"] = "Important memo"
        notes["B1"] = "Keep this sheet intact"
        wb.save(path)
    finally:
        wb.close()


class TestEndToEndPipeline:
    async def test_full_month1_run_discovery_hybrid_crawl_detail_and_exports(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        ws = workspace_dir(tmp_path / "ws", schema_dict=_load_schema_dict("with_formula.json"))
        cfg_path = ws / "config.yaml"
        cfg = load_config(cfg_path, strict=True)
        _write_initial_universities_excel(cfg.input_excel_path)

        manifest = _load_manifest()
        llm = _make_manifest_llm(manifest)
        fetcher = _make_month1_fetcher()
        search = _make_search_provider()

        svc = FScoutService(cfg_path)
        summary = await svc.run_foreground(llm=llm, search=search, fetcher=fetcher)

        assert summary["total"] == 3
        assert summary["successful"] == 3
        assert summary["failed"] == 0
        assert summary["skipped"] == 0
        assert summary["cancelled"] is False
        assert summary["changes"] == {"added": 19, "updated": 0, "removed": 0, "reappeared": 0}
        assert summary["failures_log"] is None

        # Verify external/unsafe links and non-missing profile pages were NEVER fetched
        fetched_urls = [u for u, _, _ in fetcher.calls]
        assert "https://evil.org/outside" not in fetched_urls
        assert "http://127.0.0.1/internal" not in fetched_urls
        assert fetched_urls.count("https://www.cs.hku-demo.edu.hk/faculty/mlwong") == 1
        assert "https://www.cs.hku-demo.edu.hk/faculty/tmchan" not in fetched_urls
        assert "https://cs.metro.edu/people/alice-johnson" not in fetched_urls

        # Verify SQLite persistence, CJK Ext-B preservation, detail fill, and admin exclusion
        with StateStore(cfg.db_path) as store:
            metro_recs = store.query_records("Metro University", "Computer Science")
            hku_recs = store.query_records("HKU Demo", "Electrical / Computer Engineering")
            cam_recs = store.query_records("Cambridge Demo", "Electrical / Computer Engineering")
            assert len(metro_recs) == 11
            assert len(hku_recs) == 4
            assert len(cam_recs) == 4

            hku_by_name = {r.data["English Full Name"]: r for r in hku_recs}
            assert "Ms. Amy Ng" not in hku_by_name
            assert hku_by_name["Dr. Hing-Wah Lam"].data["Chinese Full Name"] == "林𠀀明"
            assert hku_by_name["Dr. Mei-Ling Wong"].data["Email"] == "mlwong@cs.hku-demo.edu.hk"

        # Verify faculty_data.xlsx export & per-row formula translation
        wb_out = openpyxl.load_workbook(cfg.output_excel_path)
        try:
            assert wb_out.sheetnames == ["Faculty"]
            ws_fac = wb_out["Faculty"]
            headers = [ws_fac.cell(1, c).value for c in range(1, ws_fac.max_column + 1)]
            assert "_source_key" not in headers
            assert headers[-1] == "Full Label"
            assert ws_fac.max_row == 20  # 1 header + 19 active records

            name_col = headers.index("English Full Name") + 1
            inst_col = headers.index("Institution") + 1
            formula_col = headers.index("Full Label") + 1
            name_letter = get_column_letter(name_col)
            inst_letter = get_column_letter(inst_col)
            assert ws_fac.cell(2, formula_col).value == f'=CONCAT({name_letter}2," - ",{inst_letter}2)'
            assert ws_fac.cell(20, formula_col).value == f'=CONCAT({name_letter}20," - ",{inst_letter}20)'
        finally:
            wb_out.close()

        # Verify JSON & CSV exports strip _source_key and preserve "/" department names
        json_res = await svc.export_results(fmt="json")
        csv_res = await svc.export_results(fmt="csv")
        assert json_res["count"] == 19
        assert csv_res["count"] == 19

        json_rows = json.loads(Path(json_res["path"]).read_text(encoding="utf-8"))
        assert len(json_rows) == 19
        assert all("_source_key" not in row for row in json_rows)
        assert any(row["Department"] == "Electrical / Computer Engineering" for row in json_rows)

        with Path(csv_res["path"]).open("r", encoding="utf-8", newline="") as fh:
            csv_rows = list(csv.DictReader(fh))
        assert len(csv_rows) == 19
        assert all("_source_key" not in row for row in csv_rows)

        # Verify universities.xlsx sync preserved extra "Notes" sheet and updated statuses/links
        wb_in = openpyxl.load_workbook(cfg.input_excel_path)
        try:
            assert wb_in.sheetnames == ["Universities", "Notes"]
            assert wb_in["Notes"]["A1"].value == "Important memo"
            assert wb_in["Notes"]["B1"].value == "Keep this sheet intact"
        finally:
            wb_in.close()

        synced = read_universities_excel(cfg.input_excel_path)
        by_target = {(r["university"], r["department"]): r for r in synced}
        assert by_target[("Metro University", "")]["status"] == "completed"
        assert by_target[("Metro University", "Computer Science")]["status"] == "completed"
        assert by_target[("Metro University", "Computer Science")]["link"] == "https://cs.metro.edu/faculty"
        assert by_target[("HKU Demo", "Electrical / Computer Engineering")]["status"] == "completed"
        assert by_target[("Cambridge Demo", "Electrical / Computer Engineering")]["status"] == "completed"

        assert capsys.readouterr().out == ""

    async def test_month2_incremental_cache_skip_selective_refresh_and_change_tracking(
        self,
        tmp_path: Path,
    ) -> None:
        ws = workspace_dir(tmp_path / "ws_m2", schema_dict=_load_schema_dict("with_formula.json"))
        cfg_path = ws / "config.yaml"
        cfg = load_config(cfg_path, strict=True)
        _write_initial_universities_excel(cfg.input_excel_path)

        manifest = _load_manifest()
        llm = _make_manifest_llm(manifest)
        fetcher = _make_month1_fetcher()
        search = _make_search_provider()

        svc = FScoutService(cfg_path)
        m1_summary = await svc.run_foreground(llm=llm, search=search, fetcher=fetcher)
        assert m1_summary["successful"] == 3

        # Month 2: mutate ONLY Metro CS page 1 (1 promoted, 1 departed, 1 hired)
        fetcher.set_page("https://cs.metro.edu/faculty", _load_html("uniform_table_month2.html"))
        llm_calls_before_m2 = len(llm.calls)

        # Reset Excel statuses to pending (via service) and run Month 2 with cache enabled
        m2_summary = await svc.run_foreground(clear_status=True, llm=llm, search=search, fetcher=fetcher)
        assert m2_summary["total"] == 3
        assert m2_summary["skipped"] == 2
        assert m2_summary["successful"] == 1
        assert m2_summary["failed"] == 0
        assert m2_summary["changes"] == {"added": 1, "updated": 1, "removed": 1, "reappeared": 0}

        # Verify HKU Demo & Cambridge Demo triggered ZERO LLM calls in Month 2
        m2_prompts = [prompt for _, prompt in llm.calls[llm_calls_before_m2:]]
        assert not any("Tai-Man Chan" in p or "Arthur Pendelton" in p for p in m2_prompts)

        # Verify ChangeEvents in SQLite
        changes_res = await svc.get_changes(run_id=m2_summary["run_id"])
        assert changes_res["total"] == 3
        assert changes_res["counts"] == {"added": 1, "updated": 1, "removed": 1, "reappeared": 0}
        by_type = {ev["change_type"]: ev for ev in changes_res["changes"]}
        assert by_type["added"]["display_name"] == "Laura Chen"
        assert by_type["removed"]["display_name"] == "Frank Wilson"
        assert by_type["updated"]["display_name"] == "Brian Chen"
        assert by_type["updated"]["details"]["fields"]["Title"] == {"old": "Dr.", "new": "Prof."}
        assert by_type["updated"]["details"]["fields"]["Position"] == {
            "old": "Associate Professor",
            "new": "Professor",
        }

        # Verify active vs removed records in SQLite
        active_metro = await svc.get_results(university="Metro University", department="Computer Science")
        assert active_metro["total"] == 11
        active_names = {r["English Full Name"] for r in active_metro["records"]}
        assert "Laura Chen" in active_names
        assert "Frank Wilson" not in active_names

        with_removed = await svc.get_results(
            university="Metro University",
            department="Computer Science",
            include_removed=True,
        )
        assert with_removed["total"] == 12
        frank_rows = [r for r in with_removed["records"] if r["English Full Name"] == "Frank Wilson"]
        assert len(frank_rows) == 1
        assert frank_rows[0]["status"] == "removed"

        # Verify Excel export with Changes sheet
        xlsx_res = await svc.export_results(fmt="excel", include_changes=True, run_id=m2_summary["run_id"])
        wb = openpyxl.load_workbook(xlsx_res["path"])
        try:
            assert wb.sheetnames == ["Faculty", "Changes"]
            ws_changes = wb["Changes"]
            assert ws_changes.max_row == 4  # header + 3 events
            change_types = {ws_changes.cell(r, 5).value for r in range(2, 5)}
            assert change_types == {"added", "updated", "removed"}
        finally:
            wb.close()

        # Verify schema fingerprint change invalidates cache on unchanged HTML
        schema_path = cfg.schema_path
        schema_payload = json.loads(schema_path.read_text(encoding="utf-8"))
        schema_payload["columns"][0]["hint"] = "Modified academic title hint"
        schema_path.write_text(json.dumps(schema_payload), encoding="utf-8")

        m3_summary = await svc.run_foreground(clear_status=True, llm=llm, search=search, fetcher=fetcher)
        assert m3_summary["total"] == 3
        assert m3_summary["skipped"] == 0
        assert m3_summary["successful"] == 3

    async def test_zero_record_wipe_guard_and_crash_resume(self, tmp_path: Path) -> None:
        ws = workspace_dir(tmp_path / "ws_guard", schema_dict=_load_schema_dict("default.json"))
        cfg_path = ws / "config.yaml"
        cfg = load_config(cfg_path, strict=True)
        manifest = _load_manifest()
        llm = _make_manifest_llm(manifest)
        fetcher = _make_month1_fetcher()
        search = _make_search_provider()

        svc = FScoutService(cfg_path)
        await svc.add_target("Metro University", "Computer Science", link="https://cs.metro.edu/faculty")
        m1 = await svc.run_foreground(sync_excel=False, llm=llm, search=search, fetcher=fetcher)
        assert m1["successful"] == 1

        # Break Metro CS page 1 (0 records) + page 2 (403 Cloudflare block -> confirmed_empty=False)
        fetcher.set_page(
            "https://cs.metro.edu/faculty",
            (
                "<html><body><main><p>Directory unavailable</p>"
                '<a rel="next" href="/faculty?page=2">Next</a></main></body></html>'
            ),
        )
        fetcher.set_page(
            "https://cs.metro.edu/faculty?page=2",
            FetchResult(
                url="https://cs.metro.edu/faculty?page=2",
                final_url="https://cs.metro.edu/faculty?page=2",
                status_code=403,
                html=_load_html("blocked_403.html"),
                blocked=True,
                block_reason="HTTP 403",
            ),
        )

        wipe_run = await svc.run_foreground(
            clear_status=True,
            sync_excel=False,
            llm=llm,
            search=search,
            fetcher=fetcher,
        )
        assert wipe_run["failed"] == 1
        assert wipe_run["successful"] == 0
        assert wipe_run["failures_log"] is not None

        failures_path = Path(wipe_run["failures_log"])
        assert failures_path.is_file()
        failure_rows = [json.loads(line) for line in failures_path.read_text(encoding="utf-8").splitlines()]
        assert len(failure_rows) == 1
        assert failure_rows[0]["university"] == "Metro University"
        assert failure_rows[0]["department"] == "Computer Science"
        assert failure_rows[0]["reason"] == "0 records extracted while active records exist"

        with StateStore(cfg.db_path) as store:
            metro_t = store.get_target("Metro University", "Computer Science")
            assert metro_t is not None
            assert metro_t.status == TargetStatus.FAILED
            assert "0 records extracted" in metro_t.status_detail

            # All 11 active records from Month 1 MUST remain untouched
            preserved = store.query_records("Metro University", "Computer Science")
            assert len(preserved) == 11

            # Simulate an ungraceful crash leaving a stale 'running' job and a pending second target
            store.create_run(RunRecord(id="crashed-run-999", run_type="run", status="running"))
            store.upsert_target(
                "Cambridge Demo",
                "Electrical / Computer Engineering",
                link="https://ece.cambridge-demo.ac.uk/staff",
                status=TargetStatus.PENDING,
            )

        # Before startup reconciliation, overlapping run is blocked
        with pytest.raises(ConflictError):
            await svc.run_foreground(sync_excel=False, llm=llm, search=search, fetcher=fetcher)

        # Startup reconciles crashed run to 'stopped'
        await svc.startup()
        try:
            crashed = await svc.get_job("crashed-run-999")
            assert crashed["status"] == "stopped"

            # Restore Metro CS (with Month-2 updates) and resume with retry_failed=True
            fetcher.set_page("https://cs.metro.edu/faculty", _load_html("uniform_table_month2.html"))
            fetcher.set_page("https://cs.metro.edu/faculty?page=2", _load_html("uniform_table_page2.html"))

            resumed = await svc.run_foreground(
                retry_failed=True,
                sync_excel=False,
                llm=llm,
                search=search,
                fetcher=fetcher,
            )
            assert resumed["total"] == 2
            assert resumed["successful"] == 2
            assert resumed["failed"] == 0
            assert resumed["changes"] == {"added": 5, "updated": 1, "removed": 1, "reappeared": 0}

            metro_res = await svc.get_results(university="Metro University", department="Computer Science")
            cam_res = await svc.get_results(
                university="Cambridge Demo",
                department="Electrical / Computer Engineering",
            )
            assert metro_res["total"] == 11
            assert cam_res["total"] == 4
        finally:
            await svc.shutdown()
