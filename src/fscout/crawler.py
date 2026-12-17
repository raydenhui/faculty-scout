"""Async web discovery, crawling, recursive subtree validation, and detail visiting."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import urljoin

from pydantic import BaseModel, ConfigDict, Field

from .config import AppConfig
from .extractor import (
    deduplicate_records,
    extract_detail_fields,
    extract_listing_page,
    normalize_record,
)
from .fetcher import FetcherProtocol, canonicalize_url, is_safe_url, same_site
from .html_cleaner import CleanedPage, chunk_dom_blocks, clean_html
from .llm import LLMClient, TruncationError
from .logging_config import get_logger
from .models import (
    CrawlOutcome,
    FacultyRecord,
    FetchResult,
    PageSnapshot,
    ProgressEvent,
    SearchResult,
    Target,
    utc_now_iso,
)
from .schema import ColumnDef, Schema
from .search import SearchProvider, is_blocked_domain
from .store import StateStore

_log = get_logger("crawler")

_MAX_CONSECUTIVE_DETAIL_ERRORS = 5


class _URLSelection(BaseModel):
    model_config = ConfigDict(extra="ignore")

    selected_url: str = ""
    reason: str = ""


class _DepartmentPageExtraction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    departments: list[str] = Field(default_factory=list)
    next_page_url: str = ""
    sub_page_urls: list[str] = Field(default_factory=list)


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


def _is_fetch_ok(res: FetchResult) -> bool:
    return (
        res.error is None
        and not res.blocked
        and res.status_code == 200
        and bool(res.html and res.html.strip())
    )


def _fetch_failure_reason(res: FetchResult) -> str:
    if res.error:
        return res.error
    if res.blocked:
        return f"Blocked: {res.block_reason or f'HTTP {res.status_code}'}"
    return f"HTTP {res.status_code}"


def _clean_department_name(raw: str) -> str:
    cleaned = " ".join(str(raw).split()).strip(" \t\r\n•·*-|,;:")
    return cleaned


def _filter_search_candidates(
    hits: list[SearchResult],
    *,
    excluded_canon_urls: set[str],
) -> list[SearchResult]:
    filtered: list[SearchResult] = []
    seen: set[str] = set(excluded_canon_urls)
    for hit in hits:
        url = (hit.url or "").strip()
        if not url or not is_safe_url(url) or is_blocked_domain(url):
            continue
        canon = canonicalize_url(url)
        if not canon or canon in seen:
            continue
        seen.add(canon)
        filtered.append(hit)
    return filtered


def _match_candidate_url(chosen: str, candidates: list[SearchResult]) -> str:
    raw = (chosen or "").strip()
    if not raw:
        return ""
    for cand in candidates:
        if cand.url.strip() == raw:
            return cand.url.strip()
    canon_chosen = canonicalize_url(raw)
    if not canon_chosen:
        return ""
    for cand in candidates:
        if canonicalize_url(cand.url) == canon_chosen:
            return cand.url.strip()
    return ""


async def _select_candidate_url_with_llm(
    llm: LLMClient,
    *,
    purpose: str,
    target_desc: str,
    candidates: list[SearchResult],
) -> str:
    lines: list[str] = []
    for idx, cand in enumerate(candidates, start=1):
        snippet = " ".join((cand.snippet or "").split())[:240]
        title = " ".join((cand.title or "").split())[:140]
        lines.append(f"{idx}. Title: {title}\n   URL: {cand.url}\n   Snippet: {snippet}")

    prompt = (
        f"Select the single best official {purpose} URL for: {target_desc}\n\n"
        "Candidates:\n"
        + "\n".join(lines)
        + "\n\nReturn selected_url set to the exact URL from the candidate list above, "
        "or '' if none of the candidates is suitable."
    )
    system = (
        "You choose the single most authoritative official university page URL strictly from the provided candidates. "
        "Never invent or modify URLs."
    )
    selection = await llm.complete_json(prompt, _URLSelection, system=system)
    return _match_candidate_url(selection.selected_url, candidates)


async def _select_and_verify_from_queries(
    *,
    queries: list[str],
    purpose: str,
    target_desc: str,
    llm: LLMClient,
    search: SearchProvider,
    fetcher: FetcherProtocol,
) -> tuple[str, FetchResult]:
    failed_canon_urls: set[str] = set()
    last_error = ""

    for query in queries:
        try:
            raw_hits = await search.search(query)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("Search query %r failed: %s", query, exc)
            last_error = f"Search failed: {exc}"
            continue

        candidates = _filter_search_candidates(raw_hits, excluded_canon_urls=failed_canon_urls)
        remaining = list(candidates)

        while remaining:
            try:
                chosen = await _select_candidate_url_with_llm(
                    llm,
                    purpose=purpose,
                    target_desc=target_desc,
                    candidates=remaining,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.warning("LLM URL selection failed for %s: %s", target_desc, exc)
                last_error = f"URL selection failed: {exc}"
                break

            if not chosen:
                last_error = "LLM did not select any valid candidate URL"
                break

            res = await fetcher.fetch(chosen)
            final_url = (res.final_url or chosen).strip()
            if (
                _is_fetch_ok(res)
                and is_safe_url(final_url)
                and not is_blocked_domain(final_url)
            ):
                return final_url, res

            last_error = _fetch_failure_reason(res)
            canon_chosen = canonicalize_url(chosen)
            failed_canon_urls.add(canon_chosen)
            remaining = [c for c in remaining if canonicalize_url(c.url) != canon_chosen]

    detail = f" ({last_error})" if last_error else ""
    raise RuntimeError(f"Could not find a fetchable {purpose} URL for {target_desc}{detail}")


async def _extract_department_page(
    llm: LLMClient,
    university: str,
    cleaned: CleanedPage,
    page_url: str,
) -> tuple[list[str], str, list[str]]:
    if not cleaned.html.strip() and not cleaned.text.strip():
        return [], "", []

    system = (
        "You extract official academic department, school, or faculty unit names from a university directory page. "
        "Exclude administrative offices (HR, IT, library, admissions, alumni, dining) and navigation chrome. "
        "Return pagination next_page_url and any A-Z/category sub_page_urls on the same directory."
    )

    async def _run_chunk(chunk_html: str, depth: int = 0) -> _DepartmentPageExtraction:
        prompt = (
            f"University: {university}\n"
            f"Page URL: {page_url}\n\n"
            "Extract all academic departments/schools listed on this HTML fragment, plus `next_page_url` "
            "(if a next page link exists, else '') and `sub_page_urls` (A-Z index or faculty sub-directory URLs).\n\n"
            f"HTML:\n{chunk_html}"
        )
        try:
            parsed = await llm.complete_json(prompt, _DepartmentPageExtraction, system=system)
            if isinstance(parsed, _DepartmentPageExtraction):
                return parsed
            return _DepartmentPageExtraction.model_validate(parsed)
        except asyncio.CancelledError:
            raise
        except TruncationError:
            if depth >= 6 or len(chunk_html) < 20:
                raise
            half = max(10, len(chunk_html) // 2)
            sub_chunks = chunk_dom_blocks(chunk_html, max_chars=half)
            if len(sub_chunks) <= 1 or max(len(s) for s in sub_chunks) >= len(chunk_html):
                lines = [ln for ln in chunk_html.splitlines() if ln.strip()]
                if len(lines) < 2:
                    raise
                mid = len(lines) // 2
                sub_chunks = ["\n".join(lines[:mid]), "\n".join(lines[mid:])]
            if len(sub_chunks) > 2:
                mid = len(sub_chunks) // 2
                sub_chunks = ["\n".join(sub_chunks[:mid]), "\n".join(sub_chunks[mid:])]

            results = await asyncio.gather(*(_run_chunk(sub, depth + 1) for sub in sub_chunks))
            depts: list[str] = []
            next_u = ""
            subs: list[str] = []
            for item in results:
                depts.extend(item.departments)
                if not next_u and item.next_page_url.strip():
                    next_u = item.next_page_url.strip()
                subs.extend(item.sub_page_urls)
            return _DepartmentPageExtraction(departments=depts, next_page_url=next_u, sub_page_urls=subs)

    chunks = chunk_dom_blocks(cleaned.html or cleaned.text, max_chars=12000)
    if not chunks:
        return [], "", []

    chunk_results = await asyncio.gather(*(_run_chunk(chunk) for chunk in chunks))
    departments: list[str] = []
    next_page_url = ""
    sub_page_urls: list[str] = []
    for res in chunk_results:
        departments.extend(res.departments)
        if not next_page_url and res.next_page_url.strip():
            next_page_url = res.next_page_url.strip()
        sub_page_urls.extend(res.sub_page_urls)
    return departments, next_page_url, sub_page_urls


def _resolve_nav_candidate(raw_url: str, base_url: str, root_url: str) -> str:
    candidate = (raw_url or "").strip()
    if not candidate or candidate.startswith("#"):
        return ""
    lower = candidate.lower()
    if lower.startswith(("javascript:", "vbscript:", "data:", "tel:", "mailto:")):
        return ""
    try:
        resolved = urljoin(base_url, candidate)
    except ValueError:
        return ""
    if not is_safe_url(resolved) or is_blocked_domain(resolved) or not same_site(root_url, resolved):
        return ""
    return resolved


async def discover_departments(
    university: str,
    *,
    llm: LLMClient,
    search: SearchProvider,
    fetcher: FetcherProtocol,
    link: str = "",
    max_pages: int = 30,
) -> tuple[list[str], str]:
    """Discover and deduplicate academic departments for a university."""
    uni = university.strip()
    if not uni:
        raise ValueError("university cannot be blank")

    effective_max_pages = max(1, max_pages)
    explicit_link = link.strip()

    if explicit_link:
        if not is_safe_url(explicit_link) or is_blocked_domain(explicit_link):
            raise RuntimeError(f"Unsafe or blocked department directory URL: {explicit_link}")
        root_res = await fetcher.fetch(explicit_link)
        resolved_url = (root_res.final_url or explicit_link).strip()
        if not _is_fetch_ok(root_res) or not is_safe_url(resolved_url) or is_blocked_domain(resolved_url):
            raise RuntimeError(
                f"Failed to fetch department directory URL {explicit_link}: {_fetch_failure_reason(root_res)}"
            )
    else:
        queries = [
            f"{uni} academic departments directory",
            f"{uni} faculties schools and departments",
        ]
        resolved_url, root_res = await _select_and_verify_from_queries(
            queries=queries,
            purpose="academic departments directory",
            target_desc=uni,
            llm=llm,
            search=search,
            fetcher=fetcher,
        )

    canon_root = canonicalize_url(resolved_url)
    visited: set[str] = {canon_root}
    queued: set[str] = {canon_root}
    if explicit_link:
        canon_explicit = canonicalize_url(explicit_link)
        visited.add(canon_explicit)
        queued.add(canon_explicit)

    queue: deque[str] = deque()
    departments: list[str] = []
    seen_depts_lower: set[str] = set()

    def _collect_depts(raw_depts: list[str]) -> None:
        for item in raw_depts:
            if not isinstance(item, str):
                continue
            cleaned_name = _clean_department_name(item)
            if not cleaned_name:
                continue
            key = cleaned_name.lower()
            if key not in seen_depts_lower:
                seen_depts_lower.add(key)
                departments.append(cleaned_name)

    def _enqueue_nav(base: str, next_pag: str, subs: list[str]) -> None:
        if next_pag:
            resolved_next = _resolve_nav_candidate(next_pag, base, resolved_url)
            if resolved_next:
                canon_next = canonicalize_url(resolved_next)
                if canon_next and canon_next not in queued:
                    queued.add(canon_next)
                    queue.appendleft(resolved_next)
        for sub in subs:
            if not isinstance(sub, str):
                continue
            resolved_sub = _resolve_nav_candidate(sub, base, resolved_url)
            if resolved_sub:
                canon_sub = canonicalize_url(resolved_sub)
                if canon_sub and canon_sub not in queued:
                    queued.add(canon_sub)
                    queue.append(resolved_sub)

    root_cleaned = clean_html(root_res.html, base_url=resolved_url)
    root_depts, root_next, root_subs = await _extract_department_page(llm, uni, root_cleaned, resolved_url)
    _collect_depts(root_depts)
    _enqueue_nav(resolved_url, root_next, root_subs)
    pages_processed = 1

    while queue and pages_processed < effective_max_pages:
        page_url = queue.popleft()
        canon_page = canonicalize_url(page_url)
        if not canon_page or canon_page in visited:
            continue
        if not is_safe_url(page_url) or is_blocked_domain(page_url) or not same_site(resolved_url, page_url):
            continue
        visited.add(canon_page)

        try:
            res = await fetcher.fetch(page_url)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("Department sub-page fetch failed (%s): %s", page_url, exc)
            continue

        final_url = (res.final_url or page_url).strip()
        if (
            not _is_fetch_ok(res)
            or not is_safe_url(final_url)
            or is_blocked_domain(final_url)
            or not same_site(resolved_url, final_url)
        ):
            _log.warning("Skipping unreachable department sub-page %s (%s)", page_url, _fetch_failure_reason(res))
            continue

        canon_final = canonicalize_url(final_url)
        if canon_final != canon_page and canon_final in visited:
            continue
        visited.add(canon_final)
        pages_processed += 1

        cleaned = clean_html(res.html, base_url=final_url)
        try:
            page_depts, next_pag, subs = await _extract_department_page(llm, uni, cleaned, final_url)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("Department extraction failed on sub-page %s: %s", final_url, exc)
            continue

        _collect_depts(page_depts)
        _enqueue_nav(final_url, next_pag, subs)

    return departments, resolved_url


async def discover_listing_url(
    university: str,
    department: str,
    *,
    llm: LLMClient,
    search: SearchProvider,
    fetcher: FetcherProtocol,
) -> str:
    """Discover and verify an HTTP-200 official faculty listing URL for `(university, department)`."""
    uni = university.strip()
    dept = department.strip()
    if not uni or not dept:
        raise ValueError("university and department are required for listing URL discovery")

    queries = [
        f"{uni} {dept} faculty directory",
        f"{uni} {dept} people faculty",
        f'"{uni}" "{dept}" faculty staff',
    ]
    resolved_url, _ = await _select_and_verify_from_queries(
        queries=queries,
        purpose="faculty listing",
        target_desc=f"{uni} / {dept}",
        llm=llm,
        search=search,
        fetcher=fetcher,
    )
    return resolved_url


async def check_subtree_unchanged(
    root_url: str,
    root_hash: str,
    schema_fp: str,
    store: StateStore,
    fetcher: FetcherProtocol,
) -> bool:
    """Recursively verify cached snapshots for `root_url` and all descendants against live pages."""
    canon_root = canonicalize_url(root_url)
    if not canon_root:
        return False

    root_snap = store.get_snapshot(canon_root)
    if root_snap is None:
        return False
    if root_snap.schema_fingerprint != schema_fp or root_snap.content_hash != root_hash:
        return False

    visited: set[str] = {canon_root}
    pending: deque[str] = deque(root_snap.subtree_urls)

    while pending:
        child_raw = pending.popleft()
        canon_child = canonicalize_url(child_raw)
        if not canon_child or canon_child in visited:
            continue
        visited.add(canon_child)

        if not is_safe_url(canon_child):
            return False

        child_snap = store.get_snapshot(canon_child)
        if child_snap is None or child_snap.schema_fingerprint != schema_fp:
            return False

        res = await fetcher.fetch(canon_child)
        if not _is_fetch_ok(res):
            return False

        final_url = (res.final_url or canon_child).strip()
        cleaned = clean_html(res.html, base_url=final_url)
        if cleaned.content_hash != child_snap.content_hash:
            return False

        pending.extend(child_snap.subtree_urls)

    return True


def _resolve_profile_url(raw_profile: Any, base_url: str) -> str:
    if not isinstance(raw_profile, str):
        return ""
    candidate = raw_profile.strip()
    if not candidate or candidate.startswith("#"):
        return ""
    lower = candidate.lower()
    if lower.startswith(("javascript:", "vbscript:", "data:", "tel:", "mailto:")):
        return ""
    try:
        return urljoin(base_url, candidate)
    except ValueError:
        return candidate


def _is_missing_field_value(col: ColumnDef, val: Any) -> bool:
    if val is None:
        return True
    return bool(col.required and isinstance(val, str) and val.strip() == "")


def _best_person_name(norm_data: dict[str, Any], schema: Schema) -> str:
    for candidate_key in ("English Full Name", "Name", "Full Name", "Chinese Full Name"):
        val = norm_data.get(candidate_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for col in schema.extracted_columns():
        val = norm_data.get(col.name)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _has_nonempty_extracted_data(norm_data: dict[str, Any], schema: Schema) -> bool:
    cols = schema.extracted_columns() or schema.extractable_columns()
    for col in cols:
        val = norm_data.get(col.name)
        if val is not None and not (isinstance(val, str) and val.strip() == ""):
            return True
    return False


async def crawl_department(
    target: Target,
    *,
    config: AppConfig,
    schema: Schema,
    store: StateStore,
    llm: LLMClient,
    search: SearchProvider,
    fetcher: FetcherProtocol,
    force: bool = False,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> CrawlOutcome:
    """Crawl, extract, visit detail profiles if needed, normalize, and deduplicate one department."""
    uni = target.university.strip()
    dept = target.department.strip()

    listing_url = target.effective_url
    if not listing_url:
        _emit_progress(
            on_progress,
            ProgressEvent(
                stage="url",
                university=uni,
                department=dept,
                message=f"Discovering listing URL for {uni} / {dept}",
            ),
        )
        try:
            listing_url = await discover_listing_url(
                uni,
                dept,
                llm=llm,
                search=search,
                fetcher=fetcher,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return CrawlOutcome(university=uni, department=dept, error=str(exc))

    if not is_safe_url(listing_url) or is_blocked_domain(listing_url):
        return CrawlOutcome(
            university=uni,
            department=dept,
            listing_url=listing_url,
            error=f"Unsafe or blocked listing URL: {listing_url}",
        )

    _emit_progress(
        on_progress,
        ProgressEvent(
            stage="scrape",
            university=uni,
            department=dept,
            message=f"Fetching {listing_url}",
        ),
    )
    root_res = await fetcher.fetch(listing_url, expand_dynamic=config.scraping.expand_dynamic_pages)
    effective_listing_url = (root_res.final_url or listing_url).strip()

    if (
        not _is_fetch_ok(root_res)
        or not is_safe_url(effective_listing_url)
        or is_blocked_domain(effective_listing_url)
    ):
        return CrawlOutcome(
            university=uni,
            department=dept,
            listing_url=effective_listing_url,
            error=f"Failed to fetch listing page: {_fetch_failure_reason(root_res)}",
        )

    root_cleaned = clean_html(root_res.html, base_url=effective_listing_url)
    schema_fp = schema.fingerprint()
    canon_root = canonicalize_url(effective_listing_url)

    if config.files.cache_enabled and not force:
        existing_records = store.query_records(uni, dept)
        if existing_records and await check_subtree_unchanged(
            canon_root,
            root_cleaned.content_hash,
            schema_fp,
            store,
            fetcher,
        ):
            return CrawlOutcome(
                university=uni,
                department=dept,
                listing_url=effective_listing_url,
                skipped=True,
                pages_crawled=1,
            )

    visited: set[str] = {canon_root}
    canon_initial = canonicalize_url(listing_url)
    if canon_initial:
        visited.add(canon_initial)
    queued: set[str] = set(visited)

    queue: deque[tuple[str, Literal["pagination", "child"], str]] = deque()
    snapshots_by_url: dict[str, PageSnapshot] = {}
    subtree_children: dict[str, list[str]] = {}
    warnings: list[str] = []
    raw_entries: list[tuple[dict[str, Any], str]] = []

    pages_crawled = 0
    pagination_count = 0
    child_count = 0
    pages_succeeded = 0
    any_page_error = False
    any_fetch_failure = False
    last_page_error = ""

    def _enqueue_from_extraction(
        current_url: str,
        current_canon: str,
        next_page_url: str,
        child_page_urls: list[str],
    ) -> None:
        if next_page_url and pagination_count < config.scraping.max_pagination_pages:
            resolved_next = _resolve_nav_candidate(next_page_url, current_url, effective_listing_url)
            if resolved_next:
                canon_next = canonicalize_url(resolved_next)
                if canon_next and canon_next not in queued:
                    queued.add(canon_next)
                    queue.appendleft((resolved_next, "pagination", current_canon))

        threshold = config.scraping.skip_children_if_records_ge
        skip_children = threshold > 0 and len(raw_entries) >= threshold
        if skip_children or child_count >= config.scraping.max_child_pages:
            return

        for raw_child in child_page_urls:
            resolved_child = _resolve_nav_candidate(raw_child, current_url, effective_listing_url)
            if not resolved_child:
                continue
            canon_child = canonicalize_url(resolved_child)
            if canon_child and canon_child not in queued:
                queued.add(canon_child)
                queue.append((resolved_child, "child", current_canon))

    # Process root page without double-fetching.
    pages_crawled += 1
    pagination_count += 1
    snapshots_by_url[canon_root] = PageSnapshot(
        url=canon_root,
        final_url=effective_listing_url,
        content_hash=root_cleaned.content_hash,
        html=root_res.html,
        subtree_urls=[],
        schema_fingerprint=schema_fp,
        fetched_at=utc_now_iso(),
    )

    root_extraction = await extract_listing_page(
        llm,
        root_res.html,
        schema,
        base_url=effective_listing_url,
        known_urls=list(visited),
        ancestor_urls=[],
    )
    warnings.extend(root_extraction.warnings)
    if root_extraction.page_error:
        any_page_error = True
        last_page_error = root_extraction.page_error
        warnings.append(root_extraction.page_error)
    else:
        pages_succeeded += 1

    for row in root_extraction.records:
        raw_entries.append((dict(row), effective_listing_url))

    _enqueue_from_extraction(
        effective_listing_url,
        canon_root,
        root_extraction.next_page_url,
        root_extraction.child_page_urls,
    )

    # Lazy traversal: pop one URL at a time and only fetch when popped.
    while queue:
        next_url, kind, parent_canon = queue.popleft()
        if kind == "pagination" and pagination_count >= config.scraping.max_pagination_pages:
            continue
        if kind == "child" and child_count >= config.scraping.max_child_pages:
            continue

        canon_url = canonicalize_url(next_url)
        if not canon_url or canon_url in visited:
            continue
        if (
            not is_safe_url(next_url)
            or is_blocked_domain(next_url)
            or not same_site(effective_listing_url, next_url)
        ):
            continue
        visited.add(canon_url)

        res = await fetcher.fetch(next_url, expand_dynamic=config.scraping.expand_dynamic_pages)
        final_url = (res.final_url or next_url).strip()
        if (
            not _is_fetch_ok(res)
            or not is_safe_url(final_url)
            or is_blocked_domain(final_url)
            or not same_site(effective_listing_url, final_url)
        ):
            any_fetch_failure = True
            warnings.append(f"Failed to fetch {next_url}: {_fetch_failure_reason(res)}")
            continue

        canon_final = canonicalize_url(final_url)
        if canon_final != canon_url and canon_final in visited:
            continue
        visited.add(canon_final)

        pages_crawled += 1
        if kind == "pagination":
            pagination_count += 1
        else:
            child_count += 1

        cleaned = clean_html(res.html, base_url=final_url)
        snapshots_by_url[canon_final] = PageSnapshot(
            url=canon_final,
            final_url=final_url,
            content_hash=cleaned.content_hash,
            html=res.html,
            subtree_urls=[],
            schema_fingerprint=schema_fp,
            fetched_at=utc_now_iso(),
        )
        parent_children = subtree_children.setdefault(parent_canon, [])
        if canon_final not in parent_children:
            parent_children.append(canon_final)

        extraction = await extract_listing_page(
            llm,
            res.html,
            schema,
            base_url=final_url,
            known_urls=list(visited),
            ancestor_urls=[effective_listing_url],
        )
        warnings.extend(extraction.warnings)
        if extraction.page_error:
            any_page_error = True
            last_page_error = extraction.page_error
            warnings.append(extraction.page_error)
        else:
            pages_succeeded += 1

        for row in extraction.records:
            raw_entries.append((dict(row), final_url))

        _enqueue_from_extraction(
            final_url,
            canon_final,
            extraction.next_page_url,
            extraction.child_page_urls,
        )

    for snap_url, snap in snapshots_by_url.items():
        snap.subtree_urls = list(subtree_children.get(snap_url, ()))

    if pages_succeeded == 0 and not raw_entries:
        return CrawlOutcome(
            university=uni,
            department=dept,
            listing_url=effective_listing_url,
            snapshots=list(snapshots_by_url.values()),
            warnings=warnings,
            error=last_page_error or "Listing extraction failed on all pages",
            pages_crawled=pages_crawled,
            confirmed_empty=False,
        )

    # First normalization pass (`none_on_invalid=True`) identifies missing/invalid fields for detail visits.
    extractable_cols = schema.extractable_columns()
    prepared_records: list[dict[str, Any]] = []
    for raw_row, src_url in raw_entries:
        profile_url = _resolve_profile_url(raw_row.get("profile_url"), src_url)
        norm_data, _ = normalize_record(
            raw_row,
            schema,
            university=uni,
            department=dept,
            listing_url=src_url,
            profile_url=profile_url,
            none_on_invalid=True,
        )
        missing_cols = [col for col in extractable_cols if _is_missing_field_value(col, norm_data.get(col.name))]
        prepared_records.append(
            {
                "raw": raw_row,
                "norm": norm_data,
                "missing_cols": missing_cols,
                "profile_url": profile_url,
                "source_url": src_url,
            }
        )

    to_visit = [
        item
        for item in prepared_records
        if item["missing_cols"]
        and item["profile_url"]
        and is_safe_url(item["profile_url"])
        and not is_blocked_domain(item["profile_url"])
        and same_site(effective_listing_url, item["profile_url"])
    ]

    detail_pages_visited = 0
    if to_visit:
        _emit_progress(
            on_progress,
            ProgressEvent(
                stage="detail",
                done=0,
                total=len(to_visit),
                university=uni,
                department=dept,
                message=f"Visiting {len(to_visit)} detail profile page(s)",
            ),
        )
        detail_sem = asyncio.Semaphore(max(1, config.scraping.max_detail_concurrency))
        consecutive_errors = 0
        circuit_aborted = False

        async def _visit_detail(item: dict[str, Any]) -> None:
            nonlocal detail_pages_visited, consecutive_errors, circuit_aborted
            if circuit_aborted:
                return
            async with detail_sem:
                if circuit_aborted:
                    return
                prof_url = str(item["profile_url"])
                detail_pages_visited += 1
                try:
                    detail_res = await fetcher.fetch(prof_url)
                    final_prof = (detail_res.final_url or prof_url).strip()
                    if (
                        not _is_fetch_ok(detail_res)
                        or not is_safe_url(final_prof)
                        or is_blocked_domain(final_prof)
                        or not same_site(effective_listing_url, final_prof)
                    ):
                        raise RuntimeError(_fetch_failure_reason(detail_res))

                    cleaned_detail = clean_html(detail_res.html, base_url=final_prof)
                    person_name = _best_person_name(item["norm"], schema)
                    extracted = await extract_detail_fields(
                        llm,
                        cleaned_detail,
                        item["missing_cols"],
                        person_name=person_name,
                    )
                    consecutive_errors = 0
                    raw_target = item["raw"]
                    for col in item["missing_cols"]:
                        val = extracted.get(col.name)
                        if val is not None:
                            raw_target[col.name] = val
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    consecutive_errors += 1
                    warnings.append(f"Detail fetch failed ({prof_url}): {exc}")
                    if consecutive_errors >= _MAX_CONSECUTIVE_DETAIL_ERRORS and not circuit_aborted:
                        circuit_aborted = True
                        msg = (
                            f"Detail visitor circuit breaker tripped after "
                            f"{consecutive_errors} consecutive errors"
                        )
                        _log.warning("%s (%s / %s)", msg, uni, dept)
                        warnings.append(msg)

        await asyncio.gather(*(_visit_detail(item) for item in to_visit))

    # Final normalization pass (`none_on_invalid=False`) + FacultyRecord conversion + dedup.
    faculty_records: list[FacultyRecord] = []
    for item in prepared_records:
        final_data, rec_warns = normalize_record(
            item["raw"],
            schema,
            university=uni,
            department=dept,
            listing_url=item["source_url"],
            profile_url=item["profile_url"],
            none_on_invalid=False,
        )
        if not _has_nonempty_extracted_data(final_data, schema):
            continue
        faculty_records.append(
            FacultyRecord(
                university=uni,
                department=dept,
                data=final_data,
                source_url=item["source_url"],
                profile_url=item["profile_url"],
                warnings=rec_warns,
            )
        )

    deduped = deduplicate_records(faculty_records, schema, scope=config.scraping.dedup_scope)
    confirmed_empty = (
        pages_succeeded >= 1
        and not any_page_error
        and not any_fetch_failure
        and len(deduped) == 0
    )

    return CrawlOutcome(
        university=uni,
        department=dept,
        listing_url=effective_listing_url,
        records=deduped,
        snapshots=list(snapshots_by_url.values()),
        skipped=False,
        confirmed_empty=confirmed_empty,
        warnings=warnings,
        error=None,
        pages_crawled=pages_crawled,
        detail_pages_visited=detail_pages_visited,
    )
