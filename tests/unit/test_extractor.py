"""Unit tests for hybrid DOM/LLM extractor, normalization, and deduplication."""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from fscout.extractor import (
    CSSExtractionPlan,
    CSSFieldRule,
    apply_css_plan,
    build_record_model,
    deduplicate_records,
    extract_detail_fields,
    extract_listing_page,
    normalize_record,
    verify_css_plan,
)
from fscout.html_cleaner import clean_html
from fscout.llm import TruncationError
from fscout.models import FacultyRecord
from fscout.schema import ColumnDef, ColumnValidation, Schema


def _make_schema(*, require_email: bool = True) -> Schema:
    return Schema(
        columns=[
            ColumnDef(name="English Full Name", type="extracted", hint="Full name", required=True),
            ColumnDef(
                name="Email",
                type="extracted",
                hint="Email address",
                required=require_email,
                validation=ColumnValidation(email=True),
            ),
            ColumnDef(name="Position", type="extracted", hint="Academic rank"),
            ColumnDef(
                name="Department",
                type="fallback",
                value_from="department",
                hint="Department name",
            ),
            ColumnDef(name="Institution", type="static", value_from="university_name"),
            ColumnDef(name="Listing URL", type="static", value_from="listing_url"),
            ColumnDef(name="Profile URL", type="static", value_from="profile_url"),
            ColumnDef(name="Count", type="static", value=0),
            ColumnDef(name="Active", type="fallback", value=False),
            ColumnDef(
                name="Full Label",
                type="formula",
                formula='=CONCAT([@[English Full Name]]," ",[@[Institution]])',
            ),
        ],
        dedup_keys=["Email"],
    )


class _ScriptedLLM:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []
        self.active = 0
        self.peak_active = 0

    async def complete_json(self, prompt: str, response_model: type[BaseModel], *, system: str = "") -> Any:
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        self.calls.append((response_model.__name__, prompt))
        try:
            await asyncio.sleep(0.01)
            raw = self._handler(prompt, response_model, len(self.calls))
            if isinstance(raw, BaseModel):
                return raw
            return response_model.model_validate(raw)
        finally:
            self.active -= 1


def test_build_record_model_aliases_and_coercion() -> None:
    cols = [
        ColumnDef(name="English Full Name", type="extracted", hint="Full name", required=True),
        ColumnDef(name="中文姓名", type="extracted", hint="Chinese name"),
        ColumnDef(name="Profile URL", type="extracted", hint="Profile"),
    ]
    model_cls = build_record_model(cols, include_profile_url=True)
    instance = model_cls.model_validate(
        {
            "English Full Name": "Alice Smith",
            "中文姓名": ["艾丽丝", "史密斯"],
            "Profile URL": "https://mit.edu/alice",
            "profile_url": "https://mit.edu/meta",
        }
    )
    dumped = instance.model_dump(by_alias=True)
    assert dumped == {
        "English Full Name": "Alice Smith",
        "中文姓名": "艾丽丝, 史密斯",
        "Profile URL": "https://mit.edu/alice",
        "profile_url": "https://mit.edu/meta",
    }

    no_prof_cls = build_record_model(cols[:1], include_profile_url=False)
    assert "profile_url" not in no_prof_cls.model_fields


