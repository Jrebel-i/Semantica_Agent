#!/usr/bin/env bash
# Preflight checks: target validation, single migration head, remote Docker via SSH, and K8s cluster access.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

require_release_targets
require_safe_namespace "${APP_NAMESPACE}"
validate_test_domain "${TEST_DOMAIN}"

TARGET_COMMIT="${TARGET_COMMIT:-HEAD}"
GIT_SHA_FULL="$(git -C "${REPO_ROOT}" rev-parse --verify "${TARGET_COMMIT}^{commit}")"
GIT_SHA_SHORT="$(git -C "${REPO_ROOT}" rev-parse --short=7 "${GIT_SHA_FULL}")"
APP_VERSION_RESOLVED="$(read_app_version "${REPO_ROOT}")"
EXPECTED_MIGRATION_HEAD="$(resolve_expected_migration_head "${RELEASE_SNAPSHOT:-${REPO_ROOT}}")"
RUN_ID="${RUN_ID:-$(date -u +%Y%m%d%H%M%S)-${GIT_SHA_SHORT}}"
REMOTE_DOCKER_CMD="${REMOTE_DOCKER_CMD:-sudo -n docker}"

log_info "Checking remote Docker on BUILD_HOST=${BUILD_HOST} via SSH (local docker is never used)..."
if ! REMOTE_DOCKER_VERSION="$(run_remote_ssh "${BUILD_HOST}" "${REMOTE_DOCKER_CMD} version --format '{{.Server.Version}}'")"; then
  log_error "Remote Docker check failed on BUILD_HOST=${BUILD_HOST}. Refusing local Docker fallback."
  exit 1
fi
if [[ -z "${REMOTE_DOCKER_VERSION}" ]]; then
  log_error "Remote Docker version came back empty on BUILD_HOST=${BUILD_HOST}."
  exit 1
fi

log_info "Checking Kubernetes cluster context '${CLUSTER_CONTEXT}' via DEPLOY_HOST=${DEPLOY_HOST}..."
if ! run_remote_ssh "${DEPLOY_HOST}" "kubectl --context '${CLUSTER_CONTEXT}' cluster-info >/dev/null"; then
  log_error "Cluster preflight failed for context '${CLUSTER_CONTEXT}' on DEPLOY_HOST=${DEPLOY_HOST}."
  exit 1
fi

PREVIOUS_API_IMAGE="$(
  run_remote_ssh "${DEPLOY_HOST}" \
    "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' get deployment semantica-api -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true"
)"

REPORT_DIR="${REPORT_DIR:-$(mktemp -d)}"
mkdir -p "${REPORT_DIR}"

"${PYTHON_BIN}" - \
  "${REPORT_DIR}/preflight.json" \
  "${RUN_ID}" \
  "${TARGET_COMMIT}" \
  "${GIT_SHA_FULL}" \
  "${GIT_SHA_SHORT}" \
  "${APP_VERSION_RESOLVED}" \
  "${EXPECTED_MIGRATION_HEAD}" \
  "${CLUSTER_CONTEXT}" \
  "${APP_NAMESPACE}" \
  "${TEST_DOMAIN}" \
  "${REMOTE_DOCKER_VERSION}" \
  "${PREVIOUS_API_IMAGE}" <<'PYEOF'
import json
from pathlib import Path
import sys

out_path = Path(sys.argv[1])
payload = {
    "status": "passed",
    "run_id": sys.argv[2],
    "target_commit": sys.argv[3],
    "git_sha_full": sys.argv[4],
    "git_sha": sys.argv[5],
    "app_version": sys.argv[6],
    "expected_migration_head": sys.argv[7],
    "cluster_context": sys.argv[8],
    "app_namespace": sys.argv[9],
    "test_domain": sys.argv[10],
    "remote_docker_version": sys.argv[11],
    "previous_api_image": sys.argv[12] or None,
}
out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PYEOF

log_info "Preflight passed (run_id=${RUN_ID}, head=${EXPECTED_MIGRATION_HEAD}, docker=${REMOTE_DOCKER_VERSION})."
