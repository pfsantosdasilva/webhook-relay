FROM ghcr.io/astral-sh/uv:0.11.33@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 AS uv
FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS base
COPY --from=uv /uv /usr/local/bin/uv
# Debian security fixes newer than the pinned base image (remove once the base ships them).
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade \
        zlib1g libzstd1 libc6 libc-bin login passwd \
        bsdutils mount util-linux util-linux-extra libblkid1 libmount1 libsmartcols1 libuuid1 \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2 UV_CACHE_DIR=/tmp/uv-cache \
    UV_COMPILE_BYTECODE=1
WORKDIR /service
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
ENV PATH="/service/.venv/bin:$PATH"
COPY app ./app
COPY receiver ./receiver
COPY migrations ./migrations
COPY alembic.ini ./
COPY examples ./examples
# Bytecode is compiled at build time: the root filesystem is read-only at runtime.
RUN python -m compileall -q /usr/local/lib/python3.12 app receiver migrations examples
USER 10001:10001
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers", "--no-server-header", "--timeout-keep-alive", "5", "--limit-concurrency", "64"]

FROM base AS test
USER root
RUN uv sync --frozen --no-install-project
COPY tests ./tests
USER 10001:10001
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS runtime
ARG VERSION=1.0.0
ARG GIT_SHA=unknown
LABEL org.opencontainers.image.title="webhook-relay" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${GIT_SHA}"
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/health/ready', timeout=4)"]
