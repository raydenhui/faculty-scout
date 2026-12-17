"""Unit tests for pure openpyxl Excel, JSON, and CSV utilities."""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

import openpyxl
import pytest
from openpyxl.styles import Font, PatternFill

from fscout.excel import (
    export_faculty_csv,
    export_faculty_excel,
    export_faculty_json,
    read_universities_excel,
    sync_universities_excel,
    write_template_universities_excel,
)
from fscout.models import ChangeEvent, FacultyRecord, Target, TargetStatus
from fscout.schema import Schema


class TestUniversitiesExcel:
    def test_read_universities_aliases_and_blank_rows(self, tmp_path: Path) -> None:
        xlsx = tmp_path / "universities.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.append(["  University_Name ", "dept name", "Listing URL", "Status "])
        ws.append(["MIT", "Computer Science", "https://cs.mit.edu", ""])
        ws.append([None, None, None, None])
        ws.append(["", "Orphan Dept", "https://example.edu", ""])
        ws.append(["HKU", "Electrical / Computer Engineering", "", "completed"])
        wb.save(xlsx)
        wb.close()

        rows = read_universities_excel(xlsx)
        assert rows == [
            {
                "university": "MIT",
                "department": "Computer Science",
                "link": "https://cs.mit.edu",
                "status": "",
            },
            {
                "university": "HKU",
                "department": "Electrical / Computer Engineering",
                "link": "",
                "status": "completed",
            },
        ]

    def test_read_missing_or_invalid_headers(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            read_universities_excel(tmp_path / "nope.xlsx")

        bad = tmp_path / "bad.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.append(["Foo", "Bar"])
        wb.save(bad)
        wb.close()
        with pytest.raises(ValueError, match="University Name"):
            read_universities_excel(bad)

    def test_sync_universities_preserves_sheets_formatting_and_handles_slashes(
        self, tmp_path: Path
    ) -> None:
        xlsx = tmp_path / "universities.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Targets"
        # Custom column order plus an extra Notes column
        ws.append(["Status", "Link", "Department", "University", "Notes"])
        ws.append(["", "", "Electrical / Computer Engineering", "Univ A/B", "Keep me"])
        ws.cell(row=2, column=4).font = Font(bold=True, color="FF0000")
        ws.cell(row=2, column=4).fill = PatternFill(fill_type="solid", fgColor="FFFF00")

        notes_ws = wb.create_sheet("Instructions")
        notes_ws["A1"] = "Do not delete this sheet"
        wb.save(xlsx)
        wb.close()

        targets = [
            Target(
                university="Univ A/B",
                department="Electrical / Computer Engineering",
                link="",
                discovered_url="https://univab.edu/ece",
                status=TargetStatus.COMPLETED,
            ),
            Target(
                university="Oxford",
                department="Physics",
                link="https://physics.ox.ac.uk",
                status=TargetStatus.FAILED,
                status_detail="403",
            ),
        ]
        sync_universities_excel(xlsx, targets)

        # Ensure no leftover .tmp files
        assert [p.name for p in tmp_path.iterdir()] == ["universities.xlsx"]

        wb_out = openpyxl.load_workbook(xlsx)
        try:
            assert wb_out.sheetnames == ["Targets", "Instructions"]
            assert wb_out["Instructions"]["A1"].value == "Do not delete this sheet"

            ws_t = wb_out["Targets"]
            assert [ws_t.cell(row=1, column=c).value for c in range(1, 6)] == [
                "Status",
                "Link",
                "Department",
                "University",
                "Notes",
            ]
            # Existing row updated in place, formatting & Notes preserved
            assert ws_t.cell(row=2, column=1).value == "completed"
            assert ws_t.cell(row=2, column=2).value == "https://univab.edu/ece"
            assert ws_t.cell(row=2, column=5).value == "Keep me"
            assert ws_t.cell(row=2, column=4).font.bold is True
            assert ws_t.cell(row=2, column=4).fill.fgColor.rgb == "00FFFF00"

            # New target appended respecting custom column order
            assert ws_t.cell(row=3, column=1).value == "failed: 403"
            assert ws_t.cell(row=3, column=2).value == "https://physics.ox.ac.uk"
            assert ws_t.cell(row=3, column=3).value == "Physics"
            assert ws_t.cell(row=3, column=4).value == "Oxford"
        finally:
            wb_out.close()

    def test_sync_creates_new_and_adds_missing_columns(self, tmp_path: Path) -> None:
        fresh = tmp_path / "new.xlsx"
        sync_universities_excel(
            fresh,
            [
                Target(
                    university="CUHK",
                    department="",
                    discovered_url="https://cuhk.edu.hk/depts",
                    status=TargetStatus.URL_FOUND,
                )
            ],
        )
        rows = read_universities_excel(fresh)
        assert rows == [
            {
                "university": "CUHK",
                "department": "",
                "link": "https://cuhk.edu.hk/depts",
                "status": "url-found",
            }
        ]

        # Existing minimal sheet with only University column
        minimal = tmp_path / "minimal.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.append(["University"])
        ws.append(["MIT"])
        wb.save(minimal)
        wb.close()

        sync_universities_excel(
            minimal,
            [Target(university="MIT", department="", link="https://mit.edu", status=TargetStatus.SKIPPED)],
        )
        rows_min = read_universities_excel(minimal)
        assert rows_min == [
            {
                "university": "MIT",
                "department": "",
                "link": "https://mit.edu",
                "status": "Skipped",
            }
        ]

    def test_write_template_universities_excel(self, tmp_path: Path) -> None:
        tpl = tmp_path / "sub" / "universities.xlsx"
        write_template_universities_excel(tpl)
        assert tpl.is_file()
        assert read_universities_excel(tpl) == []

        wb = openpyxl.load_workbook(tpl)
        try:
            ws = wb.worksheets[0]
            assert [ws.cell(row=1, column=i).value for i in range(1, 5)] == [
                "University Name",
                "Department Name",
                "Link",
                "Status",
            ]
            assert ws.freeze_panes == "A2"
            assert ws.cell(row=1, column=1).comment is not None
        finally:
            wb.close()


class TestFacultyExports:
    def _build_schema(self) -> Schema:
        return Schema.model_validate(
            {
                "columns": [
                    {"name": "English Full Name", "type": "extracted", "required": True},
                    {
                        "name": "Last Name",
                        "type": "formula",
                        "formula": '=TEXTAFTER([@[English Full Name]]," ")',
                    },
                    {"name": "Publications", "type": "fallback", "value": 99},
                    {"name": "Active", "type": "static", "value": False},
                    {"name": "ZeroFlag", "type": "static", "value": 0},
                    {"name": "Department", "type": "fallback", "value_from": "department"},
                    {"name": "Institution", "type": "static", "value_from": "university_name"},
                    {"name": "Listing URL", "type": "static", "value_from": "listing_url"},
                    {"name": "Profile URL", "type": "static", "value_from": "profile_url"},
                    {"name": "Tags", "type": "extracted"},
                ],
                "dedup_keys": ["English Full Name"],
            }
        )

    def _build_records(self) -> list[FacultyRecord]:
        return [
            FacultyRecord(
                record_key="r1",
                university="MIT",
                department="Electrical / Computer",
                data={
                    "English Full Name": "Alice Zhang",
                    "Publications": 0,
                    "Department": "",
                    "Tags": ["AI", "Systems"],
                    "_source_key": "must-never-leak",
                },
                source_url="https://eecs.mit.edu/people",
                profile_url="https://eecs.mit.edu/alice",
            ),
            FacultyRecord(
                record_key="r2",
                university="HKU",
                department="CS",
                data={
                    "English Full Name": "=HYPERLINK(\"bad\")",
                    "Publications": None,
                    "Department": "Dept of CS",
                },
                source_url="https://cs.hku.hk/people",
                profile_url="https://cs.hku.hk/bob",
            ),
        ]

    def test_export_faculty_excel_formulas_statics_falsy_and_changes(self, tmp_path: Path) -> None:
        schema = self._build_schema()
        records = self._build_records()
        changes = [
            ChangeEvent(
                run_id="run-1",
                university="MIT",
                department="Electrical / Computer",
                change_type="added",
                record_key="r1",
                display_name="Alice Zhang",
                details={"after": {"English Full Name": "Alice Zhang"}},
                changed_at="2026-12-16T00:00:00+00:00",
            )
        ]

        out_no_changes = tmp_path / "faculty_plain.xlsx"
        count1 = export_faculty_excel(
            out_no_changes,
            records,
            schema,
            changes=changes,
            include_changes=False,
        )
        assert count1 == 2

        wb1 = openpyxl.load_workbook(out_no_changes)
        try:
            assert wb1.sheetnames == ["Faculty"]
            ws = wb1["Faculty"]
            headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
            assert headers == schema.column_names()
            assert "_source_key" not in headers
            assert ws.freeze_panes == "A2"
            assert ws.auto_filter.ref == "A1:J3"

            # Row 2 assertions (falsy preservation, fallback, static metadata, formula translation)
            assert ws.cell(row=2, column=1).value == "Alice Zhang"
            assert ws.cell(row=2, column=2).value == '=TEXTAFTER(A2," ")'
            assert ws.cell(row=2, column=3).value == 0
            assert ws.cell(row=2, column=4).value is False
            assert ws.cell(row=2, column=5).value == 0
            assert ws.cell(row=2, column=6).value == "Electrical / Computer"
            assert ws.cell(row=2, column=7).value == "MIT"
            assert ws.cell(row=2, column=8).value == "https://eecs.mit.edu/people"
            assert ws.cell(row=2, column=9).value == "https://eecs.mit.edu/alice"
            assert ws.cell(row=2, column=10).value == "AI, Systems"

            # Row 3 assertions (formula advances to row 3, fallback uses value=99, '=' extracted stays string)
            assert ws.cell(row=3, column=2).value == '=TEXTAFTER(A3," ")'
            assert ws.cell(row=3, column=1).data_type == "s"
            assert ws.cell(row=3, column=3).value == 99
            assert ws.cell(row=3, column=6).value == "Dept of CS"
        finally:
            wb1.close()

        out_with_changes = tmp_path / "faculty_changes.xlsx"
        export_faculty_excel(
            out_with_changes,
            records,
            schema,
            changes=changes,
            include_changes=True,
        )
        wb2 = openpyxl.load_workbook(out_with_changes)
        try:
            assert wb2.sheetnames == ["Faculty", "Changes"]
            ws_chg = wb2["Changes"]
            assert ws_chg.cell(row=2, column=2).value == "run-1"
            assert ws_chg.cell(row=2, column=5).value == "added"
            assert ws_chg.cell(row=2, column=7).value == "Alice Zhang"
        finally:
            wb2.close()

    def test_export_faculty_excel_wide_formula_columns_beyond_z(self, tmp_path: Path) -> None:
        cols = [{"name": f"Col{i}", "type": "extracted"} for i in range(1, 28)]
        cols.append({"name": "Derived", "type": "formula", "formula": "=UPPER([@[Col27]])"})
        wide_schema = Schema.model_validate({"columns": cols})
        rec = FacultyRecord(
            record_key="k1",
            university="MIT",
            department="CS",
            data={"Col27": "hello"},
        )
        out = tmp_path / "wide.xlsx"
        export_faculty_excel(out, [rec], wide_schema)
        wb = openpyxl.load_workbook(out)
        try:
            ws = wb["Faculty"]
            assert ws["AB2"].value == "=UPPER(AA2)"
        finally:
            wb.close()

    def test_export_faculty_json_and_csv(self, tmp_path: Path) -> None:
        schema = self._build_schema()
        records = [
            FacultyRecord(
                record_key="r1",
                university="MIT",
                department="CS",
                data={
                    "English Full Name": "張三 Alice",
                    "Publications": 0,
                    "Tags": ["NLP"],
                    "ExtraTime": datetime(2026, 12, 16),
                    "_source_key": "never-emit",
                },
                source_url="https://cs.mit.edu",
                profile_url="https://cs.mit.edu/alice",
            )
        ]

        json_path = tmp_path / "out" / "faculty.json"
        csv_path = tmp_path / "out" / "faculty.csv"

        assert export_faculty_json(json_path, records, schema) == 1
        assert export_faculty_csv(csv_path, records, schema) == 1

        parsed_json = json.loads(json_path.read_text(encoding="utf-8"))
        assert len(parsed_json) == 1
        row_json = parsed_json[0]
        assert "_source_key" not in row_json
        assert list(row_json.keys()) == schema.column_names()
        assert row_json["Last Name"] == ""
        assert row_json["Publications"] == 0
        assert row_json["Active"] is False
        assert row_json["ZeroFlag"] == 0
        assert row_json["Listing URL"] == "https://cs.mit.edu"
        assert row_json["Profile URL"] == "https://cs.mit.edu/alice"

        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            csv_rows = list(csv.DictReader(fh))
        assert len(csv_rows) == 1
        assert list(csv_rows[0].keys()) == schema.column_names()
        assert csv_rows[0]["English Full Name"] == "張三 Alice"
        assert csv_rows[0]["Publications"] == "0"
        assert csv_rows[0]["Active"] == "False"

    def test_empty_exports_and_empty_workbook_sync(self, tmp_path: Path) -> None:
        empty_xlsx = tmp_path / "blank.xlsx"
        wb_blank = openpyxl.Workbook()
        wb_blank.save(empty_xlsx)
        wb_blank.close()
        assert read_universities_excel(empty_xlsx) == []

        sync_universities_excel(
            empty_xlsx,
            [Target(university="NTU", department="CS", status=TargetStatus.PENDING)],
        )
        assert read_universities_excel(empty_xlsx) == [
            {"university": "NTU", "department": "CS", "link": "", "status": ""}
        ]

        # Styled single-column existing workbook clones header style onto appended columns
        styled = tmp_path / "styled.xlsx"
        wb_styled = openpyxl.Workbook()
        ws_s = wb_styled.worksheets[0]
        ws_s["A1"] = "University Name"
        ws_s["A1"].font = Font(bold=True, color="FFFFFF")
        ws_s["A1"].fill = PatternFill(fill_type="solid", fgColor="1F4E78")
        ws_s["A2"] = "NUS"
        wb_styled.save(styled)
        wb_styled.close()

        sync_universities_excel(
            styled,
            [Target(university="NUS", department="", status=TargetStatus.COMPLETED)],
        )
        wb_check = openpyxl.load_workbook(styled)
        try:
            assert wb_check.worksheets[0]["B1"].font.bold is True
        finally:
            wb_check.close()

        # Empty record export + formula leak guard in JSON
        schema = self._build_schema()
        empty_out = tmp_path / "empty_faculty.xlsx"
        assert export_faculty_excel(empty_out, [], schema, include_changes=True) == 0
        wb_empty = openpyxl.load_workbook(empty_out)
        try:
            assert wb_empty.sheetnames == ["Faculty", "Changes"]
            assert wb_empty["Faculty"].auto_filter.ref == "A1:J1"
        finally:
            wb_empty.close()

        rec_with_raw_formula = FacultyRecord(
            record_key="r-formula",
            university="MIT",
            department="CS",
            data={"English Full Name": "Bob Lee", "Last Name": "=TEXTAFTER(A2,\" \")"},
        )
        json_out = tmp_path / "no_formula_leak.json"
        export_faculty_json(json_out, [rec_with_raw_formula], schema)
        loaded = json.loads(json_out.read_text(encoding="utf-8"))
        assert loaded[0]["Last Name"] == ""

