"""Deterministic seeded property tests for HTML cleaning, chunking, hashing, dedup, and validation."""

from __future__ import annotations

import random
import re
from typing import Any

import pytest
from bs4 import BeautifulSoup

from fscout.config import DedupScope
from fscout.extractor import deduplicate_records, normalize_record
from fscout.html_cleaner import chunk_dom_blocks, clean_html
from fscout.models import FacultyRecord
from fscout.schema import ColumnDef, ColumnValidation, Schema, validate_value

pytestmark = pytest.mark.property

_SEED = 20261216


def _build_messy_html(rng: random.Random, idx: int) -> tuple[str, str]:
    base_url = rng.choice(
        [
            "https://cs.mit.edu/faculty/index.html",
            "https://www.hku.hk/dept/people/",
            "http://example.ac.uk/staff",
            "",
        ]
    )
    name = rng.choice(["Alice Smith", "Bob\xa0Jones", "陳大文", "Dr. O'Connor &amp; Co", "Prof. José"])
    email = f"prof{idx}@{rng.choice(['mit.edu', 'cs.hku.hk', 'ox.ac.uk'])}"
    rel_link = rng.choice(
        [
            f"/people/p{idx}",
            f"profile_{idx}.html",
            "#anchor",
            "javascript:void(0)",
            "",
        ]
    )
    chrome_wrap = rng.choice(["main", "header", "aside", "div"])
    include_non_chrome = rng.choice([True, False])

    parts: list[str] = []
    if rng.random() < 0.5:
        parts.append("<script>var x='<b>fake</b>';</script><style>.x{color:red}</style>")
    if rng.random() < 0.4:
        parts.append("<svg><circle cx='1' cy='1' r='1'/></svg><!-- noisy comment -->")
    if rng.random() < 0.4:
        parts.append("<noscript>Please enable JavaScript to view this page.</noscript>")
    if rng.random() < 0.3:
        parts.append(f"<noscript><div>Fallback {name} <a href='mailto:{email}'>Mail</a></div></noscript>")
    if include_non_chrome and chrome_wrap in ("header", "aside"):
        parts.append(f"<nav><a href='/nav{idx}'>Nav</a></nav><main><p>Body {idx}</p></main>")

    card = (
        f"<div class='card md:grid-cols-3 p-4' style='margin:0' onclick='noop()'>"
        f"<span itemprop='name'>{name}</span><br/>"
        f"<a href='mailto:{email.replace('@', '&#64;')}?subject=Hi'>Email</a>"
        f"<a href='{rel_link}' aria-label='Profile {idx}'>Profile</a>"
        f"<img src='/img/{idx}.png' alt='Photo {idx}'/>"
        f"<span data-email='{email}'></span>"
        f"</div>"
    )
    if rng.random() < 0.2:
        # Intentionally unclosed wrapper tag to exercise lxml malformed-HTML recovery
        parts.append(f"<{chrome_wrap}>{card}")
    else:
        parts.append(f"<{chrome_wrap}>{card}</{chrome_wrap}>")

    if rng.random() < 0.3:
        parts.append("\x00\x07")

    return "".join(parts), base_url


def test_clean_html_never_throws_and_is_idempotent() -> None:
    rng = random.Random(_SEED)
    for i in range(1200):
        raw_html, base_url = _build_messy_html(rng, i)
        c1 = clean_html(raw_html, base_url=base_url)
        c2 = clean_html(c1.html, base_url=base_url)

        assert c2.html == c1.html, f"Non-idempotent html at iter {i}"
        assert c2.text == c1.text, f"Non-idempotent text at iter {i}"
        assert c2.content_hash == c1.content_hash, f"Non-idempotent hash at iter {i}"
        assert c2.links == c1.links, f"Non-idempotent links at iter {i}"
        assert c2.mailto_emails == c1.mailto_emails, f"Non-idempotent mailto at iter {i}"

        assert "<script" not in c1.html.lower()
        assert "<style" not in c1.html.lower()
        assert "<svg" not in c1.html.lower()
        assert all(not u.lower().startswith(("javascript:", "mailto:")) for u in c1.links)


