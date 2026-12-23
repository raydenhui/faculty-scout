# AGENTS.md

Guidance for coding agents working on Faculty Scout. Read this before changing code.

## Project

Faculty Scout v2 extracts university faculty directories from public listing pages and exports
clean tables to Excel, JSON, and CSV. It runs as a CLI (`fscout`), a FastAPI server
(`fscout-api`), and an MCP server (`fscout-mcp`).

Three ideas explain the whole system:

1. **SQLite is the canonical store; Excel is an import/export boundary.** `StateStore`
   (`data/fscout.db`, WAL mode) holds targets, run progress, faculty records, change diffs, and
   compressed page snapshots. `universities.xlsx` and `faculty_data.xlsx` are read and written
   atomically through pure `openpyxl` helpers (`excel.py`), never held as an in-memory database.
2. **Hybrid DOM CSS + chunked structured extraction.** `html_cleaner.py` strips chrome and
   noise with BeautifulSoup/`lxml` while keeping `mailto:`, `br` line breaks, and resolved URLs.
   `extractor.py` detects repeating containers and tries a synthesized `CSSExtractionPlan` first
   (Tier 1). When a page is irregular or fails verification, it splits the DOM on element
   boundaries and runs bounded parallel Pydantic structured calls with `TruncationError`
   split-retry (Tier 2), followed by targeted detail-page visits for missing required fields.
3. **One service layer feeds every interface.** `FScoutService` (`service.py`) owns workspace
   paths, run locking, and async offloading. `cli.py`, `rest_api.py`, `mcp_server.py`, and
   `agent_api.py` are thin shells over that single service so behavior stays identical everywhere.

## Architecture and Ownership

Keep responsibilities inside their owning modules instead of leaking I/O into core logic or
formatting into the pipeline:

- `src/fscout/models.py`: Pydantic domain models (`TargetStatus`, `Target`, `FacultyRecord`,
  `ChangeEvent`, `PageSnapshot`, `RunRecord`, `ProgressEvent`, `FetchResult`, `CrawlOutcome`).
- `src/fscout/config.py`: strict v2 YAML loading (`extra="forbid"`), `${VAR:-default}` and `.env`
  resolution, config-relative path resolution, secret masking.
- `src/fscout/schema.py`: column schema (`extracted`, `fallback`, `static`, `formula`), field
  validation, and stable SHA-256 `Schema.fingerprint()`.
- `src/fscout/logging_config.py`: stderr-only logs, non-propagating `fscout.llm_conversation`
  file logger, and structured `FailureRecorder` JSONL output.
- `src/fscout/store.py`: thread-safe SQLite `StateStore` with atomic `commit_target_extraction`.
- `src/fscout/excel.py`: pure `openpyxl` (no pandas) Excel/JSON/CSV atomic import and export.
- `src/fscout/llm.py`, `search.py`, `fetcher.py`: async LLM providers, web search providers, and
  SSRF-guarded HTTP-first + lazy Playwright fetcher.
- `src/fscout/html_cleaner.py`, `extractor.py`: pure DOM cleaning, semantic hashing, repeating
  container detection, Tier 1 CSS / Tier 2 chunked extraction, normalization, deduplication.
- `src/fscout/crawler.py`, `pipeline.py`: discovery, recursive subtree cache checks, bounded
  BFS/DFS crawl, targeted detail visits, and incremental per-target commit orchestration.
- `src/fscout/service.py`, `agent_api.py`: workspace-pinned service, single-run lock, JSON envelope.
- `src/fscout/cli.py`, `rest_api.py`, `mcp_server.py`: thin CLI, HTTP, and MCP transport shells.

Read [docs/architecture.md](docs/architecture.md) for the data-flow diagram, SQLite schema,
extraction pipeline, and security model.

Key invariants to preserve when editing each area:

- **Schema and normalization**: `schema.py` forbids unknown keys, duplicate column names, invalid
  regexes, and unknown formula references at load time. Never store `_source_key` in user data;
  use `StateStore` keys `(university, department)` and `record_key` instead.
- **State and Excel boundaries**: `StateStore` (`store.py`) uses `''` (never `NULL`) for empty
  `department` so `UNIQUE(university, department)` works in SQLite. `excel.py` writes workbooks
  and JSON/CSV via temp files + `os.replace()` and translates `[@[Column]]` formulas per row.
- **SSRF and URL policy**: every fetched URL, redirect target, and crawled pagination/child/profile
  link passes `is_safe_url()`. Crawled pagination, child, and detail links also require
  `same_site(listing_url, candidate)` (handling multi-label academic TLDs like `.edu.hk`, `.ac.uk`).
- **Cache safety**: `page_snapshots` commits only inside `commit_target_extraction()` after
  extraction succeeds. Cache skip-unchanged checks both `CleanedPage.content_hash` and
  `Schema.fingerprint()` recursively across `subtree_urls`.
