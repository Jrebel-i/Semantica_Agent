# syntax=docker/dockerfile:1.7

FROM node:20.19-slim AS web-builder

WORKDIR /src/web

RUN corepack enable && corepack prepare pnpm@9.15.9 --activate

COPY web/package.json web/pnpm-lock.yaml ./
RUN --mount=type=cache,id=semantica-pnpm9,target=/var/cache/pnpm \
    pnpm install --frozen-lockfile --store-dir /var/cache/pnpm

COPY web/ ./
ARG SEMANTICA_APP_VERSION
ARG SEMANTICA_GIT_SHA
ARG SEMANTICA_BUILD_ID=""

RUN test -n "${SEMANTICA_APP_VERSION}" && test -n "${SEMANTICA_GIT_SHA}"
RUN SEMANTICA_APP_VERSION="${SEMANTICA_APP_VERSION}" \
    SEMANTICA_GIT_SHA="${SEMANTICA_GIT_SHA}" \
    SEMANTICA_BUILD_ID="${SEMANTICA_BUILD_ID:-${SEMANTICA_APP_VERSION}+${SEMANTICA_GIT_SHA}}" \
    pnpm build

FROM ghcr.io/astral-sh/uv:0.6.12 AS uv-bin

FROM python:3.12.9-slim AS runtime

COPY --from=uv-bin /uv /uvx /usr/local/bin/

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 semantica \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/semantica --shell /usr/sbin/nologin semantica

WORKDIR /app/backend

RUN chown 10001:10001 /app /app/backend

# Keep the virtualenv in the image and the download cache on the builder.
COPY backend/pyproject.toml backend/uv.lock ./
RUN --mount=type=cache,id=semantica-uv312,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv sync --frozen --no-dev --python 3.12 --no-install-project

COPY backend/src ./src
RUN --mount=type=cache,id=semantica-uv312,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv sync --frozen --no-dev --python 3.12 \
    && .venv/bin/python -c "import kombu.transport.redis"

COPY backend/alembic.ini ./
COPY backend/migrations ./migrations
COPY --from=web-builder /src/web/dist /app/web/dist

ARG SEMANTICA_APP_VERSION
ARG SEMANTICA_GIT_SHA
ARG SEMANTICA_BUILD_ID=""

RUN test -n "${SEMANTICA_APP_VERSION}" && test -n "${SEMANTICA_GIT_SHA}"

LABEL org.opencontainers.image.title="semantica-agent" \
      org.opencontainers.image.version="${SEMANTICA_APP_VERSION}" \
      org.opencontainers.image.revision="${SEMANTICA_GIT_SHA}"

ENV PATH="/app/backend/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SEMANTICA_HOST=0.0.0.0 \
    SEMANTICA_PORT=8000 \
    SEMANTICA_STATIC_DIR=/app/web/dist \
    SEMANTICA_MIGRATIONS_DIR=/app/backend/migrations \
    SEMANTICA_REQUIRE_STATIC_DIR=true \
    SEMANTICA_APP_VERSION="${SEMANTICA_APP_VERSION}" \
    SEMANTICA_GIT_SHA="${SEMANTICA_GIT_SHA}" \
    SEMANTICA_BUILD_ID="${SEMANTICA_BUILD_ID:-${SEMANTICA_APP_VERSION}+${SEMANTICA_GIT_SHA}}"

USER 10001:10001
RUN git --version

EXPOSE 8000

CMD ["semantica-serve"]
