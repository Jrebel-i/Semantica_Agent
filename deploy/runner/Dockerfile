# syntax=docker/dockerfile:1.7

FROM python:3.12.9-slim AS runtime

ARG SEMANTICA_APP_VERSION
ARG SEMANTICA_GIT_SHA

RUN test -n "${SEMANTICA_APP_VERSION}" && test -n "${SEMANTICA_GIT_SHA}"

LABEL org.opencontainers.image.title="semantica-agent-runner" \
      org.opencontainers.image.version="${SEMANTICA_APP_VERSION}" \
      org.opencontainers.image.revision="${SEMANTICA_GIT_SHA}"

RUN groupadd --gid 10002 runner \
    && useradd --uid 10002 --gid 10002 --create-home --home-dir /home/runner --shell /usr/sbin/nologin runner \
    && mkdir -p /workspace \
    && chown -R 10002:10002 /workspace

RUN cat <<'EOF' > /usr/local/bin/semantica-runner-health
#!/bin/sh
set -eu
uid=$(id -u)
if [ "${uid}" -eq 0 ]; then
  echo "runner must not execute as root" >&2
  exit 1
fi
test -d /workspace && test -w /workspace
cat /etc/semantica-runner-build.json
EOF
RUN chmod 0755 /usr/local/bin/semantica-runner-health

RUN printf '{"app_version":"%s","git_sha":"%s","uid":10002}\n' \
    "${SEMANTICA_APP_VERSION}" "${SEMANTICA_GIT_SHA}" > /etc/semantica-runner-build.json \
    && chmod 0444 /etc/semantica-runner-build.json

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/runner

USER 10002:10002

WORKDIR /workspace

CMD ["/usr/local/bin/semantica-runner-health"]
