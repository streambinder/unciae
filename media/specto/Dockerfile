FROM ghcr.io/astral-sh/uv:python3.13-alpine AS build

ENV UV_LINK_MODE=copy \
    UV_PYTHON_PREFERENCE=only-system

WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.15-alpine

ENV PYTHONUNBUFFERED=1 \
    STATE_DIR=/data

WORKDIR /app
COPY --from=build /app/.venv/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY main.py ./

RUN adduser -D specto \
    && mkdir -p /data \
    && chown specto:specto /data
USER specto

VOLUME ["/data"]
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s \
    CMD ["python", "-c", "import os, pathlib, time; p = pathlib.Path(os.environ.get('STATE_DIR', '/data')) / 'heartbeat'; raise SystemExit(0 if p.exists() and time.time() - p.stat().st_mtime < max(2 * float(os.environ.get('POLL_SECONDS', '600')), 120) else 1)"]
ENTRYPOINT ["python", "/app/main.py"]
