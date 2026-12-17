FROM python:3.12-slim

# Install Playwright Chromium runtime dependencies plus curl/util-linux once.
# Detect libasound2t64 (Debian 13+) vs libasound2 (Debian 12) so builds stay portable.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates util-linux \
    fonts-liberation \
    libglib2.0-0 libnss3 libnspr4 libdbus-1-3 libatk1.0-0 \
    libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 \
    libx11-6 libx11-xcb1 libxcb1 libxext6 libxshmfence1 \
    libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
    libgbm1 libpango-1.0-0 libcairo2 \
    $(apt-cache show libasound2t64 >/dev/null 2>&1 && echo libasound2t64 || echo libasound2) \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy metadata first so dependency + browser layers remain cached across src/ edits.
COPY pyproject.toml README.md schema.json.example config.yaml ./

RUN mkdir -p src/fscout && touch src/fscout/__init__.py \
    && pip install --no-cache-dir ".[api,mcp]" \
    && rm -rf src

ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN mkdir -p /ms-playwright \
    && python -m playwright install chromium

COPY src/ src/
RUN pip install --no-cache-dir --no-deps .

RUN useradd --create-home --shell /bin/sh appuser \
    && cp schema.json.example schema.json \
    && mkdir -p /app/data /app/data/logs \
    && chown -R appuser:appuser /app /ms-playwright \
    && chmod 755 /app /app/data /app/data/logs /ms-playwright \
    && chmod 644 /app/config.yaml /app/schema.json /app/schema.json.example

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD sh -c '[ "${FSC_MODE:-api}" = "mcp-stdio" ] || curl -fsS http://127.0.0.1:8000/health >/dev/null || exit 1'

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["fscout-api", "--host", "0.0.0.0", "--port", "8000"]
