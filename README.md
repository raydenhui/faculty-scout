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

---

## Install (Pick Your Path)

### Path A — Install with an AI Agent (Fastest)

Paste this prompt into Claude Code, Cursor, Antigravity, Codex, or Windsurf (see
[docs/install-with-ai.md](docs/install-with-ai.md) for the full agent playbook and MCP client
snippets):

```text
Install and configure Faculty Scout (https://github.com/raydenhui/faculty-scout) on my machine
following docs/install-with-ai.md in that repo. Ask whether I want CLI, REST API/Docker, or MCP,
and which LLM provider I use, then install it, configure my workspace, guide me to set my API key
safely in .env, and verify everything passes with `fscout doctor`.
```

### Path B — One-Command CLI Install (macOS, Linux, Windows)

No `git clone` or manual `.venv` needed. Installs `fscout`, `fscout-api`, and `fscout-mcp` directly
onto your `PATH` and downloads Playwright Chromium automatically:

**macOS / Linux:**

```sh
curl -LsSf https://raw.githubusercontent.com/raydenhui/faculty-scout/main/scripts/install.sh | sh
```

**Windows (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/raydenhui/faculty-scout/main/scripts/install.ps1 | iex
```

**Or directly with `uv` (all OSes):**

```sh
# Standard (CLI + REST API + MCP + OpenAI/DeepSeek/OpenRouter)
uv tool install --upgrade --python 3.12 "faculty-scout[api,mcp] @ git+https://github.com/raydenhui/faculty-scout.git"
fscout install-browser

# Or include Anthropic & Google Gemini SDKs too
uv tool install --upgrade --python 3.12 "faculty-scout[all] @ git+https://github.com/raydenhui/faculty-scout.git"
```

Then run the guided setup wizard in any workspace directory:

```sh
mkdir -p ~/faculty-workspace && cd ~/faculty-workspace
fscout setup
```

`fscout setup` lets you pick your LLM provider (`openai`, `deepseek`, `openrouter`, `anthropic`,
`google`, or `openai_compatible`), saves your API key to `.env` (`0600`), creates `config.yaml`,
`schema.json`, `universities.xlsx`, and `data/fscout.db`, optionally installs Chromium, and runs
`fscout doctor`.

> Prefer non-interactive setup? Run `fscout init --provider openai`, set `OPENAI_API_KEY` in `.env`,
> and run `fscout doctor`.

### Path C — Docker / n8n (Zero Python Setup)

Pull the prebuilt container image from GitHub Container Registry—no Python, Playwright, or git
clone required. Create a `compose.yaml` and `.env` in an empty folder:

```yaml
services:
  faculty-scout:
    image: ghcr.io/raydenhui/faculty-scout:latest
    container_name: faculty-scout
    init: true
    restart: unless-stopped
    env_file:
      - path: .env
        required: false
    environment:
      FSC_MODE: ${FSC_MODE:-api}         # api (default), mcp (/sse), or mcp-http (/mcp)
      FSCOUT_CONFIG: ${FSCOUT_CONFIG:-/app/config.yaml}
    ports:
      - "8000:8000"
    volumes:
      - ./data:/app/data
```

```sh
mkdir -p data
# Add OPENAI_API_KEY=... (and optional FSCOUT_API_TOKEN=...) to .env
docker compose up -d
curl -fsS http://127.0.0.1:8000/health
```

See [Docker Deployment](#docker-deployment) below for MCP container modes and custom workspace
overrides.

---

## Quick Usage

Add targets via CLI or edit `universities.xlsx`:

```sh
# Queue a department with a known directory URL
fscout targets add "MIT" --department "Computer Science" --link "https://www.eecs.mit.edu/role/faculty/"

# Or queue a university-only row for automatic department discovery
fscout targets add "University of Hong Kong"

# Inspect queued targets
fscout targets list

# Run pending targets (skips unchanged pages using content hash + schema fingerprint)
fscout run
```

Common run commands:

```sh
fscout discover                  # discover departments for university-only targets
fscout url-only                  # resolve listing URLs without scraping yet
fscout run --force               # ignore skip-unchanged cache
fscout clear-and-run             # reset all targets to pending and re-scrape
fscout run --debug               # write full debug_*.log + llm_*.log to data/logs/
fscout run --json                # machine-readable JSON envelope on stdout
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
fscout clear-and-run

# Inspect recent hiring, updates, and departures
fscout changes
fscout changes --university "MIT" --json

# Export results (with optional Changes worksheet in Excel)
fscout export --format excel --include-changes
fscout export --format json --output data/faculty.json
fscout export --format csv --output data/faculty.csv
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
fscout config validate
fscout config show          # masks API keys and URL credentials
```

## REST API and n8n Async Polling

Start the REST server (binds `127.0.0.1:8000` by default locally; pass `--host 0.0.0.0` in
containers):

```sh
export FSCOUT_API_TOKEN="change-me"   # optional; enforces Authorization: Bearer <token>
fscout-api --host 127.0.0.1 --port 8000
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
fscout-mcp --transport stdio                          # default for local MCP clients
fscout-mcp --transport sse --host 127.0.0.1 --port 8000
fscout-mcp --transport http --host 127.0.0.1 --port 8000
```

- `stdio` routes all logs to `stderr` so `stdout` carries pure JSON-RPC.
- `sse` serves `/sse` and `http` serves `/mcp` (Streamable HTTP); when `FSCOUT_API_TOKEN` is set,
  both HTTP transports require `Authorization: Bearer <token>`.
- See [docs/install-with-ai.md](docs/install-with-ai.md#step-4-optional-mcp-client-wiring) for
  Claude Desktop / Cursor MCP configuration examples.

## Docker Deployment

The container runs as non-root `appuser` (`entrypoint.sh` fixes `/app/data` ownership, then uses
`exec setpriv` for clean `SIGTERM` forwarding), installs Chromium to `/ms-playwright`, and mounts a
single `./data:/app/data` directory.

```sh
mkdir -p data
cp .env.example .env   # add OPENAI_API_KEY and optional FSCOUT_API_TOKEN

# REST API mode (default, port 8000; pulls ghcr.io/raydenhui/faculty-scout:latest)
docker compose up -d

# MCP SSE mode (/sse)
FSC_MODE=mcp docker compose up -d

# MCP Streamable HTTP mode (/mcp)
FSC_MODE=mcp-http docker compose up -d

# Build locally from source instead of pulling GHCR
docker compose up -d --build
```

To override `config.yaml`, `schema.json`, or `universities.xlsx` in Docker without single-file
bind-mount issues, place them in `./data/` and set `FSCOUT_CONFIG=/app/data/config.yaml` in `.env`.

## Development (From Source)

For contributors working on Faculty Scout itself:

```sh
git clone https://github.com/raydenhui/faculty-scout.git
cd faculty-scout

uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev,api,mcp]"
.venv/bin/fscout install-browser

# Run lint, strict type checks, and the offline test suite
.venv/bin/ruff check src tests scripts
.venv/bin/mypy src
.venv/bin/pytest --cov=fscout --cov-fail-under=70
```

See [AGENTS.md](AGENTS.md), [docs/architecture.md](docs/architecture.md),
[docs/testing.md](docs/testing.md), [docs/install-with-ai.md](docs/install-with-ai.md), and
[docs/release-checklist.md](docs/release-checklist.md).
