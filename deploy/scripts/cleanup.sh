#!/usr/bin/env bash
# Clean up per-run temporary build/deploy directories and migration Job without touching shared resources.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

require_env CLUSTER_CONTEXT APP_NAMESPACE BUILD_HOST DEPLOY_HOST RUN_ID
require_safe_namespace "${APP_NAMESPACE}"

if [[ ! "${RUN_ID}" =~ ^[a-z0-9][a-z0-9-]{1,62}$ ]]; then
  log_error "Unsafe RUN_ID '${RUN_ID}': refusing cleanup."
  exit 1
fi

REMOTE_BUILD_ROOT="${REMOTE_BUILD_ROOT:-/tmp/semantica-remote-build}"
REMOTE_DEPLOY_ROOT="${REMOTE_DEPLOY_ROOT:-/tmp/semantica-remote-deploy}"
REMOTE_BUILD_DIR="${REMOTE_BUILD_ROOT}/${RUN_ID}"
REMOTE_DEPLOY_DIR="${REMOTE_DEPLOY_ROOT}/${RUN_ID}"

for prefix in semantica-migrate semantica-check; do
  state=$(run_remote_ssh "${DEPLOY_HOST}" \
    "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' get job '${prefix}-${RUN_ID}' --ignore-not-found -o jsonpath='{.metadata.name}:{.status.conditions[?(@.status==\"True\")].type}'")
  case "$state" in
    ''|*:Complete|*:Failed|*' Complete'|*' Failed') ;;
    *) log_error "Job still running or state unknown; cleanup stopped."; exit 1 ;;
  esac
done

log_info "Cleaning remote build directory ${REMOTE_BUILD_DIR} on ${BUILD_HOST}..."
run_remote_ssh "${BUILD_HOST}" "rm -rf '${REMOTE_BUILD_DIR}'"

log_info "Cleaning remote deploy directory ${REMOTE_DEPLOY_DIR} on ${DEPLOY_HOST}..."
run_remote_ssh "${DEPLOY_HOST}" "rm -rf '${REMOTE_DEPLOY_DIR}'"

log_info "Removing completed migration Job semantica-migrate-${RUN_ID} in namespace ${APP_NAMESPACE}..."
run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' delete job 'semantica-migrate-${RUN_ID}' 'semantica-check-${RUN_ID}' --ignore-not-found=true >/dev/null"
run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' delete configmap 'semantica-migrate-${RUN_ID}' --ignore-not-found=true >/dev/null"

if [[ -n "${REPORT_DIR:-}" ]]; then
  mkdir -p "${REPORT_DIR}"
  "${PYTHON_BIN}" - \
    "${REPORT_DIR}/cleanup-result.json" \
    "${RUN_ID}" \
    "${APP_NAMESPACE}" \
    "${REMOTE_BUILD_DIR}" \
    "${REMOTE_DEPLOY_DIR}" <<'PYEOF'
import json
from pathlib import Path
import sys

payload = {
    "status": "cleaned",
    "run_id": sys.argv[2],
    "app_namespace": sys.argv[3],
    "removed_remote_build_dir": sys.argv[4],
    "removed_remote_deploy_dir": sys.argv[5],
    "removed_migration_job": f"semantica-migrate-{sys.argv[2]}",
}
Path(sys.argv[1]).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PYEOF
fi

log_info "Cleanup completed for run_id=${RUN_ID}."
