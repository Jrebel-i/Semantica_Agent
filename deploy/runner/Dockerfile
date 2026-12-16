# syntax=docker/dockerfile:1.7

FROM node:22.16.0-bookworm-slim AS package
ARG RUNNER_KIND=pi
RUN <<'EOF'
set -eu
case "$RUNNER_KIND" in
  pi) package=@mariozechner/pi-coding-agent@0.52.3 ;;
  claude) package=@anthropic-ai/claude-code@1.0.24 ;;
  codex) package=@openai/codex@0.19.0 ;;
  *) exit 1 ;;
esac
npm install --prefix /opt/agent --omit=dev --ignore-scripts --no-audit --no-fund "$package"
cd /opt/agent
mkdir bin
ln -s "../node_modules/.bin/$RUNNER_KIND" "bin/$RUNNER_KIND"
test -x "bin/$RUNNER_KIND"
echo "$RUNNER_KIND" > kind
EOF

FROM python:3.12.9-slim AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=cache,id=semantica-pip312,target=/root/.cache/pip \
    python -m pip install --only-binary=:all: pyarrow==26.0.1 \
    && python -I -c "import pyarrow.parquet"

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
test -x "/opt/agent/bin/$(cat /opt/agent/kind)"
test -r /opt/pi_runner.py
test -r /opt/analyze_result.py
test -r /opt/cli_bridge.py
cat /etc/semantica-runner-build.json
EOF
RUN chmod 0755 /usr/local/bin/semantica-runner-health

COPY --from=package /usr/local/bin/node /usr/local/bin/node
COPY --from=package /opt/agent /opt/agent
RUN node --version
COPY backend/src/semantica_agent/modules/chat/pi_runner.py /opt/pi_runner.py
COPY backend/src/semantica_agent/modules/chat/analyze_result.py /opt/analyze_result.py
COPY backend/src/semantica_agent/modules/chat/cli_bridge.py backend/src/semantica_agent/modules/chat/claude_cli.py backend/src/semantica_agent/modules/chat/codex_cli.py /opt/
ENV PATH=/opt/agent/bin:$PATH

ARG SEMANTICA_APP_VERSION
ARG SEMANTICA_GIT_SHA

RUN test -n "${SEMANTICA_APP_VERSION}" && test -n "${SEMANTICA_GIT_SHA}"

LABEL org.opencontainers.image.title="semantica-agent-runner" \
      org.opencontainers.image.version="${SEMANTICA_APP_VERSION}" \
      org.opencontainers.image.revision="${SEMANTICA_GIT_SHA}"

RUN printf '{"app_version":"%s","git_sha":"%s","uid":10002}\n' \
    "${SEMANTICA_APP_VERSION}" "${SEMANTICA_GIT_SHA}" > /etc/semantica-runner-build.json \
    && chmod 0444 /etc/semantica-runner-build.json

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/runner

USER 10002:10002

WORKDIR /workspace

CMD ["/usr/local/bin/semantica-runner-health"]
