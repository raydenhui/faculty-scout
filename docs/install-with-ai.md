# Install Faculty Scout with an AI Agent

Paste the prompt below into any coding agent (Claude Code, Cursor, Antigravity, Codex, Windsurf,
or similar) to install and configure Faculty Scout automatically on your machine.

## Copy-Paste Prompt

```text
Install and configure Faculty Scout (https://github.com/raydenhui/faculty-scout) on my machine.
Follow the instructions in docs/install-with-ai.md from that repository:

1. Ask me two quick questions first:
   - How I plan to use it: CLI (`fscout`), REST API / n8n (`fscout-api` or Docker), or MCP server (`fscout-mcp` for Claude/Cursor/etc.)
   - Which LLM provider I want to use (`openai`, `deepseek`, `openrouter`, `anthropic`, `google`, or `openai_compatible`)
2. Check my OS and available tools (`uv`, `python3`, `docker`).
   - For CLI, MCP, or local REST API: install `uv` if missing, install `faculty-scout` via `uv tool install` with the right extras for my provider/mode, and run `fscout install-browser`.
   - For Docker: create a workspace directory with `compose.yaml` pointing to `ghcr.io/raydenhui/faculty-scout:latest`, a `./data` directory, and a `.env` file (no Python or git clone needed).
3. Create a workspace directory, run `fscout init --provider <chosen_provider>` (or `fscout setup`), and verify `config.yaml` and `schema.json`.
4. Guide me to add my API key to `.env` with `0600` permissions (never hardcode secrets in tracked files or echo my key in logs/chat).
5. If I chose MCP, offer to add the `fscout-mcp` server block to my MCP client config.
6. Run `fscout doctor --json` to verify every required check passes, then show me the exact command to add my first university target and run a scrape.
```

---

## Agent Playbook

When a user asks you to install Faculty Scout, follow these steps in order.

### Step 1: Confirm Mode and Provider

Ask the user:

1. **Usage mode**:
   - **CLI** (`fscout`): local terminal scraping and Excel/JSON/CSV export.
   - **REST API / n8n** (`fscout-api` or Docker): HTTP server for scheduled batch runs.
   - **MCP server** (`fscout-mcp`): expose Faculty Scout tools to AI clients (`stdio`, `/sse`, `/mcp`).
   - **Docker**: zero-Python container running `ghcr.io/raydenhui/faculty-scout:latest`.
2. **LLM provider preset**:
   - `openai` (`OPENAI_API_KEY`, default model `gpt-4o-mini`)
   - `deepseek` (`DEEPSEEK_API_KEY`, base URL `https://api.deepseek.com/v1`, model `deepseek-chat`)
   - `openrouter` (`OPENROUTER_API_KEY`, base URL `https://openrouter.ai/api/v1`, model `openai/gpt-4o-mini`)
   - `anthropic` (`ANTHROPIC_API_KEY`, requires extra `[anthropic]`)
   - `google` (`GEMINI_API_KEY`, requires extra `[google]`)
   - `openai_compatible` (`OPENAI_API_KEY`, custom `base_url` such as LiteLLM or vLLM)

### Step 2: Install

#### Option A: Native CLI / Local API / MCP (macOS, Linux, Windows)

Pick the extras needed:
- Default (CLI + REST + MCP + OpenAI/DeepSeek/OpenRouter): `api,mcp`
- With Anthropic or Google SDKs included: `all`

Run the one-line installer or install directly with `uv`:

**macOS / Linux:**

```sh
curl -LsSf https://raw.githubusercontent.com/raydenhui/faculty-scout/main/scripts/install.sh | sh -s -- --extras api,mcp
```

**Windows (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/raydenhui/faculty-scout/main/scripts/install.ps1 | iex
```

**Or directly via `uv tool install` (works on macOS, Linux, and Windows):**

```sh
uv tool install --upgrade --python 3.12 "faculty-scout[all] @ git+https://github.com/raydenhui/faculty-scout.git"
fscout install-browser
```

Verify executables are on `PATH`:

```sh
fscout --version
fscout-mcp --help
```

#### Option B: Docker (Zero Python, Ideal for n8n or 24x7 Servers)

Create a workspace folder (for example `~/faculty-scout-docker`) with a `compose.yaml` file:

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
      FSC_MODE: ${FSC_MODE:-api}            # api, mcp (/sse), or mcp-http (/mcp)
      FSCOUT_CONFIG: /app/data/config.yaml
    ports:
      - "8000:8000"
    volumes:
      - ./data:/app/data
```

Start and verify health:

```sh
mkdir -p data
docker compose up -d
curl -fsS http://127.0.0.1:8000/health
```

### Step 3: Initialize Workspace and Credentials

Inside the user's chosen workspace directory (never inside a git checkout of the repo unless the user
is contributing code):

```sh
fscout init --provider <provider>
```

Have the user place their API key in `<workspace>/.env` (for example `OPENAI_API_KEY=...` or
`DEEPSEEK_API_KEY=...`). On macOS/Linux, restrict permissions:

```sh
chmod 600 .env
```

Security rules for agents:
- Never ask the user to commit `.env`.
- Never echo or log the user's raw API key.
- Use `fscout config show` (which masks secrets) when inspecting loaded configuration.

### Step 4: Optional MCP Client Wiring

If the user chose MCP, add `fscout-mcp` to their MCP client config (for example Claude Desktop's
`claude_desktop_config.json` or Cursor's `.cursor/mcp.json`), pinning `FSCOUT_CONFIG` to their
workspace's `config.yaml`:

```json
{
  "mcpServers": {
    "faculty-scout": {
      "command": "fscout-mcp",
      "args": ["--transport", "stdio"],
      "env": {
        "FSCOUT_CONFIG": "/absolute/path/to/workspace/config.yaml"
      }
    }
  }
}
```

### Step 5: Verify and Hand Off

Run:

```sh
fscout doctor --json
```

Confirm `"healthy": true` in the JSON output. If `llm_credentials` fails, remind the user which
environment variable to set in `.env`. Once healthy, show them their first scrape command:

```sh
fscout targets add "MIT" --department "Computer Science" --link "https://www.eecs.mit.edu/role/faculty/"
fscout run
fscout export --format excel --include-changes
```
