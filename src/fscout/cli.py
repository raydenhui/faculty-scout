"""Click-based CLI entry point for Faculty Scout backed by FScoutService."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import warnings
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskID, TaskProgressColumn, TextColumn
from rich.table import Table

from . import __version__
from .config import PROVIDER_PRESETS, get_provider_preset, load_config
from .logging_config import configure as configure_logging
from .models import ProgressEvent
from .service import ConflictError, FScoutService, NotFoundError, ValidationError


def _stdout_console() -> Console:
    return Console()


def _stderr_console() -> Console:
    return Console(stderr=True)


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on a dedicated loop with clean async teardown."""
    warnings.filterwarnings("ignore", category=ResourceWarning)
    with asyncio.Runner() as runner:
        result = runner.run(coro)
        with contextlib.suppress(Exception):
            runner.run(asyncio.sleep(0))
        return result


def _resolve_config_path(ctx: click.Context, config_path: str | None) -> str:
    if config_path is not None and config_path.strip():
        return config_path
    if isinstance(ctx.obj, dict):
        parent_cfg = ctx.obj.get("config_path")
        if isinstance(parent_cfg, str) and parent_cfg.strip():
            return parent_cfg
    env_cfg = os.environ.get("FSCOUT_CONFIG", "").strip()
    return env_cfg or "config.yaml"


def _resolve_logs_dir(config_path: str) -> Path:
    try:
        return load_config(config_path, strict=False).logs_dir_path
    except Exception:
        return Path(config_path).resolve().parent / "data" / "logs"


def _configure_cli_logging(
    config_path: str,
    *,
    verbose: bool = False,
    debug: bool = False,
    json_out: bool = False,
) -> None:
    logs_dir = _resolve_logs_dir(config_path) if debug else None
    configure_logging(verbose=verbose, debug=debug, logs_dir=logs_dir, json_mode=json_out)


def _error_code(exc: Exception) -> str:
    if isinstance(exc, ConflictError):
        return "CONFLICT"
    if isinstance(exc, (NotFoundError, FileNotFoundError)):
        return "NOT_FOUND"
    if isinstance(exc, (ValidationError, ValueError)):
        return "VALIDATION_ERROR"
    return "INTERNAL_ERROR"


def _emit_json(payload: dict[str, Any]) -> None:
    click.echo(json.dumps(payload, ensure_ascii=False, default=str))


def _execute[T](
    coro_factory: Callable[[], Coroutine[Any, Any, T]],
    *,
    json_out: bool,
) -> T:
    try:
        return _run_async(coro_factory())
    except KeyboardInterrupt:
        if json_out:
            _emit_json({"success": False, "error": {"code": "INTERRUPTED", "message": "Interrupted by user"}})
        else:
            _stderr_console().print("[yellow]Interrupted.[/]")
        sys.exit(130)
    except Exception as exc:
        if json_out:
            _emit_json({"success": False, "error": {"code": _error_code(exc), "message": str(exc)}})
        else:
            _stderr_console().print(f"[red]Error:[/] {exc}")
        sys.exit(1)


def _config_option(func: Callable[..., Any]) -> Callable[..., Any]:
    return click.option(
        "-c",
        "--config",
        "config_path",
        default=None,
        show_default="config.yaml",
        envvar="FSCOUT_CONFIG",
        help="Path to config.yaml.",
    )(func)


def _json_option(func: Callable[..., Any]) -> Callable[..., Any]:
    return click.option(
        "--json",
        "json_out",
        is_flag=True,
        default=False,
        help="Emit machine-readable JSON to stdout.",
    )(func)


def _run_with_progress(
    call: Callable[[Callable[[ProgressEvent], None] | None], Coroutine[Any, Any, dict[str, Any]]],
    *,
    json_out: bool,
    initial_label: str,
) -> dict[str, Any]:
    if json_out:
        return _execute(lambda: call(None), json_out=True)

    async def _with_bar() -> dict[str, Any]:
        err_console = _stderr_console()
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=err_console,
            transient=True,
        ) as progress:
            task_id: TaskID = progress.add_task(initial_label, total=None)

            def _on_progress(event: ProgressEvent) -> None:
                desc = event.message or event.stage
                if event.total > 0:
                    progress.update(task_id, total=event.total, completed=event.done, description=desc)
                else:
                    progress.update(task_id, description=desc)

            return await call(_on_progress)

    return _execute(_with_bar, json_out=False)


