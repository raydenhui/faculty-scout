# Testing

All automated CI tests run offline, deterministically, and without touching the repository working
directory. Live LLM/HTTP checks live in the separate extraction evaluation harness and release
checklist.

## Four-Tier Testing Pyramid

```
                   ┌──────────────────────────────┐
                   │  Tier 4: Eval & Release Gate │  scripts/eval_extraction.py + checklist
                   ├──────────────────────────────┤
                   │  Tier 3: Integration Tests   │  tests/integration/ (@pytest.mark.integration)
                   ├──────────────────────────────┤
                   │  Tier 2: Property Tests      │  tests/property/ (@pytest.mark.property)
                   ├──────────────────────────────┤
                   │  Tier 1: Unit Tests          │  tests/unit/
                   └──────────────────────────────┘
```

### 1. Unit Tests (`tests/unit/`)

Cover pure logic, SQLite persistence, pure `openpyxl` I/O, URL/SSRF rules, HTML cleaning,
CSS/LLM extraction, crawler decisions, pipeline orchestration, service locking, CLI, REST API,
and MCP tools.

Rules:

- Do not mock what can be tested directly. Pass real strings, dicts, and `StateStore(tmp_path / ...)`
  instances instead of patching internals.
- Inject lightweight fakes (`FetcherProtocol`, `LLMClient`, `SearchProvider`, `httpx.MockTransport`)
  rather than calling real network sockets or LLM APIs.
- Assert exact values and fields, not merely `is not None` or `success is True`.
- When a test exposes a mismatch, fix the bug in source code rather than loosening the assertion.

### 2. Deterministic Seeded Property Tests (`tests/property/`)

Marked `@pytest.mark.property`. Test invariants across 1,000+ generated inputs from a fixed seed
(`random.Random(20261216)`) in `tests/property/test_invariants.py`:

- `clean_html` never throws and is idempotent (`clean_html(clean_html(x).html) == clean_html(x)`).
- `chunk_dom_blocks` respects `max_chars`, preserves all text tokens, and never splits mid-tag.
- `compute_semantic_hash` ignores whitespace noise while changing whenever text, `mailto:`, or
  links change.
- `deduplicate_records` is deterministic and never collapses records missing a configured dedup key.
- `validate_value` and `normalize_record` preserve `0`/`False` and enforce email, URL, length,
  CJK, and regex rules.

Rules for property tests:

- Generate realistic domain-shaped inputs (cards, `<br>`, entities, mixed CJK/English names, empty
  emails), not random noise that cannot occur in HTML or schemas.
- Assert only the promise the code actually makes.
- **Mutation check**: when adding or updating a property test, temporarily break the rule under test
  in `src/fscout/`, verify the property test fails on a deterministic seed iteration, then revert
  the break. A property test that stays green over broken behavior proves nothing.

### 3. Offline Frozen-Fixture Integration Tests (`tests/integration/`)

Marked `@pytest.mark.integration`. Wire `crawl_department()`, `run_pipeline()`, `FScoutService`,
and `excel.py` together against small, checked-in HTML pages and expected outputs under
`tests/fixtures/`, writing all outputs into pytest's `tmp_path`.

Rules:

- Zero real HTTP, DNS, Playwright network access, or live LLM calls.
- Never load `config.yaml` or `schema.json` from the repository root; pass `tmp_path` copies or
  committed fixture files.
- Never commit large scraped datasets or `.xlsx` binary outputs in `tests/fixtures/`; keep HTML
  fixtures concise and readable.

### 4. Extraction Evaluation Harness (`scripts/eval_extraction.py`)

Runs outside CI against frozen fixtures (or optionally a live config) to measure extraction
quality and catch accuracy regressions.

