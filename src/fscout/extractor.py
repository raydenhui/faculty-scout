"""Hybrid DOM + structured-output extraction, normalization, and deduplication engine."""

from __future__ import annotations

import asyncio
import hashlib
import json
import keyword
import re
from typing import Any, Literal
from urllib.parse import unquote, urljoin

import soupsieve
from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator

from .config import DedupScope
from .html_cleaner import (
    CleanedPage,
    chunk_dom_blocks,
    clean_html,
    detect_repeating_containers,
    extract_visible_text,
)
from .llm import TruncationError
from .logging_config import get_logger
from .models import FacultyRecord
from .schema import ColumnDef, Schema, validate_value

_log = get_logger("extractor")

_BASE_MODEL_ATTRS = frozenset(dir(BaseModel))
_SKIP_NAV_PREFIXES = ("javascript:", "vbscript:", "data:", "tel:", "mailto:")
_NEXT_TEXT_RE = re.compile(r"^(?:next(?:\s+page)?|›|»|>|→|下一页|下頁)$", re.IGNORECASE)
_CHILD_QUERY_RE = re.compile(r"(?:^|[?&])(?:page|p|pg|letter|alpha|group|cat|type|filter)=", re.IGNORECASE)
_CHILD_TEXT_RE = re.compile(
    r"^(?:[A-Z]|all\s+faculty|faculty|adjunct|emeritus|lecturers?|instructors?|research(?:ers)?|visiting|affiliated)$",
    re.IGNORECASE,
)

_TIER1_SYSTEM_PROMPT = (
    "You are an HTML DOM extraction planner. Given 3 sample item HTML elements from a repeating "
    "faculty directory container and a list of target schema columns, produce a CSSExtractionPlan "
    "with CSS selectors relative to each item element."
)

_TIER2_SYSTEM_PROMPT = (
    "You are an academic faculty directory extractor. Extract ONLY faculty / teaching / research "
    "members (professors, lecturers, research faculty, etc.). Exclude administrative/IT staff, "
    "PhD/graduate/undergraduate students, and alumni unless the schema explicitly requests them. "
    "Preserve both English names and CJK (Chinese/Japanese/Korean) names accurately. "
    "Distinguish null (field absent on the page) from empty string '' (explicitly blank). "
    "Never invent or guess emails or URLs."
)


class CSSFieldRule(BaseModel):
    """Deterministic CSS extraction rule for a single schema column within a repeating item."""

    model_config = ConfigDict(extra="forbid")

    selector: str
    attr: Literal["text", "href", "mailto", "src", "aria-label", "data-email"] = "text"
    regex: str | None = None


class CSSExtractionPlan(BaseModel):
    """DOM extraction plan generated for a repeating faculty listing container."""

    model_config = ConfigDict(extra="forbid")

    item_selector: str
    profile_url_selector: str = ""
    fields: dict[str, CSSFieldRule] = Field(default_factory=dict)
    next_page_selector: str = ""


class PageExtractionResult(BaseModel):
    """Extracted faculty records and navigation links discovered on a listing page."""

    model_config = ConfigDict(extra="forbid")

    records: list[dict[str, Any]] = Field(default_factory=list)
    next_page_url: str = ""
    child_page_urls: list[str] = Field(default_factory=list)
    used_css_plan: bool = False
    warnings: list[str] = Field(default_factory=list)
    page_error: str = ""


def _safe_urljoin(base_url: str, ref: str) -> str:
    cleaned_ref = ref.strip()
    if not cleaned_ref:
        return ""
    if not base_url.strip():
        return cleaned_ref
    try:
        return urljoin(base_url.strip(), cleaned_ref)
    except ValueError:
        return cleaned_ref


def _sanitize_field_name(name: str, index: int, used: set[str], *, reserve_profile_url: bool) -> str:
    base = re.sub(r"[^A-Za-z0-9_]", "_", name).strip("_").lower()
    if (
        not base
        or base[0].isdigit()
        or base.startswith("_")
        or keyword.iskeyword(base)
        or base in _BASE_MODEL_ATTRS
    ):
        base = f"col_{base}" if base and not base.startswith("_") else f"col_{index}"
    if reserve_profile_url and base == "profile_url" and name != "profile_url":
        base = f"col_{base}"

    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