def _resolve_department_arg(department_arg: str, department_opt: str | None) -> str:
    if department_opt is not None and department_arg:
        if department_opt.strip() != department_arg.strip():
            raise click.UsageError("Specify department either positionally or via --department, not both.")
        return department_opt.strip()
    if department_opt is not None:
        return department_opt.strip()
    return department_arg.strip()


def _print_run_summary(summary: dict[str, Any]) -> None:
    console = _stdout_console()
    changes = summary.get("changes") or {}
    console.print(
        f"[bold]Run {summary.get('run_id', '')}[/]: "
        f"[green]{summary.get('successful', 0)} ok[/], "
        f"[yellow]{summary.get('skipped', 0)} skipped[/], "
        f"[red]{summary.get('failed', 0)} failed[/] "
        f"(total {summary.get('total', 0)})"
    )
    if any(changes.get(k, 0) for k in ("added", "updated", "removed", "reappeared")):
        console.print(
            "Changes: "
            f"+{changes.get('added', 0)} added, "
            f"~{changes.get('updated', 0)} updated, "
            f"-{changes.get('removed', 0)} removed, "
            f"^{changes.get('reappeared', 0)} reappeared"
        )
    if summary.get("failures_log"):
        console.print(f"[yellow]Failure log:[/] {summary['failures_log']}")


@click.group()
@click.version_option(__version__, prog_name="fscout")
@_config_option
@click.pass_context
def cli(ctx: click.Context, config_path: str | None) -> None:
    """fscout – AI-driven university faculty directory scraper."""
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path


def _render_doctor_table(data: dict[str, Any]) -> None:
    console = _stdout_console()
    table = Table(title="Faculty Scout Doctor")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Required")
    table.add_column("Detail")
    for chk in data.get("checks", []):
        ok = bool(chk.get("ok", False))
        req = bool(chk.get("required", True))
        badge = "[green]OK[/]" if ok else ("[red]FAIL[/]" if req else "[yellow]WARN[/]")
        table.add_row(str(chk.get("name", "")), badge, "yes" if req else "no", str(chk.get("detail", "")))
    console.print(table)