- **Hybrid extraction and detail visiting**: Tier 1 synthesizes `CSSExtractionPlan` from 3 sample
  items when `detect_repeating_containers(min_items=5)` matches and verifies `>= max(3, 0.7 *
  expected)` rows with `>= 60%` required-field coverage. Tier 2 chunks cleaned HTML at DOM
  boundaries (`<= 12,000` chars) and splits recursively on `TruncationError` (`finish_reason ==
  "length"`). Detail visiting filters strictly to records with `None`/missing required fields and a
  safe `same_site` `profile_url`, aborting after 5 consecutive detail errors.
- **Service and transport boundaries**: `FScoutService` pins a single workspace `config.yaml`,
  offloads blocking SQLite/Excel I/O via `asyncio.to_thread`, and guards runs with an in-process
  `asyncio.Lock` plus `StateStore.has_active_run()` (`409 Conflict` on overlap). `rest_api.py`
  and `mcp_server.py` enforce `FSCOUT_API_TOKEN` Bearer auth whenever set (except `/health`).
- **Docker and runtime**: `Dockerfile` runs as non-root `appuser` with Playwright browsers in
  `/ms-playwright`. `docker/entrypoint.sh` fixes `/app/data` ownership and uses `exec setpriv`
  (never `su -c`) so `SIGTERM` shuts down `fscout-api` or `fscout-mcp` cleanly.

## Commands and Scripts

Use `.venv/bin/` tools directly so checks run inside the project environment.

```sh
# Lint, type-check, and run the offline test suite with coverage
.venv/bin/ruff check src tests scripts
.venv/bin/mypy src
.venv/bin/pytest --cov=fscout --cov-fail-under=70

# Run specific test tiers
.venv/bin/pytest tests/unit -v
.venv/bin/pytest -m property -v
.venv/bin/pytest -m integration -v

# Run the offline extraction evaluation harness (not part of CI)
.venv/bin/python scripts/eval_extraction.py --offline
.venv/bin/python scripts/eval_extraction.py --offline --baseline tests/fixtures/baseline.json --gate

# Local CLI, REST API, and MCP servers
.venv/bin/fscout init
.venv/bin/fscout setup
.venv/bin/fscout install-browser
.venv/bin/fscout doctor
.venv/bin/fscout run --json
.venv/bin/fscout-api --host 127.0.0.1 --port 8000
.venv/bin/fscout-mcp --transport stdio
.venv/bin/fscout-mcp --transport sse --host 127.0.0.1 --port 8000
.venv/bin/fscout-mcp --transport http --host 127.0.0.1 --port 8000
```

Keep scripts in `scripts/` (`eval_extraction.py`, `install.sh`, `install.ps1`) standalone,
idempotent, fail-fast, and clean (`ruff`-clean for Python, `sh -n` for POSIX shell). Parameterize
paths/flags, avoid mutating repository defaults silently, and keep anything run more than once in
`scripts/` rather than duplicated in workflows or docs.

## Git Workflow and Releases

`main` is the only long-lived branch and must always pass CI.

1. **Branch from an up-to-date `main` before editing.** Use prefixes: `feat/`, `fix/`,
   `refactor/`, `test/`, `docs/`, `chore/`.
2. **Commit at working milestones.** Make one commit per logical stage, not one per file and not
   one giant dump at the end. A stage is one reviewable change you can explain in one sentence.
3. **Open one pull request per feature.** Fill out `.github/PULL_REQUEST_TEMPLATE.md` with exact
   verification commands, pass/fail/skip counts, and line coverage.
4. **Squash-merge, then delete the feature branch.** Never commit directly to `main` and never
   force-push `main`.

Use Conventional Commits for commit messages and squash-merge PR titles:

```
<type>(<scope>): <short summary>
```

