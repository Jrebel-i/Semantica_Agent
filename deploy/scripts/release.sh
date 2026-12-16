#!/usr/bin/env bash
# End-to-end release pipeline: preflight -> SSH remote build -> render -> migrate Job -> deploy -> pod imageID check -> smoke.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

require_release_targets
case "${ZONE_A_STORAGE:-disabled}" in
  disabled) OVERLAY=test ;;
  pvc) OVERLAY=zone-a ;;
  *) log_error "ZONE_A_STORAGE must be disabled or pvc"; exit 1 ;;
esac
require_safe_namespace "${APP_NAMESPACE}"
validate_test_domain "${TEST_DOMAIN}"

TARGET_COMMIT="${TARGET_COMMIT:-HEAD}"
GIT_SHA_FULL="$(git -C "${REPO_ROOT}" rev-parse --verify "${TARGET_COMMIT}^{commit}")"
GIT_SHA_SHORT="$(git -C "${REPO_ROOT}" rev-parse --short=7 "${GIT_SHA_FULL}")"
WORK_DIR="$(mktemp -d)"
cleanup_local_tmp() {
  rm -rf "${WORK_DIR}"
}
trap cleanup_local_tmp EXIT

TARGET_COMMIT="${GIT_SHA_FULL}"
SNAPSHOT="${WORK_DIR}/source"
mkdir -p "${SNAPSHOT}"
git -C "${REPO_ROOT}" archive "${TARGET_COMMIT}" backend/pyproject.toml backend/migrations deploy/k8s | tar -x -C "${SNAPSHOT}"
APP_VERSION_RESOLVED="$(read_app_version "${SNAPSHOT}")"
BUILD_ID="${BUILD_ID:-${APP_VERSION_RESOLVED}+${GIT_SHA_SHORT}}"
EXPECTED_MIGRATION_HEAD="$(resolve_expected_migration_head "${SNAPSHOT}")"
RUN_ID="${RUN_ID:-$(date -u +%Y%m%d%H%M%S)-${GIT_SHA_SHORT}}"

REPORT_DIR="${REPORT_DIR:-$(mktemp -d)}"
mkdir -p "${REPORT_DIR}"

export TARGET_COMMIT RUN_ID REPORT_DIR APP_VERSION="${APP_VERSION_RESOLVED}" BUILD_ID REPO_ROOT

log_info "Step 1/7: Preflight verification (run_id=${RUN_ID})..."
RELEASE_SNAPSHOT="${SNAPSHOT}" "${SCRIPT_DIR}/preflight.sh"

log_info "Step 2/7: Remote build & push over SSH on ${BUILD_HOST}..."
"${SCRIPT_DIR}/remote-build.sh"

APP_IMAGE_DIGEST="$("${PYTHON_BIN}" -c "import json,sys; print(json.load(open(sys.argv[1]))['app_image_digest'])" "${REPORT_DIR}/build-result.json")"
RUNNER_IMAGE_DIGEST="$("${PYTHON_BIN}" -c "import json,sys; print(json.load(open(sys.argv[1]))['runner_image_digest'])" "${REPORT_DIR}/build-result.json")"
APP_DIGEST_SHA="$(extract_digest_sha "${APP_IMAGE_DIGEST}")"

log_info "Step 3/7: Rendering pinned Kubernetes manifests..."
RENDER_DIR="${WORK_DIR}/rendered"
APP_IMAGE_DIGEST="${APP_IMAGE_DIGEST}" \
RUNNER_IMAGE_DIGEST="${RUNNER_IMAGE_DIGEST}" \
APP_NAMESPACE="${APP_NAMESPACE}" \
TEST_DOMAIN="${TEST_DOMAIN}" \
APP_VERSION="${APP_VERSION_RESOLVED}" \
GIT_SHA="${GIT_SHA_SHORT}" \
BUILD_ID="${BUILD_ID}" \
RUN_ID="${RUN_ID}" \
REPO_ROOT="${SNAPSHOT}" OUT_DIR="${RENDER_DIR}" \
"${SCRIPT_DIR}/render-manifests.sh"

REMOTE_DEPLOY_ROOT="${REMOTE_DEPLOY_ROOT:-/tmp/semantica-remote-deploy}"
REMOTE_DEPLOY_DIR="${REMOTE_DEPLOY_ROOT}/${RUN_ID}"

log_info "Step 4/7: Uploading rendered manifests to ${DEPLOY_HOST}:${REMOTE_DEPLOY_DIR}..."
run_remote_ssh "${DEPLOY_HOST}" "mkdir -p '${REMOTE_DEPLOY_DIR}'"
copy_remote_scp -r "${RENDER_DIR}/k8s" "${DEPLOY_HOST}:${REMOTE_DEPLOY_DIR}/"

log_info "Step 5/7: Ensuring namespace '${APP_NAMESPACE}' and external Secret 'semantica-app-secrets'..."
run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' apply -f '${REMOTE_DEPLOY_DIR}/k8s/base/namespace.yaml' >/dev/null"

if ! run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' get secret semantica-app-secrets semantica-migrate-secrets semantica-builder-secrets >/dev/null 2>&1"; then
  log_error "Required Secret missing in namespace '${APP_NAMESPACE}'. Halting before migration/deploy."
  exit 1
fi