@cli.command()
@_config_option
@click.option(
    "--provider",
    type=click.Choice(list(PROVIDER_PRESETS), case_sensitive=False),
    default="openai",
    show_default=True,
    help="LLM provider preset for starter config.yaml.",
)
@click.option("--model", default=None, help="Override default model name in starter config.yaml.")
@click.option("--base-url", default=None, help="Override default base_url in starter config.yaml.")
@click.option("--force", is_flag=True, default=False, help="Overwrite existing config, schema, and template Excel.")
@_json_option
@click.pass_context
def init(
    ctx: click.Context,
    config_path: str | None,
    provider: str,
    model: str | None,
    base_url: str | None,
    force: bool,
    json_out: bool,
) -> None:
    """Initialize starter config.yaml, schema.json, universities.xlsx, and data/."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(
        lambda: service.init_workspace(
            force=force,
            provider=provider,
            model=model,
            base_url=base_url,
        ),
        json_out=json_out,
    )
    if json_out:
        _emit_json({"success": True, "data": data})
        return

    console = _stdout_console()
    for path in data.get("created", []):
        console.print(f"[green]Created[/] {path}")
    for path in data.get("skipped", []):
        console.print(f"[yellow]Exists (kept)[/] {path}")
    console.print(f"[green]Database ready[/] {data.get('db_path', '')}")
    extra = data.get("extra_required", "")
    if extra:
        console.print(
            f"[cyan]Note:[/] provider '{provider}' requires optional extra '[{extra}]' "
            f"(e.g. uv tool install 'faculty-scout[api,mcp,{extra}]')."
        )


@cli.command("install-browser")
@_config_option
@click.option(
    "--with-deps",
    is_flag=True,
    default=False,
    help="Also install OS-level browser libraries (Linux; may require root/sudo).",
)
@_json_option
@click.pass_context
def install_browser(ctx: click.Context, config_path: str | None, with_deps: bool, json_out: bool) -> None:
    """Install Playwright Chromium for JavaScript-rendered faculty directories."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    if not json_out:
        _stderr_console().print("Installing Playwright Chromium...")
    data = _execute(lambda: service.install_browser(with_deps=with_deps), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print(f"[green]Chromium ready:[/] {data.get('detail', '')}")


@cli.command()
@_config_option
@click.option(
    "--provider",
    type=click.Choice(list(PROVIDER_PRESETS), case_sensitive=False),
    default=None,
    help="LLM provider preset.",
)
@click.option("--model", default=None, help="LLM model name.")
@click.option("--base-url", default=None, help="Optional OpenAI-compatible base URL.")
@click.option("--api-key", default=None, help="API key to save in .env (prefer interactive prompt or env var).")
@click.option(
    "--install-browser/--skip-browser",
    "do_install_browser",
    default=None,
    help="Install Playwright Chromium during setup.",
)
@click.option("--with-deps", is_flag=True, default=False, help="Pass --with-deps when installing Chromium.")
@click.option("--force", is_flag=True, default=False, help="Overwrite existing config, schema, and template Excel.")
@click.option("-y", "--yes", "--non-interactive", "non_interactive", is_flag=True, default=False, help="Skip prompts.")
@_json_option
@click.pass_context
def setup(
    ctx: click.Context,
    config_path: str | None,
    provider: str | None,
    model: str | None,
    base_url: str | None,
    api_key: str | None,
    do_install_browser: bool | None,
    with_deps: bool,
    force: bool,
    non_interactive: bool,
    json_out: bool,
) -> None:
    """Guided onboarding wizard: configure LLM provider, .env, workspace, Chromium, and run doctor."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    interactive = not non_interactive and not json_out

    chosen_provider = provider
    if chosen_provider is None:
        if interactive:
            chosen_provider = str(
                click.prompt(
                    "LLM provider",
                    type=click.Choice(list(PROVIDER_PRESETS), case_sensitive=False),
                    default="openai",
                )
            )
        else:
            chosen_provider = "openai"

    preset = get_provider_preset(chosen_provider)

    chosen_model = model
    if chosen_model is None and interactive:
        chosen_model = str(click.prompt("Model name", default=preset.default_model))

    chosen_base_url = base_url
    if chosen_base_url is None and interactive and preset.id in ("openai_compatible", "openrouter"):
        chosen_base_url = str(click.prompt("Base URL", default=preset.default_base_url))

    chosen_api_key = api_key
    if chosen_api_key is None and interactive:
        prompted = str(
            click.prompt(
                f"{preset.api_key_env} (leave blank to configure later)",
                default="",
                hide_input=True,
                show_default=False,
            )
        )
        chosen_api_key = prompted.strip() or None

    service = FScoutService(cfg_path)
    init_data = _execute(
        lambda: service.init_workspace(
            force=force,
            provider=preset.id,
            model=chosen_model,
            base_url=chosen_base_url,
            api_key=chosen_api_key,
        ),
        json_out=json_out,
    )

    browser_data: dict[str, Any] | None = None
    should_install_browser = do_install_browser
    if should_install_browser is None and interactive:
        pre_doctor = _execute(lambda: service.doctor(), json_out=False)
        pw_ok = any(c.get("name") == "playwright" and c.get("ok") for c in pre_doctor.get("checks", []))
        if not pw_ok:
            should_install_browser = click.confirm(
                "Install Playwright Chromium now for JS-rendered faculty pages?",
                default=True,
            )
        else:
            should_install_browser = False

    if should_install_browser:
        if not json_out:
            _stderr_console().print("Installing Playwright Chromium...")
        browser_data = _execute(lambda: service.install_browser(with_deps=with_deps), json_out=json_out)

    doctor_data = _execute(lambda: service.doctor(), json_out=json_out)
    healthy = bool(doctor_data.get("healthy", False))

    result_payload = {
        "workspace": init_data,
        "browser": browser_data,
        "doctor": doctor_data,
        "healthy": healthy,
    }
    if json_out:
        _emit_json({"success": True, "data": result_payload})
        if not healthy:
            sys.exit(1)
        return

    console = _stdout_console()
    for path in init_data.get("created", []):
        console.print(f"[green]Created[/] {path}")
    for path in init_data.get("skipped", []):
        console.print(f"[yellow]Exists (kept)[/] {path}")
    if init_data.get("env_updated"):
        console.print(f"[green]Saved[/] {init_data.get('api_key_env')} to {init_data.get('env_path')} (0600)")
    if browser_data is not None:
        console.print(f"[green]Chromium ready:[/] {browser_data.get('detail', '')}")
    if preset.extra:
        console.print(
            f"[cyan]Note:[/] provider '{preset.id}' uses optional extra '[{preset.extra}]'."
        )
    _render_doctor_table(doctor_data)
    if healthy:
        console.print(
            '\nNext step: [bold]fscout targets add "MIT" --department "Computer Science" '
            '--link "https://www.eecs.mit.edu/role/faculty/" && fscout run[/]'
        )
    else:
        console.print(
            f"\n[yellow]Setup created your workspace, but doctor reported required checks failing.[/] "
            f"Set {preset.api_key_env} in {init_data.get('env_path')} and re-run [bold]fscout doctor[/]."
        )
        sys.exit(1)


@cli.command()
@_config_option
@_json_option
@click.pass_context
def doctor(ctx: click.Context, config_path: str | None, json_out: bool) -> None:
    """Check configuration, schema, credentials, SQLite store, and Chromium."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.doctor(), json_out=json_out)
    healthy = bool(data.get("healthy", False))

    if json_out:
        _emit_json({"success": True, "data": data})
        if not healthy:
            sys.exit(1)
        return

    _render_doctor_table(data)
    if not healthy:
        sys.exit(1)


@cli.group()
def targets() -> None:
    """Manage scrape targets in SQLite and universities.xlsx."""


@targets.command("list")
@click.option(
    "--status",
    default=None,
    help="Filter by target status (pending, url_found, completed, skipped, failed).",
)
@click.option("--university", default=None, help="Filter by exact university name.")
@_config_option
@_json_option
@click.pass_context
def targets_list(
    ctx: click.Context,
    status: str | None,
    university: str | None,
    config_path: str | None,
    json_out: bool,
) -> None:
    """List configured scrape targets."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.list_targets(status=status, university=university), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return

    console = _stdout_console()
    table = Table(title=f"Targets ({data.get('total', 0)})")
    table.add_column("University")
    table.add_column("Department")
    table.add_column("Status")
    table.add_column("URL")
    table.add_column("Detail")
    for t in data.get("targets", []):
        url = t.get("link") or t.get("discovered_url") or ""
        table.add_row(
            str(t.get("university", "")),
            str(t.get("department", "") or "(university-only)"),
            str(t.get("status", "")),
            str(url),
            str(t.get("status_detail", "")),
        )
    console.print(table)


@targets.command("add")
@click.argument("university")
@click.argument("department_arg", metavar="[DEPARTMENT]", required=False, default="")
@click.option("-d", "--department", "department_opt", default=None, help="Department name.")
@click.option("--link", default="", help="Direct faculty listing URL.")
@click.option("--no-sync", is_flag=True, default=False, help="Do not sync universities.xlsx after adding.")
@_config_option
@_json_option
@click.pass_context
def targets_add(
    ctx: click.Context,
    university: str,
    department_arg: str,
    department_opt: str | None,
    link: str,
    no_sync: bool,
    config_path: str | None,
    json_out: bool,
) -> None:
    """Add or update a university or department target."""
    dept = _resolve_department_arg(department_arg, department_opt)
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(
        lambda: service.add_target(university, dept, link=link, sync_excel=not no_sync),
        json_out=json_out,
    )
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    label = f"{data['university']} / {data['department']}" if data.get("department") else data["university"]
    _stdout_console().print(f"[green]Saved target[/] {label} (status={data.get('status')})")


@targets.command("remove")
@click.argument("university")
@click.argument("department_arg", metavar="[DEPARTMENT]", required=False, default="")
@click.option("-d", "--department", "department_opt", default=None, help="Department name.")
@_config_option
@_json_option
@click.pass_context
def targets_remove(
    ctx: click.Context,
    university: str,
    department_arg: str,
    department_opt: str | None,
    config_path: str | None,
    json_out: bool,
) -> None:
    """Remove a target by university and optional department."""
    dept = _resolve_department_arg(department_arg, department_opt)
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.remove_target(university, dept), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    label = f"{university} / {dept}" if dept else university
    _stdout_console().print(f"[green]Removed target[/] {label}")


@targets.command("import")
@click.argument("path", required=False, default=None)
@_config_option
@_json_option
@click.pass_context
def targets_import(ctx: click.Context, path: str | None, config_path: str | None, json_out: bool) -> None:
    """Import targets from universities.xlsx (or PATH) into SQLite."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.import_targets_excel(path), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print(
        f"[green]Imported[/] {data.get('rows_read', 0)} row(s) from {data.get('path')} "
        f"(+{data.get('inserted', 0)} inserted, ~{data.get('updated', 0)} updated, {data.get('reset', 0)} reset)"
    )


