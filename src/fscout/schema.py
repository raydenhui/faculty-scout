"""Schema definition, validation rules, and fingerprinting for Faculty Scout."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ColumnType = Literal["extracted", "fallback", "formula", "static"]
ValueFromKey = Literal["university_name", "department", "listing_url", "profile_url"]

_RESERVED_COLUMNS = {"_source_key"}
_FORMULA_REF_PATTERN = re.compile(r"\[@\[([^\]]+)\]\]")
_EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_CJK_PATTERN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002ebef]")


class ColumnValidation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    regex: str | None = None
    max_length: int | None = Field(default=None, ge=1)
    min_length: int | None = Field(default=None, ge=0)
    contains_cjk: bool | None = None
    url_like: bool | None = None
    email: bool | None = None
    case_insensitive: bool = False

    @model_validator(mode="after")
    def _validate_constraints(self) -> ColumnValidation:
        if self.regex is not None:
            try:
                re.compile(self.regex)
            except re.error as exc:
                raise ValueError(f"Invalid validation regex {self.regex!r}: {exc}") from exc
        if self.min_length is not None and self.max_length is not None and self.min_length > self.max_length:
            raise ValueError(f"min_length ({self.min_length}) cannot exceed max_length ({self.max_length})")
        return self


class ColumnDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type: ColumnType
    hint: str | None = None
    formula: str | None = None
    comment: str | None = None
    value: Any | None = None
    value_from: ValueFromKey | None = None
    validation: ColumnValidation | None = None
    required: bool = False

    @model_validator(mode="after")
    def _validate_definition(self) -> ColumnDef:
        cleaned = self.name.strip()
        if not cleaned:
            raise ValueError("Column name cannot be blank")
        if cleaned in _RESERVED_COLUMNS:
            raise ValueError(f"Column name {cleaned!r} is reserved")
        self.name = cleaned

        if self.type == "formula" and not (self.formula and self.formula.strip()):
            raise ValueError(f"Formula column {self.name!r} must define a non-empty 'formula'")
        if self.type == "static" and self.value_from is None and self.value is None:
            raise ValueError(f"Static column {self.name!r} must define 'value_from' or 'value'")
        if self.type == "fallback" and self.value_from is None and self.value is None:
            raise ValueError(f"Fallback column {self.name!r} must define 'value_from' or 'value'")
        return self

    def is_extracted(self) -> bool:
        return self.type == "extracted"

    def is_fallback(self) -> bool:
        return self.type == "fallback"

    def is_formula(self) -> bool:
        return self.type == "formula"

    def is_static(self) -> bool:
        return self.type == "static"


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    columns: list[ColumnDef] = Field(default_factory=list)
    dedup_keys: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_schema(self) -> Schema:
        seen: set[str] = set()
        for col in self.columns:
            if col.name in seen:
                raise ValueError(f"Duplicate column name in schema: {col.name!r}")
            seen.add(col.name)

        for key in self.dedup_keys:
            if key not in seen:
                raise ValueError(f"dedup_key {key!r} does not match any column in schema")

        for col in self.columns:
            if col.type == "formula" and col.formula:
                for ref in _FORMULA_REF_PATTERN.findall(col.formula):
                    if ref not in seen:
                        raise ValueError(f"Formula in column {col.name!r} references unknown column {ref!r}")
        return self

    def extracted_columns(self) -> list[ColumnDef]:
        return [c for c in self.columns if c.is_extracted()]

    def fallback_columns(self) -> list[ColumnDef]:
        return [c for c in self.columns if c.is_fallback()]

    def extractable_columns(self) -> list[ColumnDef]:
        """Return columns populated via extraction (extracted + fallback)."""
        return [c for c in self.columns if c.is_extracted() or c.is_fallback()]

    def formula_columns(self) -> list[ColumnDef]:
        return [c for c in self.columns if c.is_formula()]

    def static_columns(self) -> list[ColumnDef]:
        return [c for c in self.columns if c.is_static()]

    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]

    def required_column_names(self) -> list[str]:
        return [c.name for c in self.columns if c.required]

    def fingerprint(self) -> str:
        """Stable SHA-256 hash covering extraction rules, hints, validations, and dedup keys."""
        payload = {
            "extractable": [
                {
                    "name": c.name,
                    "type": c.type,
                    "hint": c.hint,
                    "required": c.required,
                    "value": c.value,
                    "value_from": c.value_from,
                    "validation": c.validation.model_dump() if c.validation else None,
                }
                for c in self.extractable_columns()
            ],
            "static": [
                {"name": c.name, "value": c.value, "value_from": c.value_from}
                for c in self.static_columns()
            ],
            "dedup_keys": self.dedup_keys,
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def coerce_scalar(value: Any) -> Any:
    """Coerce list/dict LLM outputs into Excel-safe scalars without losing 0/False."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple, set)):
        parts = [str(item).strip() for item in value if item is not None and str(item).strip()]
        return ", ".join(parts)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def validate_value(
    col: ColumnDef,
    raw_value: Any,
    *,
    none_on_invalid: bool = False,
) -> tuple[Any, str | None]:
    """Normalize and validate one field value against a ColumnDef.

    Returns ``(normalized_value, warning_message)``.
    """
    if raw_value is None:
        return None, None

    value = coerce_scalar(raw_value)
    if isinstance(value, str):
        value = value.strip()
        if value == "":
            return "", None

    rules = col.validation
    if rules is None:
        return value, None

    text = str(value)
    failure: str | None = None

    if rules.min_length is not None and len(text) < rules.min_length:
        failure = f"{col.name}: length {len(text)} < min_length {rules.min_length}"
    elif rules.max_length is not None and len(text) > rules.max_length:
        failure = f"{col.name}: length {len(text)} > max_length {rules.max_length}"
    elif rules.email is True and not _EMAIL_PATTERN.fullmatch(text):
        failure = f"{col.name}: invalid email {text!r}"
    elif rules.url_like is True and not (text.startswith("http://") or text.startswith("https://")):
        failure = f"{col.name}: expected http(s) URL, got {text!r}"
    elif rules.url_like is False and (text.startswith("http://") or text.startswith("https://")):
        failure = f"{col.name}: unexpected URL {text!r}"
    elif rules.contains_cjk is True and not _CJK_PATTERN.search(text):
        failure = f"{col.name}: expected CJK characters in {text!r}"
    elif rules.contains_cjk is False and _CJK_PATTERN.search(text):
        failure = f"{col.name}: unexpected CJK characters in {text!r}"
    elif rules.regex is not None:
        flags = re.IGNORECASE if rules.case_insensitive else 0
        if not re.fullmatch(rules.regex, text, flags=flags):
            failure = f"{col.name}: value {text!r} did not match regex"

    if failure is not None:
        return (None if none_on_invalid else ""), failure
    return value, None


