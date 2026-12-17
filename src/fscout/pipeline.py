"""Pure async scraping, discovery, and incremental persistence pipeline (no stdout I/O)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

from .config import AppConfig
from .crawler import crawl_department, discover_departments, discover_listing_url
from .excel import (
    export_faculty_excel,
    read_universities_excel,
    sync_universities_excel,
)
from .fetcher import Fetcher, FetcherProtocol
from .llm import LLMClient, create_llm_client
from .logging_config import FailureRecorder, get_logger
from .models import ProgressEvent, Target, TargetStatus, utc_now_iso
from .schema import Schema
from .search import SearchProvider, create_search_provider
from .store import StateStore

_log = get_logger("pipeline")


def _emit_progress(
    on_progress: Callable[[ProgressEvent], None] | None,
    event: ProgressEvent,
) -> None:
    if on_progress is None:
        return
    try:
        on_progress(event)
    except Exception as exc:
        _log.debug("Progress callback raised and was ignored: %s", exc)


async def _sync_excel_into_store(config: AppConfig, store: StateStore) -> None:
    if not config.input_excel_path.is_file():
        return
    rows = await asyncio.to_thread(read_universities_excel, config.input_excel_path)
    await asyncio.to_thread(store.sync_targets_from_rows, rows)


async def _sync_store_into_excel(config: AppConfig, store: StateStore) -> None:
    if not config.input_excel_path.is_file():
        return
    targets = await asyncio.to_thread(store.list_targets)
    await asyncio.to_thread(sync_universities_excel, config.input_excel_path, targets)


async def run_discover(
    config: AppConfig,
    store: StateStore,
    *,
    university: str | None = None,
    link: str = "",
    run_id: str | None = None,
    retry_failed: bool = False,
    sync_excel: bool = True,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    llm: LLMClient | None = None,
    search: SearchProvider | None = None,
    fetcher: FetcherProtocol | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Discover departments for runnable university-only targets or one explicit university."""
    active_run_id = run_id or uuid.uuid4().hex[:12]
    failure_recorder = FailureRecorder(config.logs_dir_path, active_run_id)

    if university is not None:
        uni_clean = university.strip()
        if not uni_clean:
            raise ValueError("university cannot be blank")
        existing = await asyncio.to_thread(store.get_target, uni_clean, "")
        if existing is None or (link.strip() and link.strip() != existing.link):
            existing = await asyncio.to_thread(store.upsert_target, uni_clean, "", link=link.strip())
        targets = [existing]
    else:
        if sync_excel:
            await _sync_excel_into_store(config, store)
        runnable = await asyncio.to_thread(store.list_runnable_targets, retry_failed=retry_failed)
        targets = [t for t in runnable if t.is_university_only]

    total = len(targets)
    results: list[dict[str, Any]] = []
    successful = 0
    failed = 0
    cancelled = False

    if total == 0:
        return {
            "run_id": active_run_id,
            "total": 0,
            "successful": 0,
            "failed": 0,
            "cancelled": False,
            "results": [],
            "failures_log": None,
        }

    created_fetcher: Fetcher | None = None
    active_fetcher: FetcherProtocol
    if fetcher is None:
        created_fetcher = Fetcher(config.scraping)
        active_fetcher = created_fetcher
    else:
        active_fetcher = fetcher

    active_llm = llm or create_llm_client(config.llm)
    active_search = search or create_search_provider(config.search)

    try:
        for idx, target in enumerate(targets, start=1):
            if cancel_check and cancel_check():
                cancelled = True
                break

            effective_link = link.strip() if (university is not None and link.strip()) else target.effective_url
            _emit_progress(
                on_progress,
                ProgressEvent(
                    run_id=active_run_id,
                    stage="discover",
                    done=idx - 1,
                    total=total,
                    university=target.university,
                    message=f"Discovering departments for {target.university}",
                ),
            )

            try:
                depts, resolved_url = await discover_departments(
                    target.university,
                    llm=active_llm,
                    search=active_search,
                    fetcher=active_fetcher,
                    link=effective_link,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = str(exc)
                await asyncio.to_thread(
                    store.update_target_status,
                    target.university,
                    "",
                    TargetStatus.FAILED,
                    reason[:300],
                    run_id=active_run_id,
                )
                failure_recorder.record(
                    stage="discover",
                    reason=reason,
                    university=target.university,
                    url=effective_link,
                )
                failed += 1
                results.append(
                    {
                        "university": target.university,
                        "departments": [],
                        "count": 0,
                        "discovered_url": "",
                        "error": reason,
                    }
                )
                continue

            if not depts:
                reason = "No departments discovered"
                await asyncio.to_thread(
                    store.update_target_status,
                    target.university,
                    "",
                    TargetStatus.FAILED,
                    reason,
                    discovered_url=resolved_url,
                    run_id=active_run_id,
                )
                failure_recorder.record(
                    stage="discover",
                    reason=reason,
                    university=target.university,
                    url=resolved_url,
                )
                failed += 1
                results.append(
                    {
                        "university": target.university,
                        "departments": [],
                        "count": 0,
                        "discovered_url": resolved_url,
                        "error": reason,
                    }
                )
                continue

            for dept in depts:
                await asyncio.to_thread(store.upsert_target, target.university, dept)

            await asyncio.to_thread(
                store.update_target_status,
                target.university,
                "",
                TargetStatus.COMPLETED,
                discovered_url=resolved_url,
                run_id=active_run_id,
            )
            successful += 1
            results.append(
                {
                    "university": target.university,
                    "departments": depts,
                    "count": len(depts),
                    "discovered_url": resolved_url,
                    "error": None,
                }
            )

        if sync_excel:
            await _sync_store_into_excel(config, store)

        _emit_progress(
            on_progress,
            ProgressEvent(
                run_id=active_run_id,
                stage="done",
                done=len(results),
                total=total,
                message=f"Department discovery finished ({successful} ok, {failed} failed)",
            ),
        )
    finally:
        if created_fetcher is not None:
            await created_fetcher.close()

    return {
        "run_id": active_run_id,
        "total": total,
        "successful": successful,
        "failed": failed,
        "cancelled": cancelled,
        "results": results,
        "failures_log": str(failure_recorder.path) if failure_recorder.count > 0 else None,
    }


async def run_url_discovery(
    config: AppConfig,
    store: StateStore,
    *,
    run_id: str | None = None,
    retry_failed: bool = False,
    sync_excel: bool = True,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    llm: LLMClient | None = None,
    search: SearchProvider | None = None,
    fetcher: FetcherProtocol | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Discover listing URLs for runnable department targets lacking a URL."""
    active_run_id = run_id or uuid.uuid4().hex[:12]
    failure_recorder = FailureRecorder(config.logs_dir_path, active_run_id)

    if sync_excel:
        await _sync_excel_into_store(config, store)

    runnable = await asyncio.to_thread(store.list_runnable_targets, retry_failed=retry_failed)
    targets = [t for t in runnable if not t.is_university_only and not t.effective_url]
    total = len(targets)

    if total == 0:
        return {
            "run_id": active_run_id,
            "total": 0,
            "successful": 0,
            "failed": 0,
            "cancelled": False,
            "results": [],
            "failures_log": None,
        }

    created_fetcher: Fetcher | None = None
    active_fetcher: FetcherProtocol
    if fetcher is None:
        created_fetcher = Fetcher(config.scraping)
        active_fetcher = created_fetcher
    else:
        active_fetcher = fetcher

    active_llm = llm or create_llm_client(config.llm)
    active_search = search or create_search_provider(config.search)

    sem = asyncio.Semaphore(max(1, config.scraping.max_concurrent_jobs))
    state_lock = asyncio.Lock()
    results: list[dict[str, Any]] = []
    done = 0
    successful = 0
    failed = 0
    cancelled = False

    async def _discover_one(target: Target) -> None:
        nonlocal done, successful, failed, cancelled
        if cancel_check and cancel_check():
            cancelled = True
            return
        async with sem:
            if cancel_check and cancel_check():
                cancelled = True
                return
            _emit_progress(
                on_progress,
                ProgressEvent(
                    run_id=active_run_id,
                    stage="url",
                    done=done,
                    total=total,
                    university=target.university,
                    department=target.department,
                    message=f"Discovering URL for {target.university} / {target.department}",
                ),
            )
            try:
                url = await discover_listing_url(
                    target.university,
                    target.department,
                    llm=active_llm,
                    search=active_search,
                    fetcher=active_fetcher,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = str(exc)
                await asyncio.to_thread(
                    store.update_target_status,
                    target.university,
                    target.department,
                    TargetStatus.FAILED,
                    reason[:300],
                    run_id=active_run_id,
                )
                failure_recorder.record(
                    stage="url",
                    reason=reason,
                    university=target.university,
                    department=target.department,
                )
                async with state_lock:
                    done += 1
                    failed += 1
                    results.append(
                        {
                            "university": target.university,
                            "department": target.department,
                            "url": None,
                            "error": reason,
                        }
                    )
                return

            await asyncio.to_thread(
                store.update_target_status,
                target.university,
                target.department,
                TargetStatus.URL_FOUND,
                discovered_url=url,
                run_id=active_run_id,
            )
            async with state_lock:
                done += 1
                successful += 1
                results.append(
                    {
                        "university": target.university,
                        "department": target.department,
                        "url": url,
                        "error": None,
                    }
                )

    try:
        await asyncio.gather(*(_discover_one(t) for t in targets))
        if sync_excel:
            await _sync_store_into_excel(config, store)

        _emit_progress(
            on_progress,
            ProgressEvent(
                run_id=active_run_id,
                stage="done",
                done=done,
                total=total,
                message=f"URL discovery finished ({successful} ok, {failed} failed)",
            ),
        )
    finally:
        if created_fetcher is not None:
            await created_fetcher.close()

    return {
        "run_id": active_run_id,
        "total": total,
        "successful": successful,
        "failed": failed,
        "cancelled": cancelled,
        "results": results,
        "failures_log": str(failure_recorder.path) if failure_recorder.count > 0 else None,
    }


async def run_pipeline(
    config: AppConfig,
    schema: Schema,
    store: StateStore,
    *,
    run_id: str | None = None,
    force: bool = False,
    clear_status: bool = False,
    retry_failed: bool = False,
    sync_excel: bool = True,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    llm: LLMClient | None = None,
    search: SearchProvider | None = None,
    fetcher: FetcherProtocol | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute full discovery -> scrape -> atomic SQLite commit -> Excel export pipeline."""
    active_run_id = run_id or uuid.uuid4().hex[:12]
    failure_recorder = FailureRecorder(config.logs_dir_path, active_run_id)

    if await asyncio.to_thread(store.get_run, active_run_id) is None:
        await asyncio.to_thread(
            store.create_run,
            active_run_id,
            "clear-and-run" if clear_status else "run",
            force=force,
            message="Starting pipeline",
        )

    if sync_excel:
        _emit_progress(
            on_progress,
            ProgressEvent(run_id=active_run_id, stage="sync", message="Syncing input Excel into store"),
        )
        await _sync_excel_into_store(config, store)

    if clear_status:
        await asyncio.to_thread(store.clear_all_statuses)

    created_fetcher: Fetcher | None = None
    active_fetcher: FetcherProtocol | None = fetcher
    active_llm: LLMClient | None = llm
    active_search: SearchProvider | None = search

    def _ensure_clients() -> tuple[LLMClient, SearchProvider, FetcherProtocol]:
        nonlocal created_fetcher, active_fetcher, active_llm, active_search
        if active_fetcher is None:
            created_fetcher = Fetcher(config.scraping)
            active_fetcher = created_fetcher
        if active_llm is None:
            active_llm = create_llm_client(config.llm)
        if active_search is None:
            active_search = create_search_provider(config.search)
        return active_llm, active_search, active_fetcher

    done = 0
    total = 0
    successful = 0
    failed = 0
    skipped = 0
    cancelled = False
    run_changes: dict[str, int] = {
        "added": 0,
        "updated": 0,
        "removed": 0,
        "reappeared": 0,
    }
    in_flight_prev_status: dict[tuple[str, str], TargetStatus] = {}
    state_lock = asyncio.Lock()

    try:
        # Phase 1: University-only department discovery
        if config.department.discovery_enabled:
            runnable_all = await asyncio.to_thread(store.list_runnable_targets, retry_failed=retry_failed)
            uni_targets = [t for t in runnable_all if t.is_university_only]
            if uni_targets:
                cur_llm, cur_search, cur_fetcher = _ensure_clients()
                for idx, uni_target in enumerate(uni_targets, start=1):
                    if cancel_check and cancel_check():
                        cancelled = True
                        break
                    _emit_progress(
                        on_progress,
                        ProgressEvent(
                            run_id=active_run_id,
                            stage="discover",
                            done=idx - 1,
                            total=len(uni_targets),
                            university=uni_target.university,
                            message=f"Discovering departments for {uni_target.university}",
                        ),
                    )
                    try:
                        depts, resolved_url = await discover_departments(
                            uni_target.university,
                            llm=cur_llm,
                            search=cur_search,
                            fetcher=cur_fetcher,
                            link=uni_target.effective_url,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        reason = str(exc)
                        await asyncio.to_thread(
                            store.update_target_status,
                            uni_target.university,
                            "",
                            TargetStatus.FAILED,
                            reason[:300],
                            run_id=active_run_id,
                        )
                        failure_recorder.record(
                            stage="discover",
                            reason=reason,
                            university=uni_target.university,
                            url=uni_target.effective_url,
                        )
                        continue

                    if depts:
                        for dept in depts:
                            await asyncio.to_thread(store.upsert_target, uni_target.university, dept)
                        await asyncio.to_thread(
                            store.update_target_status,
                            uni_target.university,
                            "",
                            TargetStatus.COMPLETED,
                            discovered_url=resolved_url,
                            run_id=active_run_id,
                        )
                    else:
                        reason = "No departments discovered"
                        await asyncio.to_thread(
                            store.update_target_status,
                            uni_target.university,
                            "",
                            TargetStatus.FAILED,
                            reason,
                            discovered_url=resolved_url,
                            run_id=active_run_id,
                        )
                        failure_recorder.record(
                            stage="discover",
                            reason=reason,
                            university=uni_target.university,
                            url=resolved_url,
                        )

        # Phase 2: Scrape runnable department targets
        if not cancelled:
            runnable_after_disc = await asyncio.to_thread(
                store.list_runnable_targets,
                retry_failed=retry_failed,
            )
            dept_targets = [t for t in runnable_after_disc if not t.is_university_only]
            total = len(dept_targets)
            await asyncio.to_thread(
                store.update_run,
                active_run_id,
                total=total,
                done=0,
                message=f"Scraping {total} department target(s)",
            )

            if dept_targets:
                cur_llm, cur_search, cur_fetcher = _ensure_clients()
                sem = asyncio.Semaphore(max(1, config.scraping.max_concurrent_jobs))

                async def _process_target(target: Target) -> None:
                    nonlocal done, successful, failed, skipped, cancelled
                    if cancel_check and cancel_check():
                        cancelled = True
                        return

                    async with sem:
                        if cancel_check and cancel_check():
                            cancelled = True
                            return

                        target_key = (target.university, target.department)
                        in_flight_prev_status[target_key] = target.status
                        await asyncio.to_thread(
                            store.update_target_status,
                            target.university,
                            target.department,
                            TargetStatus.RUNNING,
                            run_id=active_run_id,
                        )
                        _emit_progress(
                            on_progress,
                            ProgressEvent(
                                run_id=active_run_id,
                                stage="scrape",
                                done=done,
                                total=total,
                                university=target.university,
                                department=target.department,
                                message=f"Scraping {target.university} / {target.department}",
                            ),
                        )

                        try:
                            outcome = await crawl_department(
                                target,
                                config=config,
                                schema=schema,
                                store=store,
                                llm=cur_llm,
                                search=cur_search,
                                fetcher=cur_fetcher,
                                force=force,
                                on_progress=on_progress,
                            )
                        except asyncio.CancelledError:
                            prev = in_flight_prev_status.pop(target_key, TargetStatus.PENDING)
                            store.update_target_status(
                                target.university,
                                target.department,
                                prev,
                                target.status_detail,
                            )
                            raise
                        except Exception as exc:
                            in_flight_prev_status.pop(target_key, None)
                            reason = str(exc)
                            await asyncio.to_thread(
                                store.update_target_status,
                                target.university,
                                target.department,
                                TargetStatus.FAILED,
                                reason[:300],
                                run_id=active_run_id,
                            )
                            failure_recorder.record(
                                stage="scrape",
                                reason=reason,
                                university=target.university,
                                department=target.department,
                                url=target.effective_url,
                            )
                            async with state_lock:
                                done += 1
                                failed += 1
                                await asyncio.to_thread(
                                    store.update_run,
                                    active_run_id,
                                    done=done,
                                    successful=successful,
                                    failed=failed,
                                    skipped=skipped,
                                    message=f"Processed {done}/{total}",
                                )
                            return

                        in_flight_prev_status.pop(target_key, None)

                        if outcome.skipped:
                            await asyncio.to_thread(
                                store.commit_target_extraction,
                                active_run_id,
                                target.university,
                                target.department,
                                [],
                                [],
                                listing_url=outcome.listing_url,
                                mark_skipped=True,
                            )
                            async with state_lock:
                                done += 1
                                skipped += 1
                                await asyncio.to_thread(
                                    store.update_run,
                                    active_run_id,
                                    done=done,
                                    successful=successful,
                                    failed=failed,
                                    skipped=skipped,
                                    message=f"Skipped {target.university} / {target.department}",
                                )
                            return

                        if outcome.error:
                            await asyncio.to_thread(
                                store.update_target_status,
                                target.university,
                                target.department,
                                TargetStatus.FAILED,
                                outcome.error[:300],
                                discovered_url=outcome.listing_url or None,
                                run_id=active_run_id,
                            )
                            failure_recorder.record(
                                stage="scrape",
                                reason=outcome.error,
                                university=target.university,
                                department=target.department,
                                url=outcome.listing_url,
                            )
                            async with state_lock:
                                done += 1
                                failed += 1
                                await asyncio.to_thread(
                                    store.update_run,
                                    active_run_id,
                                    done=done,
                                    successful=successful,
                                    failed=failed,
                                    skipped=skipped,
                                    message=f"Failed {target.university} / {target.department}",
                                )
                            return

                        if len(outcome.records) == 0 and not outcome.confirmed_empty:
                            existing_active = await asyncio.to_thread(
                                store.query_records,
                                target.university,
                                target.department,
                            )
                            if existing_active:
                                reason = "0 records extracted while active records exist"
                                await asyncio.to_thread(
                                    store.update_target_status,
                                    target.university,
                                    target.department,
                                    TargetStatus.FAILED,
                                    reason,
                                    discovered_url=outcome.listing_url or None,
                                    run_id=active_run_id,
                                )
                                failure_recorder.record(
                                    stage="scrape",
                                    reason=reason,
                                    university=target.university,
                                    department=target.department,
                                    url=outcome.listing_url,
                                )
                                async with state_lock:
                                    done += 1
                                    failed += 1
                                    await asyncio.to_thread(
                                        store.update_run,
                                        active_run_id,
                                        done=done,
                                        successful=successful,
                                        failed=failed,
                                        skipped=skipped,
                                        message=f"Failed {target.university} / {target.department}",
                                    )
                                return

                        events = await asyncio.to_thread(
                            store.commit_target_extraction,
                            active_run_id,
                            target.university,
                            target.department,
                            outcome.records,
                            outcome.snapshots,
                            listing_url=outcome.listing_url,
                            confirmed_empty=outcome.confirmed_empty,
                        )
                        async with state_lock:
                            for ev in events:
                                run_changes[ev.change_type] = run_changes.get(ev.change_type, 0) + 1
                            done += 1
                            successful += 1
                            await asyncio.to_thread(
                                store.update_run,
                                active_run_id,
                                done=done,
                                successful=successful,
                                failed=failed,
                                skipped=skipped,
                                message=f"Scraped {target.university} / {target.department} ({len(outcome.records)})",
                            )

                await asyncio.gather(*(_process_target(t) for t in dept_targets))

        # Final export & Excel sync
        _emit_progress(
            on_progress,
            ProgressEvent(
                run_id=active_run_id,
                stage="export",
                done=done,
                total=total,
                message="Exporting active records to Excel",
            ),
        )
        active_records = await asyncio.to_thread(store.query_records)
        await asyncio.to_thread(
            export_faculty_excel,
            config.output_excel_path,
            active_records,
            schema,
        )
        if sync_excel:
            await _sync_store_into_excel(config, store)

        summary: dict[str, Any] = {
            "run_id": active_run_id,
            "total": total,
            "successful": successful,
            "failed": failed,
            "skipped": skipped,
            "cancelled": cancelled,
            "changes": dict(run_changes),
            "failures_log": str(failure_recorder.path) if failure_recorder.count > 0 else None,
        }
        await asyncio.to_thread(
            store.update_run,
            active_run_id,
            status="stopped" if cancelled else "completed",
            total=total,
            done=done,
            successful=successful,
            failed=failed,
            skipped=skipped,
            summary=summary,
            finished_at=utc_now_iso(),
            message="Stopped" if cancelled else "Completed",
        )
        _emit_progress(
            on_progress,
            ProgressEvent(
                run_id=active_run_id,
                stage="done",
                done=done,
                total=total,
                message="Stopped" if cancelled else "Completed",
            ),
        )
        return summary

    except asyncio.CancelledError:
        for (uni, dept), prev_status in list(in_flight_prev_status.items()):
            store.update_target_status(uni, dept, prev_status)
        in_flight_prev_status.clear()

        partial_summary: dict[str, Any] = {
            "run_id": active_run_id,
            "total": total,
            "successful": successful,
            "failed": failed,
            "skipped": skipped,
            "cancelled": True,
            "changes": dict(run_changes),
            "failures_log": str(failure_recorder.path) if failure_recorder.count > 0 else None,
        }
        store.update_run(
            active_run_id,
            status="stopped",
            total=total,
            done=done,
            successful=successful,
            failed=failed,
            skipped=skipped,
            summary=partial_summary,
            finished_at=utc_now_iso(),
            message="Stopped",
        )
        raise
    except Exception as exc:
        store.update_run(
            active_run_id,
            status="failed",
            total=total,
            done=done,
            successful=successful,
            failed=failed,
            skipped=skipped,
            error=str(exc),
            finished_at=utc_now_iso(),
            message=f"Failed: {exc}",
        )
        raise
    finally:
        if created_fetcher is not None:
            await created_fetcher.close()