@targets.command("export")
@click.argument("path", required=False, default=None)
@_config_option
@_json_option
@click.pass_context
def targets_export(ctx: click.Context, path: str | None, config_path: str | None, json_out: bool) -> None:
    """Export SQLite targets back to universities.xlsx (or PATH)."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.export_targets_excel(path), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print(f"[green]Exported[/] {data.get('count', 0)} target(s) to {data.get('path')}")


@targets.command("reset")
@click.option("-y", "--yes", is_flag=True, default=False, help="Skip confirmation prompt.")
@click.option("--no-sync", is_flag=True, default=False, help="Do not sync universities.xlsx after resetting.")
@_config_option
@_json_option
@click.pass_context
def targets_reset(
    ctx: click.Context,
    yes: bool,
    no_sync: bool,
    config_path: str | None,
    json_out: bool,
) -> None:
    """Reset all target statuses back to pending."""
    if not yes and not json_out:
        click.confirm("Reset all target statuses to pending?", abort=True)
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.reset_targets(sync_excel=not no_sync), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print(f"[yellow]Reset[/] {data.get('reset', 0)} target(s) to pending.")


@cli.command()
@_config_option
@click.option("--force", is_flag=True, default=False, help="Ignore page snapshot cache and re-scrape.")
@click.option("--retry-failed", is_flag=True, default=False, help="Include previously failed targets.")
@click.option("--no-sync", is_flag=True, default=False, help="Skip syncing universities.xlsx before/after run.")
@click.option("-v", "--verbose", is_flag=True, default=False, help="Show info-level logs on stderr.")
@click.option("--debug", is_flag=True, default=False, help="Write debug and LLM trace logs under data/logs/.")
@_json_option
@click.pass_context
def run(
    ctx: click.Context,
    config_path: str | None,
    force: bool,
    retry_failed: bool,
    no_sync: bool,
    verbose: bool,
    debug: bool,
    json_out: bool,
) -> None:
    """Run all runnable targets through discovery, extraction, and export."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, verbose=verbose, debug=debug, json_out=json_out)
    service = FScoutService(cfg_path)
    summary = _run_with_progress(
        lambda cb: service.run_foreground(
            force=force,
            clear_status=False,
            retry_failed=retry_failed,
            sync_excel=not no_sync,
            on_progress=cb,
        ),
        json_out=json_out,
        initial_label="Running scrape pipeline...",
    )
    if json_out:
        _emit_json({"success": True, "data": summary})
    else:
        _print_run_summary(summary)
    if int(summary.get("failed", 0)) > 0:
        sys.exit(1)


