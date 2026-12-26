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

resolve_release_commit
# A caller-supplied migration snapshot need not contain the project metadata.
VERSION_ROOT="${REPO_ROOT}"
if [[ -z "${RELEASE_SNAPSHOT:-}" ]]; then
  RELEASE_SNAPSHOT="$(mktemp -d)"
  trap 'rm -rf -- "${RELEASE_SNAPSHOT}"' EXIT
  archive_release_inputs "${RELEASE_SNAPSHOT}" backend/migrations
  VERSION_ROOT="${RELEASE_SNAPSHOT}"
fi
APP_VERSION_RESOLVED="$(read_app_version "${VERSION_ROOT}")"
EXPECTED_MIGRATION_HEAD="$(resolve_expected_migration_head "${RELEASE_SNAPSHOT}")"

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
if ! run_cluster_kubectl "cluster-info >/dev/null"; then
  log_error "Cluster preflight failed for context '${CLUSTER_CONTEXT}' on DEPLOY_HOST=${DEPLOY_HOST}."
  exit 1
fi

if ! PREVIOUS_IMAGES="$(
  run_namespace_kubectl "get deployment/semantica-api deployment/semantica-worker configmap/semantica-app-config --ignore-not-found -o json" 2>/dev/null |
    "${PYTHON_BIN}" "${SCRIPT_DIR}/previous_images.py"
)"; then
  log_error "Could not read previous workload images."
  exit 1
fi

REPORT_DIR="${REPORT_DIR:-$(mktemp -d)}"
mkdir -p "${REPORT_DIR}"

write_release_report "${REPORT_DIR}/preflight.json" \
  status "passed" \
  run_id "${RUN_ID}" \
  target_commit "${TARGET_COMMIT}" \
  git_sha_full "${GIT_SHA_FULL}" \
  git_sha "${GIT_SHA_SHORT}" \
  app_version "${APP_VERSION_RESOLVED}" \
  expected_migration_head "${EXPECTED_MIGRATION_HEAD}" \
  cluster_context "${CLUSTER_CONTEXT}" \
  app_namespace "${APP_NAMESPACE}" \
  test_domain "${TEST_DOMAIN}" \
  remote_docker_version "${REMOTE_DOCKER_VERSION}" \
  previous_images "${PREVIOUS_IMAGES}"

log_info "Preflight passed (run_id=${RUN_ID}, head=${EXPECTED_MIGRATION_HEAD}, docker=${REMOTE_DOCKER_VERSION})."