class _DynamicRecordBase(BaseModel):
    """Base for dynamically generated record models that coerces non-str LLM field values."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _coerce_raw_fields(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        out: dict[str, Any] = {}
        for k, v in value.items():
            if v is None or isinstance(v, str):
                out[k] = v
            elif isinstance(v, (list, tuple, set)):
                parts = [str(item).strip() for item in v if item is not None and str(item).strip()]
                out[k] = ", ".join(parts)
            elif isinstance(v, dict):
                out[k] = json.dumps(v, ensure_ascii=False, sort_keys=True)
            else:
                out[k] = str(v)
        return out


def build_record_model(columns: list[ColumnDef], *, include_profile_url: bool = True) -> type[BaseModel]:
    """Build a dynamic Pydantic model using schema column names as aliases for structured output."""
    has_exact_profile_url = any(col.name == "profile_url" for col in columns)
    used_names: set[str] = set()
    if include_profile_url and not has_exact_profile_url:
        used_names.add("profile_url")

    field_defs: dict[str, Any] = {}
    for idx, col in enumerate(columns):
        py_name = _sanitize_field_name(
            col.name,
            idx,
            used_names,
            reserve_profile_url=include_profile_url and not has_exact_profile_url,
        )
        desc_parts: list[str] = []
        if col.hint:
            desc_parts.append(col.hint.strip())
        if col.required:
            desc_parts.append("(required)")
        description = " ".join(desc_parts) if desc_parts else col.name
        field_defs[py_name] = (
            str | None,
            Field(default=None, alias=col.name, description=description),
        )

    if include_profile_url and not has_exact_profile_url:
        field_defs["profile_url"] = (
            str | None,
            Field(
                default=None,
                description="Full or relative URL to this person's individual profile page, or null if none.",
            ),
        )

    return create_model("ExtractedFacultyRecord", __base__=_DynamicRecordBase, **field_defs)


def _select_one_in_item(item: Tag, selector: str) -> Tag | None:
    sel = selector.strip()
    if sel in ("", ".", ":scope"):
        return item
    try:
        found = item.select_one(sel)
    except Exception:
        return None
    if isinstance(found, Tag):
        return found
    try:
        if soupsieve.match(sel, item):
            return item
    except Exception:
        return None
    return None


def _extract_mailto_from_tag(target: Tag) -> str:
    href = target.get("href")
    if isinstance(href, str) and href.strip().lower().startswith("mailto:"):
        raw_addr = href.strip()[7:].split("?", 1)[0]
        return unquote(raw_addr).strip()

    nested = target.select_one("a[href^='mailto:' i]")
    if isinstance(nested, Tag):
        nested_href = nested.get("href")
        if isinstance(nested_href, str) and nested_href.strip().lower().startswith("mailto:"):
            raw_addr = nested_href.strip()[7:].split("?", 1)[0]
            return unquote(raw_addr).strip()

    for attr_name in ("data-email", "data-mail"):
        attr_val = target.get(attr_name)
        if isinstance(attr_val, str) and attr_val.strip():
            return attr_val.strip()
    return ""


def _extract_rule_value(item: Tag, rule: CSSFieldRule, base_url: str) -> str:
    target = _select_one_in_item(item, rule.selector)
    if target is None:
        return ""

    value = ""
    if rule.attr == "text":
        value = extract_visible_text(target)
    elif rule.attr == "href":
        raw_href = target.get("href")
        if isinstance(raw_href, str):
            href = raw_href.strip()
            if href and not href.startswith("#") and not href.lower().startswith(("javascript:", "vbscript:", "data:")):
                value = _safe_urljoin(base_url, href) if not href.lower().startswith("mailto:") else href
    elif rule.attr == "mailto":
        value = _extract_mailto_from_tag(target)
    elif rule.attr == "src":
        raw_src = target.get("src")
        src = raw_src.strip() if isinstance(raw_src, str) else ""
        data_src = target.get("data-src")
        if (not src or src.lower().startswith("data:")) and isinstance(data_src, str):
            src = data_src.strip()
        if src and not src.startswith("#") and not src.lower().startswith(("javascript:", "vbscript:", "data:")):
            value = _safe_urljoin(base_url, src)
    elif rule.attr == "aria-label":
        raw_label = target.get("aria-label")
        if isinstance(raw_label, str):
            value = raw_label.strip()
    elif rule.attr == "data-email":
        for attr_name in ("data-email", "data-mail"):
            attr_val = target.get(attr_name)
            if isinstance(attr_val, str) and attr_val.strip():
                value = attr_val.strip()
                break

    if rule.regex:
        try:
            pattern = re.compile(rule.regex)
        except re.error:
            return ""
        match = pattern.search(value)
        if match is None:
            return ""
        value = (match.group(1) or "").strip() if match.lastindex and match.lastindex >= 1 else match.group(0).strip()

    return value.strip()


def apply_css_plan(raw_or_cleaned_html: str, plan: CSSExtractionPlan, base_url: str = "") -> list[dict[str, Any]]:
    """Run deterministic BeautifulSoup CSS extraction across all matched items."""
    if not raw_or_cleaned_html.strip() or not plan.item_selector.strip():
        return []

    soup = BeautifulSoup(raw_or_cleaned_html, "lxml")
    try:
        items = [el for el in soup.select(plan.item_selector) if isinstance(el, Tag)]
    except Exception:
        return []

    records: list[dict[str, Any]] = []
    for item in items:
        row: dict[str, Any] = {}
        for col_name, rule in plan.fields.items():
            row[col_name] = _extract_rule_value(item, rule, base_url)

        if plan.profile_url_selector.strip() and not str(row.get("profile_url") or "").strip():
            prof_tag = _select_one_in_item(item, plan.profile_url_selector)
            if prof_tag is not None:
                raw_href = prof_tag.get("href")
                if isinstance(raw_href, str):
                    href = raw_href.strip()
                    if href and not href.startswith("#") and not href.lower().startswith(_SKIP_NAV_PREFIXES):
                        row["profile_url"] = _safe_urljoin(base_url, href)

        if any(str(v).strip() for v in row.values()):
            records.append(row)

    return records


def verify_css_plan(records: list[dict[str, Any]], expected_count: int, schema: Schema) -> tuple[bool, str]:
    """Verify CSS-extracted row count and required schema column coverage."""
    min_count = max(3, int(expected_count * 0.7))
    if len(records) < min_count:
        return False, f"extracted {len(records)} records < minimum {min_count} (expected ~{expected_count})"

    required_cols = [c.name for c in schema.extractable_columns() if c.required]
    if required_cols:
        for col_name in required_cols:
            populated = sum(
                1 for rec in records if str(rec.get(col_name) if rec.get(col_name) is not None else "").strip() != ""
            )
            if populated / len(records) < 0.6:
                return False, f"required column {col_name!r} populated in {populated}/{len(records)} (< 60%)"
        return True, ""

    extractable_names = [c.name for c in schema.extractable_columns()]
    if extractable_names:
        any_populated = sum(
            1
            for rec in records
            if any(str(rec.get(c) if rec.get(c) is not None else "").strip() != "" for c in extractable_names)
        )
        if any_populated / len(records) < 0.6:
            return False, f"only {any_populated}/{len(records)} records have populated extractable fields (< 60%)"

    return True, ""


def _filter_nav_url(raw_url: str, base_url: str, skip_urls: set[str]) -> str:
    candidate = raw_url.strip()
    if not candidate or candidate.startswith("#") or candidate.lower().startswith(_SKIP_NAV_PREFIXES):
        return ""
    resolved = _safe_urljoin(base_url, candidate)
    if not resolved or resolved in skip_urls:
        return ""
    return resolved


def _extract_dom_nav_links(
    raw_html: str,
    *,
    base_url: str,
    skip_urls: set[str],
    profile_urls: set[str],
    next_page_selector: str = "",
) -> tuple[str, list[str]]:
    soup = BeautifulSoup(raw_html, "lxml")
    next_page_url = ""

    if next_page_selector.strip():
        try:
            next_el = soup.select_one(next_page_selector)
        except Exception:
            next_el = None
        if isinstance(next_el, Tag):
            href = next_el.get("href")
            if isinstance(href, str):
                next_page_url = _filter_nav_url(href, base_url, skip_urls)

    if not next_page_url:
        for selector in ("a[rel='next']", "li.next > a", "a.next", ".pagination a", ".pager a"):
            try:
                matches = soup.select(selector)
            except Exception:
                continue
            for anchor in matches:
                if not isinstance(anchor, Tag):
                    continue
                href = anchor.get("href")
                if not isinstance(href, str):
                    continue
                anchor_text = anchor.get_text(" ", strip=True)
                is_rel_next = selector in ("a[rel='next']", "li.next > a", "a.next")
                if is_rel_next or _NEXT_TEXT_RE.match(anchor_text):
                    candidate = _filter_nav_url(href, base_url, skip_urls)
                    if candidate:
                        next_page_url = candidate
                        break
            if next_page_url:
                break

    if not next_page_url:
        for anchor in soup.find_all("a"):
            href = anchor.get("href")
            if not isinstance(href, str):
                continue
            if _NEXT_TEXT_RE.match(anchor.get_text(" ", strip=True)):
                candidate = _filter_nav_url(href, base_url, skip_urls)
                if candidate:
                    next_page_url = candidate
                    break

    child_urls: list[str] = []
    seen_children: set[str] = set()
    for anchor in soup.find_all("a"):
        href = anchor.get("href")
        if not isinstance(href, str):
            continue
        candidate = _filter_nav_url(href, base_url, skip_urls)
        if not candidate or candidate == next_page_url or candidate in profile_urls or candidate in seen_children:
            continue
        # Avoid site-wide top header/footer nav noise unless inside pagination/filter wrapper
        in_chrome = any(p.name in ("header", "footer") for p in anchor.parents)
        if in_chrome:
            continue
        in_nav = any(p.name == "nav" for p in anchor.parents)
        anchor_text = anchor.get_text(" ", strip=True)
        is_pag_or_alpha = bool(_CHILD_QUERY_RE.search(candidate)) or "/page/" in candidate.lower()
        is_group_link = (not in_nav) and bool(_CHILD_TEXT_RE.match(anchor_text))
        if is_pag_or_alpha or is_group_link:
            seen_children.add(candidate)
            child_urls.append(candidate)

    return next_page_url, child_urls


def _format_schema_prompt(columns: list[ColumnDef]) -> str:
    lines: list[str] = []
    for col in columns:
        req = " [REQUIRED]" if col.required else ""
        hint = f" — {col.hint}" if col.hint else ""
        lines.append(f"- {col.name}{req}{hint}")
    return "\n".join(lines)


def _build_tier1_prompt(
    columns: list[ColumnDef],
    *,
    container_selector: str,
    item_selector: str,
    item_count: int,
    samples: list[str],
    base_url: str,
) -> str:
    sample_block = "\n\n".join(f"--- Sample Item {i + 1} ---\n{html}" for i, html in enumerate(samples[:3]))
    return (
        f"Base URL: {base_url or '(unknown)'}\n"
        f"Detected Container Selector: {container_selector}\n"
        f"Detected Item Selector: {item_selector} (matches {item_count} items)\n\n"
        f"Target Schema Columns:\n{_format_schema_prompt(columns)}\n\n"
        "Return a CSSExtractionPlan with:\n"
        "- item_selector: use the detected item selector (or refine if needed) matching each faculty entry.\n"
        "- profile_url_selector: CSS selector relative to each item for the faculty member's profile link "
        "(or '' if none).\n"
        "- fields: mapping from exact schema column name to CSSFieldRule "
        "{selector, attr ('text'|'href'|'mailto'|'src'|'aria-label'|'data-email'), regex}.\n"
        "- next_page_selector: CSS selector for the 'Next page' link if visible, else ''.\n\n"
        f"{sample_block}"
    )


def _build_tier2_prompt(
    chunk_html: str,
    columns: list[ColumnDef],
    *,
    base_url: str,
    known_urls: list[str],
    ancestor_urls: list[str],
) -> str:
    skip_note = ""
    combined_known = [u for u in [*known_urls, *ancestor_urls] if u][:20]
    if combined_known:
        skip_note = "\nAlready visited URLs (do NOT emit in next_page_url or child_page_urls): " + ", ".join(
            combined_known
        )
    return (
        f"Base URL: {base_url or '(unknown)'}{skip_note}\n\n"
        f"Target Schema Columns:\n{_format_schema_prompt(columns)}\n\n"
        "Extract every faculty member record from the HTML fragment below, plus `next_page_url` "
        "(next pagination page if present, else '') and `child_page_urls` (sub-listing pages such as "
        "academic rank tabs or A-Z pages, NOT individual faculty profile URLs — put profile URLs in each "
        "record's `profile_url`).\n\n"
        f"HTML Fragment:\n{chunk_html}"
    )


async def extract_listing_page(
    llm: Any,
    raw_html: str,
    schema: Schema,
    *,
    base_url: str = "",
    known_urls: list[str] | None = None,
    ancestor_urls: list[str] | None = None,
    max_chunk_chars: int = 12000,
    max_concurrency: int = 3,
) -> PageExtractionResult:
    """Extract faculty records and navigation links from a directory listing page."""
    cleaned = clean_html(raw_html, base_url=base_url)
    if not cleaned.text.strip() and not cleaned.links and not cleaned.mailto_emails:
        return PageExtractionResult(records=[], warnings=["Empty page content"])

    extractable_cols = schema.extractable_columns()
    if not extractable_cols:
        return PageExtractionResult(records=[], warnings=["Schema has no extractable columns"])

    skip_urls = {u.strip() for u in (base_url, *(known_urls or ()), *(ancestor_urls or ())) if u and u.strip()}
    warnings: list[str] = []

    # Tier 1: Deterministic CSS extraction via synthesized CSSExtractionPlan
    containers = detect_repeating_containers(raw_html, min_items=5)
    if containers:
        top = containers[0]
        if top.item_count >= 5 and top.sample_items_html:
            tier1_prompt = _build_tier1_prompt(
                extractable_cols,
                container_selector=top.container_selector,
                item_selector=top.item_selector,
                item_count=top.item_count,
                samples=top.sample_items_html[:3],
                base_url=base_url,
            )
            try:
                plan = await llm.complete_json(tier1_prompt, CSSExtractionPlan, system=_TIER1_SYSTEM_PROMPT)
                if not isinstance(plan, CSSExtractionPlan):
                    plan = CSSExtractionPlan.model_validate(plan)
                css_records = apply_css_plan(raw_html, plan, base_url=base_url)
                verified, reason = verify_css_plan(css_records, top.item_count, schema)
                if verified:
                    profile_urls = {
                        str(r.get("profile_url") or "").strip()
                        for r in css_records
                        if str(r.get("profile_url") or "").strip()
                    }
                    next_url, child_urls = _extract_dom_nav_links(
                        raw_html,
                        base_url=base_url,
                        skip_urls=skip_urls,
                        profile_urls=profile_urls,
                        next_page_selector=plan.next_page_selector,
                    )
                    return PageExtractionResult(
                        records=css_records,
                        next_page_url=next_url,
                        child_page_urls=child_urls,
                        used_css_plan=True,
                        warnings=warnings,
                    )
                warnings.append(f"Tier 1 CSS plan failed verification ({reason}); falling back to chunked LLM")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.debug("Tier 1 CSS plan synthesis failed; falling back to Tier 2: %s", exc)
                warnings.append(f"Tier 1 CSS plan error ({exc}); falling back to chunked LLM")

    # Tier 2: Chunked parallel LLM extraction with TruncationError split-retry
    row_model = build_record_model(extractable_cols, include_profile_url=True)
    chunk_fields: dict[str, Any] = {
        "records": (list[row_model] | None, Field(default_factory=list)),  # type: ignore[valid-type]
        "next_page_url": (str | None, Field(default="")),
        "child_page_urls": (list[str] | None, Field(default_factory=list)),
    }
    chunk_model = create_model(
        "ListingChunkResponse",
        __config__=ConfigDict(extra="ignore"),
        **chunk_fields,
    )

    chunks = chunk_dom_blocks(cleaned.html, max_chars=max_chunk_chars)
    if not chunks:
        return PageExtractionResult(records=[], warnings=[*warnings, "No HTML chunks produced"])

    sem = asyncio.Semaphore(max(1, max_concurrency))
    known_list = list(known_urls or ())
    ancestor_list = list(ancestor_urls or ())

    async def _extract_chunk(
        chunk_html: str,
        depth: int = 0,
    ) -> tuple[list[dict[str, Any]], str, list[str], list[str], bool]:
        prompt = _build_tier2_prompt(
            chunk_html,
            extractable_cols,
            base_url=base_url,
            known_urls=known_list,
            ancestor_urls=ancestor_list,
        )
        try:
            async with sem:
                resp = await llm.complete_json(prompt, chunk_model, system=_TIER2_SYSTEM_PROMPT)
            raw_rows = getattr(resp, "records", None) or []
            rows: list[dict[str, Any]] = []
            for item in raw_rows:
                if isinstance(item, BaseModel):
                    rows.append(item.model_dump(by_alias=True))
                elif isinstance(item, dict):
                    rows.append(dict(item))
            next_u = str(getattr(resp, "next_page_url", "") or "").strip()
            child_u = [str(u).strip() for u in (getattr(resp, "child_page_urls", None) or []) if str(u).strip()]
            return rows, next_u, child_u, [], True
        except asyncio.CancelledError:
            raise
        except TruncationError:
            if depth >= 8 or len(chunk_html) < 80:
                return [], "", [], [f"LLM output truncated on indivisible chunk (len={len(chunk_html)})"], False

            half_budget = max(80, len(chunk_html) // 2)
            sub_chunks = chunk_dom_blocks(chunk_html, max_chars=half_budget)
            if len(sub_chunks) <= 1 or max(len(s) for s in sub_chunks) >= len(chunk_html):
                lines = [ln for ln in chunk_html.splitlines() if ln.strip()]
                if len(lines) >= 2:
                    mid = len(lines) // 2
                    sub_chunks = ["\n".join(lines[:mid]), "\n".join(lines[mid:])]
                else:
                    return [], "", [], [f"LLM output truncated at depth {depth} with no split boundary"], False

            if len(sub_chunks) > 2:
                mid = len(sub_chunks) // 2
                grouped = ["\n".join(sub_chunks[:mid]), "\n".join(sub_chunks[mid:])]
            else:
                grouped = sub_chunks

            sub_results = await asyncio.gather(*(_extract_chunk(sub, depth + 1) for sub in grouped))
            merged_rows: list[dict[str, Any]] = []
            merged_next = ""
            merged_children: list[str] = []
            merged_warns: list[str] = []
            any_ok = False
            for r_rows, r_next, r_children, r_warns, r_ok in sub_results:
                merged_rows.extend(r_rows)
                if not merged_next and r_next:
                    merged_next = r_next
                merged_children.extend(r_children)
                merged_warns.extend(r_warns)
                any_ok = any_ok or r_ok
            return merged_rows, merged_next, merged_children, merged_warns, any_ok
        except Exception as exc:
            _log.warning("Chunk extraction failed: %s", exc)
            return [], "", [], [f"Chunk extraction failed: {exc}"], False

    chunk_results = await asyncio.gather(*(_extract_chunk(chunk) for chunk in chunks))

    all_records: list[dict[str, Any]] = []
    next_page_url = ""
    raw_child_urls: list[str] = []
    any_chunk_succeeded = False

    for c_rows, c_next, c_children, c_warns, c_ok in chunk_results:
        any_chunk_succeeded = any_chunk_succeeded or c_ok
        warnings.extend(c_warns)
        for row in c_rows:
            prof = row.get("profile_url")
            if isinstance(prof, str) and prof.strip():
                resolved_prof = _filter_nav_url(prof, base_url, set())
                row["profile_url"] = resolved_prof if resolved_prof else ""
            all_records.append(row)
        if not next_page_url and c_next:
            candidate_next = _filter_nav_url(c_next, base_url, skip_urls)
            if candidate_next:
                next_page_url = candidate_next
        raw_child_urls.extend(c_children)

    profile_url_set = {
        str(r.get("profile_url") or "").strip() for r in all_records if str(r.get("profile_url") or "").strip()
    }
    child_page_urls: list[str] = []
    seen_children: set[str] = set()
    for raw_child in raw_child_urls:
        resolved_child = _filter_nav_url(raw_child, base_url, skip_urls)
        if (
            resolved_child
            and resolved_child != next_page_url
            and resolved_child not in profile_url_set
            and resolved_child not in seen_children
        ):
            seen_children.add(resolved_child)
            child_page_urls.append(resolved_child)

    if not next_page_url:
        dom_next, _ = _extract_dom_nav_links(
            raw_html,
            base_url=base_url,
            skip_urls=skip_urls,
            profile_urls=profile_url_set,
        )
        next_page_url = dom_next

    page_error = ""
    if not any_chunk_succeeded and not all_records and warnings:
        page_error = warnings[-1]

    return PageExtractionResult(
        records=all_records,
        next_page_url=next_page_url,
        child_page_urls=child_page_urls,
        used_css_plan=False,
        warnings=warnings,
        page_error=page_error,
    )


async def extract_detail_fields(
    llm: Any,
    cleaned: CleanedPage,
    target_cols: list[ColumnDef],
    *,
    person_name: str = "",
) -> dict[str, Any]:
    """Extract only requested missing fields for a single person from a cleaned profile page."""
    if not target_cols:
        return {}

    detail_model = build_record_model(target_cols, include_profile_url=False)
    person_label = person_name.strip() or "this faculty member"
    cols_block = _format_schema_prompt(target_cols)

    content = cleaned.html if len(cleaned.html) <= 24000 else cleaned.text[:16000]
    if not content.strip():
        return {col.name: None for col in target_cols}

    mailto_note = f"\nDetected mailto emails: {', '.join(cleaned.mailto_emails)}" if cleaned.mailto_emails else ""
    prompt = (
        f"Extract ONLY the requested fields for {person_label} from this profile page.\n"
        f"Ignore information belonging to co-authors, advisors, or unrelated people.{mailto_note}\n\n"
        f"Requested Fields:\n{cols_block}\n\n"
        f"Profile Content:\n{content}"
    )
    system = (
        "You extract missing profile attributes for a single faculty member. "
        "Return null for any field not present on the page. Never invent emails or titles."
    )

    try:
        parsed = await llm.complete_json(prompt, detail_model, system=system)
    except TruncationError:
        fallback_text = cleaned.text[:12000] or cleaned.html[:12000]
        retry_prompt = (
            f"Extract ONLY the requested fields for {person_label} from this profile text.{mailto_note}\n\n"
            f"Requested Fields:\n{cols_block}\n\n"
            f"Profile Text:\n{fallback_text}"
        )
        parsed = await llm.complete_json(retry_prompt, detail_model, system=system)

    if isinstance(parsed, BaseModel):
        dumped = parsed.model_dump(by_alias=True)
    elif isinstance(parsed, dict):
        dumped = dict(parsed)
    else:
        dumped = {}

    return {col.name: dumped.get(col.name) for col in target_cols}


def _normalize_col_key(key: str) -> str:
    return re.sub(r"[\s_\-]+", "_", key.strip().lower()).strip("_")


def _lookup_raw_value(raw: dict[str, Any], col_name: str) -> Any:
    if col_name in raw:
        return raw[col_name]

    target_lower = col_name.strip().lower()
    for k, v in raw.items():
        if isinstance(k, str) and k.strip().lower() == target_lower:
            return v

    target_norm = _normalize_col_key(col_name)
    for k, v in raw.items():
        if isinstance(k, str) and _normalize_col_key(k) == target_norm:
            return v

    return None


def _is_missing_value(val: Any) -> bool:
    if val is None:
        return True
    return isinstance(val, str) and val.strip() == ""


def normalize_record(
    raw: dict[str, Any],
    schema: Schema,
    *,
    university: str,
    department: str,
    listing_url: str = "",
    profile_url: str = "",
    none_on_invalid: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Resolve schema columns, apply static/fallback rules, and validate values."""
    effective_profile_url = profile_url.strip() or str(raw.get("profile_url") or "").strip()
    meta_values: dict[str, Any] = {
        "university_name": university,
        "department": department,
        "listing_url": listing_url,
        "profile_url": effective_profile_url,
    }

    normalized: dict[str, Any] = {}
    warnings: list[str] = []

    for col in schema.columns:
        if col.is_formula():
            continue

        if col.is_static():
            static_raw: Any = None
            if col.value_from is not None:
                static_raw = meta_values.get(col.value_from)
            if _is_missing_value(static_raw) and col.value is not None:
                static_raw = col.value
            val, warn = validate_value(col, static_raw, none_on_invalid=none_on_invalid)
            normalized[col.name] = val
            if warn:
                warnings.append(warn)
            continue

        raw_val = _lookup_raw_value(raw, col.name)
        val, warn = validate_value(col, raw_val, none_on_invalid=none_on_invalid)
        if warn:
            warnings.append(warn)

        if col.is_fallback() and _is_missing_value(val):
            fb_raw: Any = None
            if col.value_from is not None:
                fb_raw = meta_values.get(col.value_from)
            if _is_missing_value(fb_raw) and col.value is not None:
                fb_raw = col.value
            fb_val, fb_warn = validate_value(col, fb_raw, none_on_invalid=none_on_invalid)
            normalized[col.name] = fb_val
            if fb_warn:
                warnings.append(fb_warn)
        else:
            normalized[col.name] = val

    return normalized, warnings


