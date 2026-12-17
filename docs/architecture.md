# Architecture

Faculty Scout v2 separates web fetching, DOM/LLM extraction, SQLite state persistence, Excel/JSON
boundaries, and transport shells behind one shared async service layer.

## Module Map

```
src/fscout/
  models.py          Domain models: TargetStatus, Target, FacultyRecord, ChangeEvent,
                     PageSnapshot, RunRecord, ProgressEvent, FetchResult, SearchResult, CrawlOutcome.
  config.py          Strict AppConfig loader (version: 2, extra="forbid"), ${VAR:-default} and .env
                     expansion, config-dir-relative path resolution, mask_secrets().
  schema.py          Schema & ColumnDef validation (extracted, fallback, static, formula),
                     validate_value(), Schema.fingerprint().
  logging_config.py  Stderr logging, isolated fscout.llm_conversation trace files (--debug only),
                     thread-safe FailureRecorder JSONL writer.
  store.py           SQLite StateStore (WAL, busy_timeout=5000, RLock) for targets, runs,
                     faculty_records, compressed page_snapshots, and changes audit events.
  excel.py           Pure openpyxl (no pandas) atomic import/export: read_universities_excel,
                     sync_universities_excel, export_faculty_excel, export_faculty_json/csv.
  llm.py             LLMClient protocol, OpenAI/DeepSeek/Azure + lazy Anthropic/Google clients,
                     TruncationError detection, Retry-After tenacity retries.
  search.py          SearchProvider protocol (DuckDuckGo, Serper, Tavily, Brave) + exact-host
                     is_blocked_domain().
  fetcher.py         SSRF-safe Fetcher (is_safe_url, canonicalize_url, same_site,
                     detect_blocked_page, needs_browser_render), pooled httpx + lazy Playwright.
  html_cleaner.py    BeautifulSoup/lxml cleaner, semantic hash, repeating container detector,
                     DOM-boundary chunk_dom_blocks().
  extractor.py       Hybrid Tier 1 CSS synthesis + Tier 2 parallel chunked LLM extraction with
                     TruncationError split-retry, detail extraction, normalize_record, dedup.
  crawler.py         Department & URL discovery, recursive subtree unchanged check, BFS/DFS crawl,
                     targeted detail visitor with consecutive-error circuit breaker.
  pipeline.py        Pure async orchestration (zero stdout), per-target atomic commits, 0-record
                     wipe guard, FailureRecorder, final Excel export & target sync.
  service.py         FScoutService pinned to workspace config, single active run lock, thread
                     offloading for SQLite/Excel I/O.
  agent_api.py       Plain JSON-envelope async facade over FScoutService.
  cli.py             Click CLI (`fscout`) rendering Rich progress/tables and clean `--json`.
  rest_api.py        FastAPI server (`fscout-api`) with optional Bearer auth and async job routes.
  mcp_server.py      FastMCP server (`fscout-mcp`) for stdio, SSE (`/sse`), and HTTP (`/mcp`).
```

## End-to-End Data Flow

```
  universities.xlsx (optional input)
          │ read_universities_excel()
          ▼
  StateStore.sync_targets_from_rows() ──► SQLite targets table (data/fscout.db)
                                                │
          ┌─────────────────────────────────────┴─────────────────────────────────────┐
          ▼                                                                           ▼
  Phase 1: Department Discovery (university-only targets)                  Phase 2: Department Crawl
  discover_departments() ──► upsert child (uni, dept) rows                 crawl_department() per target
                                                                                      │
                                      ┌───────────────────────────────────────────────┤
                                      ▼                                               ▼
                        effective_url or discover_listing_url()         Fetcher (HTTP -> Playwright)
                                                                                      │
                                                                                      ▼
                                                                      clean_html() + check_subtree_unchanged()
                                                                         ├── unchanged & cached ─► SKIPPED
                                                                         └── changed / --force  ─► extract
                                                                                      │
                                                      ┌───────────────────────────────┤
                                                      ▼                               ▼
                                      Tier 1: detect_repeating_containers()   Tier 2: chunk_dom_blocks()
                                      -> CSSExtractionPlan + verify()         -> parallel LLM + split-retry
                                                      │                               │
                                                      └───────────────┬───────────────┘
                                                                      ▼
                                                       normalize_record(none_on_invalid=True)
                                                                      │
                                                       missing required/None & safe profile_url?
                                                                      ├── yes ─► visit detail page (<=5 errors)
                                                                      └── no  ─► skip detail fetch
                                                                      │
                                                                      ▼
                                                       normalize_record(none_on_invalid=False)
                                                       + deduplicate_records()
                                                                      │
                                                                      ▼
                                              StateStore.commit_target_extraction()  [ONE TRANSACTION]
                                               - 0-record wipe guard (needs confirmed_empty)
                                               - diff faculty_records -> insert changes events
                                               - zlib-compress & upsert page_snapshots
                                               - mark target completed
                                                                      │
                                                                      ▼
                                              export_faculty_excel() + sync_universities_excel()
                                              (atomic .tmp write + os.replace)
```

