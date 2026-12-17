"""Programmatic async envelope facade for Faculty Scout backed by FScoutService.

Every function returns a JSON-serializable envelope:
    {"success": True, "data": ...}
    {"success": False, "error": {"code": str, "message": str}}
"""

from __future__ import annotations

from typing import Any

from .logging_config import get_logger
from .service import ConflictError, FScoutService, NotFoundError, ValidationError

_log = get_logger("agent_api")


def ok(data: Any) -> dict[str, Any]:
    """Build a success envelope."""
    return {"success": True, "data": data}


def err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """Build a structured failure envelope."""
    return {"success": False, "error": {"code": code, "message": message, **extra}}


def _map_exception(exc: Exception, *, default_code: str = "INTERNAL_ERROR") -> dict[str, Any]:
    if isinstance(exc, ConflictError):
        return err("CONFLICT", str(exc))
    if isinstance(exc, (NotFoundError, FileNotFoundError)):
        return err("NOT_FOUND", str(exc))
    if isinstance(exc, (ValidationError, ValueError)):
        return err("VALIDATION_ERROR", str(exc))
    _log.error("agent_api operation failed (%s): %s", default_code, exc)
    return err(default_code, str(exc))


async def init_workspace(
    config_path: str = "config.yaml",
    force: bool = False,
) -> dict[str, Any]:
    """Initialize config, schema, template Excel, and SQLite workspace."""
    try:
        data = await FScoutService(config_path).init_workspace(force=force)
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def doctor(config_path: str = "config.yaml") -> dict[str, Any]:
    """Run workspace health checks."""
    try:
        data = await FScoutService(config_path).doctor()
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def validate_config(config_path: str = "config.yaml") -> dict[str, Any]:
    """Validate config.yaml and schema.json."""
    try:
        data = await FScoutService(config_path).validate_config()
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def show_config(config_path: str = "config.yaml") -> dict[str, Any]:
    """Return resolved config with secrets masked."""
    try:
        data = await FScoutService(config_path).show_config()
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def run(
    config_path: str = "config.yaml",
    force: bool = False,
    retry_failed: bool = False,
) -> dict[str, Any]:
    """Run the full scrape pipeline over runnable targets."""
    try:
        summary = await FScoutService(config_path).run_foreground(
            force=force,
            clear_status=False,
            retry_failed=retry_failed,
        )
        return ok(summary)
    except Exception as exc:
        return _map_exception(exc, default_code="PIPELINE_ERROR")


async def clear_and_run(
    config_path: str = "config.yaml",
    force: bool = False,
    retry_failed: bool = False,
) -> dict[str, Any]:
    """Reset all target statuses to pending and run the full pipeline."""
    try:
        summary = await FScoutService(config_path).run_foreground(
            force=force,
            clear_status=True,
            retry_failed=retry_failed,
        )
        return ok(summary)
    except Exception as exc:
        return _map_exception(exc, default_code="PIPELINE_ERROR")


async def discover_departments(
    university: str | None = None,
    link: str | None = None,
    config_path: str = "config.yaml",
) -> dict[str, Any]:
    """Discover academic departments for one university or all pending university-only targets."""
    try:
        data = await FScoutService(config_path).discover_departments(
            university,
            link=link or "",
        )
        return ok(data)
    except Exception as exc:
        return _map_exception(exc, default_code="DISCOVERY_ERROR")


async def discover_urls(
    config_path: str = "config.yaml",
    retry_failed: bool = False,
) -> dict[str, Any]:
    """Discover listing URLs for runnable department targets missing a link."""
    try:
        data = await FScoutService(config_path).discover_urls(retry_failed=retry_failed)
        return ok(data)
    except Exception as exc:
        return _map_exception(exc, default_code="DISCOVERY_ERROR")


async def add_target(
    university: str,
    department: str | None = None,
    link: str | None = None,
    config_path: str = "config.yaml",
) -> dict[str, Any]:
    """Add or update a scrape target in SQLite (and sync Excel if present)."""
    try:
        data = await FScoutService(config_path).add_target(
            university,
            department or "",
            link=link or "",
        )
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def remove_target(
    university: str,
    department: str | None = None,
    config_path: str = "config.yaml",
) -> dict[str, Any]:
    """Remove a scrape target from SQLite."""
    try:
        data = await FScoutService(config_path).remove_target(
            university,
            department or "",
        )
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def list_targets(
    config_path: str = "config.yaml",
    status: str | None = None,
    university: str | None = None,
) -> dict[str, Any]:
    """List configured targets and status counts."""
    try:
        data = await FScoutService(config_path).list_targets(
            status=status,
            university=university,
        )
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def import_targets(
    path: str | None = None,
    config_path: str = "config.yaml",
) -> dict[str, Any]:
    """Import target rows from an Excel workbook into SQLite."""
    try:
        data = await FScoutService(config_path).import_targets_excel(path)
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def export_targets(
    path: str | None = None,
    config_path: str = "config.yaml",
) -> dict[str, Any]:
    """Sync SQLite targets out to an Excel workbook."""
    try:
        data = await FScoutService(config_path).export_targets_excel(path)
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def reset_targets(config_path: str = "config.yaml") -> dict[str, Any]:
    """Reset all target statuses to pending."""
    try:
        data = await FScoutService(config_path).reset_targets()
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def get_status(config_path: str = "config.yaml") -> dict[str, Any]:
    """Return target status counts, failed target details, active run, and recent runs."""
    try:
        data = await FScoutService(config_path).get_status()
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def get_results(
    config_path: str = "config.yaml",
    university: str | None = None,
    department: str | None = None,
    include_removed: bool = False,
) -> dict[str, Any]:
    """Query extracted faculty records filtered by optional university/department."""
    try:
        data = await FScoutService(config_path).get_results(
            university=university,
            department=department,
            include_removed=include_removed,
        )
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def get_changes(
    config_path: str = "config.yaml",
    run_id: str | None = None,
    university: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Query change audit events."""
    try:
        data = await FScoutService(config_path).get_changes(
            run_id=run_id,
            university=university,
            limit=limit,
        )
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def export(
    config_path: str = "config.yaml",
    fmt: str = "excel",
    output_path: str | None = None,
    include_changes: bool = False,
) -> dict[str, Any]:
    """Export active faculty records to `excel`, `json`, or `csv`."""
    try:
        data = await FScoutService(config_path).export_results(
            fmt=fmt,
            output_path=output_path,
            include_changes=include_changes,
        )
        return ok(data)
    except Exception as exc:
        return _map_exception(exc, default_code="EXPORT_ERROR")


async def get_job(job_id: str, config_path: str = "config.yaml") -> dict[str, Any]:
    """Fetch a run/job record by ID."""
    try:
        data = await FScoutService(config_path).get_job(job_id)
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def list_jobs(config_path: str = "config.yaml", limit: int = 50) -> dict[str, Any]:
    """List recent run/job records."""
    try:
        data = await FScoutService(config_path).list_jobs(limit=limit)
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def cache_stats(config_path: str = "config.yaml") -> dict[str, Any]:
    """Return SQLite snapshot cache stats."""
    try:
        data = await FScoutService(config_path).cache_stats()
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)


async def clear_cache(config_path: str = "config.yaml") -> dict[str, Any]:
    """Clear all SQLite page snapshots."""
    try:
        data = await FScoutService(config_path).clear_cache()
        return ok(data)
    except Exception as exc:
        return _map_exception(exc)