def _stable_hash(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def _merge_record_pair(base: FacultyRecord, incoming: FacultyRecord) -> None:
    for key, val in incoming.data.items():
        cur = base.data.get(key)
        if _is_missing_value(cur) and not _is_missing_value(val):
            base.data[key] = val
    if not base.profile_url.strip() and incoming.profile_url.strip():
        base.profile_url = incoming.profile_url.strip()
    if not base.source_url.strip() and incoming.source_url.strip():
        base.source_url = incoming.source_url.strip()
    existing_warns = set(base.warnings)
    for warn in incoming.warnings:
        if warn not in existing_warns:
            existing_warns.add(warn)
            base.warnings.append(warn)


def deduplicate_records(
    records: list[FacultyRecord],
    schema: Schema,
    *,
    scope: DedupScope = "department",
) -> list[FacultyRecord]:
    """Deduplicate records within scope without collapsing incomplete keys, assigning deterministic record_keys."""
    result: list[FacultyRecord] = []
    dedup_index: dict[tuple[tuple[str, str], tuple[str, ...]], FacultyRecord] = {}
    fallback_counts: dict[tuple[str, str, str], int] = {}
    used_keys_per_target: dict[tuple[str, str], set[str]] = {}

    dedup_keys = list(schema.dedup_keys)

    for rec in records:
        copy_rec = rec.model_copy(deep=True)
        uni_norm = copy_rec.university.strip().lower()
        dept_norm = copy_rec.department.strip().lower()
        target_bucket = (uni_norm, dept_norm)
        used_keys = used_keys_per_target.setdefault(target_bucket, set())

        if scope == "department":
            scope_prefix = (uni_norm, dept_norm)
        elif scope == "university":
            scope_prefix = (uni_norm, "")
        else:
            scope_prefix = ("", "")

        key_vals: list[str] = []
        if dedup_keys:
            for key_name in dedup_keys:
                raw_k = copy_rec.data.get(key_name)
                key_vals.append("" if raw_k is None else str(raw_k).strip().lower())

        has_complete_dedup_key = bool(dedup_keys) and all(v != "" for v in key_vals)

        if has_complete_dedup_key:
            lookup_key = (scope_prefix, tuple(key_vals))
            existing = dedup_index.get(lookup_key)
            if existing is not None:
                _merge_record_pair(existing, copy_rec)
                continue

            base_key = f"k:{_stable_hash(key_vals)}"
            candidate_key = base_key
            occ = 1
            while candidate_key in used_keys:
                candidate_key = f"{base_key}:{occ}"
                occ += 1
            used_keys.add(candidate_key)
            copy_rec.record_key = candidate_key
            dedup_index[lookup_key] = copy_rec
            result.append(copy_rec)
            continue

        # At least one dedup_key is blank (or no dedup_keys configured): NEVER collapse records together.
        non_empty_fields = {
            str(k): str(v).strip().lower()
            for k, v in sorted(copy_rec.data.items(), key=lambda kv: str(kv[0]))
            if not _is_missing_value(v)
        }
        fallback_payload = {
            "fields": non_empty_fields,
            "profile_url": copy_rec.profile_url.strip().lower(),
        }
        base_hash = _stable_hash(fallback_payload)
        count_key = (uni_norm, dept_norm, base_hash)
        occ_idx = fallback_counts.get(count_key, 0)
        fallback_counts[count_key] = occ_idx + 1

        candidate_key = f"f:{base_hash}" if occ_idx == 0 else f"f:{base_hash}:{occ_idx}"
        while candidate_key in used_keys:
            occ_idx += 1
            fallback_counts[count_key] = occ_idx + 1
            candidate_key = f"f:{base_hash}:{occ_idx}"

        used_keys.add(candidate_key)
        copy_rec.record_key = candidate_key
        result.append(copy_rec)

    return result