@cli.command("clear-and-run")
@_config_option
@click.option("--force", is_flag=True, default=False, help="Ignore page snapshot cache and re-scrape.")
@click.option("-y", "--yes", is_flag=True, default=False, help="Skip confirmation prompt.")
@click.option("--no-sync", is_flag=True, default=False, help="Skip syncing universities.xlsx before/after run.")
@click.option("-v", "--verbose", is_flag=True, default=False, help="Show info-level logs on stderr.")
@click.option("--debug", is_flag=True, default=False, help="Write debug and LLM trace logs under data/logs/.")
@_json_option
@click.pass_context
def clear_and_run(
    ctx: click.Context,
    config_path: str | None,
    force: bool,
    yes: bool,
    no_sync: bool,
    verbose: bool,
    debug: bool,
    json_out: bool,
) -> None:
    """Reset all target statuses to pending and run the full pipeline."""
    if not yes and not json_out:
        click.confirm("Reset all target statuses to pending and re-run?", abort=True)
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, verbose=verbose, debug=debug, json_out=json_out)
    service = FScoutService(cfg_path)
    summary = _run_with_progress(
        lambda cb: service.run_foreground(
            force=force,
            clear_status=True,
            sync_excel=not no_sync,
            on_progress=cb,
        ),
        json_out=json_out,
        initial_label="Clearing statuses and running pipeline...",
    )
    if json_out:
        _emit_json({"success": True, "data": summary})
    else:
        _print_run_summary(summary)
    if int(summary.get("failed", 0)) > 0:
        sys.exit(1)