Allowed types: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`, `perf`. Scopes match module
areas such as `store`, `fetcher`, `extractor`, `pipeline`, `api`, `mcp`, `cli`, `docker`, `ci`.

For releases, tag `vX.Y.Z` on `main` and derive release notes directly from git history rather than
memory:

```sh
git log --oneline "$(git describe --tags --abbrev=0)..main"
```

Verify `pyproject.toml` `version` and `src/fscout/__init__.py` `__version__` match the release tag,
and run every check in [docs/release-checklist.md](docs/release-checklist.md) before cutting a tag.

## Testing

All CI tests run 100% offline with zero real network calls and zero LLM API calls. The suite uses
four tiers:

1. **Unit tests (`tests/unit/`)**: pure logic, SQLite store, pure `openpyxl` I/O, URL/SSRF
   guards, HTML cleaning, CSS/chunked extraction, crawler, pipeline, service, CLI, REST, and MCP.
2. **Deterministic seeded property tests (`tests/property/`)**: marked `@pytest.mark.property`,
   using `random.Random(20261216)` across 1,000+ realistic inputs for HTML cleaning idempotence,
   DOM chunk bounds, semantic hash sensitivity, dedup non-collapse, and schema validation.
3. **Offline frozen-fixture integration tests (`tests/integration/`)**: marked
   `@pytest.mark.integration`, exercising the full pipeline from frozen HTML in `tests/fixtures/`
   to SQLite and Excel/JSON/CSV inside `tmp_path`.
4. **Eval harness (`scripts/eval_extraction.py`) + release checklist**: measures recall, precision,
   required-field accuracy, and regressions against frozen fixtures outside CI.

Do not mock pure functions that can be tested directly. Assert specific values, not just truthiness.
When a property or unit test catches a bug, fix the code, not the test. Check new or changed
property tests by temporarily mutating the rule in `src/fscout/` to verify the test fails. Read
[docs/testing.md](docs/testing.md) for fixture rules, mutation checks, and CI gates.

## Logging and Observability

- **Stderr only for logs.** `logging_config.configure()` attaches its `StreamHandler` to
  `sys.stderr` so stdout stays clean for `--json` CLI output and MCP `stdio` JSON-RPC framing.
- **Keep LLM traces isolated.** `fscout.llm_conversation` has `propagate = False`. Normal runs
  attach `NullHandler` at `CRITICAL + 1` so `--verbose` never dumps multi-hundred-kilobyte HTML
  prompts to stderr. Only `--debug` writes `debug_*.log` and `llm_*.log` under `config.logs_dir_path`
  (automatically rotated to the newest 10 files each).
- **Record structured failures.** Use `FailureRecorder` (`data/logs/failures-{run_id}.jsonl`) on
  discovery, fetch, extraction, and commit failures so operators inspect JSONL records instead of
  scraping console text.
- **Never log secrets.** Run config displays through `mask_secrets()` before printing or returning.

## Writing and Small Changes

Write plain prose with short sentences and common words. Use "use" instead of "utilize", "start"
instead of "initialize", and "check" instead of "ascertain". One idea per sentence.

- Comments explain *why*, not *what*. The code already shows what it does.
- Keep diffs small and local. Do not rewrite unrelated files, reformat untouched blocks, or add
  speculative abstractions ("three similar lines beat a premature interface").
- Avoid silent exception swallowing in pipeline or service boundaries; log context or attach
  structured error fields.
- Update `docs/architecture.md`, `docs/testing.md`, and `README.md` in the same pull request when a
  change alters behavior, config keys, CLI flags, API routes, or test counts.

## Boundaries

**Always**

- Run `ruff check src tests scripts`, `mypy src`, and `pytest --cov=fscout --cov-fail-under=70`
  before opening a pull request.
- Use `tmp_path` in every test that touches files, SQLite, or config.
- Validate public URLs with `is_safe_url()` and `same_site()` before fetching or following links.
- Commit `PageSnapshot` entries inside `StateStore.commit_target_extraction` only after extraction
  succeeds.
- Protect non-empty active records with `StateStore`'s 0-record wipe guard unless `confirmed_empty`
  is explicitly verified.
- Preserve falsy scalars (`0`, `False`) when resolving static/fallback schema columns and exports.
- Update living docs in the same PR as the code change.

**Never**

- Write `print()`, `Console()` on stdout, or log lines to stdout in `pipeline.py`, `crawler.py`,
  `service.py`, `agent_api.py`, `--json` CLI commands, or `fscout-mcp` stdio mode.
- Bypass `is_safe_url()`, `same_site()`, server-pinned workspace paths, or optional Bearer auth.
- Cache fetched HTML into `page_snapshots` before extraction completes (causes silent stale skips).
- Let tests write `faculty_data.*`, `universities.xlsx`, `schema.json`, or `data/` into the repo
  working directory.
- Add dependencies, commit directly to `main`, or force-push `main`.

## Known Limitations and References

- **JS-protected emails**: pages that decode emails only on user click (such as
  `[javascript protected email address]`) cannot be recovered from static or rendered HTML; note
  them rather than guessing addresses.
- **Anti-bot / CAPTCHA gates**: `detect_blocked_page()` surfaces HTTP `401`/`403`/`429`/`503` and
  Cloudflare/challenge titles as structured `FetchResult.blocked` errors; never automate CAPTCHA
  solving or bypasses.
- **First-run files**: `schema.json` and `universities.xlsx` are intentionally untracked; copy
  `schema.json.example` or run `fscout init` in a fresh workspace.

Reference docs:

- [docs/architecture.md](docs/architecture.md) — system layout, data flow, SQLite lifecycle,
  hybrid extraction, and REST/MCP security.
- [docs/testing.md](docs/testing.md) — 4-tier pyramid, fixture manifest format, `tmp_path`
  isolation, mutation checks, and CI gates.
- [docs/install-with-ai.md](docs/install-with-ai.md) — copy-paste AI-agent install prompt,
  step-by-step setup playbook, and MCP client configuration snippets.
- [docs/release-checklist.md](docs/release-checklist.md) — verifiable pre-release verification
  steps across CLI, REST, MCP, eval harness, and Docker.