if [[ "${OVERLAY}" == zone-a ]]; then
  run_remote_ssh "${DEPLOY_HOST}" \
    "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' get pvc semantica-zone-a >/dev/null"
fi

log_info "Step 6/7: Running single migration Job 'semantica-migrate-${RUN_ID}' before updating workloads..."
run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' apply -f '${REMOTE_DEPLOY_DIR}/k8s/base/serviceaccount.yaml' -f '${REMOTE_DEPLOY_DIR}/k8s/base/migration-config.yaml' -f '${REMOTE_DEPLOY_DIR}/k8s/base/migration-job.yaml' >/dev/null"
if ! run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' wait --for=condition=complete 'job/semantica-migrate-${RUN_ID}' --timeout='${MIGRATION_TIMEOUT:-300}s'"; then
  log_error "Migration Job 'semantica-migrate-${RUN_ID}' failed; stopping BEFORE touching Deployments."
  exit 1
fi

log_info "Checking application credentials and migration head before rollout..."
run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' apply -f '${REMOTE_DEPLOY_DIR}/k8s/base/runtime-check.yaml' >/dev/null"
run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' wait --for=condition=complete 'job/semantica-check-${RUN_ID}' --timeout='${MIGRATION_TIMEOUT:-300}s'"

log_info "Inspecting kustomize diff and applying workloads..."
DIFF_RC=0
run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' diff -k '${REMOTE_DEPLOY_DIR}/k8s/overlays/${OVERLAY}'" || DIFF_RC=$?
if [[ "${DIFF_RC}" -gt 1 ]]; then
  log_error "kubectl diff failed with exit code ${DIFF_RC}; halting apply."
  exit "${DIFF_RC}"
fi

run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' apply -k '${REMOTE_DEPLOY_DIR}/k8s/overlays/${OVERLAY}'"

run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' rollout status deployment/semantica-api --timeout=600s"
run_remote_ssh "${DEPLOY_HOST}" \
  "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' rollout status deployment/semantica-worker --timeout=600s"

log_info "Verifying running Pod imageIDs match ${APP_DIGEST_SHA}..."
run_remote_ssh "${DEPLOY_HOST}" \
    "kubectl --context '${CLUSTER_CONTEXT}' -n '${APP_NAMESPACE}' get pods -l 'app.kubernetes.io/part-of=semantica-agent,app.kubernetes.io/component in (api,worker)' -o json" >"${WORK_DIR}/pods.json"

"${PYTHON_BIN}" - "${WORK_DIR}/pods.json" "${APP_DIGEST_SHA}" <<'PYEOF'
import json
import sys

seen = set()
for pod in json.load(open(sys.argv[1]))["items"]:
    meta = pod["metadata"]
    if meta.get("deletionTimestamp"):
        continue
    role = meta["labels"]["app.kubernetes.io/component"]
    containers = pod["status"].get("containerStatuses", [])
    main = next((c for c in containers if c["name"] == role), None)
    if not main or not main["ready"] or main["imageID"].split("@")[-1] != sys.argv[2]:
        sys.exit(f"Pod imageID mismatch or container not ready: {meta['name']}")
    seen.add(role)
if seen != {"api", "worker"}:
    sys.exit("Missing API or worker")
PYEOF

log_info "Step 7/7: Running HTTP smoke verification against ${TEST_URL:-https://${TEST_DOMAIN}}..."
TEST_URL="${TEST_URL:-https://${TEST_DOMAIN}}" \
EXPECTED_GIT_SHA="${GIT_SHA_SHORT}" \
EXPECTED_MIGRATION_HEAD="${EXPECTED_MIGRATION_HEAD}" \
EXPECTED_APP_VERSION="${APP_VERSION_RESOLVED}" \
EXPECTED_BUILD_ID="${BUILD_ID}" \
REPORT_FILE="${REPORT_DIR}/smoke-result.json" \
"${SCRIPT_DIR}/smoke.sh"

"${PYTHON_BIN}" - \
  "${REPORT_DIR}/release-record.json" \
  "${REPORT_DIR}/preflight.json" \
  "${REPORT_DIR}/build-result.json" \
  "${REPORT_DIR}/smoke-result.json" \
  "${RUN_ID}" \
  "${REMOTE_DEPLOY_DIR}" <<'PYEOF'
import json
from pathlib import Path
import sys

out_path = Path(sys.argv[1])
preflight = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
build = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
smoke = json.loads(Path(sys.argv[4]).read_text(encoding="utf-8"))

record = {
    "status": "released",
    "run_id": sys.argv[5],
    "cluster_context": preflight["cluster_context"],
    "app_namespace": preflight["app_namespace"],
    "test_domain": preflight["test_domain"],
    "commit": build["git_sha_full"],
    "git_sha": build["git_sha"],
    "app_version": build["app_version"],
    "build_id": build["build_id"],
    "migration_head": preflight["expected_migration_head"],
    "app_image_digest": build["app_image_digest"],
    "runner_image_digest": build["runner_image_digest"],
    "previous_api_image": preflight.get("previous_api_image"),
    "remote_build_dir": build["remote_build_dir"],
    "remote_deploy_dir": sys.argv[6],
    "smoke": smoke,
}
out_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
PYEOF

log_info "Release pipeline succeeded (run_id=${RUN_ID}). Record saved to ${REPORT_DIR}/release-record.json."
