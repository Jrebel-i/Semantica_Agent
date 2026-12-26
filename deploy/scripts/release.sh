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

resolve_release_commit
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "${WORK_DIR}"' EXIT

TARGET_COMMIT="${GIT_SHA_FULL}"
SNAPSHOT="${WORK_DIR}/source"
archive_release_inputs "${SNAPSHOT}" backend/migrations deploy/k8s
APP_VERSION_RESOLVED="$(read_app_version "${SNAPSHOT}")"
BUILD_ID="${BUILD_ID:-${APP_VERSION_RESOLVED}+${GIT_SHA_SHORT}}"

# Keep decision inputs private, even when another run publishes to the same directory.
REPORT_ROOT="${REPORT_DIR:-$(mktemp -d)}"
mkdir -p "${REPORT_ROOT}"
REPORT_DIR="$(mktemp -d "${REPORT_ROOT}/.release-XXXXXXXX")"
trap 'rm -rf -- "${WORK_DIR}" "${REPORT_DIR}"' EXIT

publish_report() {
  cp -- "${REPORT_DIR}/$1" "${REPORT_DIR}/.publish"
  mv -f -- "${REPORT_DIR}/.publish" "${REPORT_ROOT}/$1"
}

export TARGET_COMMIT RUN_ID REPORT_DIR APP_VERSION="${APP_VERSION_RESOLVED}" BUILD_ID REPO_ROOT

log_info "Step 1/7: Preflight verification (run_id=${RUN_ID})..."
RELEASE_SNAPSHOT="${SNAPSHOT}" "${SCRIPT_DIR}/preflight.sh"
publish_report preflight.json

log_info "Step 2/7: Remote build & push over SSH on ${BUILD_HOST}..."
"${SCRIPT_DIR}/remote-build.sh"
publish_report build-result.json

# Preflight resolved the migration graph from this exact archive before the build.
ARTIFACTS="$("${PYTHON_BIN}" - "${REPORT_DIR}" <<'PYEOF'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
build = json.loads((root / "build-result.json").read_text(encoding="utf-8"))
preflight = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
print(build["app_image_digest"], build["runner_image_digest"], preflight["expected_migration_head"])
PYEOF
)"
read -r APP_IMAGE_DIGEST RUNNER_IMAGE_DIGEST EXPECTED_MIGRATION_HEAD <<<"${ARTIFACTS}"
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
run_cluster_kubectl "apply -f '${REMOTE_DEPLOY_DIR}/k8s/base/namespace.yaml' >/dev/null"

if ! run_namespace_kubectl "get secret semantica-app-secrets semantica-migrate-secrets semantica-builder-secrets >/dev/null 2>&1"; then
  log_error "Required Secret missing in namespace '${APP_NAMESPACE}'. Halting before migration/deploy."
  exit 1
fi

if [[ "${OVERLAY}" == zone-a ]]; then
  run_namespace_kubectl "get pvc semantica-zone-a >/dev/null"
fi

log_info "Step 6/7: Running single migration Job 'semantica-migrate-${RUN_ID}' before updating workloads..."
run_cluster_kubectl "apply -f '${REMOTE_DEPLOY_DIR}/k8s/base/serviceaccount.yaml' -f '${REMOTE_DEPLOY_DIR}/k8s/base/migration-config.yaml' -f '${REMOTE_DEPLOY_DIR}/k8s/base/migration-job.yaml' >/dev/null"
if ! run_namespace_kubectl "wait --for=condition=complete 'job/semantica-migrate-${RUN_ID}' --timeout='${MIGRATION_TIMEOUT:-300}s'"; then
  log_error "Migration Job 'semantica-migrate-${RUN_ID}' failed; stopping BEFORE touching Deployments."
  exit 1
fi

log_info "Checking application credentials and migration head before rollout..."
run_cluster_kubectl "apply -f '${REMOTE_DEPLOY_DIR}/k8s/base/runtime-check.yaml' >/dev/null"
run_namespace_kubectl "wait --for=condition=complete 'job/semantica-check-${RUN_ID}' --timeout='${MIGRATION_TIMEOUT:-300}s'"

log_info "Inspecting kustomize diff and applying workloads..."
DIFF_RC=0
run_cluster_kubectl "diff -k '${REMOTE_DEPLOY_DIR}/k8s/overlays/${OVERLAY}'" || DIFF_RC=$?
if [[ "${DIFF_RC}" -gt 1 ]]; then
  log_error "kubectl diff failed with exit code ${DIFF_RC}; halting apply."
  exit "${DIFF_RC}"
fi

run_cluster_kubectl "apply -k '${REMOTE_DEPLOY_DIR}/k8s/overlays/${OVERLAY}'"

run_namespace_kubectl "rollout status deployment/semantica-api --timeout=600s"
run_namespace_kubectl "rollout status deployment/semantica-worker --timeout=600s"

log_info "Verifying running Pod imageIDs match ${APP_DIGEST_SHA}..."
run_namespace_kubectl "get pods -l 'app.kubernetes.io/part-of=semantica-agent,app.kubernetes.io/component in (api,worker)' -o json" >"${WORK_DIR}/pods.json"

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
publish_report smoke-result.json

"${PYTHON_BIN}" - "${REPORT_DIR}" "${RUN_ID}" "${REMOTE_DEPLOY_DIR}" <<'PYEOF'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
preflight, build, smoke = (
    json.loads((root / name).read_text(encoding="utf-8"))
    for name in ("preflight.json", "build-result.json", "smoke-result.json")
)
record = {
    "status": "released",
    "run_id": sys.argv[2],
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
    **{key: value for key, value in preflight.items() if key.startswith("previous_")},
    "remote_build_dir": build["remote_build_dir"],
    "remote_deploy_dir": sys.argv[3],
    "smoke": smoke,
}
(root / "release-record.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
PYEOF

publish_report release-record.json
log_info "Release pipeline succeeded (run_id=${RUN_ID}). Record saved to ${REPORT_ROOT}/release-record.json."
