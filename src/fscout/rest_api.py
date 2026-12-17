"""RESTful HTTP API server for Faculty Scout backed by workspace-pinned FScoutService."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Body, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .config import load_config
from .logging_config import configure as configure_logging
from .logging_config import get_logger
from .service import ConflictError, FScoutService, NotFoundError, ValidationError

_log = get_logger("rest_api")

_MEDIA_TYPES = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".json": "application/json",
    ".csv": "text/csv; charset=utf-8",
}


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: bool = False
    retry_failed: bool = False
    sync_excel: bool = True


class DiscoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    university: str | None = None
    link: str | None = None
    retry_failed: bool = False
    sync_excel: bool = True


class AddTargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    university: str
    department: str | None = None
    link: str | None = None
    sync_excel: bool = True


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fmt: str = "excel"
    filename: str | None = None
    include_changes: bool = False
    university: str | None = None
    department: str | None = None


def _ok(data: Any, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse({"success": True, "data": data}, status_code=status_code)


def _error(code: str, message: str, *, status_code: int) -> JSONResponse:
    return JSONResponse(
        {"success": False, "error": {"code": code, "message": message}},
        status_code=status_code,
    )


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


def _media_type_for(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return _MEDIA_TYPES.get(suffix, "application/octet-stream")


def _resolve_server_config(pinned_path: Path | str | None) -> Path:
    if pinned_path is not None:
        return Path(pinned_path).resolve()
    env_cfg = os.environ.get("FSCOUT_CONFIG", "").strip()
    return Path(env_cfg or "config.yaml").resolve()


def _get_service(request: Request) -> FScoutService:
    svc = getattr(request.app.state, "service", None)
    if isinstance(svc, FScoutService):
        return svc
    pinned = getattr(request.app.state, "pinned_config_path", None)
    svc = FScoutService(_resolve_server_config(pinned))
    request.app.state.service = svc
    return svc


def create_app(
    config_path: Path | str | None = None,
    *,
    api_token: str | None = None,
) -> FastAPI:
    """Build a FastAPI application pinned to a single server configuration."""
    pinned = Path(config_path).resolve() if config_path is not None else None
    configured_token = api_token.strip() if api_token is not None else ""

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        service = FScoutService(_resolve_server_config(pinned))
        fastapi_app.state.service = service
        await service.startup()
        try:
            yield
        finally:
            await service.shutdown()
            if pinned is None:
                fastapi_app.state.service = None

    fastapi_app = FastAPI(
        title="Faculty Scout API",
        description="Extract university faculty directories into SQLite and Excel/JSON/CSV.",
        version=__version__,
        lifespan=lifespan,
    )
    fastapi_app.state.pinned_config_path = pinned
    fastapi_app.state.service = FScoutService(pinned) if pinned is not None else None

    @fastapi_app.middleware("http")
    async def _bearer_auth_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if not (request.method == "GET" and request.url.path == "/health"):
            expected = configured_token or os.environ.get("FSCOUT_API_TOKEN", "").strip()
            if expected:
                auth_header = request.headers.get("authorization", "")
                scheme, _, token = auth_header.partition(" ")
                if (
                    scheme.lower() != "bearer"
                    or not token.strip()
                    or not hmac.compare_digest(token.strip(), expected)
                ):
                    return JSONResponse(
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
        return await call_next(request)

    @fastapi_app.exception_handler(ConflictError)
    async def _handle_conflict(_request: Request, exc: ConflictError) -> JSONResponse:
        return _error("CONFLICT", str(exc), status_code=409)

    @fastapi_app.exception_handler(NotFoundError)
    async def _handle_not_found(_request: Request, exc: NotFoundError) -> JSONResponse:
        return _error("NOT_FOUND", str(exc), status_code=404)

    @fastapi_app.exception_handler(FileNotFoundError)
    async def _handle_file_not_found(_request: Request, exc: FileNotFoundError) -> JSONResponse:
        return _error("NOT_FOUND", str(exc), status_code=404)

    @fastapi_app.exception_handler(ValidationError)
    async def _handle_validation(_request: Request, exc: ValidationError) -> JSONResponse:
        return _error("VALIDATION_ERROR", str(exc), status_code=422)

    @fastapi_app.exception_handler(ValueError)
    async def _handle_value_error(_request: Request, exc: ValueError) -> JSONResponse:
        return _error("VALIDATION_ERROR", str(exc), status_code=422)

    @fastapi_app.exception_handler(RequestValidationError)
    async def _handle_request_validation(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error("VALIDATION_ERROR", str(exc), status_code=422)

    @fastapi_app.exception_handler(StarletteHTTPException)
    async def _handle_http_exc(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR"
        return _error(code, str(exc.detail), status_code=exc.status_code)

    @fastapi_app.exception_handler(Exception)
    async def _handle_unexpected(_request: Request, exc: Exception) -> JSONResponse:
        _log.error("Unhandled REST API error: %s", exc)
        return _error("INTERNAL_ERROR", str(exc), status_code=500)

    @fastapi_app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @fastapi_app.get("/api/targets")
    async def list_targets(
        request: Request,
        status: str | None = Query(default=None),
        university: str | None = Query(default=None),
    ) -> JSONResponse:
        data = await _get_service(request).list_targets(status=status, university=university)
        return _ok(data)

    @fastapi_app.post("/api/targets")
    async def add_target(request: Request, body: AddTargetRequest) -> JSONResponse:
        data = await _get_service(request).add_target(
            body.university,
            body.department or "",
            link=body.link or "",
            sync_excel=body.sync_excel,
        )
        return _ok(data)

    @fastapi_app.delete("/api/targets")
    async def remove_target(
        request: Request,
        university: str = Query(...),
        department: str = Query(default=""),
    ) -> JSONResponse:
        data = await _get_service(request).remove_target(university, department)
        return _ok(data)

    @fastapi_app.get("/api/status")
    async def status(request: Request) -> JSONResponse:
        data = await _get_service(request).get_status()
        return _ok(data)

    @fastapi_app.get("/api/results")
    async def results(
        request: Request,
        university: str | None = Query(default=None),
        department: str | None = Query(default=None),
        include_removed: bool = Query(default=False),
        limit: int | None = Query(default=None, ge=0),
        offset: int = Query(default=0, ge=0),
    ) -> JSONResponse:
        data = await _get_service(request).get_results(
            university=university,
            department=department,
            include_removed=include_removed,
            limit=limit,
            offset=offset,
        )
        return _ok(data)

    @fastapi_app.get("/api/changes")
    async def changes(
        request: Request,
        run_id: str | None = Query(default=None),
        university: str | None = Query(default=None),
        limit: int = Query(default=500, ge=1),
    ) -> JSONResponse:
        data = await _get_service(request).get_changes(
            run_id=run_id,
            university=university,
            limit=limit,
        )
        return _ok(data)

    @fastapi_app.post("/api/discover")
    async def discover(
        request: Request,
        body: Annotated[DiscoverRequest | None, Body()] = None,
    ) -> JSONResponse:
        payload = body or DiscoverRequest()
        data = await _get_service(request).discover_departments(
            payload.university,
            link=payload.link or "",
            retry_failed=payload.retry_failed,
            sync_excel=payload.sync_excel,
        )
        return _ok(data)

    @fastapi_app.post("/api/run", status_code=202)
    async def run(
        request: Request,
        body: Annotated[RunRequest | None, Body()] = None,
    ) -> JSONResponse:
        payload = body or RunRequest()
        data = await _get_service(request).start_background_run(
            force=payload.force,
            clear_status=False,
            retry_failed=payload.retry_failed,
            sync_excel=payload.sync_excel,
        )
        return _ok(data, status_code=202)

    @fastapi_app.post("/api/clear-and-run", status_code=202)
    async def clear_and_run(
        request: Request,
        body: Annotated[RunRequest | None, Body()] = None,
    ) -> JSONResponse:
        payload = body or RunRequest()
        data = await _get_service(request).start_background_run(
            force=payload.force,
            clear_status=True,
            retry_failed=payload.retry_failed,
            sync_excel=payload.sync_excel,
        )
        return _ok(data, status_code=202)

    @fastapi_app.get("/api/jobs")
    async def list_jobs(
        request: Request,
        limit: int = Query(default=50, ge=1),
    ) -> JSONResponse:
        data = await _get_service(request).list_jobs(limit=limit)
        return _ok(data)

    @fastapi_app.get("/api/jobs/{job_id}")
    async def get_job(request: Request, job_id: str) -> JSONResponse:
        data = await _get_service(request).get_job(job_id)
        return _ok(data)

    @fastapi_app.post("/api/jobs/{job_id}/stop")
    async def stop_job(request: Request, job_id: str) -> JSONResponse:
        data = await _get_service(request).stop_job(job_id)
        return _ok(data)

    @fastapi_app.post("/api/export")
    async def export_data(
        request: Request,
        body: Annotated[ExportRequest | None, Body()] = None,
    ) -> JSONResponse:
        payload = body or ExportRequest()
        svc = _get_service(request)
        fmt_norm = (payload.fmt or "").strip().lower()
        if fmt_norm not in {"excel", "json", "csv"}:
            raise ValidationError(f"Unsupported export format {payload.fmt!r}. Expected one of: csv, excel, json")

        cfg = await asyncio.to_thread(load_config, svc.config_path, strict=True)
        exports_dir = (cfg.data_dir / "exports").resolve()
        default_names = {
            "excel": cfg.output_excel_path.name,
            "json": "faculty_data.json",
            "csv": "faculty_data.csv",
        }
        safe_name = (
            _validate_export_filename(payload.filename)
            if payload.filename is not None and payload.filename != ""
            else default_names[fmt_norm]
        )
        target_path = (exports_dir / safe_name).resolve()
        if target_path.parent != exports_dir:
            raise ValidationError(f"Invalid export path for {safe_name!r}")

        result = await svc.export_results(
            fmt=fmt_norm,
            output_path=target_path,
            include_changes=payload.include_changes,
            university=payload.university,
            department=payload.department,
        )
        return _ok(
            {
                **result,
                "filename": safe_name,
                "download_url": f"/api/exports/{safe_name}",
            }
        )

    @fastapi_app.get("/api/exports/{filename:path}")
    async def download_export(request: Request, filename: str) -> FileResponse:
        safe_name = _validate_export_filename(filename)
        svc = _get_service(request)
        cfg = await asyncio.to_thread(load_config, svc.config_path, strict=True)
        exports_dir = (cfg.data_dir / "exports").resolve()
        target_path = (exports_dir / safe_name).resolve()
        if not target_path.is_relative_to(exports_dir) or target_path.parent != exports_dir:
            raise ValidationError(f"Invalid export filename: {filename!r}")
        if not target_path.is_file():
            raise NotFoundError(f"Export file not found: {safe_name}")
        return FileResponse(
            path=target_path,
            filename=safe_name,
            media_type=_media_type_for(safe_name),
        )

    @fastapi_app.get("/api/cache")
    async def cache_stats(request: Request) -> JSONResponse:
        data = await _get_service(request).cache_stats()
        return _ok(data)

    @fastapi_app.delete("/api/cache")
    async def clear_cache(request: Request) -> JSONResponse:
        data = await _get_service(request).clear_cache()
        return _ok(data)

    return fastapi_app


app = create_app()


def main() -> None:
    """Entry point for ``fscout-api``."""
    parser = argparse.ArgumentParser(description="Run the Faculty Scout REST API server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000).")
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

    configure_logging(
        verbose=args.verbose,
        debug=args.debug,
        logs_dir=logs_dir if args.debug else None,
    )

    import uvicorn

    server_app = create_app(args.config)
    uvicorn.run(server_app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