def test_apply_css_plan_and_verify_css_plan() -> None:
    html = """
    <html><body><main>
      <div class="card">
        <h3>Dr. Alice<br>Smith</h3>
        <span class="rank">Professor</span>
        <span class="office">Room: 32-G812</span>
        <a class="mail" href="mailto:alice%40mit.edu?subject=Hi">Email</a>
        <a class="prof" href="/people/alice">Profile</a>
        <img src="/imgs/alice.png" alt="Alice"/>
      </div>
      <div class="card">
        <h3>Dr. Bob Jones</h3>
        <span class="rank">Associate Professor</span>
        <span class="office">Room: 32-G900</span>
        <span class="data-mail" data-email="bob@mit.edu"></span>
        <a class="prof" href="bob.html">Profile</a>
      </div>
      <div class="card">
        <h3>Dr. Carol Lee</h3>
        <span class="rank">Assistant Professor</span>
        <span class="office">Room: 32-G700</span>
        <a class="mail" href="mailto:carol@mit.edu">Email</a>
        <a class="prof" href="/people/carol">Profile</a>
      </div>
    </main></body></html>
    """
    plan = CSSExtractionPlan(
        item_selector="div.card",
        profile_url_selector="a.prof",
        fields={
            "English Full Name": CSSFieldRule(selector="h3", attr="text"),
            "Position": CSSFieldRule(selector="span.rank", attr="text"),
            "Email": CSSFieldRule(selector="a.mail", attr="mailto"),
            "Office": CSSFieldRule(selector="span.office", attr="text", regex=r"Room:\s*(\S+)"),
            "Photo": CSSFieldRule(selector="img", attr="src"),
        },
    )
    rows = apply_css_plan(html, plan, base_url="https://cs.mit.edu/faculty/dir.html")
    assert len(rows) == 3
    assert rows[0]["English Full Name"] == "Dr. Alice\nSmith"
    assert rows[0]["Email"] == "alice@mit.edu"
    assert rows[0]["Office"] == "32-G812"
    assert rows[0]["Photo"] == "https://cs.mit.edu/imgs/alice.png"
    assert rows[0]["profile_url"] == "https://cs.mit.edu/people/alice"
    assert rows[1]["profile_url"] == "https://cs.mit.edu/faculty/bob.html"

    # Invalid CSS selector / regex gracefully returns empty
    bad_plan = CSSExtractionPlan(item_selector="div[[invalid", fields={})
    assert apply_css_plan(html, bad_plan) == []

    schema = _make_schema()
    ok, reason = verify_css_plan(rows, expected_count=3, schema=schema)
    assert ok, reason

    # Missing required email in 2/3 records -> < 60% fails verification
    ok_low_email, reason_low = verify_css_plan(rows, expected_count=3, schema=schema)
    assert ok_low_email  # 2/3 = 66.7% >= 60%
    rows_missing_email = [
        {"English Full Name": "A", "Email": ""},
        {"English Full Name": "B", "Email": ""},
        {"English Full Name": "C", "Email": "c@mit.edu"},
    ]
    ok_fail, reason_fail = verify_css_plan(rows_missing_email, expected_count=3, schema=schema)
    assert not ok_fail
    assert "Email" in reason_fail

    ok_count_fail, _ = verify_css_plan(rows[:2], expected_count=5, schema=schema)
    assert not ok_count_fail


async def test_extract_listing_page_tier1_deterministic() -> None:
    cards = "".join(
        f"""
        <div class="faculty-card">
          <h3 class="name">Prof. Member {i}</h3>
          <p class="pos">Professor</p>
          <a class="email" href="mailto:m{i}@mit.edu">m{i}@mit.edu</a>
          <a class="profile" href="/people/m{i}">View</a>
        </div>
        """
        for i in range(8)
    )
    html = f"""
    <html><body>
      <main>
        <div id="faculty-list">{cards}</div>
        <a href="/faculty/emeritus">Emeritus</a>
      </main>
      <nav class="pagination">
        <a rel="next" href="/faculty?page=2">Next</a>
      </nav>
    </body></html>
    """
    schema = _make_schema()

    def handler(prompt: str, response_model: type[BaseModel], call_idx: int) -> dict[str, Any]:
        assert response_model is CSSExtractionPlan
        return {
            "item_selector": "#faculty-list > div.faculty-card",
            "profile_url_selector": "a.profile",
            "fields": {
                "English Full Name": {"selector": "h3.name", "attr": "text"},
                "Position": {"selector": "p.pos", "attr": "text"},
                "Email": {"selector": "a.email", "attr": "mailto"},
            },
            "next_page_selector": "a[rel='next']",
        }

    llm = _ScriptedLLM(handler)
    result = await extract_listing_page(
        llm,
        html,
        schema,
        base_url="https://cs.mit.edu/faculty?page=1",
        known_urls=["https://cs.mit.edu/faculty?page=1"],
    )
    assert result.used_css_plan is True
    assert len(llm.calls) == 1
    assert len(result.records) == 8
    assert result.records[0]["English Full Name"] == "Prof. Member 0"
    assert result.records[7]["Email"] == "m7@mit.edu"
    assert result.records[7]["profile_url"] == "https://cs.mit.edu/people/m7"
    assert result.next_page_url == "https://cs.mit.edu/faculty?page=2"
    assert "https://cs.mit.edu/faculty/emeritus" in result.child_page_urls
    assert all(f"https://cs.mit.edu/people/m{i}" not in result.child_page_urls for i in range(8))


