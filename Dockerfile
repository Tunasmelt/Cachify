# Cachify gateway image (M6.3, ADR-031). Build: docker build -t cachify .
# Base images are pinned by digest; Dependabot's docker ecosystem keeps them current.

FROM ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c AS uv

FROM python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
# Dependencies first, so source changes do not reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY alembic.ini ./
COPY migrations ./migrations
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev
# The pinned embedding model (ADR-008), fetched now so the container never downloads at runtime.
# World-readable: the runtime user is not root and the filesystem may be read-only.
RUN /app/.venv/bin/python -c "from pcg.embedding import FastEmbedder; FastEmbedder(cache_dir='/opt/pcg/models').embed(['warm up'])" \
    && chmod -R a+rX /opt/pcg/models

FROM python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c
LABEL org.opencontainers.image.source="https://github.com/Tunasmelt/Cachify" \
      org.opencontainers.image.description="Cachify prompt cache gateway" \
      org.opencontainers.image.licenses="MIT"
# The base is pinned by digest, so apply Debian's security fixes released since then (ADR-036).
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 pcg \
    && useradd --system --uid 10001 --gid pcg --home-dir /app --shell /usr/sbin/nologin pcg \
    && mkdir -p /data && chown pcg:pcg /data
COPY --from=build --chown=root:root /app /app
COPY --from=build --chown=root:root /opt/pcg/models /opt/pcg/models
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HF_HUB_OFFLINE=1 \
    PCG_EMBED_CACHE_DIR=/opt/pcg/models \
    PCG_DB_URL=sqlite:////data/pcg.db
WORKDIR /app
USER pcg
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/pcg/health', timeout=2)"]
# Migrations run at startup (ADR-003). Bind all interfaces inside the container only.
CMD ["pcg", "serve", "--host", "0.0.0.0", "--port", "8080"]