## SQLite Schema and Atomic Commit Lifecycle

`StateStore` configures `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`,
`PRAGMA busy_timeout=5000`, and `PRAGMA foreign_keys=ON` behind a `threading.RLock`. Five tables
persist all state:

| Table | Key / Uniqueness | Purpose |
|---|---|---|
| `targets` | `UNIQUE(university, department)` (`''` for university-only) | Queue state (`pending`, `url_found`, `running`, `completed`, `skipped`, `failed`), explicit `link`, `discovered_url`, `last_run_id`. |
| `runs` | `id TEXT PRIMARY KEY` | Background/CLI job progress (`total`, `done`, `successful`, `failed`, `skipped`, `status`, `summary_json`). |
| `faculty_records` | `UNIQUE(university, department, record_key)` | Canonical JSON payload (`data_json`), `source_url`, `profile_url`, `warnings_json`, `status` (`active` or `removed`), `first_seen`, `last_seen`. |
| `page_snapshots` | `url TEXT PRIMARY KEY` | Canonical URL, `content_hash`, zlib-compressed `html_gz`, `subtree_urls_json`, `schema_fingerprint`, `fetched_at`. |
| `changes` | `id INTEGER PRIMARY KEY` | Audit trail (`added`, `updated`, `removed`, `reappeared`) keyed by `run_id` and `(university, department)`. |

### Commit Invariants

1. **No write-before-commit caching.** `Fetcher` and `crawl_department()` hold crawled HTML and
   computed hashes in memory for the current target only. `page_snapshots` are written exclusively
   inside `StateStore.commit_target_extraction()`, preventing a failed LLM call or stopped run
   from poisoning future skip-unchanged checks.
2. **0-record wipe guard.** If incoming `records` is empty while active rows already exist for
   `(university, department)` and `confirmed_empty=False`, `commit_target_extraction()` raises
   `ValueError` and the pipeline marks the target `failed` without deleting prior records.
3. **Skip-unchanged verification.** `check_subtree_unchanged()` requires every page in the
   recursive `subtree_urls` graph (guarded by a `visited` set) to exist in `page_snapshots`, share
   the current `Schema.fingerprint()`, and match its re-fetched `CleanedPage.content_hash`. Any
   change to `schema.json` columns, hints, validations, or dedup keys invalidates the fingerprint.
4. **Atomic exports.** `excel.py` writes `faculty_data.xlsx`, `universities.xlsx`, JSON, and CSV
   to a temporary file in the target's parent directory and promotes it via `os.replace()`. Existing
   extra sheets, column order, and cell styles in `universities.xlsx` are preserved.

## Hybrid Extraction and Detail Visiting

1. **DOM cleaning (`html_cleaner.py`)**:
   - Strips control characters, comments, `<script>`, `<style>`, `<svg>`, `<iframe>`, `<template>`,
     and JS-boilerplate `<noscript>` blocks while keeping `<noscript>` blocks that hold contacts.
   - Drops `<nav>`, `<header>`, `<footer>`, `<aside>` chrome unless a page wraps all meaningful
     body text inside `<header>` or `<aside>` (guarding against empty output). Preserves `<header>`
     and `<footer>` inside `<article>`.
   - Converts `<br>` and block elements into line breaks, decodes entities (`&#64;`), keeps `mailto:`
     and `data-email`/`data-mail`, resolves relative links via `urljoin(base_url, ...)`, and hashes
     normalized text + sorted `mailto_emails` + sorted `links` into `content_hash`.
