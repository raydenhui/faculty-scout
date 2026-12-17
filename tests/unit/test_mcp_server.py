"""Offline unit tests for fscout.mcp_server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from starlette.applications import Starlette
from starlette.testclient import TestClient

from fscout.mcp_server import build_http_app, create_mcp_server, mcp
from fscout.models import FacultyRecord, RunRecord
from fscout.store import StateStore

_EXPECTED_TOOLS = {
    "add_target",
    "remove_target",
    "list_targets",
    "discover_departments",
    "run_scrape",
    "clear_and_run",
    "get_job",
    "stop_job",
    "get_status",
    "get_results",
    "get_changes",
    "export_results",
}


def _write_workspace(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_data = {
        "version": 2,
        "llm": {"provider": "openai", "model": "gpt-4o-mini", "api_key": "sk-mcp-test-123456"},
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
        store.create_run(RunRecord(id="mcp-run-1", run_type="run", status="completed"))
        store.commit_target_extraction(
            "mcp-run-1",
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
            [],
            listing_url="https://cs.mit.edu/faculty",
        )


def _decode_tool_result(raw: Any) -> dict[str, Any]:
    blocks = raw[0] if isinstance(raw, tuple) else raw
    text = blocks[0].text
    return dict(json.loads(text))


async def _probe_sse_endpoint(
    asgi_app: Starlette,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, dict[bytes, bytes], bytes]:
    sent_headers: dict[bytes, bytes] = {}
    status_code = 0
    first_chunk = b""
    got_event = asyncio.Event()
    disconnect = asyncio.Event()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/sse",
        "raw_path": b"/sse",
        "query_string": b"",
        "headers": headers or [(b"host", b"127.0.0.1:8000")],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }

    async def receive() -> dict[str, Any]:
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, sent_headers, first_chunk
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            sent_headers = dict(message.get("headers", []))
        elif message["type"] == "http.response.body":
            chunk = bytes(message.get("body", b""))
            if chunk and not first_chunk:
                first_chunk = chunk
            if not message.get("more_body", False) or b"endpoint" in chunk:
                got_event.set()

    task = asyncio.create_task(asgi_app(scope, receive, send))
    try:
        await asyncio.wait_for(got_event.wait(), timeout=2.0)
    finally:
        disconnect.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        for bg in list(asyncio.all_tasks()):
            coro = bg.get_coro()
            if getattr(coro, "__qualname__", "") == "_shutdown_watcher" and not bg.done():
                bg.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bg
    return status_code, sent_headers, first_chunk


class TestMcpCliAndStdio:
    def test_mcp_help_exits_zero_immediately(self, tmp_path: Path) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "fscout.mcp_server", "--help"],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0
        assert "--transport" in proc.stdout
        assert "stdio" in proc.stdout
        assert "streamable-http" in proc.stdout

    def test_mcp_stdio_pure_jsonrpc_stdout(self, tmp_path: Path) -> None:
        cfg_path = _write_workspace(tmp_path)
        proc = subprocess.Popen(
            [sys.executable, "-m", "fscout.mcp_server", "--transport", "stdio", "--config", str(cfg_path)],
            cwd=str(tmp_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            init_req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "1.0"},
                    },
                }
            )
            proc.stdin.write(init_req + "\n")
            proc.stdin.flush()
            line1 = proc.stdout.readline()
            msg1 = json.loads(line1)
            assert msg1["id"] == 1 and "result" in msg1

            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
            proc.stdin.flush()
            line2 = proc.stdout.readline()
            msg2 = json.loads(line2)
            assert msg2["id"] == 2
            tool_names = {t["name"] for t in msg2["result"]["tools"]}
            assert tool_names >= _EXPECTED_TOOLS

            proc.stdin.close()
            proc.wait(timeout=15)
            assert proc.returncode == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)


class TestMcpTools:
    async def test_all_registered_tools_and_pinning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)
        _seed_store(tmp_path)
        monkeypatch.setenv("FSCOUT_CONFIG", str(cfg_path))

        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        assert names == _EXPECTED_TOOLS
        for t in tools:
            props = t.inputSchema.get("properties", {})
            assert "config_path" not in props
            assert "output_path" not in props

        add_res = _decode_tool_result(
            await mcp.call_tool(
                "add_target",
                {"university": "Stanford", "department": "CS", "link": "https://cs.stanford.edu/people"},
            )
        )
        assert add_res["success"] is True
        assert add_res["data"]["university"] == "Stanford"

        list_res = _decode_tool_result(await mcp.call_tool("list_targets", {"university": "Stanford"}))
        assert list_res["success"] is True
        assert list_res["data"]["total"] == 1

        rem_res = _decode_tool_result(
            await mcp.call_tool("remove_target", {"university": "Stanford", "department": "CS"})
        )
        assert rem_res["success"] is True
        assert rem_res["data"]["removed"] is True

        async def _fake_discover(self: Any, university: str | None = None, **kwargs: Any) -> dict[str, Any]:
            return {"university": university or "MIT", "departments": ["CS"], "count": 1, "discovered_url": ""}

        monkeypatch.setattr("fscout.service.FScoutService.discover_departments", _fake_discover)
        disc_res = _decode_tool_result(
            await mcp.call_tool("discover_departments", {"university": "MIT"})
        )
        assert disc_res["success"] is True
        assert disc_res["data"]["departments"] == ["CS"]

        status_res = _decode_tool_result(await mcp.call_tool("get_status", {}))
        assert status_res["success"] is True
        assert status_res["data"]["stats"]["completed"] == 1

        results_res = _decode_tool_result(await mcp.call_tool("get_results", {"university": "MIT"}))
        assert results_res["success"] is True
        assert results_res["data"]["total"] == 1
        assert results_res["data"]["records"][0]["Email"] == "alice@mit.edu"

        changes_res = _decode_tool_result(await mcp.call_tool("get_changes", {"university": "MIT"}))
        assert changes_res["success"] is True
        assert changes_res["data"]["counts"]["added"] == 1

        for fmt, fname in (("excel", "out.xlsx"), ("json", "out.json"), ("csv", "out.csv")):
            exp_res = _decode_tool_result(
                await mcp.call_tool("export_results", {"fmt": fmt, "filename": fname})
            )
            assert exp_res["success"] is True
            assert Path(exp_res["data"]["path"]).is_file()
            assert Path(exp_res["data"]["path"]).parent == (tmp_path / "data" / "exports").resolve()

        bad_exp = _decode_tool_result(
            await mcp.call_tool("export_results", {"fmt": "json", "filename": "../escape.json"})
        )
        assert bad_exp["success"] is False
        assert bad_exp["error"]["code"] == "VALIDATION_ERROR"

        # Background run + get_job + stop_job, plus wait=True for run_scrape and clear_and_run
        async def _slow_pipeline(
            cfg: Any,
            schema: Any,
            store: Any,
            *,
            run_id: str | None = None,
            cancel_check: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            for _ in range(40):
                if cancel_check and cancel_check():
                    break
                await asyncio.sleep(0.02)
            return {"run_id": run_id, "total": 0, "successful": 0, "failed": 0, "skipped": 0}

        monkeypatch.setattr("fscout.service.run_pipeline", _slow_pipeline)

        server = create_mcp_server(cfg_path)
        started = _decode_tool_result(await server.call_tool("run_scrape", {"wait": False}))
        assert started["success"] is True
        job_id = started["data"]["job_id"]

        job_state = _decode_tool_result(await server.call_tool("get_job", {"job_id": job_id}))
        assert job_state["success"] is True
        assert job_state["data"]["id"] == job_id

        stopped = _decode_tool_result(await server.call_tool("stop_job", {"job_id": job_id}))
        assert stopped["success"] is True
        assert stopped["data"]["status"] == "stopped"

        async def _fast_pipeline(
            cfg: Any,
            schema: Any,
            store: Any,
            *,
            run_id: str | None = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            assert run_id is not None
            store.update_run(run_id, status="completed", finished_at="2026-12-17T00:00:00Z")
            return {"run_id": run_id, "total": 1, "successful": 1, "failed": 0, "skipped": 0}

        monkeypatch.setattr("fscout.service.run_pipeline", _fast_pipeline)
        waited_run = _decode_tool_result(await server.call_tool("run_scrape", {"wait": True}))
        assert waited_run["success"] is True
        assert waited_run["data"]["successful"] == 1

        waited_clear = _decode_tool_result(await server.call_tool("clear_and_run", {"wait": True}))
        assert waited_clear["success"] is True
        assert waited_clear["data"]["successful"] == 1

        monkeypatch.setattr("fscout.service.run_pipeline", _slow_pipeline)
        bg_clear = _decode_tool_result(await server.call_tool("clear_and_run", {"wait": False}))
        assert bg_clear["success"] is True
        assert bg_clear["data"]["run_type"] == "clear-and-run"
        stop_bg = _decode_tool_result(await server.call_tool("stop_job", {"job_id": bg_clear["data"]["job_id"]}))
        assert stop_bg["success"] is True
        assert stop_bg["data"]["status"] == "stopped"


class TestMcpHttpApp:
    async def test_http_mode_serves_health_mcp_sse_and_bearer_auth(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cfg_path = _write_workspace(tmp_path)
        server = create_mcp_server(cfg_path, host="127.0.0.1", port=8000)

        http_app = build_http_app(server, transport_mode="http", api_token="mcp-secret")
        assert isinstance(http_app, Starlette)

        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        }
        mcp_headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer mcp-secret",
        }

        with TestClient(http_app, base_url="http://127.0.0.1:8000") as client:
            # /health stays public
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

            # /mcp requires Bearer token
            unauth_mcp = client.post(
                "/mcp",
                json=init_payload,
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert unauth_mcp.status_code == 401

            bad_mcp = client.post(
                "/mcp",
                json=init_payload,
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": "Bearer wrong",
                },
            )
            assert bad_mcp.status_code == 401

            # /sse and /messages/ also require Bearer token
            unauth_sse = client.get("/sse")
            assert unauth_sse.status_code == 401
            unauth_msg = client.post("/messages/", json={})
            assert unauth_msg.status_code == 401

            # Valid Bearer token works on /mcp
            ok_mcp = client.post("/mcp", json=init_payload, headers=mcp_headers)
            assert ok_mcp.status_code == 200
            assert "protocolVersion" in ok_mcp.text

            # DNS rebinding check rejects untrusted Host on localhost server
            evil_host = client.post(
                "/mcp",
                json=init_payload,
                headers={**mcp_headers, "Host": "evil.example.com"},
            )
            assert evil_host.status_code == 421

            # Authorized /messages/ hits SSE transport (400 session_id required)
            ok_msg = client.post(
                "/messages/",
                json={},
                headers={"Authorization": "Bearer mcp-secret"},
            )
            assert ok_msg.status_code == 400

        # Authorized /sse emits SSE endpoint event
        status_code, resp_headers, first_chunk = await _probe_sse_endpoint(
            http_app,
            headers=[
                (b"host", b"127.0.0.1:8000"),
                (b"authorization", b"Bearer mcp-secret"),
            ],
        )
        assert status_code == 200
        assert b"text/event-stream" in resp_headers.get(b"content-type", b"")
        assert b"event: endpoint" in first_chunk
        assert b"/messages/?session_id=" in first_chunk

    async def test_sse_streamable_modes_and_docker_host_binding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FSCOUT_API_TOKEN", raising=False)
        cfg_path = _write_workspace(tmp_path)

        # SSE-only mode
        sse_server = create_mcp_server(cfg_path, host="0.0.0.0", port=8000)
        sse_only_app = build_http_app(sse_server, transport_mode="sse")
        with TestClient(sse_only_app, base_url="http://faculty-scout:8000") as client:
            assert client.get("/health").status_code == 200
            assert client.post("/mcp", json={}).status_code == 404

        status_code, _, chunk = await _probe_sse_endpoint(
            sse_only_app,
            headers=[(b"host", b"faculty-scout:8000")],
        )
        assert status_code == 200
        assert b"event: endpoint" in chunk

        # Streamable-HTTP-only mode with Docker 0.0.0.0 binding accepts container hostname
        http_server = create_mcp_server(cfg_path, host="0.0.0.0", port=8000)
        streamable_only = build_http_app(http_server, transport_mode="streamable-http")
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "docker", "version": "1.0"},
            },
        }
        with TestClient(streamable_only, base_url="http://faculty-scout:8000") as client:
            assert client.get("/health").status_code == 200
            r = client.post(
                "/mcp",
                json=init_payload,
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert r.status_code == 200
            assert "protocolVersion" in r.text
            assert client.get("/sse").status_code == 404