async def test_extract_listing_page_tier1_fallback_and_tier2_parallel_truncation_split() -> None:
    cards = "".join(
        f"""
        <div class="faculty-card">
          <h3 class="name">Prof. Ada {i}</h3>
          <p class="pos">Associate Professor</p>
          <a class="email" href="mailto:ada{i}@mit.edu">Email</a>
          <a class="profile" href="/p/ada{i}">Profile</a>
        </div>
        """
        for i in range(6)
    )
    html = f"<html><body><main><div id='list'>{cards}</div></main></body></html>"
    schema = _make_schema()

    def handler(prompt: str, response_model: type[BaseModel], call_idx: int) -> dict[str, Any]:
        if response_model is CSSExtractionPlan:
            # Intentionally broken CSS plan -> triggers Tier 1 verification failure -> Tier 2 fallback
            return {
                "item_selector": "div.nonexistent",
                "profile_url_selector": "",
                "fields": {"English Full Name": {"selector": "h3", "attr": "text"}},
            }
        # Tier 2: simulate TruncationError whenever a chunk still has >= 2 faculty cards
        card_hits = [int(n) for n in __import__("re").findall(r"Prof\. Ada (\d+)", prompt)]
        if len(card_hits) >= 2:
            raise TruncationError("max_tokens reached")
        records = [
            {
                "English Full Name": f"Prof. Ada {idx}",
                "Email": f"ada{idx}@mit.edu",
                "Position": "Associate Professor",
                "profile_url": f"/p/ada{idx}",
            }
            for idx in card_hits
        ]
        return {
            "records": records,
            "next_page_url": None,
            "child_page_urls": ["/faculty/lecturers", f"/p/ada{card_hits[0]}" if card_hits else ""],
        }

    llm = _ScriptedLLM(handler)
    result = await extract_listing_page(
        llm,
        html,
        schema,
        base_url="https://cs.mit.edu/faculty",
        known_urls=["https://cs.mit.edu/faculty/already"],
        max_chunk_chars=12000,
        max_concurrency=1,  # Must NOT deadlock on recursive split even at concurrency=1!
    )
    assert result.used_css_plan is False
    assert any("falling back" in w.lower() for w in result.warnings)
    names = sorted(r["English Full Name"] for r in result.records)
    assert names == [f"Prof. Ada {i}" for i in range(6)]
    assert result.records[0]["profile_url"].startswith("https://cs.mit.edu/p/ada")
    assert result.child_page_urls == ["https://cs.mit.edu/faculty/lecturers"]


async def test_extract_listing_page_tier2_parallel_concurrency_cap() -> None:
    blocks = "".join(
        f"<section><h2>Group {i}</h2><p>Prof. Person {i} - p{i}@mit.edu</p></section>" for i in range(6)
    )
    html = f"<html><body><main>{blocks}</main></body></html>"
    schema = _make_schema()

    def handler(prompt: str, response_model: type[BaseModel], call_idx: int) -> dict[str, Any]:
        nums = [int(n) for n in __import__("re").findall(r"Prof\. Person (\d+)", prompt)]
        return {
            "records": [
                {"English Full Name": f"Prof. Person {n}", "Email": f"p{n}@mit.edu"} for n in nums
            ],
            "next_page_url": "/faculty?p=2",
            "child_page_urls": [],
        }

    llm = _ScriptedLLM(handler)
    res = await extract_listing_page(
        llm,
        html,
        schema,
        base_url="https://cs.mit.edu/faculty",
        max_chunk_chars=110,
        max_concurrency=2,
    )
    assert len(res.records) == 6
    assert 1 <= llm.peak_active <= 2
    assert res.next_page_url == "https://cs.mit.edu/faculty?p=2"


async def test_extract_detail_fields_targeted_and_truncation_fallback() -> None:
    raw = """
    <html><body><main>
      <h1>Prof. Jane Doe</h1>
      <p>Professor of Computer Science</p>
      <a href="mailto:jdoe@mit.edu">Email</a>
      <aside>Chair: Prof. Other Person (other@mit.edu)</aside>
    </main></body></html>
    """
    cleaned = clean_html(raw, base_url="https://cs.mit.edu/people/jdoe")
    target_cols = [
        ColumnDef(name="Email", type="extracted", validation=ColumnValidation(email=True)),
        ColumnDef(name="Position", type="extracted"),
    ]

    def handler(prompt: str, response_model: type[BaseModel], call_idx: int) -> dict[str, Any]:
        assert "Prof. Jane Doe" in prompt
        if call_idx == 1:
            raise TruncationError("truncated first try")
        return {"Email": "jdoe@mit.edu", "Position": "Professor of Computer Science"}

    llm = _ScriptedLLM(handler)
    extracted = await extract_detail_fields(llm, cleaned, target_cols, person_name="Prof. Jane Doe")
    assert extracted == {"Email": "jdoe@mit.edu", "Position": "Professor of Computer Science"}
    assert await extract_detail_fields(llm, cleaned, [], person_name="Prof. Jane Doe") == {}