```sh
# Evaluate offline against tests/fixtures/manifest.json
.venv/bin/python scripts/eval_extraction.py --offline

# Save or compare against a baseline and fail if recall or required-field accuracy drops
.venv/bin/python scripts/eval_extraction.py --offline --baseline tests/fixtures/baseline.json
.venv/bin/python scripts/eval_extraction.py --offline --baseline tests/fixtures/baseline.json --gate

# Write detailed JSONL failure records for missed records or mismatched fields
.venv/bin/python scripts/eval_extraction.py --offline --failures-out data/logs/eval-failures.jsonl
```

#### Fixture Manifest Format (`tests/fixtures/manifest.json`)

Integration tests and `scripts/eval_extraction.py` share one manifest format under `tests/fixtures/`:

```json
{
  "version": 1,
  "cases": [
    {
      "name": "mit_cs_table",
      "html_file": "html/mit_cs.html",
      "base_url": "https://cs.mit.edu/faculty",
      "university": "MIT",
      "department": "Computer Science",
      "schema_file": "schemas/default.json",
      "expected_tier": "tier1",
      "expected_next_page_url": "https://cs.mit.edu/faculty?page=2",
      "expected_child_page_urls": [],
      "expected_records": [
        {
          "English Full Name": "Prof. Alice Smith",
          "Email": "alice@mit.edu",
          "Position": "Professor",
          "Department": "Computer Science",
          "Institution": "MIT"
        }
      ],
      "mock_plan": {
        "item_selector": "table.faculty > tbody > tr",
        "profile_url_selector": "a.profile",
        "fields": {
          "English Full Name": { "selector": "td.name", "attr": "text" },
          "Position": { "selector": "td.rank", "attr": "text" },
          "Email": { "selector": "a.email", "attr": "mailto" }
        },
        "next_page_selector": "a[rel='next']"
      },
      "mock_chunks": [
        {
          "records": [],
          "next_page_url": "",
          "child_page_urls": []
        }
      ]
    }
  ]
}
```

Field notes:

- `schema_file` (relative to `tests/fixtures/`) or inline `"schema": {...}` is optional; if omitted,
  `default_schema_dict()` is used.
- `expected_records` may be inline or loaded via `expected_records_file` (relative JSON path).
- `mock_plan` supplies the Tier 1 `CSSExtractionPlan` response when repeating containers trigger
  Tier 1. Omit `mock_plan` (or supply an unverified selector) to test fallback into Tier 2.
- `mock_chunks` supplies Tier 2 `ListingChunkResponse` payloads (a single object, a sequential list,
  or objects with `"match_text"` / `"simulate_truncation": true` to exercise `TruncationError`
  split-retry deterministically).
- `max_chunk_chars` (optional, default `12000`) can be lowered in a case to force multi-chunk
  splitting on compact fixtures.

## `tmp_path` Isolation Rule

Every test that reads or writes files (`fscout.db`, `universities.xlsx`, `faculty_data.xlsx`,
`faculty_data.json`, `schema.json`, `config.yaml`, logs) **must** operate inside pytest's `tmp_path`.
Never default an `export` test to CWD `faculty_data.json` or write into the repository root.

CI verifies both `git status --porcelain` and absence of leaked runtime files (`faculty_data.*`,
`universities.xlsx`, `schema.json`, `data/`, `logs/`, `*.db`, `*.lock`) after running `pytest`.

## CI Coverage and Test-Count Gates

`.github/workflows/ci.yml` enforces four gates on every push to `main` and every pull request:

1. **Static checks**: `.venv/bin/ruff check src tests scripts` and `.venv/bin/mypy src`.
2. **Line coverage floor**: `.venv/bin/pytest --cov=fscout --cov-fail-under=70 --junitxml=pytest.xml`.
3. **Test-count floor**: parses `pytest.xml` and fails if total executed tests fall below
   `MINIMUM_VALIDATION_TESTS` (initially `140`, raised as new milestones land) or if any test fails,
   errors, or skips.
4. **Clean working tree**: fails if tests modify tracked files or leave stray runtime files in CWD.
