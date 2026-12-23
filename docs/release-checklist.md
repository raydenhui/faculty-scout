# Release Checklist

Run every check below before tagging a `vX.Y.Z` release on `main`. Every item must be verified
with a real command or request; an unchecked step blocks the tag.

## 1. Automated Quality Gates

- [ ] Lint passes with zero warnings:
  ```sh
  .venv/bin/ruff check src tests scripts
  ```
- [ ] Strict type check passes:
  ```sh
  .venv/bin/mypy src
  ```
- [ ] Full offline unit, property, and integration suite passes with zero skips and `>= 70%` coverage:
  ```sh
  .venv/bin/pytest --cov=fscout --cov-fail-under=70 --junitxml=pytest.xml
  ```
- [ ] Working tree is clean after tests (`git status --porcelain` is empty; no `faculty_data.*`,
  `universities.xlsx`, `schema.json`, or `data/` files created in repo root).
- [ ] Offline extraction evaluation gate passes (`>= 0.90` recall and required-field accuracy, no
  regression against baseline):
  ```sh
  .venv/bin/python scripts/eval_extraction.py --offline --baseline tests/fixtures/baseline.json --gate
  ```

## 2. CLI Verification (`fscout`)

Run inside a clean temporary directory (do not pollute the repo checkout):

- [ ] `fscout init` creates starter `config.yaml`, `schema.json`, `universities.xlsx`, and `data/`.
- [ ] `fscout doctor` reports green checks for config, schema, SQLite store, data directory write
  permissions, and Playwright Chromium binary.
- [ ] `fscout config validate` and `fscout config show` exit `0` and mask `api_key` / URL
  credentials.
- [ ] `fscout targets add` / `fscout targets list` / `fscout targets reset` operate cleanly on SQLite
  and sync `universities.xlsx` when requested.
- [ ] Every `--json` command (`run --json`, `status --json`, `results --json`, `changes --json`,
  `export --json`, `doctor --json`) emits a single valid JSON envelope to `stdout` (`python3 -m json.tool`)
  with all logs routed exclusively to `stderr`.

## 3. REST API Verification (`fscout-api`)

Start the server against a temporary workspace:

```sh
FSCOUT_API_TOKEN=test-secret .venv/bin/fscout-api --host 127.0.0.1 --port 8000
```

- [ ] `GET /health` returns HTTP `200` `{"status": "ok"}` without requiring a Bearer token.
- [ ] Protected routes (`GET /api/targets`, `POST /api/run`) return HTTP `401` when
  `FSCOUT_API_TOKEN` is set and the `Authorization: Bearer ...` header is missing or wrong.
- [ ] `POST /api/run` returns HTTP `202` with `job_id` immediately; a second concurrent
  `POST /api/run` while the first is active returns HTTP `409 Conflict`.
- [ ] `GET /api/jobs/{id}` reports live `done`/`total` progress and transitions cleanly to
  `completed`, `stopped`, or `failed`.
- [ ] `POST /api/jobs/{id}/stop` cancels gracefully without corrupting previously committed targets.
- [ ] `POST /api/export` works for `excel`, `json`, and `csv` and rejects path traversal outside the
  workspace data directory.

## 4. MCP Server Verification (`fscout-mcp`)

- [ ] `.venv/bin/fscout-mcp --help` prints options and exits `0` immediately (never hangs on stdio).
- [ ] **Stdio mode** (`fscout-mcp --transport stdio`): initialize handshake and `tools/list` + a
  tool call (`list_targets` or `get_status`) emit pure JSON-RPC on `stdout` with zero Rich/log noise.
- [ ] **SSE mode** (`fscout-mcp --transport sse --host 127.0.0.1 --port 8001`): serves `/sse` and
  enforces Bearer auth when `FSCOUT_API_TOKEN` is configured.
- [ ] **Streamable HTTP mode** (`fscout-mcp --transport http --host 127.0.0.1 --port 8002`): serves
  `/mcp` cleanly and enforces Bearer auth when `FSCOUT_API_TOKEN` is configured.

## 5. Docker Image and Compose Verification

- [ ] Build image on a clean context without host `schema.json` or `.venv`:
  ```sh
  docker build -t faculty-scout:release-check .
  ```
- [ ] Start default REST container via Compose and wait for healthy status:
  ```sh
  docker compose up -d --build
  docker inspect --format='{{.State.Health.Status}}' faculty-scout   # -> healthy
  curl -fsS http://127.0.0.1:8000/health
  ```
- [ ] Verify non-root execution (`docker exec faculty-scout id -u` != `0`) and writable `/app/data`
  (`docker exec faculty-scout test -w /app/data`).
- [ ] Verify Playwright Chromium launches as `appuser` inside the container:
  ```sh
  docker exec faculty-scout python -c "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); b = p.chromium.launch(); b.close(); p.stop()"
  ```
- [ ] Verify graceful `SIGTERM` shutdown (`docker compose stop -t 5`) exits `0` without hitting the
  10-second `SIGKILL` timeout.
- [ ] Verify `FSC_MODE=mcp` (`--transport sse`) and `FSC_MODE=mcp-http` (`--transport http`) start
  and respond cleanly, then tear down with `docker compose down`.

## 6. Release Tagging and Automated Publishing

`.github/workflows/release.yml` builds and pushes `ghcr.io/raydenhui/faculty-scout` on every push
to `main` (`:latest`, `:sha-*`) and on every `v*.*.*` tag (`:vX.Y.Z`, `:vX.Y`, `:latest`).
To also publish wheels/sdists to PyPI on `v*.*.*` tags via Trusted Publishing, configure the
`pypi` GitHub Environment on PyPI and set repository variable `PYPI_PUBLISH_ENABLED=true`.

- [ ] Verify `fscout setup --non-interactive --skip-browser --json` and `fscout install-browser`
  work cleanly in a temporary workspace.
- [ ] Verify `sh -n scripts/install.sh` passes and `scripts/install.sh --from . --skip-browser`
  installs cleanly into a temporary `UV_TOOL_DIR`.
- [ ] Generate changelog from git history since last tag (never from memory):
  ```sh
  git log --oneline "$(git describe --tags --abbrev=0)..main"
  ```
- [ ] Verify `pyproject.toml` `version` and `src/fscout/__init__.py` `__version__` match the tag.
- [ ] Tag `vX.Y.Z` on `main` and push tag after CI passes on `main`, then verify the
  `Release & Container Image` workflow succeeds and `ghcr.io/raydenhui/faculty-scout:vX.Y.Z` pulls
  cleanly.
