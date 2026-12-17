"""Pure openpyxl Excel, JSON, and CSV import/export utilities (no pandas)."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
from copy import copy
from pathlib import Path
from typing import Any, cast

import openpyxl
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .models import ChangeEvent, FacultyRecord, Target
from .schema import ColumnDef, Schema, coerce_scalar

_FORMULA_REF_PATTERN = re.compile(r"\[@\[([^\]]+)\]\]")
_HEADER_NORM_PATTERN = re.compile(r"[\s_\-]+")

_HEADER_ALIASES: dict[str, set[str]] = {
    "university": {"university", "universityname", "uni", "institution", "school", "college"},
    "department": {"department", "departmentname", "dept", "deptname", "faculty", "schoolordepartment"},
    "link": {"link", "url", "listingurl", "pageurl", "website", "directoryurl"},
    "status": {"status", "state", "scrapestatus"},
}

_CANONICAL_HEADERS = {
    "university": "University Name",
    "department": "Department Name",
    "link": "Link",
    "status": "Status",
}

_HEADER_FILL = PatternFill(fill_type="solid", fgColor="1F4E78")
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_ALIGN = Alignment(horizontal="left", vertical="center")


def _normalize_header(raw: Any) -> str:
    if raw is None:
        return ""
    return _HEADER_NORM_PATTERN.sub("", str(raw).strip().lower())


def _match_column_role(raw_header: Any) -> str | None:
    norm = _normalize_header(raw_header)
    if not norm:
        return None
    for role, aliases in _HEADER_ALIASES.items():
        if norm in aliases:
            return role
    return None


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _display_width(value: Any) -> int:
    if value is None:
        return 0
    text = str(value)
    if not text:
        return 0
    max_line = 0
    for line in text.splitlines():
        width = sum(2 if ord(ch) > 0x2E80 else 1 for ch in line)
        if width > max_line:
            max_line = width
    return max_line


def _style_header_row(ws: Worksheet, headers: list[str]) -> None:
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = _HEADER_ALIGN
    ws.freeze_panes = "A2"


def _autofit_columns(ws: Worksheet, *, skip_formula_cols: set[int] | None = None) -> None:
    skip = skip_formula_cols or set()
    max_row = ws.max_row
    max_col = ws.max_column
    for col_idx in range(1, max_col + 1):
        header_val = ws.cell(row=1, column=col_idx).value
        best = max(_display_width(header_val), 8)
        if col_idx not in skip:
            for row_idx in range(2, max_row + 1):
                val = ws.cell(row=row_idx, column=col_idx).value
                w = _display_width(val)
                if w > best:
                    best = w
        else:
            best = max(best, 14)
        col_letter = get_column_letter(col_idx)
        ws.column_dimensions[col_letter].width = float(min(max(best + 4, 12), 60))


def _atomic_save_workbook(wb: openpyxl.Workbook, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.stem}.",
        suffix=".tmp.xlsx",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(tmp_path)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_text(content: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.stem}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def read_universities_excel(path: Path | str) -> list[dict[str, str]]:
    """Read sheet 0 of an input Excel file into normalized target dicts."""
    excel_path = Path(path)
    if not excel_path.is_file():
        raise FileNotFoundError(f"Input Excel file not found: {excel_path}")

    wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        row_iter = ws.iter_rows(values_only=True)
        header_row = next(row_iter, None)
        if header_row is None:
            return []

        role_to_idx: dict[str, int] = {}
        for idx, raw_header in enumerate(header_row):
            role = _match_column_role(raw_header)
            if role is not None and role not in role_to_idx:
                role_to_idx[role] = idx

        if "university" not in role_to_idx:
            if all(_cell_str(v) == "" for v in header_row):
                return []
            raise ValueError(
                f"Input Excel {excel_path} is missing a 'University Name' column in sheet 0"
            )

        results: list[dict[str, str]] = []
        for row in row_iter:
            if not row or all(_cell_str(v) == "" for v in row):
                continue

            def _get(role_name: str, current_row: tuple[Any, ...] = row) -> str:
                col_i = role_to_idx.get(role_name)
                if col_i is None or col_i >= len(current_row):
                    return ""
                return _cell_str(current_row[col_i])

            university = _get("university")
            if not university:
                continue

            results.append(
                {
                    "university": university,
                    "department": _get("department"),
                    "link": _get("link"),
                    "status": _get("status"),
                }
            )
        return results
    finally:
        wb.close()


def sync_universities_excel(path: Path | str, targets: list[Target]) -> None:
    """Sync `targets` into sheet 0 of `path` atomically, preserving extra sheets & formatting."""
    excel_path = Path(path)

    if excel_path.is_file():
        wb = openpyxl.load_workbook(excel_path)
        try:
            ws = wb.worksheets[0]
            has_headers = any(
                _cell_str(ws.cell(row=1, column=c).value) != ""
                for c in range(1, max(ws.max_column, 1) + 1)
            )

            role_to_col: dict[str, int] = {}
            if not has_headers:
                headers = [
                    _CANONICAL_HEADERS["university"],
                    _CANONICAL_HEADERS["department"],
                    _CANONICAL_HEADERS["link"],
                    _CANONICAL_HEADERS["status"],
                ]
                _style_header_row(ws, headers)
                role_to_col = {"university": 1, "department": 2, "link": 3, "status": 4}
            else:
                for col_idx in range(1, ws.max_column + 1):
                    role = _match_column_role(ws.cell(row=1, column=col_idx).value)
                    if role is not None and role not in role_to_col:
                        role_to_col[role] = col_idx

                if "university" not in role_to_col:
                    raise ValueError(
                        f"Existing Excel {excel_path} is missing a 'University Name' column in sheet 0"
                    )

                next_col = ws.max_column + 1
                sample_header_cell = ws.cell(row=1, column=role_to_col["university"])
                for role in ("department", "link", "status"):
                    if role not in role_to_col:
                        cell = ws.cell(row=1, column=next_col, value=_CANONICAL_HEADERS[role])
                        if sample_header_cell.has_style:
                            cell.font = cast(Font, copy(sample_header_cell.font))
                            cell.fill = cast(PatternFill, copy(sample_header_cell.fill))
                        role_to_col[role] = next_col
                        next_col += 1

            uni_col = role_to_col["university"]
            dept_col = role_to_col["department"]
            link_col = role_to_col["link"]
            status_col = role_to_col["status"]

            existing_rows: dict[tuple[str, str], list[int]] = {}
            last_nonempty_row = 1
            for row_idx in range(2, ws.max_row + 1):
                uni_val = _cell_str(ws.cell(row=row_idx, column=uni_col).value)
                dept_val = _cell_str(ws.cell(row=row_idx, column=dept_col).value)
                link_val = _cell_str(ws.cell(row=row_idx, column=link_col).value)
                status_val = _cell_str(ws.cell(row=row_idx, column=status_col).value)
                if uni_val or dept_val or link_val or status_val:
                    last_nonempty_row = row_idx
                if uni_val:
                    existing_rows.setdefault((uni_val, dept_val), []).append(row_idx)

            next_append_row = last_nonempty_row + 1
            for target in targets:
                uni_clean = target.university.strip()
                if not uni_clean:
                    continue
                dept_clean = target.department.strip()
                key = (uni_clean, dept_clean)
                effective_link = target.link.strip() or target.discovered_url.strip()
                excel_status = target.status.to_excel_value(target.status_detail)

                matched_rows = existing_rows.get(key)
                if matched_rows:
                    for row_idx in matched_rows:
                        if effective_link:
                            ws.cell(row=row_idx, column=link_col).value = effective_link
                        ws.cell(row=row_idx, column=status_col).value = excel_status
                else:
                    ws.cell(row=next_append_row, column=uni_col).value = uni_clean
                    ws.cell(row=next_append_row, column=dept_col).value = dept_clean
                    ws.cell(row=next_append_row, column=link_col).value = effective_link
                    ws.cell(row=next_append_row, column=status_col).value = excel_status
                    existing_rows.setdefault(key, []).append(next_append_row)
                    next_append_row += 1

            _atomic_save_workbook(wb, excel_path)
        finally:
            wb.close()
        return

    wb = openpyxl.Workbook()
    try:
        ws_new = wb.worksheets[0]
        ws_new.title = "Universities"
        headers = [
            _CANONICAL_HEADERS["university"],
            _CANONICAL_HEADERS["department"],
            _CANONICAL_HEADERS["link"],
            _CANONICAL_HEADERS["status"],
        ]
        _style_header_row(ws_new, headers)
        for row_idx, target in enumerate(targets, start=2):
            effective_link = target.link.strip() or target.discovered_url.strip()
            excel_status = target.status.to_excel_value(target.status_detail)
            ws_new.cell(row=row_idx, column=1, value=target.university.strip())
            ws_new.cell(row=row_idx, column=2, value=target.department.strip())
            ws_new.cell(row=row_idx, column=3, value=effective_link)
            ws_new.cell(row=row_idx, column=4, value=excel_status)
        _autofit_columns(ws_new)
        _atomic_save_workbook(wb, excel_path)
    finally:
        wb.close()


def write_template_universities_excel(path: Path | str) -> None:
    """Create a starter `universities.xlsx` template with styled headers and guidance comments."""
    excel_path = Path(path)
    wb = openpyxl.Workbook()
    try:
        ws = wb.worksheets[0]
        ws.title = "Universities"
        headers = [
            _CANONICAL_HEADERS["university"],
            _CANONICAL_HEADERS["department"],
            _CANONICAL_HEADERS["link"],
            _CANONICAL_HEADERS["status"],
        ]
        _style_header_row(ws, headers)

        comments = {
            1: "Required. Example: University of Hong Kong",
            2: "Optional. Leave blank to auto-discover departments.",
            3: "Optional. Direct faculty listing URL; auto-discovered if left blank.",
            4: "Leave blank to scrape. Clear 'completed' or 'failed' to re-scrape.",
        }
        for col_idx, text in comments.items():
            ws.cell(row=1, column=col_idx).comment = Comment(text, "Faculty Scout")

        widths = {1: 30.0, 2: 32.0, 3: 45.0, 4: 20.0}
        for col_idx, width in widths.items():
            ws.column_dimensions[get_column_letter(col_idx)].width = width

        _atomic_save_workbook(wb, excel_path)
    finally:
        wb.close()


def _resolve_non_formula_value(col: ColumnDef, rec: FacultyRecord) -> Any:
    meta: dict[str, str] = {
        "university_name": rec.university,
        "department": rec.department,
        "listing_url": rec.source_url,
        "profile_url": rec.profile_url,
    }

    if col.is_static():
        if col.value_from is not None:
            return meta.get(col.value_from, "")
        return "" if col.value is None else col.value

    if col.is_fallback():
        raw = rec.data.get(col.name)
        is_empty = raw is None or (isinstance(raw, str) and raw.strip() == "")
        if not is_empty:
            return coerce_scalar(raw)
        if col.value_from is not None:
            return meta.get(col.value_from, "")
        if col.value is not None:
            return col.value
        return ""

    raw = rec.data.get(col.name)
    if raw is None:
        return ""
    return coerce_scalar(raw)


def _translate_formula(formula: str, row_num: int, col_letters: dict[str, str]) -> str:
    def _replace(match: re.Match[str]) -> str:
        col_name = match.group(1)
        letter = col_letters.get(col_name)
        if letter is None:
            return match.group(0)
        return f"{letter}{row_num}"

    translated = _FORMULA_REF_PATTERN.sub(_replace, formula.strip())
    if translated and not translated.startswith("="):
        translated = f"={translated}"
    return translated


def _schema_export_columns(schema: Schema) -> list[ColumnDef]:
    return [col for col in schema.columns if col.name != "_source_key"]


def _resolve_flat_record(rec: FacultyRecord, columns: list[ColumnDef]) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for col in columns:
        if col.is_formula():
            existing = rec.data.get(col.name)
            if isinstance(existing, str) and existing.strip().startswith("="):
                row[col.name] = ""
            elif existing is not None:
                row[col.name] = coerce_scalar(existing)
            else:
                row[col.name] = ""
        else:
            row[col.name] = _resolve_non_formula_value(col, rec)
    return row


def export_faculty_excel(
    path: Path | str,
    records: list[FacultyRecord],
    schema: Schema,
    *,
    changes: list[ChangeEvent] | None = None,
    include_changes: bool = False,
) -> int:
    """Export faculty records to a styled Excel workbook atomically.

    Writes a single `'Faculty'` sheet (plus `'Changes'` only when `include_changes=True`).
    """
    excel_path = Path(path)
    columns = _schema_export_columns(schema)
    col_letters = {col.name: get_column_letter(idx) for idx, col in enumerate(columns, start=1)}
    formula_col_indices = {idx for idx, col in enumerate(columns, start=1) if col.is_formula()}

    wb = openpyxl.Workbook()
    try:
        ws = wb.worksheets[0]
        ws.title = "Faculty"
        headers = [col.name for col in columns]
        if headers:
            _style_header_row(ws, headers)

        for row_num, rec in enumerate(records, start=2):
            for col_idx, col in enumerate(columns, start=1):
                if col.is_formula():
                    formula_str = _translate_formula(col.formula or "", row_num, col_letters)
                    ws.cell(row=row_num, column=col_idx, value=formula_str)
                else:
                    val = _resolve_non_formula_value(col, rec)
                    cell = ws.cell(row=row_num, column=col_idx, value=val)
                    if isinstance(val, str) and val.startswith("="):
                        cell.data_type = "s"

        if headers:
            last_col = get_column_letter(len(headers))
            last_row = max(1, len(records) + 1)
            ws.auto_filter.ref = f"A1:{last_col}{last_row}"
            _autofit_columns(ws, skip_formula_cols=formula_col_indices)

        if include_changes:
            ws_changes = wb.create_sheet("Changes")
            change_headers = [
                "Changed At",
                "Run ID",
                "University",
                "Department",
                "Change Type",
                "Record Key",
                "Display Name",
                "Details",
            ]
            _style_header_row(ws_changes, change_headers)
            change_list = changes or []
            for row_num, ev in enumerate(change_list, start=2):
                details_str = (
                    json.dumps(ev.details, ensure_ascii=False, default=str)
                    if ev.details
                    else ""
                )
                row_vals = [
                    ev.changed_at,
                    ev.run_id,
                    ev.university,
                    ev.department,
                    ev.change_type,
                    ev.record_key,
                    ev.display_name,
                    details_str,
                ]
                for col_idx, val in enumerate(row_vals, start=1):
                    cell = ws_changes.cell(row=row_num, column=col_idx, value=val)
                    if isinstance(val, str) and val.startswith("="):
                        cell.data_type = "s"
            ws_changes.auto_filter.ref = f"A1:H{max(1, len(change_list) + 1)}"
            _autofit_columns(ws_changes)

        _atomic_save_workbook(wb, excel_path)
    finally:
        wb.close()

    return len(records)


def export_faculty_json(path: Path | str, records: list[FacultyRecord], schema: Schema) -> int:
    """Export faculty records as a clean JSON array of schema-column dicts atomically."""
    out_path = Path(path)
    columns = _schema_export_columns(schema)
    rows = [_resolve_flat_record(rec, columns) for rec in records]
    payload = json.dumps(rows, indent=2, ensure_ascii=False, default=str) + "\n"
    _atomic_write_text(payload, out_path)
    return len(rows)


def export_faculty_csv(path: Path | str, records: list[FacultyRecord], schema: Schema) -> int:
    """Export faculty records as a clean UTF-8 CSV matching schema columns atomically."""
    out_path = Path(path)
    columns = _schema_export_columns(schema)
    headers = [col.name for col in columns]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for rec in records:
        resolved = _resolve_flat_record(rec, columns)
        csv_row = {
            k: ("" if v is None else str(v) if not isinstance(v, (str, int, float, bool)) else v)
            for k, v in resolved.items()
        }
        writer.writerow(csv_row)
    _atomic_write_text(buf.getvalue(), out_path)
    return len(records)
