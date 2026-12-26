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
  state=$(run_namespace_kubectl "get job '${prefix}-${RUN_ID}' --ignore-not-found -o jsonpath='{.metadata.name}:{.status.conditions[?(@.status==\"True\")].type}'")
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
run_namespace_kubectl "delete job 'semantica-migrate-${RUN_ID}' 'semantica-check-${RUN_ID}' --ignore-not-found=true >/dev/null"
run_namespace_kubectl "delete configmap 'semantica-migrate-${RUN_ID}' --ignore-not-found=true >/dev/null"

if [[ -n "${REPORT_DIR:-}" ]]; then
  mkdir -p "${REPORT_DIR}"
  write_release_report "${REPORT_DIR}/cleanup-result.json" \
    status "cleaned" \
    run_id "${RUN_ID}" \
    app_namespace "${APP_NAMESPACE}" \
    removed_remote_build_dir "${REMOTE_BUILD_DIR}" \
    removed_remote_deploy_dir "${REMOTE_DEPLOY_DIR}" \
    removed_migration_job "semantica-migrate-${RUN_ID}"
fi

log_info "Cleanup completed for run_id=${RUN_ID}."