2. **Tier 1 (CSS plan synthesis)**:
   - `detect_repeating_containers(raw_html, min_items=5)` locates sibling groups with stable
     tag/class signatures before attribute pruning.
   - Sends up to 3 sample HTML items to `llm.complete_json(..., CSSExtractionPlan)`.
   - Applies selectors across all items with `apply_css_plan()` and checks `verify_css_plan()`
     (`>= max(3, 0.7 * expected)` rows and `>= 60%` population on required columns).
   - Extracts pagination (`next_page_url`) and group/A-Z sub-pages (`child_page_urls`) from DOM
     links, excluding chrome and already-captured profile URLs.
3. **Tier 2 (chunked parallel LLM fallback)**:
   - Splits `cleaned.html` with `chunk_dom_blocks()` along element boundaries (`<= max_chunk_chars`).
   - Calls `llm.complete_json(..., ListingChunkResponse)` bounded by `asyncio.Semaphore`.
   - On `TruncationError` (`finish_reason == "length"` / `max_tokens`), splits the chunk in half
     outside the semaphore and retries recursively (up to depth 8).
4. **Pagination and child crawling (`crawler.py`)**:
   - Uses a `deque` with `next_page_url` pushed via `appendleft` (depth-first, bounded by
     `max_pagination_pages`) and `child_page_urls` appended via `append` (breadth-first, bounded
     by `max_child_pages`), enforcing `is_safe_url()` and `same_site()`.
   - When `skip_children_if_records_ge > 0` is met on a page, child links are skipped while
     `next_page_url` pagination still continues.
5. **Targeted detail visiting**:
   - First pass runs `normalize_record(..., none_on_invalid=True)` so invalid or empty required
     fields appear as `None`.
   - Only records with a safe `same_site` `profile_url` and at least one `None`/missing required
     field are visited, bounded by `max_detail_concurrency`.
   - `extract_detail_fields()` asks the LLM only for that person's missing columns. Five
     consecutive detail errors trip the circuit breaker for the remaining profiles on that target.
6. **Deduplication**:
   - `deduplicate_records()` normalizes configured `dedup_keys` with `.strip().lower()` within
     `scraping.dedup_scope` (`department`, `university`, or `global`).
   - Records missing any configured `dedup_key` never collapse together; each gets a deterministic
     content hash key (`f:<hash>[:occ]`) so distinct email-less staff never overwrite one another.

## REST API and MCP Security Model

- **Server-pinned workspace**: `rest_api.py` and `mcp_server.py` bind `FScoutService` to a single
  server-configured `config.yaml` (`--config` or `FSCOUT_CONFIG`). HTTP clients and MCP tool callers
  cannot pass arbitrary `config_path` or escape `config.data_dir` via export `output_path`.
- **Optional Bearer authentication**: when `FSCOUT_API_TOKEN` is non-empty, mutating and read
  API/MCP HTTP endpoints require `Authorization: Bearer <token>` (checked with constant-time
  comparison), leaving `/health` unauthenticated for Docker/load-balancer healthchecks.
- **Bind defaults and DNS rebinding**: `fscout-api` defaults to `127.0.0.1` locally and `0.0.0.0`
  in Docker (`CMD`). `fscout-mcp` supports `stdio` (default, pure JSON-RPC on stdout), `sse`
  (`/sse`), and `http` (`/mcp`), keeping DNS rebinding protection enabled for local `127.0.0.1`
  bindings unless configured for container hostnames.
- **Single-run exclusion and shutdown**: `FScoutService` guards runs with an in-process
  `asyncio.Lock` plus `StateStore.has_active_run()`, returning `409 Conflict` on overlapping runs.
  On startup, `mark_stale_runs_stopped()` reconciles interrupted jobs left `running` by crashes.
- **SSRF and URL policy**: `Fetcher` enforces `is_safe_url()` on the initial URL, in an `httpx`
  request hook across redirects, and inside Playwright document route interception, rejecting
  non-HTTP schemes, loopback/private/link-local/CGNAT IPs, and `.local`/`.internal` hosts.
