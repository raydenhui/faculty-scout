# Faculty Scout

AI-driven async CLI, REST API, and MCP server that extracts **university faculty directories**
into a durable SQLite state store and exports clean Excel, JSON, and CSV tables.

## Highlights

- **SQLite state store + atomic Excel boundaries**: `data/fscout.db` (WAL mode) persists targets,
  run progress, faculty records, change diffs, and compressed snapshots per target. `universities.xlsx`
  and `faculty_data.xlsx` are imported and exported atomically via pure `openpyxl`.
- **Hybrid DOM + structured LLM extraction**:
  - **Tier 1 (CSS plan)**: detects repeating faculty card/table containers, synthesizes a
    `CSSExtractionPlan` from 3 sample items, verifies coverage, and extracts all rows
    deterministically.
  - **Tier 2 (chunked structured LLM)**: splits irregular pages along DOM element boundaries and
    runs parallel Pydantic structured calls with automatic `TruncationError` split-retry.
  - **Targeted detail visits**: visits profile pages only for records missing required fields.
- **Monthly change tracking**: tracks `added`, `updated`, `removed`, and `reappeared` faculty
  records across runs (`fscout changes`, `Changes` Excel sheet, REST `/api/changes`).
- **One service across CLI, REST, and MCP**: workspace-pinned `FScoutService` with optional Bearer
  authentication (`FSCOUT_API_TOKEN`), SSRF protections, and `409 Conflict` overlap guards.

## Quickstart

### 1. Install

```sh
git clone https://github.com/raydenhui/faculty-scout.git
cd faculty-scout

uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[api,mcp]"
.venv/bin/python -m playwright install chromium
```

Optional LLM provider extras:

```sh
uv pip install --python .venv/bin/python -e ".[anthropic,google]"
```

### 2. Initialize workspace and verify environment

```sh
.venv/bin/fscout init
```

`fscout init` creates starter `config.yaml`, `schema.json` (from `schema.json.example`),
`universities.xlsx`, and `data/`. Copy `.env.example` to `.env` and add your API key:

```sh
cp .env.example .env
# Edit .env and set OPENAI_API_KEY (or OPENAI_BASE_URL + LLM_MODEL for DeepSeek / gateway)
```

Verify configuration, schema, database permissions, and Playwright Chromium:

```sh
.venv/bin/fscout doctor
```

### 3. Add targets and run

Add targets via CLI or edit `universities.xlsx`:

```sh
# Queue a department with a known directory URL
.venv/bin/fscout targets add "MIT" --department "Computer Science" --link "https://www.eecs.mit.edu/role/faculty/"

# Or queue a university-only row for automatic department discovery
.venv/bin/fscout targets add "University of Hong Kong"

# Inspect queued targets
.venv/bin/fscout targets list

# Run pending targets (skips unchanged pages using content hash + schema fingerprint)
.venv/bin/fscout run
```

Common run commands:

```sh
.venv/bin/fscout discover                  # discover departments for university-only targets
.venv/bin/fscout url-only                  # resolve listing URLs without scraping yet
.venv/bin/fscout run --force               # ignore skip-unchanged cache
.venv/bin/fscout clear-and-run             # reset all targets to pending and re-scrape
.venv/bin/fscout run --debug               # write full debug_*.log + llm_*.log to data/logs/
.venv/bin/fscout run --json                # machine-readable JSON envelope on stdout
```

Every CLI command supports `--json` for scripts and AI agents (`stdout` stays pure JSON; all logs
go to `stderr`).

## Schema Customization (`schema.json`)

`schema.json` defines output columns, validation rules, and deduplication keys:

```json
{
  "columns": [
    {
      "name": "English Full Name",
      "type": "extracted",
      "hint": "The faculty member's full name in English.",
      "required": true
    },
    {
      "name": "Chinese Full Name",
      "type": "extracted",
      "hint": "The faculty member's Chinese name if listed, otherwise empty.",
      "validation": { "contains_cjk": true }
    },
    {
      "name": "Email",
      "type": "extracted",
      "hint": "University email address.",
      "required": true,
      "validation": { "email": true }
    },
    {
      "name": "Department",
      "type": "fallback",
      "hint": "Official department name.",
      "value_from": "department"
    },
    {
      "name": "Institution",
      "type": "static",
      "value_from": "university_name"
    },
    {
      "name": "Profile URL",
      "type": "static",
      "value_from": "profile_url"
    }
  ],
  "dedup_keys": ["Email"]
}
```

### Column Types and Validation

| Column type | Behavior |
|---|---|
| `extracted` | Extracted from HTML (Tier 1 CSS plan or Tier 2 structured LLM). |
| `fallback` | Extracted first; falls back to `value_from` or literal `value` if empty. |
| `static` | Always populated from metadata (`university_name`, `department`, `listing_url`, `profile_url`) or `value`. |
| `formula` | Excel formula using `[@[Column Name]]` references, translated per row at export time. |

Supported `validation` keys: `regex`, `case_insensitive`, `min_length`, `max_length`,
`contains_cjk` (`true`/`false`), `url_like` (`true`/`false`), `email` (`true`/`false`).

Changing `schema.json` automatically updates `Schema.fingerprint()` and invalidates cached
snapshots so stale records are not skipped on the next run.

## Monthly Refresh and Change Tracking

Each target commits atomically into SQLite as soon as its crawl finishes. Subsequent runs compare
incoming records against stored `faculty_records` and record `added`, `updated`, `removed`, and
`reappeared` events in the `changes` table.

