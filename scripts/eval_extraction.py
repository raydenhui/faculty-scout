"""Offline and live extraction evaluation harness for Faculty Scout."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from fscout.extractor import (
    CSSExtractionPlan,
    deduplicate_records,
    extract_listing_page,
    normalize_record,
)
from fscout.html_cleaner import clean_html
from fscout.llm import TruncationError
from fscout.models import FacultyRecord
from fscout.schema import ColumnDef, Schema, default_schema_dict, load_schema

T = TypeVar("T", bound=BaseModel)

_IDENTITY_PRIORITY_COLS = (
    "Email",
    "English Full Name",
    "Chinese Full Name",
    "Profile URL",
    "Name",
    "Full Name",
)


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def _norm_compare(value: Any, *, case_insensitive: bool = False) -> str:
    text = _norm_text(value)
    return text.lower() if case_insensitive else text


def _values_match(expected: Any, actual: Any, col: ColumnDef | None) -> bool:
    is_email = bool(col and col.validation and col.validation.email)
    is_url = bool(col and col.validation and col.validation.url_like)
    ci = is_email or is_url or (col is not None and col.name.strip().lower() in ("email", "profile url"))
    return _norm_compare(expected, case_insensitive=ci) == _norm_compare(actual, case_insensitive=ci)


def _is_nonempty(value: Any) -> bool:
    return _norm_text(value) != ""


class _OfflineMockLLM:
    """Deterministic scripted LLM client for offline fixture evaluation."""

    def __init__(self, case: dict[str, Any]) -> None:
        self._case = case
        self._mock_plan = case.get("mock_plan")
        raw_chunks = case.get("mock_chunks")
        if isinstance(raw_chunks, dict):
            self._mock_chunks: list[dict[str, Any]] = [raw_chunks]
        elif isinstance(raw_chunks, list):
            self._mock_chunks = [c for c in raw_chunks if isinstance(c, dict)]
        else:
            self._mock_chunks = []
        self._chunk_idx = 0
        self._consumed_indices: set[int] = set()
        self.calls: list[str] = []

    @property
    def token_usage(self) -> dict[str, int]:
        return {"prompt_tokens": 0, "completion_tokens": 0, "requests": len(self.calls)}

    async def complete_text(self, prompt: str, *, system: str = "") -> str:
        _ = (prompt, system)
        return ""

    async def complete_json(self, prompt: str, response_model: type[T], *, system: str = "") -> T:
        _ = system
        self.calls.append(response_model.__name__)

        if response_model is CSSExtractionPlan:
            if not isinstance(self._mock_plan, dict):
                raise RuntimeError("No mock_plan configured; falling back to Tier 2")
            return response_model.model_validate(self._mock_plan)

        selected = self._select_chunk_payload(prompt)
        if selected.get("simulate_truncation"):
            raise TruncationError("Simulated truncation in offline fixture")
        return response_model.model_validate(selected)

    def _matches_rule(self, spec: dict[str, Any], prompt: str) -> bool:
        when_all = spec.get("when_contains_all")
        if isinstance(when_all, list) and when_all:
            return all(str(needle) in prompt for needle in when_all)
        match_text = spec.get("match_text")
        if isinstance(match_text, str) and match_text:
            return match_text in prompt
        return False

    def _select_chunk_payload(self, prompt: str) -> dict[str, Any]:
        for idx, spec in enumerate(self._mock_chunks):
            has_matcher = bool(spec.get("match_text") or spec.get("when_contains_all"))
            if not has_matcher:
                continue
            if spec.get("once") and idx in self._consumed_indices:
                continue
            if self._matches_rule(spec, prompt):
                if spec.get("once"):
                    self._consumed_indices.add(idx)
                return self._clean_chunk_payload(spec)

        while self._chunk_idx < len(self._mock_chunks):
            spec = self._mock_chunks[self._chunk_idx]
            self._chunk_idx += 1
            if spec.get("match_text") or spec.get("when_contains_all"):
                continue
            return self._clean_chunk_payload(spec)

        return {"records": [], "next_page_url": "", "child_page_urls": []}

    @staticmethod
    def _clean_chunk_payload(spec: dict[str, Any]) -> dict[str, Any]:
        if spec.get("simulate_truncation"):
            return {"simulate_truncation": True}
        return {
            "records": spec.get("records") if spec.get("records") is not None else [],
            "next_page_url": spec.get("next_page_url") or "",
            "child_page_urls": spec.get("child_page_urls") or [],
        }


def load_fixture_cases(fixtures_dir: Path, case_filter: str | None = None) -> list[dict[str, Any]]:
    """Load fixture cases from ``manifest.json`` or fallback ``*.expected.json`` pairs."""
    if not fixtures_dir.is_dir():
        return []

    manifest_path = fixtures_dir / "manifest.json"
    raw_cases: list[dict[str, Any]] = []

    if manifest_path.is_file():
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            candidates = payload.get("cases", [])
        elif isinstance(payload, list):
            candidates = payload
        else:
            raise ValueError(f"Unsupported manifest format in {manifest_path}")
        raw_cases = [c for c in candidates if isinstance(c, dict)]
    else:
        for expected_file in sorted(fixtures_dir.rglob("*.expected.json")):
            stem = expected_file.name.removesuffix(".expected.json")
            html_candidate = expected_file.with_name(f"{stem}.html")
            if not html_candidate.is_file():
                continue
            expected_data = json.loads(expected_file.read_text(encoding="utf-8"))
            if isinstance(expected_data, list):
                case_dict: dict[str, Any] = {
                    "name": stem,
                    "html_file": str(html_candidate.relative_to(fixtures_dir)),
                    "expected_records": expected_data,
                }
            elif isinstance(expected_data, dict):
                case_dict = dict(expected_data)
                case_dict.setdefault("name", stem)
                case_dict.setdefault("html_file", str(html_candidate.relative_to(fixtures_dir)))
            else:
                continue
            raw_cases.append(case_dict)

    if case_filter:
        raw_cases = [c for c in raw_cases if str(c.get("name", "")) == case_filter]
    return raw_cases


def _load_case_schema(case: dict[str, Any], fixtures_dir: Path) -> Schema:
    if isinstance(case.get("schema"), dict):
        return Schema.model_validate(case["schema"])
    schema_rel = case.get("schema_file")
    if isinstance(schema_rel, str) and schema_rel.strip():
        return load_schema(fixtures_dir / schema_rel)
    return Schema.model_validate(default_schema_dict())


def _load_expected_records(case: dict[str, Any], fixtures_dir: Path) -> list[dict[str, Any]]:
    records_rel = case.get("expected_records_file")
    if isinstance(records_rel, str) and records_rel.strip():
        raw = json.loads((fixtures_dir / records_rel).read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError(f"Expected JSON list in {fixtures_dir / records_rel}")
        return [r for r in raw if isinstance(r, dict)]
    raw_inline = case.get("expected_records") or []
    return [r for r in raw_inline if isinstance(r, dict)]


def _extracted_row_view(rec: FacultyRecord) -> dict[str, Any]:
    view = dict(rec.data)
    if rec.profile_url and "Profile URL" not in view:
        view["Profile URL"] = rec.profile_url
    if rec.profile_url and "profile_url" not in view:
        view["profile_url"] = rec.profile_url
    return view


def _match_score(
    expected: dict[str, Any],
    actual_view: dict[str, Any],
    schema: Schema,
    col_map: dict[str, ColumnDef],
) -> float:
    dedup_keys = list(schema.dedup_keys)
    if dedup_keys and all(_is_nonempty(expected.get(k)) for k in dedup_keys) and all(
        _values_match(expected.get(k), actual_view.get(k), col_map.get(k)) for k in dedup_keys
    ):
        return 100.0

    for id_col in _IDENTITY_PRIORITY_COLS:
        if _is_nonempty(expected.get(id_col)) and _values_match(
            expected.get(id_col), actual_view.get(id_col), col_map.get(id_col)
        ):
            return 50.0

    # Fallback: require at least one non-empty extractable field in common
    extractable = [c for c in schema.extractable_columns() if _is_nonempty(expected.get(c.name))]
    if not extractable:
        return 0.0
    hits = sum(1 for c in extractable if _values_match(expected.get(c.name), actual_view.get(c.name), c))
    if hits == 0:
        return 0.0
    return float(hits) / float(len(extractable))


def _match_records(
    expected_records: list[dict[str, Any]],
    extracted_records: list[FacultyRecord],
    schema: Schema,
) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    col_map = {c.name: c for c in schema.columns}
    actual_views = [_extracted_row_view(rec) for rec in extracted_records]

    candidates: list[tuple[float, int, int]] = []
    for exp_idx, exp in enumerate(expected_records):
        for act_idx, act_view in enumerate(actual_views):
            score = _match_score(exp, act_view, schema, col_map)
            if score > 0.0:
                candidates.append((score, exp_idx, act_idx))

    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    used_exp: set[int] = set()
    used_act: set[int] = set()
    matched_pairs: list[tuple[int, int]] = []

    for _score, exp_idx, act_idx in candidates:
        if exp_idx in used_exp or act_idx in used_act:
            continue
        used_exp.add(exp_idx)
        used_act.add(act_idx)
        matched_pairs.append((exp_idx, act_idx))

    missed = [i for i in range(len(expected_records)) if i not in used_exp]
    extra = [j for j in range(len(extracted_records)) if j not in used_act]
    return matched_pairs, missed, extra


async def _evaluate_case(
    case: dict[str, Any],
    fixtures_dir: Path,
    *,
    live_llm: Any | None = None,
    live_fetcher: Any | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    name = str(case.get("name") or "unnamed_case")
    base_url = str(case.get("base_url") or "")
    university = str(case.get("university") or "Test University")
    department = str(case.get("department") or "Test Department")
    max_chunk_chars = int(case.get("max_chunk_chars") or 12000)

    schema = _load_case_schema(case, fixtures_dir)
    expected_records = _load_expected_records(case, fixtures_dir)

    if live_fetcher is not None and case.get("fetch_live") and base_url:
        fetched = await live_fetcher.fetch(base_url)
        if fetched.error or fetched.blocked:
            raise RuntimeError(f"Live fetch failed for {base_url}: {fetched.error or fetched.block_reason}")
        raw_html = fetched.html
        base_url = fetched.final_url or base_url
    else:
        html_file = case.get("html_file")
        if not isinstance(html_file, str) or not html_file.strip():
            raise ValueError(f"Case {name!r} is missing 'html_file'")
        raw_html = (fixtures_dir / html_file).read_text(encoding="utf-8")

    cleaned = clean_html(raw_html, base_url=base_url)
    llm = live_llm if live_llm is not None else _OfflineMockLLM(case)

    page_res = await extract_listing_page(
        llm,
        raw_html,
        schema,
        base_url=base_url,
        max_chunk_chars=max_chunk_chars,
    )

    normalized: list[FacultyRecord] = []
    for raw_rec in page_res.records:
        raw_profile = str(raw_rec.get("profile_url") or "").strip()
        norm_data, rec_warnings = normalize_record(
            raw_rec,
            schema,
            university=university,
            department=department,
            listing_url=base_url,
            profile_url=raw_profile,
            none_on_invalid=False,
        )
        normalized.append(
            FacultyRecord(
                university=university,
                department=department,
                data=norm_data,
                source_url=base_url,
                profile_url=raw_profile,
                warnings=rec_warnings,
            )
        )

    deduped = deduplicate_records(normalized, schema)
    matched_pairs, missed_idx, extra_idx = _match_records(expected_records, deduped, schema)

    col_map = {c.name: c for c in schema.columns}
    req_cols = [c for c in schema.extractable_columns() if c.required]
    if not req_cols:
        req_cols = schema.extractable_columns()
    non_formula_cols = [c for c in schema.columns if not c.is_formula()]

    req_total = 0
    req_correct = 0
    all_total = 0
    all_correct = 0
    failures: list[dict[str, Any]] = []

    if page_res.page_error:
        failures.append(
            {
                "case": name,
                "reason": "page_error",
                "base_url": base_url,
                "detail": page_res.page_error,
                "warnings": page_res.warnings,
            }
        )

    for exp_i, act_j in matched_pairs:
        exp = expected_records[exp_i]
        act_view = _extracted_row_view(deduped[act_j])

        for col in req_cols:
            if not _is_nonempty(exp.get(col.name)):
                continue
            req_total += 1
            if _values_match(exp.get(col.name), act_view.get(col.name), col):
                req_correct += 1
            else:
                failures.append(
                    {
                        "case": name,
                        "reason": "required_field_mismatch",
                        "field": col.name,
                        "expected": exp.get(col.name),
                        "actual": act_view.get(col.name),
                        "expected_record": exp,
                    }
                )

        for col in non_formula_cols:
            if col.name not in exp:
                continue
            all_total += 1
            if _values_match(exp.get(col.name), act_view.get(col.name), col_map.get(col.name)):
                all_correct += 1
            elif col not in req_cols:
                failures.append(
                    {
                        "case": name,
                        "reason": "field_mismatch",
                        "field": col.name,
                        "expected": exp.get(col.name),
                        "actual": act_view.get(col.name),
                        "expected_record": exp,
                    }
                )

    for exp_i in missed_idx:
        exp = expected_records[exp_i]
        for col in req_cols:
            if _is_nonempty(exp.get(col.name)):
                req_total += 1
        for col in non_formula_cols:
            if col.name in exp:
                all_total += 1
        failures.append(
            {
                "case": name,
                "reason": "missed_record",
                "base_url": base_url,
                "expected": exp,
            }
        )

    for act_j in extra_idx:
        failures.append(
            {
                "case": name,
                "reason": "extra_record",
                "base_url": base_url,
                "actual": _extracted_row_view(deduped[act_j]),
            }
        )

    expected_next = case.get("expected_next_page_url")
    if isinstance(expected_next, str) and expected_next != page_res.next_page_url:
        failures.append(
            {
                "case": name,
                "reason": "nav_mismatch",
                "field": "next_page_url",
                "expected": expected_next,
                "actual": page_res.next_page_url,
            }
        )

    expected_children = case.get("expected_child_page_urls")
    if isinstance(expected_children, list) and sorted(expected_children) != sorted(page_res.child_page_urls):
        failures.append(
            {
                "case": name,
                "reason": "nav_mismatch",
                "field": "child_page_urls",
                "expected": expected_children,
                "actual": page_res.child_page_urls,
            }
        )

    exp_count = len(expected_records)
    ext_count = len(deduped)
    matched_count = len(matched_pairs)

    recall = (matched_count / exp_count) if exp_count > 0 else (1.0 if ext_count == 0 else 0.0)
    precision = (matched_count / ext_count) if ext_count > 0 else (1.0 if exp_count == 0 else 0.0)
    req_acc = (req_correct / req_total) if req_total > 0 else (1.0 if ext_count == 0 and exp_count == 0 else 0.0)
    all_acc = (all_correct / all_total) if all_total > 0 else 1.0

    used_tier = "tier1" if page_res.used_css_plan else "tier2"
    expected_tier = case.get("expected_tier")
    if isinstance(expected_tier, str) and expected_tier and expected_tier != used_tier:
        failures.append(
            {
                "case": name,
                "reason": "tier_mismatch",
                "expected": expected_tier,
                "actual": used_tier,
                "warnings": page_res.warnings,
            }
        )

    case_report = {
        "name": name,
        "tier": used_tier,
        "cleaned_chars": len(cleaned.html),
        "containers_detected": len(cleaned.repeating_containers),
        "expected_count": exp_count,
        "extracted_count": ext_count,
        "matched_count": matched_count,
        "req_correct": req_correct,
        "req_total": req_total,
        "all_correct": all_correct,
        "all_total": all_total,
        "record_recall": round(recall, 4),
        "record_precision": round(precision, 4),
        "required_field_accuracy": round(req_acc, 4),
        "all_field_accuracy": round(all_acc, 4),
        "warnings": page_res.warnings,
    }
    return case_report, failures


async def evaluate_suite(
    fixtures_dir: Path,
    *,
    live: bool = False,
    config_path: Path | None = None,
    case_filter: str | None = None,
) -> dict[str, Any]:
    """Run extraction evaluation across all discovered fixture cases."""
    cases = load_fixture_cases(fixtures_dir, case_filter=case_filter)
    if not cases:
        return {
            "mode": "live" if live else "offline",
            "fixtures_dir": str(fixtures_dir),
            "cases_count": 0,
            "metrics": {
                "record_recall": 0.0,
                "record_precision": 0.0,
                "required_field_accuracy": 0.0,
                "all_field_accuracy": 0.0,
            },
            "cases": [],
            "failures": [],
        }

    live_llm: Any | None = None
    live_fetcher: Any | None = None
    if live:
        from fscout.config import load_config
        from fscout.fetcher import Fetcher
        from fscout.llm import create_llm_client

        cfg = load_config(config_path or "config.yaml")
        live_llm = create_llm_client(cfg.llm)
        live_fetcher = Fetcher(cfg.scraping)

    reports: list[dict[str, Any]] = []
    all_failures: list[dict[str, Any]] = []

    try:
        for case in cases:
            report, case_failures = await _evaluate_case(
                case,
                fixtures_dir,
                live_llm=live_llm,
                live_fetcher=live_fetcher,
            )
            reports.append(report)
            all_failures.extend(case_failures)
    finally:
        if live_fetcher is not None:
            await live_fetcher.close()

    total_expected = sum(int(r["expected_count"]) for r in reports)
    total_extracted = sum(int(r["extracted_count"]) for r in reports)
    total_matched = sum(int(r["matched_count"]) for r in reports)
    total_req_correct = sum(int(r["req_correct"]) for r in reports)
    total_req_total = sum(int(r["req_total"]) for r in reports)
    total_all_correct = sum(int(r["all_correct"]) for r in reports)
    total_all_total = sum(int(r["all_total"]) for r in reports)

    recall = (total_matched / total_expected) if total_expected > 0 else (1.0 if total_extracted == 0 else 0.0)
    precision = (total_matched / total_extracted) if total_extracted > 0 else (1.0 if total_expected == 0 else 0.0)
    req_acc = (total_req_correct / total_req_total) if total_req_total > 0 else 1.0
    all_acc = (total_all_correct / total_all_total) if total_all_total > 0 else 1.0

    return {
        "mode": "live" if live else "offline",
        "fixtures_dir": str(fixtures_dir),
        "cases_count": len(reports),
        "metrics": {
            "record_recall": round(recall, 4),
            "record_precision": round(precision, 4),
            "required_field_accuracy": round(req_acc, 4),
            "all_field_accuracy": round(all_acc, 4),
        },
        "totals": {
            "expected": total_expected,
            "extracted": total_extracted,
            "matched": total_matched,
            "failures": len(all_failures),
        },
        "cases": reports,
        "failures": all_failures,
    }


def _baseline_payload(summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 1,
        "cases_count": summary["cases_count"],
        "metrics": summary["metrics"],
        "cases": {
            str(c["name"]): {
                "tier": c["tier"],
                "record_recall": c["record_recall"],
                "record_precision": c["record_precision"],
                "required_field_accuracy": c["required_field_accuracy"],
                "all_field_accuracy": c["all_field_accuracy"],
            }
            for c in summary["cases"]
        },
    }


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(row, ensure_ascii=False, default=str) for row in rows]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _check_gate(
    summary: dict[str, Any],
    *,
    min_recall: float,
    min_accuracy: float,
    baseline_data: dict[str, Any] | None,
) -> list[str]:
    reasons: list[str] = []
    if summary["cases_count"] == 0:
        reasons.append("No evaluation fixture cases were executed")
        return reasons

    metrics = summary["metrics"]
    if metrics["record_recall"] < min_recall:
        reasons.append(f"record_recall {metrics['record_recall']:.4f} < minimum {min_recall:.4f}")
    if metrics["required_field_accuracy"] < min_accuracy:
        reasons.append(
            f"required_field_accuracy {metrics['required_field_accuracy']:.4f} < minimum {min_accuracy:.4f}"
        )

    if baseline_data is not None:
        base_metrics = baseline_data.get("metrics", {})
        for key in ("record_recall", "required_field_accuracy"):
            if key in base_metrics:
                base_val = float(base_metrics[key])
                cur_val = float(metrics[key])
                if cur_val + 1e-6 < base_val:
                    reasons.append(f"{key} regressed from baseline {base_val:.4f} to {cur_val:.4f}")
    return reasons


def _print_report(summary: dict[str, Any], baseline_data: dict[str, Any] | None, gate_reasons: list[str]) -> None:
    print(f"Extraction Evaluation ({summary['mode']}) — fixtures: {summary['fixtures_dir']}")
    if summary["cases_count"] == 0:
        print("No fixture cases found (expected tests/fixtures/manifest.json).")
        if gate_reasons:
            for reason in gate_reasons:
                print(f"GATE FAIL: {reason}", file=sys.stderr)
        return

    print(
        f"{'Case':<28} {'Tier':<6} {'Matched':>9} {'Recall':>8} {'Prec':>8} {'ReqAcc':>8} {'AllAcc':>8}"
    )
    print("-" * 81)
    for c in summary["cases"]:
        matched_str = f"{c['matched_count']}/{c['expected_count']}"
        print(
            f"{str(c['name'])[:28]:<28} {c['tier']:<6} {matched_str:>9} "
            f"{c['record_recall']:>8.3f} {c['record_precision']:>8.3f} "
            f"{c['required_field_accuracy']:>8.3f} {c['all_field_accuracy']:>8.3f}"
        )
    print("-" * 81)
    m = summary["metrics"]
    totals = summary["totals"]
    print(
        f"OVERALL ({summary['cases_count']} cases, {totals['matched']}/{totals['expected']} matched, "
        f"{totals['failures']} failure items): "
        f"recall={m['record_recall']:.4f}, precision={m['record_precision']:.4f}, "
        f"req_acc={m['required_field_accuracy']:.4f}, all_acc={m['all_field_accuracy']:.4f}"
    )

    if baseline_data is not None:
        bm = baseline_data.get("metrics", {})
        deltas = []
        for k in ("record_recall", "record_precision", "required_field_accuracy", "all_field_accuracy"):
            if k in bm:
                diff = float(m[k]) - float(bm[k])
                deltas.append(f"{k}={diff:+.4f}")
        if deltas:
            print("Baseline deltas: " + ", ".join(deltas))

    for reason in gate_reasons:
        print(f"GATE FAIL: {reason}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate Faculty Scout HTML extraction against fixtures.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--offline", action="store_true", help="Run deterministic offline fixture eval (default).")
    mode_group.add_argument("--live", action="store_true", help="Run live LLM/HTTP eval using --config-path.")
    parser.add_argument(
        "--fixtures-dir",
        type=Path,
        default=Path("tests/fixtures"),
        help="Directory containing manifest.json and fixture HTML files.",
    )
    parser.add_argument("--config-path", type=Path, default=Path("config.yaml"), help="Config path for --live mode.")
    parser.add_argument("--case", default=None, help="Run only the named fixture case.")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Compare against baseline JSON (or save it when absent and --gate is not set).",
    )
    parser.add_argument("--save-baseline", type=Path, default=None, help="Write baseline metrics JSON to PATH.")
    parser.add_argument("--gate", action="store_true", help="Exit non-zero if thresholds or baseline regress.")
    parser.add_argument("--min-recall", type=float, default=0.90, help="Minimum record recall for --gate.")
    parser.add_argument("--min-accuracy", type=float, default=0.90, help="Minimum required-field accuracy for --gate.")
    parser.add_argument("--failures-out", type=Path, default=None, help="Write failure cases as JSONL to PATH.")
    parser.add_argument("--json", action="store_true", help="Emit evaluation summary as JSON to stdout.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    summary = asyncio.run(
        evaluate_suite(
            args.fixtures_dir,
            live=bool(args.live),
            config_path=args.config_path,
            case_filter=args.case,
        )
    )

    if args.failures_out is not None:
        _write_jsonl(args.failures_out, summary["failures"])

    baseline_data: dict[str, Any] | None = None
    gate_reasons: list[str] = []

    if args.baseline is not None:
        if args.baseline.is_file():
            baseline_data = json.loads(args.baseline.read_text(encoding="utf-8"))
        elif args.gate:
            gate_reasons.append(f"Baseline file not found: {args.baseline}")
        elif summary["cases_count"] > 0:
            _write_json(args.baseline, _baseline_payload(summary))
            if not args.json:
                print(f"Saved baseline metrics to {args.baseline}")

    if args.save_baseline is not None and summary["cases_count"] > 0:
        _write_json(args.save_baseline, _baseline_payload(summary))
        if not args.json:
            print(f"Saved baseline metrics to {args.save_baseline}")

    if args.gate:
        gate_reasons.extend(
            _check_gate(
                summary,
                min_recall=args.min_recall,
                min_accuracy=args.min_accuracy,
                baseline_data=baseline_data,
            )
        )

    if args.json:
        output = {
            "summary": summary,
            "gate_passed": len(gate_reasons) == 0,
            "gate_reasons": gate_reasons,
        }
        print(json.dumps(output, indent=2, ensure_ascii=False, default=str))
    else:
        _print_report(summary, baseline_data, gate_reasons)

    return 1 if gate_reasons else 0


if __name__ == "__main__":
    raise SystemExit(main())
