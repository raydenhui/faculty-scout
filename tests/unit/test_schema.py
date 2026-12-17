"""Unit tests for schema definitions, validation rules, coercion, and fingerprinting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from fscout.schema import (
    ColumnDef,
    ColumnValidation,
    Schema,
    coerce_scalar,
    default_schema_dict,
    load_schema,
    validate_value,
)


class TestSchemaValidation:
    def test_forbids_extra_fields_on_all_models(self) -> None:
        with pytest.raises(ValidationError):
            ColumnValidation.model_validate({"email": True, "extra_rule": 1})

        with pytest.raises(ValidationError):
            ColumnDef.model_validate({"name": "Email", "type": "extracted", "unknown": True})

        with pytest.raises(ValidationError):
            Schema.model_validate({"columns": [], "extra_top": 1})

    def test_rejects_blank_reserved_and_duplicate_columns(self) -> None:
        with pytest.raises(ValidationError, match="blank"):
            ColumnDef(name="   ", type="extracted")

        with pytest.raises(ValidationError, match="reserved"):
            ColumnDef(name=" _source_key ", type="extracted")

        stripped = ColumnDef(name="  Email  ", type="extracted")
        assert stripped.name == "Email"

        with pytest.raises(ValidationError, match="Duplicate column name"):
            Schema(
                columns=[
                    ColumnDef(name="Email", type="extracted"),
                    ColumnDef(name=" Email ", type="extracted"),
                ]
            )

    def test_rejects_invalid_column_type_requirements_and_allows_falsy_scalars(self) -> None:
        with pytest.raises(ValidationError, match="formula"):
            ColumnDef(name="Full Label", type="formula", formula="   ")

        with pytest.raises(ValidationError, match="Static column"):
            ColumnDef(name="Inst", type="static")

        with pytest.raises(ValidationError, match="Fallback column"):
            ColumnDef(name="Dept", type="fallback")

        zero_static = ColumnDef(name="Count", type="static", value=0)
        false_fallback = ColumnDef(name="Active", type="fallback", value=False)
        assert zero_static.value == 0
        assert false_fallback.value is False

    def test_rejects_invalid_regex_min_gt_max_dedup_keys_and_formula_refs(self) -> None:
        with pytest.raises(ValidationError, match="Invalid validation regex"):
            ColumnValidation(regex="[unclosed")

        with pytest.raises(ValidationError, match="cannot exceed max_length"):
            ColumnValidation(min_length=10, max_length=5)

        with pytest.raises(ValidationError, match="dedup_key"):
            Schema(
                columns=[ColumnDef(name="Email", type="extracted")],
                dedup_keys=["NonExistent"],
            )

        with pytest.raises(ValidationError, match="unknown column"):
            Schema(
                columns=[
                    ColumnDef(name="English Full Name", type="extracted"),
                    ColumnDef(
                        name="Bad Formula",
                        type="formula",
                        formula='=CONCAT([@[English Full Name]]," ",[@[Missing Col]])',
                    ),
                ]
            )


class TestSchemaFingerprintAndLoading:
    def test_fingerprint_sensitivity(self) -> None:
        base = Schema.model_validate(default_schema_dict())
        fp_base = base.fingerprint()
        assert len(fp_base) == 64
        assert fp_base == base.fingerprint()

        # Hint change alters fingerprint
        diff_hint = base.model_copy(deep=True)
        diff_hint.columns[0].hint = "Updated academic title hint"
        assert diff_hint.fingerprint() != fp_base

        # Required flag change alters fingerprint
        diff_req = base.model_copy(deep=True)
        diff_req.columns[0].required = True
        assert diff_req.fingerprint() != fp_base

        # Validation change alters fingerprint
        diff_val = base.model_copy(deep=True)
        diff_val.columns[0].validation = ColumnValidation(max_length=25)
        assert diff_val.fingerprint() != fp_base

        # Dedup keys change alters fingerprint
        diff_dedup = base.model_copy(deep=True)
        diff_dedup.dedup_keys = ["English Full Name"]
        assert diff_dedup.fingerprint() != fp_base

        # Formula/comment additions do not alter extraction fingerprint
        with_formula = base.model_copy(deep=True)
        with_formula.columns.append(
            ColumnDef(
                name="Display",
                type="formula",
                formula='=CONCAT([@[English Full Name]]," - ",[@[Institution]])',
                comment="Display formula",
            )
        )
        assert with_formula.fingerprint() == fp_base

    def test_load_schema_strict_and_allow_missing(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing_schema.json"
        with pytest.raises(FileNotFoundError, match="Schema file not found"):
            load_schema(missing)

        empty_loaded = load_schema(missing, allow_missing=True)
        assert empty_loaded.columns == []

        empty_file = tmp_path / "empty.json"
        empty_file.write_text('{"columns": []}', encoding="utf-8")
        with pytest.raises(ValueError, match="defines no columns"):
            load_schema(empty_file)

        valid_file = tmp_path / "schema.json"
        valid_file.write_text(json.dumps(default_schema_dict()), encoding="utf-8")
        loaded = load_schema(valid_file)
        assert loaded.required_column_names() == ["English Full Name", "Email"]
        assert loaded.dedup_keys == ["Email"]


class TestCoerceAndValidateValue:
    def test_coerce_scalar_preserves_falsy_scalars_and_formats_containers(self) -> None:
        assert coerce_scalar(None) is None
        assert coerce_scalar(0) == 0
        assert coerce_scalar(0) is not False
        assert coerce_scalar(False) is False
        assert coerce_scalar(3.5) == 3.5
        assert coerce_scalar(["AI", None, " ", "Systems"]) == "AI, Systems"
        assert coerce_scalar({"b": 2, "a": 1}) == '{"a": 1, "b": 2}'

    def test_validate_value_rules_and_none_on_invalid(self) -> None:
        plain_col = ColumnDef(name="Notes", type="extracted")
        assert validate_value(plain_col, None) == (None, None)
        assert validate_value(plain_col, "   ") == ("", None)
        assert validate_value(plain_col, "  Dr. Alice  ") == ("Dr. Alice", None)
        assert validate_value(plain_col, 0) == (0, None)
        assert validate_value(plain_col, False) == (False, None)

        # Regex uses fullmatch, not partial search
        regex_col = ColumnDef(
            name="Code",
            type="extracted",
            validation=ColumnValidation(regex=r"[A-Z]{2}-\d{3}", case_insensitive=True),
        )
        assert validate_value(regex_col, " cs-101 ") == ("cs-101", None)
        val_bad_re, warn_bad_re = validate_value(regex_col, "prefix cs-101 suffix")
        assert val_bad_re == ""
        assert warn_bad_re is not None

        # CJK BMP and Extension-B+ support
        cjk_req = ColumnDef(name="CN", type="extracted", validation=ColumnValidation(contains_cjk=True))
        assert validate_value(cjk_req, "陳大文") == ("陳大文", None)
        assert validate_value(cjk_req, "林\U00020000明") == ("林\U00020000明", None)
        val_no_cjk, warn_no_cjk = validate_value(cjk_req, "Alice Chan", none_on_invalid=True)
        assert val_no_cjk is None
        assert warn_no_cjk is not None and "CJK" in warn_no_cjk

        cjk_forbid = ColumnDef(name="EN", type="extracted", validation=ColumnValidation(contains_cjk=False))
        assert validate_value(cjk_forbid, "Alice Chan") == ("Alice Chan", None)
        assert validate_value(cjk_forbid, "Alice 陳")[0] == ""

        # Tri-state url_like
        url_req = ColumnDef(name="Homepage", type="extracted", validation=ColumnValidation(url_like=True))
        assert validate_value(url_req, "https://cs.metro.edu/alice") == ("https://cs.metro.edu/alice", None)
        assert validate_value(url_req, "/relative/path", none_on_invalid=True)[0] is None

        url_forbid = ColumnDef(name="Title", type="extracted", validation=ColumnValidation(url_like=False))
        assert validate_value(url_forbid, "Professor") == ("Professor", None)
        assert validate_value(url_forbid, "https://evil.org")[0] == ""

        # Email validation
        email_col = ColumnDef(name="Email", type="extracted", validation=ColumnValidation(email=True))
        assert validate_value(email_col, " alice.johnson@cs.metro.edu ") == ("alice.johnson@cs.metro.edu", None)
        val_bad_email, warn_bad_email = validate_value(email_col, "not-an-email", none_on_invalid=True)
        assert val_bad_email is None
        assert warn_bad_email is not None and "invalid email" in warn_bad_email

        # Length validation
        len_col = ColumnDef(name="Rank", type="extracted", validation=ColumnValidation(min_length=3, max_length=12))
        assert validate_value(len_col, "Prof") == ("Prof", None)
        assert validate_value(len_col, "Dr")[0] == ""
        assert validate_value(len_col, "A" * 13, none_on_invalid=True)[0] is None
