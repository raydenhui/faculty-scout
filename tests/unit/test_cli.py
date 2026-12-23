"""Offline unit tests for the fscout Click CLI."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import openpyxl
import pytest
import yaml
from click.testing import CliRunner

from fscout import __version__
from fscout.cli import cli
from fscout.models import FacultyRecord, PageSnapshot, RunRecord
from fscout.service import FScoutService
from fscout.store import StateStore


def _write_workspace(tmp_path: Path, *, api_key: str = "sk-cli-secret-987654") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_data = {
        "version": 2,
        "llm": {
            "provider": "openai",
            "model": "gpt-4o-mini",
            "base_url": "https://user:pass123@proxy.example.edu/v1",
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
        store.create_run(RunRecord(id="run-1", run_type="run", status="completed"))
        store.commit_target_extraction(
            "run-1",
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
                    content_hash="hash-1",
                    html="<html><body>Alice</body></html>",
                    schema_fingerprint="fp-1",
                )
            ],
            listing_url="https://cs.mit.edu/faculty",
        )


class TestCliBasicsAndConfig:
    def test_version_and_no_chat_command(self) -> None:
        runner = CliRunner()
        res = runner.invoke(cli, ["--version"])
        assert res.exit_code == 0
        assert __version__ in res.stdout
        assert "chat" not in cli.commands

    def test_init_and_doctor_json(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = tmp_path / "ws" / "config.yaml"
        runner = CliRunner()

        res = runner.invoke(cli, ["init", "-c", str(cfg_path)])
        assert res.exit_code == 0
        assert cfg_path.is_file()
        assert (tmp_path / "ws" / "schema.json").is_file()
        assert (tmp_path / "ws" / "universities.xlsx").is_file()
        assert (tmp_path / "ws" / "data" / "fscout.db").is_file()

        res_force = runner.invoke(cli, ["init", "-c", str(cfg_path), "--force"])
        assert res_force.exit_code == 0

        # Missing OPENAI_API_KEY in env -> doctor exits 1 with healthy=False
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        doc_fail = runner.invoke(cli, ["doctor", "-c", str(cfg_path), "--json"])
        assert doc_fail.exit_code == 1
        fail_payload = json.loads(doc_fail.stdout)
        assert fail_payload["success"] is True
        assert fail_payload["data"]["healthy"] is False

        # Configured API key -> doctor exits 0 with healthy=True
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-env-key-123456")
        doc_ok = runner.invoke(cli, ["doctor", "-c", str(cfg_path), "--json"])
        assert doc_ok.exit_code == 0
        ok_payload = json.loads(doc_ok.stdout)
        assert ok_payload["success"] is True
        assert ok_payload["data"]["healthy"] is True

    def test_config_validate_and_show_masks_secrets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)
        runner = CliRunner()

        val_res = runner.invoke(cli, ["config", "validate", "-c", str(cfg_path), "--json"])
        assert val_res.exit_code == 0
        val_payload = json.loads(val_res.stdout)
        assert val_payload["success"] is True
        assert val_payload["data"]["valid"] is True
        assert val_payload["data"]["schema_columns"] == 4

        show_res = runner.invoke(cli, ["config", "show", "-c", str(cfg_path), "--json"])
        assert show_res.exit_code == 0
        show_payload = json.loads(show_res.stdout)
        assert show_payload["success"] is True
        assert "987654" not in show_payload["data"]["llm"]["api_key"]
        assert "pass123" not in show_payload["data"]["llm"]["base_url"]

        # Legacy --path alias still supported
        legacy_res = runner.invoke(cli, ["config", "validate", "--path", str(cfg_path), "--json"])
        assert legacy_res.exit_code == 0
        assert json.loads(legacy_res.stdout)["data"]["valid"] is True

        # Missing config in --json mode returns structured error
        missing_res = runner.invoke(cli, ["config", "validate", "-c", str(tmp_path / "missing.yaml"), "--json"])
        assert missing_res.exit_code == 1
        err_payload = json.loads(missing_res.stdout)
        assert err_payload["success"] is False
        assert err_payload["error"]["code"] == "NOT_FOUND"


class TestCliTargetsAndQueries:
    def test_targets_crud_import_export_reset_and_env_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)
        monkeypatch.setenv("FSCOUT_CONFIG", str(cfg_path))
        runner = CliRunner()

        add1 = runner.invoke(
            cli,
            ["targets", "add", "MIT", "Computer Science", "--link", "https://cs.mit.edu/faculty", "--json"],
        )
        assert add1.exit_code == 0
        assert json.loads(add1.stdout)["data"]["department"] == "Computer Science"

        add2 = runner.invoke(
            cli,
            ["targets", "add", "Stanford", "--department", "Math", "--no-sync", "--json"],
        )
        assert add2.exit_code == 0
        assert json.loads(add2.stdout)["data"]["university"] == "Stanford"

        listed = runner.invoke(cli, ["targets", "list", "--university", "MIT", "--json"])
        assert listed.exit_code == 0
        list_payload = json.loads(listed.stdout)
        assert list_payload["data"]["total"] == 1
        assert list_payload["data"]["targets"][0]["university"] == "MIT"

        exported_xlsx = tmp_path / "targets_out.xlsx"
        exp_t = runner.invoke(cli, ["targets", "export", str(exported_xlsx), "--json"])
        assert exp_t.exit_code == 0
        assert exported_xlsx.is_file()

        rem = runner.invoke(cli, ["targets", "remove", "Stanford", "Math", "--json"])
        assert rem.exit_code == 0
        assert json.loads(rem.stdout)["data"]["removed"] is True

        imp_t = runner.invoke(cli, ["targets", "import", str(exported_xlsx), "--json"])
        assert imp_t.exit_code == 0
        assert json.loads(imp_t.stdout)["data"]["inserted"] == 1

        # Declining confirmation aborts reset
        abort_res = runner.invoke(cli, ["targets", "reset"], input="n\n")
        assert abort_res.exit_code == 1

        reset_res = runner.invoke(cli, ["targets", "reset", "--yes", "--json"])
        assert reset_res.exit_code == 0
        assert json.loads(reset_res.stdout)["success"] is True

    def test_export_all_formats_changes_results_status_and_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)
        _seed_store(tmp_path)
        runner = CliRunner()

        status_res = runner.invoke(cli, ["-c", str(cfg_path), "status", "--json"])
        assert status_res.exit_code == 0
        assert json.loads(status_res.stdout)["data"]["stats"]["completed"] == 1

        res_q = runner.invoke(cli, ["results", "-c", str(cfg_path), "--university", "MIT", "--json"])
        assert res_q.exit_code == 0
        res_payload = json.loads(res_q.stdout)
        assert res_payload["data"]["total"] == 1
        assert res_payload["data"]["records"][0]["Email"] == "alice@mit.edu"

        chg_q = runner.invoke(cli, ["changes", "-c", str(cfg_path), "--university", "MIT", "--json"])
        assert chg_q.exit_code == 0
        chg_payload = json.loads(chg_q.stdout)
        assert chg_payload["data"]["counts"]["added"] == 1

        xlsx_path = tmp_path / "out.xlsx"
        exp_xlsx = runner.invoke(
            cli,
            ["export", "-c", str(cfg_path), "-f", "excel", "-o", str(xlsx_path), "--include-changes", "--json"],
        )
        assert exp_xlsx.exit_code == 0
        assert json.loads(exp_xlsx.stdout)["data"]["count"] == 1
        wb = openpyxl.load_workbook(xlsx_path)
        try:
            assert "Faculty" in wb.sheetnames
            assert "Changes" in wb.sheetnames
        finally:
            wb.close()

        json_path = tmp_path / "out.json"
        exp_json = runner.invoke(
            cli,
            ["export", "-c", str(cfg_path), "-f", "json", "-o", str(json_path), "--json"],
        )
        assert exp_json.exit_code == 0
        assert json.loads(json_path.read_text(encoding="utf-8"))[0]["Email"] == "alice@mit.edu"

        csv_path = tmp_path / "out.csv"
        exp_csv = runner.invoke(
            cli,
            ["export", "-c", str(cfg_path), "-f", "csv", "-o", str(csv_path), "--json"],
        )
        assert exp_csv.exit_code == 0
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert rows[0]["Email"] == "alice@mit.edu"

        cstats = runner.invoke(cli, ["cache", "stats", "-c", str(cfg_path), "--json"])
        assert cstats.exit_code == 0
        assert json.loads(cstats.stdout)["data"]["snapshots"] == 1

        cclear = runner.invoke(cli, ["cache", "clear", "-c", str(cfg_path), "--json"])
        assert cclear.exit_code == 0
        assert json.loads(cclear.stdout)["data"]["cleared"] == 1


class TestCliExecutionAndSignals:
    def test_run_json_pure_stdout_and_failed_exit_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)
        captured_kwargs: dict[str, Any] = {}

        class FakeSvc(FScoutService):
            async def run_foreground(self, **kwargs: Any) -> dict[str, Any]:
                captured_kwargs.update(kwargs)
                return {
                    "run_id": "fake-run-1",
                    "total": 2,
                    "successful": 2,
                    "failed": 0,
                    "skipped": 0,
                    "cancelled": False,
                    "changes": {"added": 2, "updated": 0, "removed": 0, "reappeared": 0},
                    "failures_log": None,
                }

        monkeypatch.setattr("fscout.cli.FScoutService", FakeSvc)
        runner = CliRunner()
        res = runner.invoke(
            cli,
            ["run", "-c", str(cfg_path), "--force", "--retry-failed", "--no-sync", "--json"],
        )
        assert res.exit_code == 0
        assert captured_kwargs["force"] is True
        assert captured_kwargs["retry_failed"] is True
        assert captured_kwargs["sync_excel"] is False
        assert captured_kwargs["on_progress"] is None
        parsed = json.loads(res.stdout)
        assert parsed["success"] is True
        assert parsed["data"]["run_id"] == "fake-run-1"
        assert res.stdout.strip().startswith("{")

        class FailingSvc(FScoutService):
            async def run_foreground(self, **kwargs: Any) -> dict[str, Any]:
                return {"run_id": "fake-run-2", "total": 1, "successful": 0, "failed": 1, "skipped": 0}

        monkeypatch.setattr("fscout.cli.FScoutService", FailingSvc)
        fail_res = runner.invoke(cli, ["run", "-c", str(cfg_path), "--json"])
        assert fail_res.exit_code == 1
        assert json.loads(fail_res.stdout)["data"]["failed"] == 1

    def test_clear_and_run_discover_url_only_and_ctrl_c_130(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)

        class FakeSvc(FScoutService):
            async def run_foreground(self, **kwargs: Any) -> dict[str, Any]:
                return {"run_id": "cr-1", "total": 1, "successful": 1, "failed": 0, "skipped": 0}

            async def discover_departments(self, university: str | None = None, **kwargs: Any) -> dict[str, Any]:
                return {"university": university or "MIT", "departments": ["CS"], "count": 1, "discovered_url": ""}

            async def discover_urls(self, **kwargs: Any) -> dict[str, Any]:
                return {"run_id": "u-1", "total": 1, "successful": 1, "failed": 0, "results": []}

        monkeypatch.setattr("fscout.cli.FScoutService", FakeSvc)
        runner = CliRunner()

        cr_res = runner.invoke(cli, ["clear-and-run", "-c", str(cfg_path), "--yes", "--json"])
        assert cr_res.exit_code == 0
        assert json.loads(cr_res.stdout)["data"]["run_id"] == "cr-1"

        disc_res = runner.invoke(cli, ["discover", "MIT", "-c", str(cfg_path), "--json"])
        assert disc_res.exit_code == 0
        assert json.loads(disc_res.stdout)["data"]["departments"] == ["CS"]

        url_res = runner.invoke(cli, ["url-only", "-c", str(cfg_path), "--json"])
        assert url_res.exit_code == 0
        assert json.loads(url_res.stdout)["data"]["successful"] == 1

        class InterruptSvc(FScoutService):
            async def run_foreground(self, **kwargs: Any) -> dict[str, Any]:
                raise KeyboardInterrupt()

        monkeypatch.setattr("fscout.cli.FScoutService", InterruptSvc)
        int_res = runner.invoke(cli, ["run", "-c", str(cfg_path)])
        assert int_res.exit_code == 130

    def test_human_mode_commands_and_progress_bar(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)
        _seed_store(tmp_path)
        runner = CliRunner()

        assert runner.invoke(cli, ["doctor", "-c", str(cfg_path)]).exit_code == 0
        assert runner.invoke(cli, ["targets", "list", "-c", str(cfg_path)]).exit_code == 0
        assert runner.invoke(cli, ["status", "-c", str(cfg_path)]).exit_code == 0
        assert runner.invoke(cli, ["results", "-c", str(cfg_path)]).exit_code == 0
        assert runner.invoke(cli, ["changes", "-c", str(cfg_path)]).exit_code == 0
        assert runner.invoke(cli, ["cache", "stats", "-c", str(cfg_path)]).exit_code == 0
        assert runner.invoke(cli, ["config", "validate", "-c", str(cfg_path)]).exit_code == 0
        assert runner.invoke(cli, ["config", "show", "-c", str(cfg_path)]).exit_code == 0
        exp = runner.invoke(cli, ["export", "-c", str(cfg_path), "-f", "json", "-o", str(tmp_path / "h.json")])
        assert exp.exit_code == 0

        from fscout.models import ProgressEvent

        class ProgressSvc(FScoutService):
            async def run_foreground(self, **kwargs: Any) -> dict[str, Any]:
                cb = kwargs.get("on_progress")
                assert cb is not None
                cb(ProgressEvent(run_id="h1", stage="scrape", done=1, total=2, message="Scraping MIT"))
                cb(ProgressEvent(run_id="h1", stage="done", done=2, total=2, message="Completed"))
                return {
                    "run_id": "h1",
                    "total": 2,
                    "successful": 2,
                    "failed": 0,
                    "skipped": 0,
                    "changes": {"added": 1, "updated": 0, "removed": 0, "reappeared": 0},
                }

        monkeypatch.setattr("fscout.cli.FScoutService", ProgressSvc)
        run_human = runner.invoke(cli, ["run", "-c", str(cfg_path)])
        assert run_human.exit_code == 0
        assert "Run h1" in run_human.stdout
        assert "Changes:" in run_human.stdout


class TestSetupAndInstallBrowserCli:
    def test_install_browser_json_and_human(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = tmp_path / "config.yaml"

        class FakeBrowserSvc(FScoutService):
            async def install_browser(self, *, with_deps: bool = False) -> dict[str, Any]:
                return {"installed": True, "detail": f"Chromium ready (with_deps={with_deps})", "command": []}

        monkeypatch.setattr("fscout.cli.FScoutService", FakeBrowserSvc)
        runner = CliRunner()

        res_json = runner.invoke(cli, ["install-browser", "-c", str(cfg_path), "--with-deps", "--json"])
        assert res_json.exit_code == 0
        payload = json.loads(res_json.stdout)
        assert payload["success"] is True
        assert payload["data"]["installed"] is True
        assert "with_deps=True" in payload["data"]["detail"]

        res_human = runner.invoke(cli, ["install-browser", "-c", str(cfg_path)])
        assert res_human.exit_code == 0
        assert "Chromium ready" in res_human.stdout

    def test_setup_non_interactive_json_and_interactive_wizard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("LLM_MODEL", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

        runner = CliRunner()
        cfg1 = tmp_path / "ws1" / "config.yaml"
        res_json = runner.invoke(
            cli,
            [
                "setup",
                "-c",
                str(cfg1),
                "--provider",
                "deepseek",
                "--api-key",
                "sk-deepseek-wizard-secret",
                "--skip-browser",
                "--json",
            ],
        )
        assert res_json.exit_code == 0
        payload = json.loads(res_json.stdout)
        assert payload["success"] is True
        assert payload["data"]["healthy"] is True
        assert payload["data"]["workspace"]["provider"] == "deepseek"
        assert "sk-deepseek-wizard-secret" not in res_json.stdout
        assert (tmp_path / "ws1" / ".env").is_file()

        # Interactive setup wizard with piped responses (provider, model, api key)
        cfg2 = tmp_path / "ws2" / "config.yaml"
        res_interactive = runner.invoke(
            cli,
            ["setup", "-c", str(cfg2), "--skip-browser"],
            input="openai\ngpt-4o-mini\nsk-interactive-secret-9999\n",
        )
        assert res_interactive.exit_code == 0
        assert "sk-interactive-secret-9999" not in res_interactive.stdout
        assert "Next step:" in res_interactive.stdout
        assert "OPENAI_API_KEY=sk-interactive-secret-9999" in (tmp_path / "ws2" / ".env").read_text(encoding="utf-8")

