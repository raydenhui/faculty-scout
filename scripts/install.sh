#!/usr/bin/env sh
# One-line installer for Faculty Scout on macOS and Linux.
#
# Usage:
#   curl -LsSf https://raw.githubusercontent.com/raydenhui/faculty-scout/main/scripts/install.sh | sh
#   sh scripts/install.sh --extras all
#   sh scripts/install.sh --from . --skip-browser
set -eu

REPO_URL="git+https://github.com/raydenhui/faculty-scout.git"
EXTRAS="api,mcp"
FROM_SPEC=""
SKIP_BROWSER=0
PYTHON_VERSION="3.12"

usage() {
    cat <<'EOF'
Install Faculty Scout (`fscout`, `fscout-api`, `fscout-mcp`) using uv.

Options:
  --extras <list>    Comma-separated optional extras (default: api,mcp; use "all" or "none")
  --from <spec>      Package source (default: git+https://github.com/raydenhui/faculty-scout.git)
  --python <ver>     Python version for uv tool environment (default: 3.12)
  --skip-browser     Skip Playwright Chromium download
  -h, --help         Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --extras)
            EXTRAS="$2"
            shift 2
            ;;
        --from)
            FROM_SPEC="$2"
            shift 2
            ;;
        --python)
            PYTHON_VERSION="$2"
            shift 2
            ;;
        --skip-browser)
            SKIP_BROWSER=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Error: unknown option '$1'" >&2
            usage >&2
            exit 2
            ;;
    esac
done

ensure_uv() {
    if command -v uv >/dev/null 2>&1; then
        return 0
    fi
    echo "Installing uv (Python package manager)..."
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | sh
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- https://astral.sh/uv/install.sh | sh
    else
        echo "Error: neither curl nor wget is installed; install uv manually from https://docs.astral.sh/uv/" >&2
        exit 1
    fi
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
    if ! command -v uv >/dev/null 2>&1; then
        echo "Error: uv installed but not found on PATH. Restart your shell and re-run." >&2
        exit 1
    fi
}

build_install_spec() {
    src="${FROM_SPEC:-$REPO_URL}"
    if [ -z "$EXTRAS" ] || [ "$EXTRAS" = "none" ]; then
        printf '%s' "$src"
        return 0
    fi
    case "$src" in
        git+*|http://*|https://*)
            printf 'faculty-scout[%s] @ %s' "$EXTRAS" "$src"
            ;;
        *)
            printf '%s[%s]' "$src" "$EXTRAS"
            ;;
    esac
}

ensure_uv
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

INSTALL_SPEC="$(build_install_spec)"
echo "Installing Faculty Scout ($INSTALL_SPEC)..."
uv tool install --upgrade --python "$PYTHON_VERSION" "$INSTALL_SPEC"

FSCOUT_BIN="$(command -v fscout || true)"
if [ -z "$FSCOUT_BIN" ] && [ -x "$HOME/.local/bin/fscout" ]; then
    FSCOUT_BIN="$HOME/.local/bin/fscout"
fi

if [ "$SKIP_BROWSER" -eq 0 ]; then
    if [ -n "$FSCOUT_BIN" ]; then
        echo "Installing Playwright Chromium..."
        "$FSCOUT_BIN" install-browser
    else
        echo "Warning: fscout binary not yet on PATH; run 'fscout install-browser' after restarting your shell." >&2
    fi
fi

cat <<'EOF'

Faculty Scout is installed!

Next steps:
  1. Open a new terminal (if ~/.local/bin was just added to PATH).
  2. Run guided setup in your workspace directory:
       mkdir -p ~/faculty-workspace && cd ~/faculty-workspace
       fscout setup
  3. Add your first university and scrape:
       fscout targets add "MIT" --department "Computer Science" --link "https://www.eecs.mit.edu/role/faculty/"
       fscout run
EOF