@cli.command()
@click.argument("university", required=False, default=None)
@click.option("--link", default="", help="Optional university department directory URL.")
@click.option("--retry-failed", is_flag=True, default=False, help="Retry failed university-only targets.")
@click.option("--no-sync", is_flag=True, default=False, help="Skip syncing universities.xlsx.")
@_config_option
@click.option("-v", "--verbose", is_flag=True, default=False, help="Show info-level logs on stderr.")
@click.option("--debug", is_flag=True, default=False, help="Write debug and LLM trace logs under data/logs/.")
@_json_option
@click.pass_context
def discover(
    ctx: click.Context,
    university: str | None,
    link: str,
    retry_failed: bool,
    no_sync: bool,
    config_path: str | None,
    verbose: bool,
    debug: bool,
    json_out: bool,
) -> None:
    """Discover departments for one university or all pending university-only targets."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, verbose=verbose, debug=debug, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _run_with_progress(
        lambda cb: service.discover_departments(
            university,
            link=link,
            retry_failed=retry_failed,
            sync_excel=not no_sync,
            on_progress=cb,
        ),
        json_out=json_out,
        initial_label="Discovering departments...",
    )
    if json_out:
        _emit_json({"success": True, "data": data})
    else:
        console = _stdout_console()
        if "results" in data:
            for item in data.get("results", []):
                if item.get("error"):
                    console.print(f"[red]{item['university']}[/]: {item['error']}")
                else:
                    console.print(f"[green]{item['university']}[/]: {item.get('count', 0)} department(s)")
        else:
            console.print(f"[green]{data.get('university')}[/]: {data.get('count', 0)} department(s)")
            for dept in data.get("departments", []):
                console.print(f"  - {dept}")
    if int(data.get("failed", 0)) > 0:
        sys.exit(1)


@cli.command("url-only")
@_config_option
@click.option("--retry-failed", is_flag=True, default=False, help="Include failed department targets.")
@click.option("--no-sync", is_flag=True, default=False, help="Skip syncing universities.xlsx.")
@click.option("-v", "--verbose", is_flag=True, default=False, help="Show info-level logs on stderr.")
@click.option("--debug", is_flag=True, default=False, help="Write debug and LLM trace logs under data/logs/.")
@_json_option
@click.pass_context
def url_only(
    ctx: click.Context,
    config_path: str | None,
    retry_failed: bool,
    no_sync: bool,
    verbose: bool,
    debug: bool,
    json_out: bool,
) -> None:
    """Discover faculty listing URLs without extracting records."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, verbose=verbose, debug=debug, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _run_with_progress(
        lambda cb: service.discover_urls(
            retry_failed=retry_failed,
            sync_excel=not no_sync,
            on_progress=cb,
        ),
        json_out=json_out,
        initial_label="Discovering listing URLs...",
    )
    if json_out:
        _emit_json({"success": True, "data": data})
    else:
        console = _stdout_console()
        for item in data.get("results", []):
            label = f"{item.get('university')} / {item.get('department')}"
            if item.get("url"):
                console.print(f"[green]{label}[/]: {item['url']}")
            else:
                console.print(f"[red]{label}[/]: {item.get('error') or 'no URL found'}")
        console.print(
            f"URL discovery: {data.get('successful', 0)} ok, {data.get('failed', 0)} failed "
            f"(total {data.get('total', 0)})"
        )
    if int(data.get("failed", 0)) > 0:
        sys.exit(1)


