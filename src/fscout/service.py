"""Unified async application service layer shared by CLI, REST API, MCP, and agent_api."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from .config import (
    AppConfig,
    default_config_yaml,
    get_provider_preset,
    load_config,
    mask_secrets,
    write_env_file,
)
from .excel import (
    export_faculty_csv,
    export_faculty_excel,
    export_faculty_json,
    read_universities_excel,
    sync_universities_excel,
    write_template_universities_excel,
)
from .fetcher import FetcherProtocol, is_safe_url
from .llm import LLMClient
from .logging_config import get_logger
from .models import FacultyRecord, ProgressEvent, RunRecord, TargetStatus, utc_now_iso
from .pipeline import run_discover, run_pipeline, run_url_discovery
from .schema import ColumnDef, Schema, coerce_scalar, default_schema_dict, load_schema
from .search import SearchProvider
from .store import StateStore

_log = get_logger("service")

_ALLOWED_EXPORT_FORMATS = frozenset({"excel", "json", "csv"})


class ConflictError(RuntimeError):
    """Raised when an overlapping scrape job cannot start while another is active."""


class NotFoundError(LookupError):
    """Raised when a requested job, target, or workspace file does not exist."""


class ValidationError(ValueError):
    """Raised when caller-supplied arguments fail domain validation."""


def _strip_internal_metadata(rec: FacultyRecord) -> FacultyRecord:
    clean_data = {
        k: v
        for k, v in rec.data.items()
        if not (isinstance(k, str) and (k == "_source_key" or k.startswith("_")))
    }
    return rec.model_copy(update={"data": clean_data})


def _resolve_flat_record(
    rec: FacultyRecord,
    schema: Schema,
    *,
    include_removed: bool = False,
) -> dict[str, Any]:
    clean_rec = _strip_internal_metadata(rec)
    if not schema.columns:
        row = dict(clean_rec.data)
        if include_removed and "status" not in row:
            row["status"] = clean_rec.status
        return row

    meta: dict[str, str] = {
        "university_name": clean_rec.university,
        "department": clean_rec.department,
        "listing_url": clean_rec.source_url,
        "profile_url": clean_rec.profile_url,
    }
    row = {}
    columns: list[ColumnDef] = [c for c in schema.columns if c.name != "_source_key"]
    for col in columns:
        if col.is_formula():
            existing = clean_rec.data.get(col.name)
            if isinstance(existing, str) and existing.strip().startswith("="):
                row[col.name] = ""
            elif existing is not None:
                row[col.name] = coerce_scalar(existing)
            else:
                row[col.name] = ""
        elif col.is_static():
            if col.value_from is not None:
                row[col.name] = meta.get(col.value_from, "")
            else:
                row[col.name] = "" if col.value is None else col.value
        elif col.is_fallback():
            raw = clean_rec.data.get(col.name)
            is_empty = raw is None or (isinstance(raw, str) and raw.strip() == "")
            if not is_empty:
                row[col.name] = coerce_scalar(raw)
            elif col.value_from is not None:
                row[col.name] = meta.get(col.value_from, "")
            elif col.value is not None:
                row[col.name] = col.value
            else:
                row[col.name] = ""
        else:
            raw = clean_rec.data.get(col.name)
            row[col.name] = "" if raw is None else coerce_scalar(raw)

    if include_removed and "status" not in row:
        row["status"] = clean_rec.status
    return row


def _parse_target_status_filter(raw: str) -> TargetStatus:
    norm = raw.strip().lower()
    if norm == "url-found":
        return TargetStatus.URL_FOUND
    for member in TargetStatus:
        if norm == member.value:
            return member
    valid = ", ".join(m.value for m in TargetStatus)
    raise ValidationError(f"Unknown target status {raw!r}. Expected one of: {valid}")


def _check_llm_credentials(cfg: AppConfig) -> tuple[bool, str]:
    provider = cfg.llm.provider
    if cfg.llm.api_key.strip():
        if provider == "azure" and not (
            cfg.llm.azure_endpoint.strip()
            or cfg.llm.base_url.strip()
            or os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip()
        ):
            return False, "Azure provider requires azure_endpoint or base_url"
        return True, f"Configured for provider={provider}"

    env_map = {
        "openai": ("OPENAI_API_KEY",),
        "deepseek": ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
        "azure": ("AZURE_OPENAI_API_KEY",),
        "anthropic": ("ANTHROPIC_API_KEY",),
        "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    }
    if provider == "openai_compatible":
        return True, "openai_compatible configured (API key optional for local endpoints)"

    keys = env_map.get(provider, ())
    if any(os.environ.get(k, "").strip() for k in keys):
        if provider == "azure" and not (
            cfg.llm.azure_endpoint.strip()
            or cfg.llm.base_url.strip()
            or os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip()
        ):
            return False, "Azure provider requires azure_endpoint or AZURE_OPENAI_ENDPOINT"
        return True, f"Credentials found in environment for provider={provider}"

    expected = " or ".join(keys) if keys else "api_key"
    return False, f"Missing LLM API key ({expected}) for provider={provider}"


def _check_search_provider(cfg: AppConfig) -> tuple[bool, str]:
    provider = cfg.search.provider
    if provider == "duckduckgo":
        if importlib.util.find_spec("ddgs") is not None:
            return True, "duckduckgo (ddgs available)"
        return False, "duckduckgo selected but 'ddgs' package is not installed"

    if cfg.search.api_key.strip():
        return True, f"{provider} API key configured"
    return False, f"Missing search.api_key for provider={provider}"


def _check_playwright_available() -> tuple[bool, str]:
    if importlib.util.find_spec("playwright") is None:
        return False, "playwright package not installed"
    browsers_env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    candidates: list[Path] = []
    if browsers_env:
        candidates.append(Path(browsers_env))
    candidates.extend(
        [
            Path.home() / ".cache" / "ms-playwright",
            Path.home() / "Library" / "Caches" / "ms-playwright",
            Path("/ms-playwright"),
        ]
    )
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "ms-playwright")
    for path in candidates:
        if path.is_dir() and any(path.glob("chromium*")):
            return True, f"Chromium installed at {path}"
    if shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome"):
        return True, "System Chromium executable found"
    return False, "Playwright installed; run 'fscout install-browser' for JS-rendered pages"


class FScoutService:
    """Server/CLI-pinned service layer mediating all Faculty Scout operations."""

    def __init__(self, config_path: Path | str = "config.yaml") -> None:
        self.config_path = Path(config_path).resolve()
        self._run_lock = asyncio.Lock()
        self._active_tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_flags: dict[str, threading.Event] = {}
        self._store: StateStore | None = None

    @contextmanager
    def _open_store(self, cfg: AppConfig) -> Iterator[StateStore]:
        if self._store is not None:
            yield self._store
            return
        with StateStore(cfg.db_path) as store:
            yield store

    async def startup(self) -> int:
        """Open managed StateStore and mark any stale running jobs from crashes as stopped."""
        if self._store is not None:
            return await asyncio.to_thread(self._store.mark_stale_runs_stopped)
        cfg = load_config(self.config_path, strict=False)
        self._store = StateStore(cfg.db_path)
        return await asyncio.to_thread(self._store.mark_stale_runs_stopped)

    async def shutdown(self) -> None:
        """Signal and await active background tasks, mark stale runs stopped, and close StateStore."""
        for flag in list(self._cancel_flags.values()):
            flag.set()

        tasks = [t for t in self._active_tasks.values() if not t.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=2.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        self._active_tasks.clear()
        self._cancel_flags.clear()

        if self._store is not None:
            try:
                await asyncio.to_thread(self._store.mark_stale_runs_stopped)
            finally:
                self._store.close()
                self._store = None

    def _load_cfg(self) -> AppConfig:
        return load_config(self.config_path, strict=True)

    def _load_schema(self, cfg: AppConfig, *, allow_missing: bool = False) -> Schema:
        return load_schema(cfg.schema_path, allow_missing=allow_missing)

    async def init_workspace(
        self,
        *,
        force: bool = False,
        provider: str = "openai",
        model: str | None = None,
        base_url: str | None = None,
        api_key_env: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        """Scaffold `config.yaml`, `schema.json`, `universities.xlsx`, `.env`, and SQLite store."""
        def _sync_init() -> dict[str, Any]:
            try:
                preset = get_provider_preset(provider)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

            created: list[str] = []
            skipped: list[str] = []
            self.config_path.parent.mkdir(parents=True, exist_ok=True)

            if force or not self.config_path.exists():
                cfg_yaml = default_config_yaml(
                    provider=preset.id,
                    model=model,
                    base_url=base_url,
                    api_key_env=api_key_env,
                )
                self.config_path.write_text(cfg_yaml, encoding="utf-8")
                created.append(str(self.config_path))
            else:
                skipped.append(str(self.config_path))

            env_path = self.config_path.parent / ".env"
            effective_key_env = (api_key_env or preset.api_key_env).strip()
            env_updated = False
            if api_key is not None and api_key.strip():
                write_env_file(env_path, {effective_key_env: api_key.strip()})
                env_updated = True
                if str(env_path) not in created:
                    created.append(str(env_path))

            cfg = load_config(self.config_path, strict=True)
            cfg.data_dir.mkdir(parents=True, exist_ok=True)
            cfg.logs_dir_path.mkdir(parents=True, exist_ok=True)

            if force or not cfg.schema_path.exists():
                cfg.schema_path.parent.mkdir(parents=True, exist_ok=True)
                cfg.schema_path.write_text(
                    json.dumps(default_schema_dict(), indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                created.append(str(cfg.schema_path))
            else:
                skipped.append(str(cfg.schema_path))

            if force or not cfg.input_excel_path.exists():
                write_template_universities_excel(cfg.input_excel_path)
                created.append(str(cfg.input_excel_path))
            else:
                skipped.append(str(cfg.input_excel_path))

            with self._open_store(cfg) as store:
                store.ensure_schema()

            return {
                "config_path": str(self.config_path),
                "schema_path": str(cfg.schema_path),
                "input_excel": str(cfg.input_excel_path),
                "db_path": str(cfg.db_path),
                "env_path": str(env_path),
                "env_updated": env_updated,
                "provider": preset.id,
                "api_key_env": effective_key_env,
                "extra_required": preset.extra,
                "created": created,
                "skipped": skipped,
            }

        return await asyncio.to_thread(_sync_init)

    async def install_browser(self, *, with_deps: bool = False) -> dict[str, Any]:
        """Install Playwright Chromium browser binary for JS-rendered pages."""
        def _sync_install() -> dict[str, Any]:
            if importlib.util.find_spec("playwright") is None:
                raise RuntimeError("playwright package is not installed in the active Python environment")
            cmd = [sys.executable, "-m", "playwright", "install"]
            if with_deps:
                cmd.append("--with-deps")
            cmd.append("chromium")
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"Playwright browser install failed (exit {proc.returncode}): {detail}")
            ok, check_detail = _check_playwright_available()
            return {
                "installed": ok,
                "detail": check_detail,
                "command": cmd,
            }

        return await asyncio.to_thread(_sync_install)

    async def doctor(self) -> dict[str, Any]:
        """Run non-destructive configuration, schema, credential, DB, and runtime checks."""
        def _sync_doctor() -> dict[str, Any]:
            checks: list[dict[str, Any]] = []
            cfg: AppConfig | None = None

            try:
                cfg = self._load_cfg()
                checks.append(
                    {
                        "name": "config",
                        "ok": True,
                        "required": True,
                        "detail": f"Loaded {self.config_path} (version={cfg.version})",
                    }
                )
            except Exception as exc:
                checks.append(
                    {
                        "name": "config",
                        "ok": False,
                        "required": True,
                        "detail": str(exc),
                    }
                )

            if cfg is not None:
                try:
                    schema = self._load_schema(cfg)
                    checks.append(
                        {
                            "name": "schema",
                            "ok": True,
                            "required": True,
                            "detail": (
                                f"{len(schema.columns)} columns "
                                f"({len(schema.required_column_names())} required)"
                            ),
                        }
                    )
                except Exception as exc:
                    checks.append(
                        {
                            "name": "schema",
                            "ok": False,
                            "required": True,
                            "detail": str(exc),
                        }
                    )

                llm_ok, llm_detail = _check_llm_credentials(cfg)
                checks.append(
                    {
                        "name": "llm_credentials",
                        "ok": llm_ok,
                        "required": True,
                        "detail": llm_detail,
                    }
                )

                search_ok, search_detail = _check_search_provider(cfg)
                checks.append(
                    {
                        "name": "search_provider",
                        "ok": search_ok,
                        "required": True,
                        "detail": search_detail,
                    }
                )

                try:
                    with self._open_store(cfg) as store:
                        summary = store.status_summary()
                    checks.append(
                        {
                            "name": "database",
                            "ok": True,
                            "required": True,
                            "detail": f"SQLite ready at {cfg.db_path} ({summary['total']} targets)",
                        }
                    )
                except Exception as exc:
                    checks.append(
                        {
                            "name": "database",
                            "ok": False,
                            "required": True,
                            "detail": str(exc),
                        }
                    )

                if cfg.input_excel_path.is_file():
                    try:
                        rows = read_universities_excel(cfg.input_excel_path)
                        checks.append(
                            {
                                "name": "input_excel",
                                "ok": True,
                                "required": False,
                                "detail": f"{len(rows)} target row(s) in {cfg.input_excel_path}",
                            }
                        )
                    except Exception as exc:
                        checks.append(
                            {
                                "name": "input_excel",
                                "ok": False,
                                "required": False,
                                "detail": str(exc),
                            }
                        )
                else:
                    checks.append(
                        {
                            "name": "input_excel",
                            "ok": True,
                            "required": False,
                            "detail": f"No {cfg.input_excel_path.name} file yet (using SQLite targets)",
                        }
                    )

            pw_ok, pw_detail = _check_playwright_available()
            checks.append(
                {
                    "name": "playwright",
                    "ok": pw_ok,
                    "required": False,
                    "detail": pw_detail,
                }
            )

            healthy = all(bool(c["ok"]) for c in checks if c.get("required", True))
            return {"healthy": healthy, "checks": checks}

        return await asyncio.to_thread(_sync_doctor)

    async def validate_config(self) -> dict[str, Any]:
        """Strictly validate config.yaml and schema.json."""
        def _sync_validate() -> dict[str, Any]:
            cfg = self._load_cfg()
            schema = self._load_schema(cfg)
            return {
                "valid": True,
                "config_path": str(self.config_path),
                "schema_path": str(cfg.schema_path),
                "version": cfg.version,
                "llm_provider": cfg.llm.provider,
                "llm_model": cfg.llm.model,
                "search_provider": cfg.search.provider,
                "schema_columns": len(schema.columns),
            }

        return await asyncio.to_thread(_sync_validate)

    async def show_config(self) -> dict[str, Any]:
        """Load config.yaml and return a dict with secrets masked."""
        def _sync_show() -> dict[str, Any]:
            cfg = self._load_cfg()
            return mask_secrets(cfg)

        return await asyncio.to_thread(_sync_show)

    async def add_target(
        self,
        university: str,
        department: str = "",
        *,
        link: str = "",
        sync_excel: bool = True,
    ) -> dict[str, Any]:
        """Add or update a target in SQLite and optionally sync `universities.xlsx`."""
        uni_clean = (university or "").strip()
        if not uni_clean:
            raise ValidationError("university cannot be blank")
        dept_clean = (department or "").strip()
        link_clean = (link or "").strip()
        if link_clean and not is_safe_url(link_clean):
            raise ValidationError(f"Unsafe or invalid target URL: {link_clean}")

        def _sync_add() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                target = store.upsert_target(uni_clean, dept_clean, link=link_clean)
                if sync_excel and cfg.input_excel_path.is_file():
                    sync_universities_excel(cfg.input_excel_path, store.list_targets())
            return target.model_dump()

        return await asyncio.to_thread(_sync_add)

    async def remove_target(self, university: str, department: str = "") -> dict[str, Any]:
        """Remove a target from SQLite by `(university, department)`."""
        uni_clean = (university or "").strip()
        if not uni_clean:
            raise ValidationError("university cannot be blank")
        dept_clean = (department or "").strip()

        def _sync_remove() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                removed = store.remove_target(uni_clean, dept_clean)
            if not removed:
                label = f"{uni_clean} / {dept_clean}" if dept_clean else uni_clean
                raise NotFoundError(f"Target not found: {label}")
            return {"removed": True, "university": uni_clean, "department": dept_clean}

        return await asyncio.to_thread(_sync_remove)

    async def list_targets(
        self,
        *,
        status: str | None = None,
        university: str | None = None,
        sync_excel: bool = False,
    ) -> dict[str, Any]:
        """List targets optionally filtered by status and/or university."""
        parsed_status = _parse_target_status_filter(status) if status is not None else None

        def _sync_list() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                if sync_excel and cfg.input_excel_path.is_file():
                    rows = read_universities_excel(cfg.input_excel_path)
                    store.sync_targets_from_rows(rows)
                targets = store.list_targets(status=parsed_status, university=university)
                status_counts: dict[str, int] = {}
                for target in targets:
                    st = target.status.value
                    status_counts[st] = status_counts.get(st, 0) + 1
                summary = store.status_summary()

            return {
                "targets": [t.model_dump() for t in targets],
                "total": len(targets),
                "status_counts": status_counts,
                "summary": summary,
            }

        return await asyncio.to_thread(_sync_list)

    async def import_targets_excel(self, path: Path | str | None = None) -> dict[str, Any]:
        """Import target rows from Excel into SQLite."""
        def _sync_import() -> dict[str, Any]:
            cfg = self._load_cfg()
            if path is not None and str(path).strip():
                candidate = Path(str(path).strip())
                excel_path = candidate if candidate.is_absolute() else (cfg.config_dir / candidate).resolve()
            else:
                excel_path = cfg.input_excel_path

            if not excel_path.is_file():
                raise NotFoundError(f"Input Excel file not found: {excel_path}")

            rows = read_universities_excel(excel_path)
            with self._open_store(cfg) as store:
                counts = store.sync_targets_from_rows(rows)
            return {
                "path": str(excel_path),
                "rows_read": len(rows),
                **counts,
            }

        return await asyncio.to_thread(_sync_import)

    async def export_targets_excel(self, path: Path | str | None = None) -> dict[str, Any]:
        """Sync SQLite targets out to an Excel workbook atomically."""
        def _sync_export_targets() -> dict[str, Any]:
            cfg = self._load_cfg()
            if path is not None and str(path).strip():
                candidate = Path(str(path).strip())
                excel_path = candidate if candidate.is_absolute() else (cfg.config_dir / candidate).resolve()
            else:
                excel_path = cfg.input_excel_path

            with self._open_store(cfg) as store:
                targets = store.list_targets()
            sync_universities_excel(excel_path, targets)
            return {"path": str(excel_path), "count": len(targets)}

        return await asyncio.to_thread(_sync_export_targets)

    async def reset_targets(self, *, sync_excel: bool = True) -> dict[str, Any]:
        """Reset all target statuses back to `pending`."""
        def _sync_reset() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                cleared = store.clear_all_statuses()
                if sync_excel and cfg.input_excel_path.is_file():
                    sync_universities_excel(cfg.input_excel_path, store.list_targets())
            return {"reset": cleared}

        return await asyncio.to_thread(_sync_reset)

    async def discover_departments(
        self,
        university: str | None = None,
        *,
        link: str = "",
        retry_failed: bool = False,
        sync_excel: bool = True,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        llm: LLMClient | None = None,
        search: SearchProvider | None = None,
        fetcher: FetcherProtocol | None = None,
    ) -> dict[str, Any]:
        """Discover academic departments for one university or all pending university-only targets."""
        if university is not None and not university.strip():
            raise ValidationError("university cannot be blank")
        clean_link = (link or "").strip()
        if clean_link and not is_safe_url(clean_link):
            raise ValidationError(f"Unsafe or invalid URL: {clean_link}")

        cfg = await asyncio.to_thread(self._load_cfg)
        with self._open_store(cfg) as store:
            result = await run_discover(
                cfg,
                store,
                university=university.strip() if university is not None else None,
                link=clean_link,
                retry_failed=retry_failed,
                sync_excel=sync_excel,
                on_progress=on_progress,
                llm=llm,
                search=search,
                fetcher=fetcher,
            )

        if university is not None:
            items = result.get("results", [])
            if not items:
                raise RuntimeError(f"No discovery result returned for {university}")
            item = items[0]
            if item.get("error"):
                raise RuntimeError(str(item["error"]))
            return {
                "university": item["university"],
                "departments": item["departments"],
                "count": item["count"],
                "discovered_url": item.get("discovered_url", ""),
            }
        return result

    async def discover_urls(
        self,
        *,
        retry_failed: bool = False,
        sync_excel: bool = True,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        llm: LLMClient | None = None,
        search: SearchProvider | None = None,
        fetcher: FetcherProtocol | None = None,
    ) -> dict[str, Any]:
        """Discover faculty listing URLs for department targets lacking a URL."""
        cfg = await asyncio.to_thread(self._load_cfg)
        with self._open_store(cfg) as store:
            return await run_url_discovery(
                cfg,
                store,
                retry_failed=retry_failed,
                sync_excel=sync_excel,
                on_progress=on_progress,
                llm=llm,
                search=search,
                fetcher=fetcher,
            )

    def _has_inprocess_active_run(self) -> str | None:
        for run_id, task in list(self._active_tasks.items()):
            if not task.done():
                return run_id
            self._active_tasks.pop(run_id, None)
            self._cancel_flags.pop(run_id, None)
        return None

    async def start_background_run(
        self,
        *,
        force: bool = False,
        clear_status: bool = False,
        retry_failed: bool = False,
        sync_excel: bool = True,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        llm: LLMClient | None = None,
        search: SearchProvider | None = None,
        fetcher: FetcherProtocol | None = None,
    ) -> dict[str, Any]:
        """Start an asynchronous scrape run in the background, returning job metadata immediately."""
        cfg = await asyncio.to_thread(self._load_cfg)
        schema = await asyncio.to_thread(self._load_schema, cfg)
        run_type: Literal["run", "clear-and-run"] = "clear-and-run" if clear_status else "run"

        async with self._run_lock:
            active_inproc = self._has_inprocess_active_run()
            if active_inproc is not None:
                raise ConflictError(f"A scrape run is already active (job_id={active_inproc})")

            bg_store: StateStore = self._store if self._store is not None else StateStore(cfg.db_path)
            owns_store = self._store is None
            try:
                existing_run = await asyncio.to_thread(bg_store.has_active_run)
                if existing_run is not None:
                    raise ConflictError(f"A scrape run is already active (job_id={existing_run.id})")

                run_id = uuid.uuid4().hex[:12]
                await asyncio.to_thread(
                    bg_store.create_run,
                    RunRecord(
                        id=run_id,
                        run_type=run_type,
                        status="running",
                        force=force,
                        message="Starting...",
                        started_at=utc_now_iso(),
                    ),
                )
                cancel_flag = threading.Event()
                self._cancel_flags[run_id] = cancel_flag

                async def _runner() -> None:
                    try:
                        await run_pipeline(
                            cfg,
                            schema,
                            bg_store,
                            run_id=run_id,
                            force=force,
                            clear_status=clear_status,
                            retry_failed=retry_failed,
                            sync_excel=sync_excel,
                            on_progress=on_progress,
                            llm=llm,
                            search=search,
                            fetcher=fetcher,
                            cancel_check=cancel_flag.is_set,
                        )
                    except asyncio.CancelledError:
                        await asyncio.to_thread(
                            bg_store.update_run,
                            run_id,
                            status="stopped",
                            finished_at=utc_now_iso(),
                            message="Stopped",
                        )
                        raise
                    except Exception as exc:
                        _log.error("Background run %s failed: %s", run_id, exc)
                        await asyncio.to_thread(
                            bg_store.update_run,
                            run_id,
                            status="failed",
                            error=str(exc),
                            finished_at=utc_now_iso(),
                            message=f"Failed: {exc}",
                        )
                    finally:
                        self._active_tasks.pop(run_id, None)
                        self._cancel_flags.pop(run_id, None)
                        if owns_store:
                            bg_store.close()

                task = asyncio.create_task(_runner())
                self._active_tasks[run_id] = task
            except BaseException:
                if owns_store:
                    bg_store.close()
                raise

        return {
            "job_id": run_id,
            "run_id": run_id,
            "status": "running",
            "run_type": run_type,
            "message": "Job started",
        }

    async def run_foreground(
        self,
        *,
        force: bool = False,
        clear_status: bool = False,
        retry_failed: bool = False,
        sync_excel: bool = True,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        llm: LLMClient | None = None,
        search: SearchProvider | None = None,
        fetcher: FetcherProtocol | None = None,
    ) -> dict[str, Any]:
        """Run the full pipeline in the foreground while enforcing the single-active-run lock."""
        cfg = await asyncio.to_thread(self._load_cfg)
        schema = await asyncio.to_thread(self._load_schema, cfg)
        run_type: Literal["run", "clear-and-run"] = "clear-and-run" if clear_status else "run"

        fg_store: StateStore = self._store if self._store is not None else StateStore(cfg.db_path)
        owns_store = self._store is None

        try:
            async with self._run_lock:
                active_inproc = self._has_inprocess_active_run()
                if active_inproc is not None:
                    raise ConflictError(f"A scrape run is already active (job_id={active_inproc})")
                existing_run = await asyncio.to_thread(fg_store.has_active_run)
                if existing_run is not None:
                    raise ConflictError(f"A scrape run is already active (job_id={existing_run.id})")

                run_id = uuid.uuid4().hex[:12]
                await asyncio.to_thread(
                    fg_store.create_run,
                    RunRecord(
                        id=run_id,
                        run_type=run_type,
                        status="running",
                        force=force,
                        message="Starting...",
                        started_at=utc_now_iso(),
                    ),
                )
                cancel_flag = threading.Event()
                self._cancel_flags[run_id] = cancel_flag
                cur_task = asyncio.current_task()
                if cur_task is not None:
                    self._active_tasks[run_id] = cur_task

            try:
                return await run_pipeline(
                    cfg,
                    schema,
                    fg_store,
                    run_id=run_id,
                    force=force,
                    clear_status=clear_status,
                    retry_failed=retry_failed,
                    sync_excel=sync_excel,
                    on_progress=on_progress,
                    llm=llm,
                    search=search,
                    fetcher=fetcher,
                    cancel_check=cancel_flag.is_set,
                )
            except asyncio.CancelledError:
                await asyncio.to_thread(
                    fg_store.update_run,
                    run_id,
                    status="stopped",
                    finished_at=utc_now_iso(),
                    message="Stopped",
                )
                raise
            except Exception as exc:
                await asyncio.to_thread(
                    fg_store.update_run,
                    run_id,
                    status="failed",
                    error=str(exc),
                    finished_at=utc_now_iso(),
                    message=f"Failed: {exc}",
                )
                raise
            finally:
                self._active_tasks.pop(run_id, None)
                self._cancel_flags.pop(run_id, None)
        finally:
            if owns_store:
                fg_store.close()

    async def get_job(self, job_id: str) -> dict[str, Any]:
        """Return persisted run/job state by ID."""
        if not job_id or not job_id.strip():
            raise ValidationError("job_id cannot be blank")

        def _sync_get_job() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                run = store.get_run(job_id.strip())
            if run is None:
                raise NotFoundError(f"Job {job_id} not found")
            return run.model_dump()

        return await asyncio.to_thread(_sync_get_job)

    async def list_jobs(self, *, limit: int = 50) -> dict[str, Any]:
        """Return recent scrape jobs ordered newest first."""
        if limit < 1:
            raise ValidationError("limit must be >= 1")

        def _sync_list_jobs() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                runs = store.list_runs(limit=limit)
            return {
                "jobs": [r.model_dump() for r in runs],
                "total": len(runs),
            }

        return await asyncio.to_thread(_sync_list_jobs)

    async def stop_job(self, job_id: str, *, stop_timeout: float = 5.0) -> dict[str, Any]:
        """Gracefully stop an active job via cancel flag, clean task shutdown, and `stopped` status."""
        clean_id = (job_id or "").strip()
        if not clean_id:
            raise ValidationError("job_id cannot be blank")

        cfg = await asyncio.to_thread(self._load_cfg)

        def _read_run() -> Any:
            with self._open_store(cfg) as store:
                return store.get_run(clean_id)

        run = await asyncio.to_thread(_read_run)
        if run is None:
            raise NotFoundError(f"Job {clean_id} not found")

        if run.status not in ("running", "stopping"):
            return {
                "job_id": clean_id,
                "status": run.status,
                "message": f"Job already {run.status}",
            }

        flag = self._cancel_flags.get(clean_id)
        if flag is not None:
            flag.set()

        def _mark_stopping() -> None:
            with self._open_store(cfg) as store:
                store.update_run(clean_id, status="stopping", message="Stop requested")

        await asyncio.to_thread(_mark_stopping)

        task = self._active_tasks.get(clean_id)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=max(0.05, stop_timeout))
            except TimeoutError:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    _log.debug("Task raised during forced stop (%s): %s", clean_id, exc)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                _log.debug("Task raised during graceful stop (%s): %s", clean_id, exc)

        def _finalize_stopped() -> dict[str, Any]:
            with self._open_store(cfg) as store:
                current = store.get_run(clean_id)
                if current is not None and current.status in ("running", "stopping"):
                    updated = store.update_run(
                        clean_id,
                        status="stopped",
                        finished_at=utc_now_iso(),
                        message="Stopped",
                    )
                    if updated is not None:
                        current = updated
                assert current is not None
                return {
                    "job_id": clean_id,
                    "status": current.status,
                    "message": current.message or "Stopped",
                }

        self._active_tasks.pop(clean_id, None)
        self._cancel_flags.pop(clean_id, None)
        return await asyncio.to_thread(_finalize_stopped)

    async def get_status(self) -> dict[str, Any]:
        """Return target status counts, failed target details, active run, and recent runs."""
        def _sync_status() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                stats = store.status_summary()
                failed_targets = store.list_targets(status=TargetStatus.FAILED)
                active_run = store.has_active_run()
                recent_runs = store.list_runs(limit=10)
            return {
                "stats": stats,
                "failed_details": [
                    {
                        "university": t.university,
                        "department": t.department,
                        "error": t.status_detail,
                    }
                    for t in failed_targets
                ],
                "active_run": active_run.model_dump() if active_run is not None else None,
                "recent_runs": [r.model_dump() for r in recent_runs],
            }

        return await asyncio.to_thread(_sync_status)

    async def get_results(
        self,
        *,
        university: str | None = None,
        department: str | None = None,
        include_removed: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Query extracted faculty records formatted cleanly against schema columns."""
        if offset < 0:
            raise ValidationError("offset must be >= 0")
        if limit is not None and limit < 0:
            raise ValidationError("limit must be >= 0")

        def _sync_results() -> dict[str, Any]:
            cfg = self._load_cfg()
            schema = self._load_schema(cfg, allow_missing=True)
            with self._open_store(cfg) as store:
                records = store.query_records(
                    university=university,
                    department=department,
                    include_removed=include_removed,
                )
            formatted = [
                _resolve_flat_record(rec, schema, include_removed=include_removed)
                for rec in records
            ]
            total = len(formatted)
            sliced = formatted[offset:] if limit is None else formatted[offset : offset + limit]
            return {"records": sliced, "total": total}

        return await asyncio.to_thread(_sync_results)

    async def get_changes(
        self,
        *,
        run_id: str | None = None,
        university: str | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Return change audit events (`added`, `updated`, `removed`, `reappeared`)."""
        if limit < 1:
            raise ValidationError("limit must be >= 1")

        def _sync_changes() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                events = store.query_changes(run_id=run_id, university=university, limit=limit)
            counts = {"added": 0, "updated": 0, "removed": 0, "reappeared": 0}
            for ev in events:
                counts[ev.change_type] = counts.get(ev.change_type, 0) + 1
            return {
                "changes": [ev.model_dump() for ev in events],
                "total": len(events),
                "counts": counts,
            }

        return await asyncio.to_thread(_sync_changes)

    async def export_results(
        self,
        *,
        fmt: str = "excel",
        output_path: Path | str | None = None,
        include_changes: bool = False,
        university: str | None = None,
        department: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Export faculty records atomically to `excel`, `json`, or `csv`."""
        fmt_norm = (fmt or "").strip().lower()
        if fmt_norm not in _ALLOWED_EXPORT_FORMATS:
            allowed = ", ".join(sorted(_ALLOWED_EXPORT_FORMATS))
            raise ValidationError(f"Unsupported export format {fmt!r}. Expected one of: {allowed}")

        def _sync_export() -> dict[str, Any]:
            cfg = self._load_cfg()
            schema = self._load_schema(cfg)

            if output_path is not None and str(output_path).strip():
                candidate = Path(str(output_path).strip())
                out_path = candidate if candidate.is_absolute() else (cfg.config_dir / candidate).resolve()
            elif fmt_norm == "excel":
                out_path = cfg.output_excel_path
            elif fmt_norm == "json":
                out_path = cfg.data_dir / "faculty_data.json"
            else:
                out_path = cfg.data_dir / "faculty_data.csv"

            with self._open_store(cfg) as store:
                raw_records = store.query_records(university=university, department=department)
                clean_records = [_strip_internal_metadata(r) for r in raw_records]
                changes = (
                    store.query_changes(run_id=run_id, university=university)
                    if (include_changes and fmt_norm == "excel")
                    else None
                )

            if fmt_norm == "excel":
                count = export_faculty_excel(
                    out_path,
                    clean_records,
                    schema,
                    changes=changes,
                    include_changes=include_changes,
                )
            elif fmt_norm == "json":
                count = export_faculty_json(out_path, clean_records, schema)
            else:
                count = export_faculty_csv(out_path, clean_records, schema)

            return {
                "format": fmt_norm,
                "path": str(out_path),
                "count": count,
            }

        return await asyncio.to_thread(_sync_export)

    async def cache_stats(self) -> dict[str, Any]:
        """Return page snapshot cache counts and compressed size."""
        def _sync_stats() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                return store.cache_stats()

        return await asyncio.to_thread(_sync_stats)

    async def clear_cache(self) -> dict[str, Any]:
        """Clear all cached page snapshots from SQLite."""
        def _sync_clear() -> dict[str, Any]:
            cfg = self._load_cfg()
            with self._open_store(cfg) as store:
                cleared = store.clear_snapshots()
            return {"cleared": cleared}

        return await asyncio.to_thread(_sync_clear)
