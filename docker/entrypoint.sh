#!/bin/sh
set -eu

export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/ms-playwright}"

mkdir -p /app/data /app/data/logs
if [ "$(id -u)" -eq 0 ]; then
    chown -R appuser:appuser /app/data 2>/dev/null || true
fi

drop_privs() {
    if [ "$(id -u)" -eq 0 ]; then
        exec setpriv --reuid=appuser --regid=appuser --init-groups -- "$@"
    else
        exec "$@"
    fi
}

MODE="${FSC_MODE:-api}"

# Honor custom CMD or `docker compose run` overrides verbatim.
# When the container keeps the default Dockerfile CMD while FSC_MODE selects
# an MCP transport, dispatch to the requested FSC_MODE server instead.
IS_DEFAULT_CMD=0
if [ "$#" -eq 5 ] \
    && [ "$1" = "fscout-api" ] \
    && [ "$2" = "--host" ] \
    && [ "$3" = "0.0.0.0" ] \
    && [ "$4" = "--port" ] \
    && [ "$5" = "8000" ]; then
    IS_DEFAULT_CMD=1
fi

if [ "$#" -gt 0 ]; then
    if [ "$IS_DEFAULT_CMD" -eq 0 ] || [ "$MODE" = "api" ]; then
        drop_privs "$@"
    fi
fi

case "$MODE" in
    api)
        drop_privs fscout-api --host 0.0.0.0 --port 8000
        ;;
    mcp)
        drop_privs fscout-mcp --transport sse --host 0.0.0.0 --port 8000
        ;;
    mcp-http)
        drop_privs fscout-mcp --transport http --host 0.0.0.0 --port 8000
        ;;
    mcp-stdio)
        drop_privs fscout-mcp --transport stdio
        ;;
    *)
        echo "Error: unknown FSC_MODE='$MODE' (expected api, mcp, mcp-http, or mcp-stdio)" >&2
        exit 2
        ;;
esac