@cli.command()
@_config_option
@_json_option
@click.pass_context
def status(ctx: click.Context, config_path: str | None, json_out: bool) -> None:
    """Show target status counts, active job, failed targets, and recent runs."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.get_status(), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return

    console = _stdout_console()
    stats = data.get("stats", {})
    console.print(
        f"Targets (total={stats.get('total', 0)}): "
        f"pending={stats.get('pending', 0)}, "
        f"url_found={stats.get('url_found', 0)}, "
        f"running={stats.get('running', 0)}, "
        f"completed={stats.get('completed', 0)}, "
        f"skipped={stats.get('skipped', 0)}, "
        f"failed={stats.get('failed', 0)}"
    )
    active = data.get("active_run")
    if active:
        console.print(
            f"[cyan]Active run:[/] {active.get('id')} ({active.get('status')}) "
            f"{active.get('done', 0)}/{active.get('total', 0)} — {active.get('message', '')}"
        )
    failed_details = data.get("failed_details", [])
    if failed_details:
        ftable = Table(title="Failed Targets")
        ftable.add_column("University")
        ftable.add_column("Department")
        ftable.add_column("Error")
        for f in failed_details:
            ftable.add_row(str(f.get("university", "")), str(f.get("department", "")), str(f.get("error", "")))
        console.print(ftable)


@cli.command()
@click.option("--university", default=None, help="Filter by university.")
@click.option("--department", default=None, help="Filter by department.")
@click.option("--include-removed", is_flag=True, default=False, help="Include records marked removed.")
@click.option("--limit", type=int, default=100, show_default=True, help="Maximum records to display.")
@click.option("--offset", type=int, default=0, show_default=True, help="Result offset.")
@_config_option
@_json_option
@click.pass_context
def results(
    ctx: click.Context,
    university: str | None,
    department: str | None,
    include_removed: bool,
    limit: int,
    offset: int,
    config_path: str | None,
    json_out: bool,
) -> None:
    """Query extracted faculty records."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(
        lambda: service.get_results(
            university=university,
            department=department,
            include_removed=include_removed,
            limit=limit,
            offset=offset,
        ),
        json_out=json_out,
    )
    if json_out:
        _emit_json({"success": True, "data": data})
        return

    console = _stdout_console()
    records = data.get("records", [])
    if not records:
        console.print(f"No records found (total={data.get('total', 0)}).")
        return
    cols = list(records[0].keys())
    table = Table(title=f"Faculty Records (showing {len(records)} of {data.get('total', 0)})")
    for col in cols:
        table.add_column(str(col))
    for row in records:
        table.add_row(*(str(row.get(c, "")) for c in cols))
    console.print(table)


