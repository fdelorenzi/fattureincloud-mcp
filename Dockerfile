# Remote MCP server (Streamable HTTP). Clients send their own Fatture in Cloud
# token as "Authorization: Bearer ..."; the image holds no credentials.
# Pin both stages to the same image (override with a digest for reproducible builds).
ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
# Copy source files explicitly so no stray file (.env, tokens, caches) ends up in the image.
COPY server.py cache.py auth.py http_server.py ./
RUN .venv/bin/python -m compileall -q server.py cache.py auth.py http_server.py

FROM ${PYTHON_IMAGE}
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin mcp
WORKDIR /app
COPY --from=build --chown=root:root /app /app
RUN mkdir -p /tmp/fic-cache && chown mcp /tmp/fic-cache
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    FIC_CACHE_DIR=/tmp/fic-cache \
    FIC_CACHE_DISABLED=1 \
    PORT=8000
USER mcp
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz',timeout=2)"
CMD ["python", "http_server.py"]