def test_chunk_dom_blocks_size_midtag_and_completeness() -> None:
    rng = random.Random(_SEED + 1)
    for i in range(1000):
        n_items = rng.randint(1, 18)
        tokens: list[str] = []
        blocks: list[str] = []
        for j in range(n_items):
            tok = f"TOK_{i}_{j}"
            tokens.append(tok)
            extra = " ".join(f"w{k}" for k in range(rng.randint(2, 25)))
            blocks.append(f"<div><h3>{tok}</h3><p>{extra}</p><a href='https://u.edu/{j}'>Link {j}</a></div>")
        html = f"<section>{''.join(blocks)}</section>"
        max_chars = rng.choice([120, 250, 500, 1200])

        chunks = chunk_dom_blocks(html, max_chars=max_chars)
        assert chunks
        for chunk in chunks:
            assert len(chunk) <= max_chars
            assert not re.search(r"<[^>]*$", chunk)
            assert not re.search(r"^[^<]*>", chunk)
            parsed = BeautifulSoup(chunk, "lxml")
            assert parsed is not None

        combined_text = " ".join(BeautifulSoup(c, "lxml").get_text(" ", strip=True) for c in chunks)
        for tok in tokens:
            assert tok in combined_text


def test_semantic_hash_sensitivity_and_whitespace_invariance() -> None:
    rng = random.Random(_SEED + 2)
    for i in range(1000):
        ws_a = " " * rng.randint(1, 4)
        ws_b = "\n" + " " * rng.randint(2, 6)
        name = rng.choice(["Alice", "Bob", "Carol", "張三"])
        domain = rng.choice(["mit.edu", "hku.hk", "stanford.edu"])
        base_url = f"https://{domain}/dept"

        html_a = (
            f"<main><p>{name}{ws_a}Smith</p>"
            f"<a href='mailto:a{i}@{domain}'>Email</a>"
            f"<a href='/p/{i}'>Profile</a></main>"
        )
        html_ws = (
            f"<main><p>{name}{ws_b}Smith</p>"
            f"<a href='mailto:a{i}@{domain}'>Email</a>"
            f"<a href='/p/{i}'>Profile</a></main>"
        )
        html_mail_mut = (
            f"<main><p>{name}{ws_a}Smith</p>"
            f"<a href='mailto:b{i}@{domain}'>Email</a>"
            f"<a href='/p/{i}'>Profile</a></main>"
        )
        html_link_mut = (
            f"<main><p>{name}{ws_a}Smith</p>"
            f"<a href='mailto:a{i}@{domain}'>Email</a>"
            f"<a href='/p/{i}_alt'>Profile</a></main>"
        )
        html_text_mut = (
            f"<main><p>{name}{ws_a}Jones</p>"
            f"<a href='mailto:a{i}@{domain}'>Email</a>"
            f"<a href='/p/{i}'>Profile</a></main>"
        )

        c_a = clean_html(html_a, base_url=base_url)
        c_ws = clean_html(html_ws, base_url=base_url)
        c_mail = clean_html(html_mail_mut, base_url=base_url)
        c_link = clean_html(html_link_mut, base_url=base_url)
        c_text = clean_html(html_text_mut, base_url=base_url)

        assert c_a.content_hash == c_ws.content_hash
        assert c_a.content_hash != c_mail.content_hash
        assert c_a.content_hash != c_link.content_hash
        assert c_a.content_hash != c_text.content_hash


