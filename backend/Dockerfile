FROM python:3.11-slim

# Pin uv; copy the binary from the official distroless image.
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /uvx /bin/

# Disable Python stdout buffering to ensure logs print immediately
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy
ENV UV_PYTHON_DOWNLOADS=never
ENV UV_NO_CACHE=1
ENV VIRTUAL_ENV=/app/.venv
ENV PATH="/app/.venv/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

WORKDIR /app

# git: test_demo_flow / evidence pack call `git rev-parse`.
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    python3-dev \
    libpq-dev \
    git \
    && rm -rf /var/lib/apt/lists/*

# Layer cache: lock + metadata before source.
COPY backend/pyproject.toml backend/uv.lock /app/
RUN uv sync --frozen --no-dev --group postgres --no-install-project

# Copy source code and environment configuration
COPY backend/ /app/backend/
COPY scripts/ /app/scripts/
COPY hermes_sdk/ /app/hermes_sdk/
COPY hermes_audit_verify.py /app/hermes_audit_verify.py

RUN groupadd --gid 10001 hermes \
    && useradd --uid 10001 --gid hermes --create-home --home-dir /home/hermes hermes \
    && mkdir -p /app/backend/data \
    && touch /app/backend/data/.keep \
    && chown -R hermes:hermes /app /home/hermes

USER hermes

EXPOSE 8000

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
