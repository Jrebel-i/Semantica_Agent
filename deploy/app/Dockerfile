# syntax=docker/dockerfile:1.7

FROM node:20.19-slim AS web-builder

ARG SEMANTICA_APP_VERSION
ARG SEMANTICA_GIT_SHA
ARG SEMANTICA_BUILD_ID=""

WORKDIR /src/web

RUN test -n "${SEMANTICA_APP_VERSION}" && test -n "${SEMANTICA_GIT_SHA}" \
    && corepack enable && corepack prepare pnpm@9.15.9 --activate

COPY web/package.json web/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile

COPY web/ ./
RUN SEMANTICA_APP_VERSION="${SEMANTICA_APP_VERSION}" \
    SEMANTICA_GIT_SHA="${SEMANTICA_GIT_SHA}" \
    SEMANTICA_BUILD_ID="${SEMANTICA_BUILD_ID:-${SEMANTICA_APP_VERSION}+${SEMANTICA_GIT_SHA}}" \
    pnpm build

FROM ghcr.io/astral-sh/uv:0.6.12 AS uv-bin

FROM python:3.12.9-slim AS runtime

ARG SEMANTICA_APP_VERSION
ARG SEMANTICA_GIT_SHA
ARG SEMANTICA_BUILD_ID=""

RUN test -n "${SEMANTICA_APP_VERSION}" && test -n "${SEMANTICA_GIT_SHA}"

LABEL org.opencontainers.image.title="semantica-agent" \
      org.opencontainers.image.version="${SEMANTICA_APP_VERSION}" \
      org.opencontainers.image.revision="${SEMANTICA_GIT_SHA}"

COPY --from=uv-bin /uv /uvx /usr/local/bin/

RUN groupadd --gid 10001 semantica \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/semantica --shell /usr/sbin/nologin semantica

WORKDIR /app/backend

COPY backend/pyproject.toml backend/uv.lock backend/alembic.ini ./
COPY backend/migrations ./migrations
COPY backend/src ./src

RUN uv sync --frozen --no-dev --python 3.12
RUN .venv/bin/python -c "import kombu.transport.redis"

COPY --from=web-builder /src/web/dist /app/web/dist

RUN chown -R 10001:10001 /app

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

EXPOSE 8000

CMD ["semantica-serve"]
