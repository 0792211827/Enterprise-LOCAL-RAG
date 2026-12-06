FROM ghcr.io/astral-sh/uv:python3.12-bookworm AS base

WORKDIR /app

# UV_COMPILE_BYTECODE for generating .pyc files -> faster application startup.
# UV_LINK_MODE=copy to silence warnings about not being able to use hard links
# since the cache and sync target are on separate file systems.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# Install dependencies (no dev group, no local-embeddings extra: production reaches
# embeddings through an Inference endpoint, and torch resolves to CPU-only wheels).
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=/app/uv.lock \
    --mount=type=bind,source=pyproject.toml,target=/app/pyproject.toml \
    uv sync --frozen --no-dev --no-install-project

COPY src /app/src

FROM python:3.12.8-slim AS final

EXPOSE 8000

ARG VERSION=0.1.0
ENV PYTHONUNBUFFERED=1 \
    APP_VERSION=$VERSION \
    PATH="/app/.venv/bin:$PATH" \
    HF_HOME=/data/hf-cache

# Unprivileged user. The directories below are created here so named volumes mounted on
# them start out owned by this user.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /home/app --create-home app \
    && mkdir -p /data/hf-cache /tmp/rag-uploads \
    && chown -R app:app /data /tmp/rag-uploads

WORKDIR /app
COPY --from=base /app /app

USER app

# One worker by default: ingestion (Docling) is memory-hungry and each worker is a separate
# process. Raise UVICORN_WORKERS only on hosts with memory to spare.
CMD ["sh", "-c", "uvicorn src.main:app --host 0.0.0.0 --port 8000 --workers ${UVICORN_WORKERS:-1} --proxy-headers --forwarded-allow-ips='*'"]