def load_schema(path: str | Path = "schema.json", *, allow_missing: bool = False) -> Schema:
    """Load and strictly validate `schema.json`."""
    schema_path = Path(path)
    if not schema_path.is_file():
        if allow_missing:
            return Schema()
        raise FileNotFoundError(f"Schema file not found: {schema_path}")
    data = json.loads(schema_path.read_text(encoding="utf-8"))
    schema = Schema.model_validate(data)
    if not schema.columns and not allow_missing:
        raise ValueError(f"Schema file defines no columns: {schema_path}")
    return schema


def default_schema_dict() -> dict[str, Any]:
    """Return a clean default schema matching `schema.json.example`."""
    return {
        "columns": [
            {
                "name": "Title",
                "type": "extracted",
                "hint": "Academic title such as Prof., Dr., or empty if not shown.",
                "validation": {"max_length": 40},
            },
            {
                "name": "English Full Name",
                "type": "extracted",
                "hint": "The faculty member's full name in English.",
                "required": True,
            },
            {
                "name": "Chinese Full Name",
                "type": "extracted",
                "hint": "The faculty member's Chinese name if listed, otherwise empty.",
                "validation": {"contains_cjk": True},
            },
            {
                "name": "Position",
                "type": "extracted",
                "hint": "Academic rank or position, e.g. Associate Professor.",
                "validation": {"max_length": 200},
            },
            {
                "name": "Email",
                "type": "extracted",
                "hint": "University email address.",
                "required": True,
                "validation": {"email": True},
            },
            {
                "name": "Department",
                "type": "fallback",
                "hint": "Official department name.",
                "value_from": "department",
                "validation": {"max_length": 150},
            },
            {
                "name": "Institution",
                "type": "static",
                "value_from": "university_name",
            },
            {
                "name": "Profile URL",
                "type": "static",
                "value_from": "profile_url",
            },
            {
                "name": "Remark",
                "type": "extracted",
                "hint": "Notable status or email protection note if relevant, otherwise empty.",
            },
        ],
        "dedup_keys": ["Email"],
    }
