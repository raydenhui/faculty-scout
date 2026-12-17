"""Offline unit tests for fscout.rest_api."""

from __future__ import annotations

import asyncio
import csv
import io
import json
from pathlib import Path
from typing import Any

import openpyxl
import pytest
import yaml
from fastapi.testclient import TestClient

from fscout.models import FacultyRecord, PageSnapshot, RunRecord
from fscout.rest_api import app, create_app
from fscout.store import StateStore


def _write_workspace(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_data = {
        "version": 2,
        "llm": {"provider": "openai", "model": "gpt-4o-mini", "api_key": "sk-api-test-123456"},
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
    schema_data = {
        "columns": [
            {"name": "English Full Name", "type": "extracted", "required": True},
            {"name": "Email", "type": "extracted", "required": True, "validation": {"email": True}},
            {"name": "Department", "type": "fallback", "value_from": "department"},
            {"name": "Institution", "type": "static", "value_from": "university_name"},
        ],
        "dedup_keys": ["Email"],
    }
    (tmp_path / "schema.json").write_text(json.dumps(schema_data), encoding="utf-8")
    return cfg_path


def _seed_store(tmp_path: Path) -> None:
    with StateStore(tmp_path / "data" / "fscout.db") as store:
        store.create_run(RunRecord(id="stale-run-0", run_type="run", status="running"))
        store.create_run(RunRecord(id="done-run-1", run_type="run", status="completed"))
        store.commit_target_extraction(
            "done-run-1",
            "MIT",
            "CS",
            [
                FacultyRecord(
                    record_key="alice@mit.edu",
                    university="MIT",
                    department="CS",
                    data={"English Full Name": "Alice Smith", "Email": "alice@mit.edu"},
                    source_url="https://cs.mit.edu/faculty",
                )
            ],
            [
                PageSnapshot(
                    url="https://cs.mit.edu/faculty",
                    final_url="https://cs.mit.edu/faculty",
                    content_hash="h1",
                    html="<html><body>Alice</body></html>",
                    schema_fingerprint="fp1",
                )
            ],
            listing_url="https://cs.mit.edu/faculty",
        )


class TestRestAuthAndLifespan:
    def test_lifespan_marks_stale_runs_stopped_and_enforces_bearer_auth(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)
        _seed_store(tmp_path)
        monkeypatch.setenv("FSCOUT_CONFIG", str(cfg_path))
        monkeypatch.setenv("FSCOUT_API_TOKEN", "top-secret-token")

        with TestClient(app) as client:
            # /health stays public even with FSCOUT_API_TOKEN set
            h = client.get("/health")
            assert h.status_code == 200
            assert h.json() == {"status": "ok"}

            # Unauthorized requests fail with 401 envelope
            unauth = client.get("/api/targets")
            assert unauth.status_code == 401
            assert unauth.json()["success"] is False
            assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

            bad_auth = client.get("/api/status", headers={"Authorization": "Bearer wrong-token"})
            assert bad_auth.status_code == 401

            headers = {"Authorization": "Bearer top-secret-token"}
            # Startup lifespan reconciled stale running job to stopped
            stale = client.get("/api/jobs/stale-run-0", headers=headers)
            assert stale.status_code == 200
            assert stale.json()["data"]["status"] == "stopped"

            # Unknown job -> 404
            missing = client.get("/api/jobs/does-not-exist", headers=headers)
            assert missing.status_code == 404
            assert missing.json()["error"]["code"] == "NOT_FOUND"


class TestRestTargetsJobsAndExports:
    def test_targets_crud_results_changes_cache_and_rejects_client_config_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FSCOUT_API_TOKEN", raising=False)
        cfg_path = _write_workspace(tmp_path)
        _seed_store(tmp_path)

        test_app = create_app(cfg_path)
        with TestClient(test_app) as client:
            # Client-supplied config_path in body is rejected (extra="forbid")
            bad_body = client.post(
                "/api/targets",
                json={"university": "MIT", "config_path": "/etc/passwd"},
            )
            assert bad_body.status_code == 422
            assert bad_body.json()["error"]["code"] == "VALIDATION_ERROR"

            added = client.post(
                "/api/targets",
                json={"university": "HKU", "department": "AI", "link": "https://ai.hku.hk/people"},
            )
            assert added.status_code == 200
            assert added.json()["data"]["university"] == "HKU"

            listed = client.get("/api/targets", params={"university": "HKU"})
            assert listed.status_code == 200
            assert listed.json()["data"]["total"] == 1
            assert listed.json()["data"]["targets"][0]["department"] == "AI"

            deleted = client.delete("/api/targets", params={"university": "HKU", "department": "AI"})
            assert deleted.status_code == 200
            assert deleted.json()["data"]["removed"] is True

            deleted_again = client.delete("/api/targets", params={"university": "HKU", "department": "AI"})
            assert deleted_again.status_code == 404

            res = client.get("/api/results", params={"university": "MIT"})
            assert res.status_code == 200
            assert res.json()["data"]["total"] == 1
            assert res.json()["data"]["records"][0]["Email"] == "alice@mit.edu"

            chg = client.get("/api/changes", params={"university": "MIT"})
            assert chg.status_code == 200
            assert chg.json()["data"]["counts"]["added"] == 1

            status = client.get("/api/status")
            assert status.status_code == 200
            assert status.json()["data"]["stats"]["completed"] == 1

            c_stats = client.get("/api/cache")
            assert c_stats.status_code == 200
            assert c_stats.json()["data"]["snapshots"] == 1

            c_clear = client.delete("/api/cache")
            assert c_clear.status_code == 200
            assert c_clear.json()["data"]["cleared"] == 1

    def test_run_returns_202_overlapping_returns_409_and_stop_works(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FSCOUT_API_TOKEN", raising=False)
        cfg_path = _write_workspace(tmp_path)

        async def _slow_pipeline(
            cfg: Any,
            schema: Any,
            store: Any,
            *,
            run_id: str | None = None,
            cancel_check: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            for _ in range(50):
                if cancel_check and cancel_check():
                    break
                await asyncio.sleep(0.02)
            return {"run_id": run_id, "total": 0, "successful": 0, "failed": 0, "skipped": 0}

        monkeypatch.setattr("fscout.service.run_pipeline", _slow_pipeline)

        test_app = create_app(cfg_path)
        with TestClient(test_app) as client:
            r1 = client.post("/api/run", json={"force": False})
            assert r1.status_code == 202
            body1 = r1.json()
            assert body1["success"] is True
            job_id = body1["data"]["job_id"]
            assert body1["data"]["status"] == "running"

            # Overlapping /api/run and /api/clear-and-run must return 409 Conflict
            r2 = client.post("/api/run", json={})
            assert r2.status_code == 409
            assert r2.json()["error"]["code"] == "CONFLICT"

            r3 = client.post("/api/clear-and-run", json={})
            assert r3.status_code == 409

            jobs = client.get("/api/jobs")
            assert jobs.status_code == 200
            assert jobs.json()["data"]["total"] >= 1

            stopped = client.post(f"/api/jobs/{job_id}/stop")
            assert stopped.status_code == 200
            assert stopped.json()["data"]["status"] == "stopped"

            stopped_missing = client.post("/api/jobs/nonexistent/stop")
            assert stopped_missing.status_code == 404

    def test_export_formats_downloads_and_path_traversal_rejection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FSCOUT_API_TOKEN", raising=False)
        cfg_path = _write_workspace(tmp_path)
        _seed_store(tmp_path)

        test_app = create_app(cfg_path)
        with TestClient(test_app) as client:
            # Export excel, json, csv and download each via /api/exports/{filename}
            exp_xlsx = client.post("/api/export", json={"fmt": "excel", "filename": "report.xlsx"})
            assert exp_xlsx.status_code == 200
            dl_xlsx = client.get(exp_xlsx.json()["data"]["download_url"])
            assert dl_xlsx.status_code == 200
            wb = openpyxl.load_workbook(io.BytesIO(dl_xlsx.content))
            try:
                assert wb["Faculty"].cell(2, 2).value == "alice@mit.edu"
            finally:
                wb.close()

            exp_json = client.post("/api/export", json={"fmt": "json", "filename": "report.json"})
            assert exp_json.status_code == 200
            dl_json = client.get(exp_json.json()["data"]["download_url"])
            assert dl_json.status_code == 200
            assert dl_json.json()[0]["Email"] == "alice@mit.edu"

            exp_csv = client.post("/api/export", json={"fmt": "csv", "filename": "report.csv"})
            assert exp_csv.status_code == 200
            dl_csv = client.get(exp_csv.json()["data"]["download_url"])
            assert dl_csv.status_code == 200
            rows = list(csv.DictReader(io.StringIO(dl_csv.text)))
            assert rows[0]["Email"] == "alice@mit.edu"

            # Invalid format -> 422
            bad_fmt = client.post("/api/export", json={"fmt": "xml"})
            assert bad_fmt.status_code == 422

            # Path traversal attempts rejected with 422
            for bad_name in ("../escape.json", "sub/file.json", "..\\escape.json", "/etc/passwd"):
                bad_exp = client.post("/api/export", json={"fmt": "json", "filename": bad_name})
                assert bad_exp.status_code == 422
                assert bad_exp.json()["error"]["code"] == "VALIDATION_ERROR"

            bad_dl = client.get("/api/exports/..%2Fconfig.yaml")
            assert bad_dl.status_code == 422

            missing_dl = client.get("/api/exports/does_not_exist.json")
            assert missing_dl.status_code == 404

    def test_discover_and_unexpected_error_envelope(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FSCOUT_API_TOKEN", raising=False)
        cfg_path = _write_workspace(tmp_path)

        test_app = create_app(cfg_path)

        async def _fake_discover(self: Any, university: str | None = None, **kwargs: Any) -> dict[str, Any]:
            if university == "CrashU":
                raise RuntimeError("boom")
            return {"university": university, "departments": ["CS", "Math"], "count": 2, "discovered_url": ""}

        monkeypatch.setattr("fscout.service.FScoutService.discover_departments", _fake_discover)

        with TestClient(test_app, raise_server_exceptions=False) as client:
            ok_disc = client.post("/api/discover", json={"university": "MIT"})
            assert ok_disc.status_code == 200
            assert ok_disc.json()["data"]["departments"] == ["CS", "Math"]

            err_disc = client.post("/api/discover", json={"university": "CrashU"})
            assert err_disc.status_code == 500
            assert err_disc.json()["success"] is False
            assert err_disc.json()["error"]["code"] == "INTERNAL_ERROR"