def test_dedup_non_collapse_and_determinism() -> None:
    rng = random.Random(_SEED + 3)
    scopes: tuple[DedupScope, ...] = ("department", "university", "global")
    for i in range(1000):
        key_mode = rng.choice([["Email"], ["Department", "Email"], []])
        schema = Schema(
            columns=[
                ColumnDef(name="English Full Name", type="extracted"),
                ColumnDef(name="Department", type="fallback", value_from="department"),
                ColumnDef(name="Email", type="extracted"),
            ],
            dedup_keys=key_mode,
        )
        scope = rng.choice(scopes)

        n_recs = rng.randint(2, 10)
        batch: list[FacultyRecord] = []
        incomplete_count = 0
        for j in range(n_recs):
            uni = rng.choice(["MIT", "Stanford"])
            dept = rng.choice(["CS", "EE"])
            email_choice = rng.choice(["", "  ", None, f"a{j % 3}@{uni.lower()}.edu", f" A{j % 3}@{uni.lower()}.EDU "])
            rec = FacultyRecord(
                university=uni,
                department=dept,
                data={
                    "English Full Name": f"Prof {i}_{j}",
                    "Department": dept,
                    "Email": email_choice,
                },
                profile_url=f"https://u.edu/{i}/{j}" if rng.random() < 0.7 else "",
            )
            batch.append(rec)
            if not key_mode or any(
                (rec.data.get(k) is None or str(rec.data.get(k)).strip() == "") for k in key_mode
            ):
                incomplete_count += 1

        out1 = deduplicate_records(batch, schema, scope=scope)
        out2 = deduplicate_records(batch, schema, scope=scope)

        # Deterministic keys on repeat runs
        assert [r.record_key for r in out1] == [r.record_key for r in out2]
        assert all(r.record_key != "" for r in out1)

        # Unique (university, department, record_key) invariant
        seen_per_target: set[tuple[str, str, str]] = set()
        for r in out1:
            t_key = (r.university.strip().lower(), r.department.strip().lower(), r.record_key)
            assert t_key not in seen_per_target
            seen_per_target.add(t_key)

        # Incomplete-key records NEVER collapse
        out_incomplete = sum(
            1
            for r in out1
            if not key_mode
            or any((r.data.get(k) is None or str(r.data.get(k)).strip() == "") for k in key_mode)
        )
        assert out_incomplete == incomplete_count


def test_schema_validate_value_and_normalize_invariants() -> None:
    rng = random.Random(_SEED + 4)
    sample_values: list[Any] = [
        None,
        "",
        "   ",
        0,
        False,
        42,
        "alice@mit.edu",
        " ALICE@MIT.EDU ",
        "not-an-email",
        "https://cs.mit.edu/alice",
        "http://hku.hk/p",
        "/relative/path",
        "張三",
        "Prof. Ada Lovelace",
        "x" * 60,
        ["AI", "Systems"],
        {"k": "v"},
    ]
    for _ in range(1200):
        rule_kind = rng.choice(["none", "email", "url_true", "url_false", "cjk_true", "cjk_false", "len", "regex"])
        validation: ColumnValidation | None = None
        if rule_kind == "email":
            validation = ColumnValidation(email=True)
        elif rule_kind == "url_true":
            validation = ColumnValidation(url_like=True)
        elif rule_kind == "url_false":
            validation = ColumnValidation(url_like=False)
        elif rule_kind == "cjk_true":
            validation = ColumnValidation(contains_cjk=True)
        elif rule_kind == "cjk_false":
            validation = ColumnValidation(contains_cjk=False)
        elif rule_kind == "len":
            validation = ColumnValidation(min_length=2, max_length=25)
        elif rule_kind == "regex":
            validation = ColumnValidation(regex=r"[a-z]+@[a-z]+\.[a-z]{2,}", case_insensitive=True)

        col = ColumnDef(name="Field", type="extracted", validation=validation)
        raw_val = rng.choice(sample_values)
        none_on_invalid = rng.choice([True, False])

        val, warn = validate_value(col, raw_val, none_on_invalid=none_on_invalid)

        if validation is None and raw_val in (0, False):
            assert val == raw_val
            assert warn is None

        if warn is not None:
            assert val is (None if none_on_invalid else "")
        elif isinstance(val, str) and val != "" and validation is not None:
            if validation.max_length is not None:
                assert len(val) <= validation.max_length
            if validation.min_length is not None:
                assert len(val) >= validation.min_length
            if validation.email is True:
                assert "@" in val and "." in val.split("@", 1)[1]
            if validation.url_like is True:
                assert val.startswith(("http://", "https://"))
            if validation.url_like is False:
                assert not val.startswith(("http://", "https://"))

        # Check normalize_record preserves static/fallback invariants cleanly
        schema = Schema(
            columns=[
                col,
                ColumnDef(name="Uni", type="static", value_from="university_name"),
                ColumnDef(name="Zero", type="static", value=0),
                ColumnDef(name="Flag", type="fallback", value=False),
            ]
        )
        norm_data, _ = normalize_record(
            {"field": raw_val},
            schema,
            university="MIT",
            department="CS",
            none_on_invalid=none_on_invalid,
        )
        assert norm_data["Uni"] == "MIT"
        assert norm_data["Zero"] == 0 and norm_data["Zero"] is not False
        assert norm_data["Flag"] is False