def test_normalize_record_static_fallback_aliases_and_validation() -> None:
    schema = _make_schema()
    raw = {
        "english_full_name": "  Dr. Alice Smith  ",
        "EMAIL": "invalid-not-an-email",
        "position": "Professor",
        "profile_url": "https://cs.mit.edu/people/alice",
    }
    data, warnings = normalize_record(
        raw,
        schema,
        university="MIT",
        department="Computer Science",
        listing_url="https://cs.mit.edu/faculty",
        profile_url="",
        none_on_invalid=False,
    )
    assert data["English Full Name"] == "Dr. Alice Smith"
    assert data["Email"] == ""
    assert any("Email" in w for w in warnings)
    assert data["Position"] == "Professor"
    assert data["Department"] == "Computer Science"
    assert data["Institution"] == "MIT"
    assert data["Listing URL"] == "https://cs.mit.edu/faculty"
    assert data["Profile URL"] == "https://cs.mit.edu/people/alice"
    # Falsy 0 and False MUST be preserved
    assert data["Count"] == 0
    assert data["Count"] is not False
    assert data["Active"] is False
    assert "Full Label" not in data

    # Check none_on_invalid=True returns None instead of ""
    data_none, warnings_none = normalize_record(
        raw,
        schema,
        university="MIT",
        department="CS",
        listing_url="https://cs.mit.edu/faculty",
        profile_url="https://cs.mit.edu/override",
        none_on_invalid=True,
    )
    assert data_none["Email"] is None
    assert data_none["Profile URL"] == "https://cs.mit.edu/override"
    assert len(warnings_none) == 1


def test_deduplicate_records_case_normalization_scopes_and_no_blank_collapse() -> None:
    schema_multi = Schema(
        columns=[
            ColumnDef(name="English Full Name", type="extracted"),
            ColumnDef(name="Department", type="fallback", value_from="department"),
            ColumnDef(name="Email", type="extracted"),
            ColumnDef(name="Position", type="extracted"),
        ],
        dedup_keys=["Department", "Email"],
    )

    records = [
        FacultyRecord(
            university="MIT",
            department="CS",
            data={"English Full Name": "Alice", "Department": "CS", "Email": " Alice@MIT.edu ", "Position": ""},
            profile_url="",
        ),
        FacultyRecord(
            university="MIT",
            department="CS",
            data={"English Full Name": "Alice", "Department": "cs", "Email": "alice@mit.edu", "Position": "Prof"},
            profile_url="https://cs.mit.edu/alice",
        ),
        # Two email-less faculty in the same CS department -> MUST NOT collapse!
        FacultyRecord(
            university="MIT",
            department="CS",
            data={"English Full Name": "NoEmail One", "Department": "CS", "Email": ""},
            profile_url="https://cs.mit.edu/one",
        ),
        FacultyRecord(
            university="MIT",
            department="CS",
            data={"English Full Name": "NoEmail Two", "Department": "CS", "Email": None},
            profile_url="https://cs.mit.edu/two",
        ),
        # Same Alice email in another department / university
        FacultyRecord(
            university="MIT",
            department="EE",
            data={"English Full Name": "Alice", "Department": "EE", "Email": "alice@mit.edu"},
        ),
        FacultyRecord(
            university="Stanford",
            department="CS",
            data={"English Full Name": "Alice", "Department": "CS", "Email": "alice@mit.edu"},
        ),
    ]

    dept_dedup = deduplicate_records(records, schema_multi, scope="department")
    assert len(dept_dedup) == 5
    alice_cs = dept_dedup[0]
    assert alice_cs.data["Position"] == "Prof"
    assert alice_cs.profile_url == "https://cs.mit.edu/alice"
    assert alice_cs.record_key != ""

    no_email_1, no_email_2 = dept_dedup[1], dept_dedup[2]
    assert no_email_1.data["English Full Name"] == "NoEmail One"
    assert no_email_2.data["English Full Name"] == "NoEmail Two"
    assert no_email_1.record_key != ""
    assert no_email_2.record_key != ""
    assert no_email_1.record_key != no_email_2.record_key

    # Deterministic re-run produces identical record_keys
    dept_dedup_repeat = deduplicate_records(records, schema_multi, scope="department")
    assert [r.record_key for r in dept_dedup] == [r.record_key for r in dept_dedup_repeat]

    # Single-key Email schema to test university and global scopes
    email_schema = Schema(
        columns=[
            ColumnDef(name="English Full Name", type="extracted"),
            ColumnDef(name="Email", type="extracted"),
        ],
        dedup_keys=["Email"],
    )
    uni_dedup = deduplicate_records(records, email_schema, scope="university")
    assert len(uni_dedup) == 4  # MIT Alice EE collapses into MIT Alice CS; Stanford Alice stays
    global_dedup = deduplicate_records(records, email_schema, scope="global")
    assert len(global_dedup) == 3  # Stanford Alice also collapses into MIT Alice
