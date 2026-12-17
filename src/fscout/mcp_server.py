"""MCP server exposing Faculty Scout over stdio, SSE, and Streamable HTTP."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import load_config
from .logging_config import configure as configure_logging
from .logging_config import get_logger
from .service import ConflictError, FScoutService, NotFoundError, ValidationError

try:
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "The 'mcp' package (>=1.25,<2.0) is required to run the MCP server.\n"
        'Install it with: pip install "faculty-scout[mcp]"'
    ) from exc

_log = get_logger("mcp_server")


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _ok(data: Any) -> str:
    return _dump({"success": True, "data": data})


def _err(code: str, message: str) -> str:
    return _dump({"success": False, "error": {"code": code, "message": message}})


def _map_exception(exc: Exception, *, default_code: str = "INTERNAL_ERROR") -> str:
    if isinstance(exc, ConflictError):
        return _err("CONFLICT", str(exc))
    if isinstance(exc, (NotFoundError, FileNotFoundError)):
        return _err("NOT_FOUND", str(exc))
    if isinstance(exc, (ValidationError, ValueError)):
        return _err("VALIDATION_ERROR", str(exc))
    _log.error("MCP tool operation failed (%s): %s", default_code, exc)
    return _err(default_code, str(exc))


def _validate_export_filename(raw_name: str) -> str:
    cleaned = raw_name.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or "\x00" in cleaned
        or Path(cleaned).name != cleaned
    ):
        raise ValidationError(f"Invalid export filename (must be a plain basename): {raw_name!r}")
    return cleaned


def _build_transport_security(host: str) -> TransportSecuritySettings:
    extra_hosts = [
        item.strip()
        for item in os.environ.get("FSCOUT_ALLOWED_HOSTS", "").split(",")
        if item.strip()
    ]
    if host in ("127.0.0.1", "localhost", "::1"):
        allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
        allowed_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
        for extra in extra_hosts:
            if extra not in allowed_hosts:
                allowed_hosts.append(extra)
                allowed_origins.append(f"http://{extra}")
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )

    if extra_hosts:
        allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*", "faculty-scout:*"]
        for extra in extra_hosts:
            if extra not in allowed_hosts:
                allowed_hosts.append(extra)
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"http://{h}" for h in allowed_hosts],
        )

    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


class _BearerAuthMiddleware:
    """Pure ASGI Bearer auth middleware keeping GET /health public and streaming intact."""

    def __init__(self, app: ASGIApp, api_token: str = "") -> None:
        self.app = app
        self._configured_token = api_token.strip()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = str(scope.get("path", ""))
            method = str(scope.get("method", "GET")).upper()
            if not (method == "GET" and path == "/health"):
                expected = self._configured_token or os.environ.get("FSCOUT_API_TOKEN", "").strip()
                if expected:
                    headers = Headers(scope=scope)
                    auth_header = headers.get("authorization", "")
                    scheme, _, token = auth_header.partition(" ")
                    if (
                        scheme.lower() != "bearer"
                        or not token.strip()
                        or not hmac.compare_digest(token.strip(), expected)
                    ):
                        resp = JSONResponse(
                            {
                                "success": False,
                                "error": {
                                    "code": "UNAUTHORIZED",
                                    "message": "Missing or invalid Bearer token",
                                },
                            },
                            status_code=401,
                            headers={"WWW-Authenticate": "Bearer"},
                        )
                        await resp(scope, receive, send)
                        return
        await self.app(scope, receive, send)


def create_mcp_server(
    config_path: Path | str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "WARNING",
    transport_security: TransportSecuritySettings | None = None,
) -> FastMCP:
    """Create a FastMCP instance bound to a server-side workspace config."""
    pinned_service = FScoutService(Path(config_path).resolve()) if config_path is not None else None
    service_cache: dict[Path, FScoutService] = {}

    def _get_service() -> FScoutService:
        if pinned_service is not None:
            return pinned_service
        env_cfg = os.environ.get("FSCOUT_CONFIG", "").strip()
        resolved = Path(env_cfg or "config.yaml").resolve()
        cached = service_cache.get(resolved)
        if cached is None:
            cached = FScoutService(resolved)
            service_cache[resolved] = cached
        return cached

    effective_security = transport_security or _build_transport_security(host)
    server = FastMCP(
        "fscout",
        host=host,
        port=port,
        sse_path="/sse",
        message_path="/messages/",
        streamable_http_path="/mcp",
        log_level=log_level,
        transport_security=effective_security,
    )
    server._fscout_service = pinned_service  # type: ignore[attr-defined]
    server._fscout_service_cache = service_cache  # type: ignore[attr-defined]

    @server.tool()
    async def add_target(university: str, department: str = "", link: str = "") -> str:
        """Add or update a university or department scrape target.

        Args:
            university: Official university name.
            department: Department name, or empty string for university-wide discovery.
            link: Optional direct faculty directory URL.
        """
        try:
            data = await _get_service().add_target(university, department, link=link)
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc)

    @server.tool()
    async def remove_target(university: str, department: str = "") -> str:
        """Remove a scrape target from SQLite by university and optional department."""
        try:
            data = await _get_service().remove_target(university, department)
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc)

    @server.tool()
    async def list_targets(status: str | None = None, university: str | None = None) -> str:
        """List configured scrape targets, optionally filtered by status or university."""
        try:
            data = await _get_service().list_targets(status=status, university=university)
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc)

    @server.tool()
    async def discover_departments(university: str | None = None, link: str = "") -> str:
        """Discover academic departments for one university or all pending university-only targets."""
        try:
            data = await _get_service().discover_departments(university, link=link)
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc, default_code="DISCOVERY_ERROR")

    @server.tool()
    async def run_scrape(
        force: bool = False,
        retry_failed: bool = False,
        wait: bool = False,
    ) -> str:
        """Run the scrape pipeline over runnable targets.

        By default (`wait=False`), starts a background job and returns `{job_id, status}`
        for polling with `get_job` or cancelling with `stop_job`. Set `wait=True` to
        block until completion and return the full run summary.
        """
        try:
            svc = _get_service()
            if wait:
                data = await svc.run_foreground(
                    force=force,
                    clear_status=False,
                    retry_failed=retry_failed,
                )
            else:
                data = await svc.start_background_run(
                    force=force,
                    clear_status=False,
                    retry_failed=retry_failed,
                )
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc, default_code="PIPELINE_ERROR")

    @server.tool()
    async def clear_and_run(force: bool = False, wait: bool = False) -> str:
        """Reset all target statuses to pending and run the full scrape pipeline.

        By default (`wait=False`), starts a background job and returns `{job_id, status}`.
        Set `wait=True` to wait for completion and return the summary.
        """
        try:
            svc = _get_service()
            if wait:
                data = await svc.run_foreground(force=force, clear_status=True)
            else:
                data = await svc.start_background_run(force=force, clear_status=True)
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc, default_code="PIPELINE_ERROR")

    @server.tool()
    async def get_job(job_id: str) -> str:
        """Get persisted status, progress counters, and summary for a run job ID."""
        try:
            data = await _get_service().get_job(job_id)
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc)

    @server.tool()
    async def stop_job(job_id: str) -> str:
        """Request graceful stop for an active background scrape job."""
        try:
            data = await _get_service().stop_job(job_id)
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc)

    @server.tool()
    async def get_status() -> str:
        """Return target status counts, failed target details, active run, and recent runs."""
        try:
            data = await _get_service().get_status()
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc)

    @server.tool()
    async def get_results(
        university: str | None = None,
        department: str | None = None,
        include_removed: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> str:
        """Query extracted faculty records formatted against schema columns."""
        try:
            data = await _get_service().get_results(
                university=university,
                department=department,
                include_removed=include_removed,
                limit=limit,
                offset=offset,
            )
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc)

    @server.tool()
    async def get_changes(
        run_id: str | None = None,
        university: str | None = None,
        limit: int = 200,
    ) -> str:
        """Query faculty change audit events (`added`, `updated`, `removed`, `reappeared`)."""
        try:
            data = await _get_service().get_changes(
                run_id=run_id,
                university=university,
                limit=limit,
            )
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc)

    @server.tool()
    async def export_results(
        fmt: str = "excel",
        filename: str | None = None,
        include_changes: bool = False,
    ) -> str:
        """Export active faculty records to `excel`, `json`, or `csv` inside the workspace data dir.

        Args:
            fmt: Export format (`excel`, `json`, or `csv`).
            filename: Optional plain basename (no slashes or `..`), written under `data/exports/`.
            include_changes: Include Changes worksheet when exporting `excel`.
        """
        try:
            svc = _get_service()
            fmt_norm = (fmt or "").strip().lower()
            if fmt_norm not in {"excel", "json", "csv"}:
                raise ValidationError(
                    f"Unsupported export format {fmt!r}. Expected one of: csv, excel, json"
                )
            out_path: Path | None = None
            if filename is not None and filename != "":
                safe_name = _validate_export_filename(filename)
                cfg = await asyncio.to_thread(load_config, svc.config_path, strict=True)
                exports_dir = (cfg.data_dir / "exports").resolve()
                out_path = (exports_dir / safe_name).resolve()
                if out_path.parent != exports_dir:
                    raise ValidationError(f"Invalid export filename: {filename!r}")
            data = await svc.export_results(
                fmt=fmt_norm,
                output_path=out_path,
                include_changes=include_changes,
            )
            return _ok(data)
        except Exception as exc:
            return _map_exception(exc, default_code="EXPORT_ERROR")

    return server


mcp = create_mcp_server()


def build_http_app(
    mcp_instance: FastMCP,
    transport_mode: str = "http",
    api_token: str = "",
) -> Starlette:
    """Build a Starlette ASGI app exposing `/health` and MCP SSE / Streamable HTTP routes."""
    mode = transport_mode.strip().lower()
    if mode not in {"http", "sse", "streamable-http"}:
        raise ValueError(f"Unsupported HTTP transport mode: {transport_mode!r}")

    async def _health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    routes: list[BaseRoute] = [Route("/health", endpoint=_health, methods=["GET"])]

    uses_streamable = mode in {"http", "streamable-http"}
    if uses_streamable:
        existing_sm = getattr(mcp_instance, "_session_manager", None)
        if existing_sm is not None and getattr(existing_sm, "_has_started", False):
            mcp_instance._session_manager = None
        streamable_app = mcp_instance.streamable_http_app()
        routes.extend(streamable_app.routes)

    if mode in {"http", "sse"}:
        sse_app = mcp_instance.sse_app()
        routes.extend(sse_app.routes)

    @asynccontextmanager
    async def _lifespan(_app: Starlette) -> AsyncIterator[None]:
        pinned_svc = getattr(mcp_instance, "_fscout_service", None)
        cached_svcs: dict[Path, FScoutService] = getattr(mcp_instance, "_fscout_service_cache", {})
        if isinstance(pinned_svc, FScoutService):
            await pinned_svc.startup()
        try:
            if uses_streamable:
                async with mcp_instance.session_manager.run():
                    yield
            else:
                yield
        finally:
            if isinstance(pinned_svc, FScoutService):
                await pinned_svc.shutdown()
            for cached in list(cached_svcs.values()):
                await cached.shutdown()

    return Starlette(
        routes=routes,
        middleware=[Middleware(_BearerAuthMiddleware, api_token=api_token)],
        lifespan=_lifespan,
    )


def main() -> None:
    """Entry point for ``fscout-mcp``."""
    parser = argparse.ArgumentParser(description="Run the Faculty Scout MCP server.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http", "http"],
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8000, help="HTTP bind port (default: 8000).")
    parser.add_argument(
        "--config",
        default=os.environ.get("FSCOUT_CONFIG", "config.yaml"),
        help="Path to config.yaml (default: FSCOUT_CONFIG or config.yaml).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable info-level stderr logs.")
    parser.add_argument("--debug", action="store_true", help="Enable debug/LLM file logging.")
    args = parser.parse_args()

    try:
        logs_dir = load_config(args.config, strict=False).logs_dir_path
    except Exception:
        logs_dir = Path(args.config).resolve().parent / "data" / "logs"

    is_stdio = args.transport == "stdio"
    configure_logging(
        verbose=args.verbose,
        debug=args.debug,
        logs_dir=logs_dir if args.debug else None,
        json_mode=is_stdio,
    )

    mcp_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = (
        "DEBUG" if args.debug else ("INFO" if args.verbose else ("ERROR" if is_stdio else "WARNING"))
    )
    server = create_mcp_server(
        args.config,
        host=args.host,
        port=args.port,
        log_level=mcp_level,
    )

    if is_stdio:
        async def _run_stdio() -> None:
            svc = getattr(server, "_fscout_service", None)
            if isinstance(svc, FScoutService):
                await svc.startup()
            try:
                await server.run_stdio_async()
            finally:
                if isinstance(svc, FScoutService):
                    await svc.shutdown()

        asyncio.run(_run_stdio())
        return

    import uvicorn

    http_app = build_http_app(
        server,
        transport_mode=args.transport,
        api_token=os.environ.get("FSCOUT_API_TOKEN", ""),
    )
    uvicorn.run(http_app, host=args.host, port=args.port, log_level=mcp_level.lower())


if __name__ == "__main__":
    main()