@cli.command()
@click.option("--run-id", default=None, help="Filter change events by run ID.")
@click.option("--university", default=None, help="Filter change events by university.")
@click.option("--limit", type=int, default=200, show_default=True, help="Maximum events to return.")
@_config_option
@_json_option
@click.pass_context
def changes(
    ctx: click.Context,
    run_id: str | None,
    university: str | None,
    limit: int,
    config_path: str | None,
    json_out: bool,
) -> None:
    """Inspect faculty change audit events (added, updated, removed, reappeared)."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(
        lambda: service.get_changes(run_id=run_id, university=university, limit=limit),
        json_out=json_out,
    )
    if json_out:
        _emit_json({"success": True, "data": data})
        return

    console = _stdout_console()
    table = Table(title=f"Changes ({data.get('total', 0)})")
    table.add_column("Changed At")
    table.add_column("Run ID")
    table.add_column("Type")
    table.add_column("University")
    table.add_column("Department")
    table.add_column("Name")
    for ev in data.get("changes", []):
        table.add_row(
            str(ev.get("changed_at", "")),
            str(ev.get("run_id", "")),
            str(ev.get("change_type", "")),
            str(ev.get("university", "")),
            str(ev.get("department", "")),
            str(ev.get("display_name", "")),
        )
    console.print(table)


@cli.command()
@click.option(
    "--format",
    "-f",
    "fmt",
    type=click.Choice(["excel", "json", "csv"], case_sensitive=False),
    default="excel",
    show_default=True,
    help="Export format.",
)
@click.option("--output", "-o", "output_path", default=None, help="Output file path.")
@click.option("--include-changes", is_flag=True, default=False, help="Include Changes worksheet in Excel export.")
@click.option("--university", default=None, help="Filter exported records by university.")
@click.option("--department", default=None, help="Filter exported records by department.")
@_config_option
@_json_option
@click.pass_context
def export(
    ctx: click.Context,
    fmt: str,
    output_path: str | None,
    include_changes: bool,
    university: str | None,
    department: str | None,
    config_path: str | None,
    json_out: bool,
) -> None:
    """Export active faculty records to Excel, JSON, or CSV."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(
        lambda: service.export_results(
            fmt=fmt.lower(),
            output_path=output_path,
            include_changes=include_changes,
            university=university,
            department=department,
        ),
        json_out=json_out,
    )
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print(f"[green]{data['path']}[/] written ({data['count']} records).")


@cli.group()
def cache() -> None:
    """Inspect or clear SQLite page snapshots."""


@cache.command("stats")
@_config_option
@_json_option
@click.pass_context
def cache_stats(ctx: click.Context, config_path: str | None, json_out: bool) -> None:
    """Show cached snapshot count and compressed size."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.cache_stats(), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print(
        f"Snapshots: {data.get('snapshots', 0)} ({data.get('compressed_bytes', 0)} compressed bytes)"
    )


@cache.command("clear")
@_config_option
@_json_option
@click.pass_context
def cache_clear(ctx: click.Context, config_path: str | None, json_out: bool) -> None:
    """Delete all cached page snapshots."""
    cfg_path = _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.clear_cache(), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print(f"[yellow]Cleared[/] {data.get('cleared', 0)} cached snapshot(s).")


@cli.group()
def config() -> None:
    """Validate and inspect configuration."""


@config.command("validate")
@_config_option
@click.option("--path", "legacy_path", default=None, hidden=True, help="Deprecated alias for --config.")
@_json_option
@click.pass_context
def config_validate(
    ctx: click.Context,
    config_path: str | None,
    legacy_path: str | None,
    json_out: bool,
) -> None:
    """Validate config.yaml and schema.json."""
    cfg_path = legacy_path or _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.validate_config(), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print(
        f"[green]Config valid.[/] version={data.get('version')} "
        f"provider={data.get('llm_provider')} model={data.get('llm_model')} "
        f"columns={data.get('schema_columns')}"
    )


@config.command("show")
@_config_option
@click.option("--path", "legacy_path", default=None, hidden=True, help="Deprecated alias for --config.")
@_json_option
@click.pass_context
def config_show(
    ctx: click.Context,
    config_path: str | None,
    legacy_path: str | None,
    json_out: bool,
) -> None:
    """Show resolved config with secrets masked."""
    cfg_path = legacy_path or _resolve_config_path(ctx, config_path)
    _configure_cli_logging(cfg_path, json_out=json_out)
    service = FScoutService(cfg_path)
    data = _execute(lambda: service.show_config(), json_out=json_out)
    if json_out:
        _emit_json({"success": True, "data": data})
        return
    _stdout_console().print_json(json.dumps(data))


if __name__ == "__main__":
    cli()