```sh
# Run a fresh monthly sweep (resets statuses and re-checks every target)
.venv/bin/fscout clear-and-run

# Inspect recent hiring, updates, and departures
.venv/bin/fscout changes
.venv/bin/fscout changes --university "MIT" --json

# Export results (with optional Changes worksheet in Excel)
.venv/bin/fscout export --format excel --include-changes
.venv/bin/fscout export --format json --output data/faculty.json
.venv/bin/fscout export --format csv --output data/faculty.csv
```

## Configuration (`config.yaml`)

`config.yaml` uses `version: 2` with strict validation and `${VAR:-default}` placeholders resolved
from environment variables and `.env`:

- **LLM providers**: `openai`, `openai_compatible` (OpenRouter, LiteLLM, vLLM), `deepseek`,
  `azure`, `anthropic`, `google`.
- **Search providers**: `duckduckgo` (default, zero-key), `serper`, `tavily`, `brave`.
- **Relative paths**: resolved against the directory holding `config.yaml` (`data/fscout.db`,
  `data/logs`, `universities.xlsx`, `faculty_data.xlsx`, `schema.json`).

Check configuration safely at any time:

```sh
.venv/bin/fscout config validate
.venv/bin/fscout config show          # masks API keys and URL credentials
```

## REST API and n8n Async Polling

Start the REST server (binds `127.0.0.1:8000` by default locally; pass `--host 0.0.0.0` in
containers):

```sh
export FSCOUT_API_TOKEN="change-me"   # optional; enforces Authorization: Bearer <token>
.venv/bin/fscout-api --host 127.0.0.1 --port 8000
```

Interactive OpenAPI docs live at `http://127.0.0.1:8000/docs`.

| Method | Path | Auth | Status codes | Description |
|---|---|---|---|---|
| `GET` | `/health` | Public | `200` | Liveness check (`{"status": "ok"}`) |
| `GET` | `/api/targets` | Bearer | `200`, `401` | List targets and statuses |
| `POST` | `/api/targets` | Bearer | `200`, `401`, `422` | Add or update a target |
| `DELETE` | `/api/targets` | Bearer | `200`, `401`, `404` | Remove a target |
| `GET` | `/api/status` | Bearer | `200`, `401` | Target summary and active run info |
| `GET` | `/api/results` | Bearer | `200`, `401` | Query active records (`university`, `department`) |
| `GET` | `/api/changes` | Bearer | `200`, `401` | Query change events (`run_id`, `university`, `limit`) |
| `POST` | `/api/discover` | Bearer | `200`, `401`, `422` | Discover departments for a university |
| `POST` | `/api/run` | Bearer | `202`, `401`, `409` | Start background run (`409` if already running) |
| `POST` | `/api/clear-and-run` | Bearer | `202`, `401`, `409` | Reset statuses and start background run |
| `GET` | `/api/jobs` | Bearer | `200`, `401` | List persisted runs |
| `GET` | `/api/jobs/{id}` | Bearer | `200`, `401`, `404` | Poll job progress (`running`, `stopping`, `stopped`, `completed`, `failed`) |
| `POST` | `/api/jobs/{id}/stop` | Bearer | `200`, `401`, `404` | Request graceful stop (preserves committed targets) |
| `POST` | `/api/export` | Bearer | `200`, `400`, `401` | Export `excel`, `json`, or `csv` inside workspace data dir |

### n8n Monthly Async Pattern

```sh
# 1. Trigger background refresh (returns HTTP 202 with job_id immediately)
curl -X POST http://faculty-scout:8000/api/clear-and-run \
  -H "Authorization: Bearer ${FSCOUT_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"force": false}'

# 2. Poll until status is completed, stopped, or failed
curl -H "Authorization: Bearer ${FSCOUT_API_TOKEN}" \
  http://faculty-scout:8000/api/jobs/<job_id>
```

The workspace path is pinned server-side (`FSCOUT_CONFIG` / `--config`); HTTP clients cannot pass
arbitrary `config_path` or write exports outside `config.data_dir`.

## MCP Server

`fscout-mcp` exposes the service layer over three transports:

```sh
.venv/bin/fscout-mcp --transport stdio                          # default for local MCP clients
.venv/bin/fscout-mcp --transport sse --host 127.0.0.1 --port 8000
.venv/bin/fscout-mcp --transport http --host 127.0.0.1 --port 8000
```

- `stdio` routes all logs to `stderr` so `stdout` carries pure JSON-RPC.
- `sse` serves `/sse` and `http` serves `/mcp` (Streamable HTTP); when `FSCOUT_API_TOKEN` is set,
  both HTTP transports require `Authorization: Bearer <token>`.

## Docker Deployment

The container runs as non-root `appuser` (`entrypoint.sh` fixes `/app/data` ownership, then uses
`exec setpriv` for clean `SIGTERM` forwarding), installs Chromium to `/ms-playwright`, and mounts a
single `./data:/app/data` directory.

```sh
mkdir -p data
cp .env.example .env   # add OPENAI_API_KEY and optional FSCOUT_API_TOKEN

# REST API mode (default, port 8000)
docker compose up -d --build

# MCP SSE mode (/sse)
FSC_MODE=mcp docker compose up -d --build

# MCP Streamable HTTP mode (/mcp)
FSC_MODE=mcp-http docker compose up -d --build
```

To override `config.yaml`, `schema.json`, or `universities.xlsx` in Docker without single-file
bind-mount issues, place them in `./data/` and set `FSCOUT_CONFIG=/app/data/config.yaml` in `.env`.

## Development and Docs

See [AGENTS.md](AGENTS.md), [docs/architecture.md](docs/architecture.md),
[docs/testing.md](docs/testing.md), and [docs/release-checklist.md](docs/release-checklist.md).
