#!/usr/bin/env bash
# Package exact commit archive, transfer via SCP, and execute remote docker build & push over SSH.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

require_release_targets
require_safe_namespace "${APP_NAMESPACE}"

resolve_release_commit
REMOTE_BUILD_ROOT="${REMOTE_BUILD_ROOT:-/tmp/semantica-remote-build}"
REMOTE_BUILD_DIR="${REMOTE_BUILD_ROOT}/${RUN_ID}"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT
if [[ -z "${APP_VERSION:-}" ]]; then
  archive_release_inputs "${TMP_DIR}"
fi
APP_VERSION_RESOLVED="$(read_app_version "${TMP_DIR}")"
BUILD_ID="${BUILD_ID:-${APP_VERSION_RESOLVED}+${GIT_SHA_SHORT}}"
ARCHIVE_PATH="${TMP_DIR}/semantica-${GIT_SHA_SHORT}.tar.gz"

log_info "Archiving commit ${GIT_SHA_SHORT} from ${REPO_ROOT}..."
git -C "${REPO_ROOT}" archive --format=tar.gz --output="${ARCHIVE_PATH}" "${GIT_SHA_FULL}"

log_info "Preparing remote build workspace ${REMOTE_BUILD_DIR} on ${BUILD_HOST}..."
if ! run_remote_ssh "${BUILD_HOST}" "${REMOTE_DOCKER_CMD} version >/dev/null && mkdir -p '${REMOTE_BUILD_DIR}/src'"; then
  log_error "Remote Docker verification or directory setup failed on ${BUILD_HOST}; refusing local build."
  exit 1
fi

log_info "Uploading source archive to ${BUILD_HOST}:${REMOTE_BUILD_DIR}/source.tar.gz..."
if ! copy_remote_scp "${ARCHIVE_PATH}" "${BUILD_HOST}:${REMOTE_BUILD_DIR}/source.tar.gz"; then
  log_error "Failed to transfer commit archive to ${BUILD_HOST}."
  exit 1
fi

APP_TAG="${IMAGE_REGISTRY}/${APP_IMAGE_NAME}:${GIT_SHA_SHORT}"
RUNNER_TAG="${IMAGE_REGISTRY}/${RUNNER_IMAGE_NAME}:${GIT_SHA_SHORT}"

REMOTE_SCRIPT=$(cat <<EOF
set -euo pipefail
tar -xzf '${REMOTE_BUILD_DIR}/source.tar.gz' -C '${REMOTE_BUILD_DIR}/src'
cd '${REMOTE_BUILD_DIR}/src'
${REMOTE_DOCKER_CMD} build -f deploy/app/Dockerfile \
  --build-arg SEMANTICA_APP_VERSION='${APP_VERSION_RESOLVED}' \
  --build-arg SEMANTICA_GIT_SHA='${GIT_SHA_SHORT}' \
  --build-arg SEMANTICA_BUILD_ID='${BUILD_ID}' \
  -t '${APP_TAG}' .
${REMOTE_DOCKER_CMD} push '${APP_TAG}'
APP_DIGEST=\$(${REMOTE_DOCKER_CMD} image inspect --format '{{index .RepoDigests 0}}' '${APP_TAG}')

${REMOTE_DOCKER_CMD} build -f deploy/runner/Dockerfile \
  --build-arg SEMANTICA_APP_VERSION='${APP_VERSION_RESOLVED}' \
  --build-arg SEMANTICA_GIT_SHA='${GIT_SHA_SHORT}' \
  -t '${RUNNER_TAG}' .
${REMOTE_DOCKER_CMD} push '${RUNNER_TAG}'
RUNNER_DIGEST=\$(${REMOTE_DOCKER_CMD} image inspect --format '{{index .RepoDigests 0}}' '${RUNNER_TAG}')

printf 'APP_IMAGE_DIGEST=%s\n' "\${APP_DIGEST}"
printf 'RUNNER_IMAGE_DIGEST=%s\n' "\${RUNNER_DIGEST}"
EOF
)

log_info "Executing remote build & push on ${BUILD_HOST}..."
if ! BUILD_OUTPUT="$(run_remote_ssh "${BUILD_HOST}" "${REMOTE_SCRIPT}")"; then
  log_error "Remote Docker build/push failed on ${BUILD_HOST}."
  exit 1
fi

APP_IMAGE_DIGEST="$(printf '%s\n' "${BUILD_OUTPUT}" | sed -n 's/^APP_IMAGE_DIGEST=//p' | tail -n 1)"
RUNNER_IMAGE_DIGEST="$(printf '%s\n' "${BUILD_OUTPUT}" | sed -n 's/^RUNNER_IMAGE_DIGEST=//p' | tail -n 1)"

validate_image_digest "${APP_IMAGE_DIGEST}" "APP_IMAGE_DIGEST"
validate_image_digest "${RUNNER_IMAGE_DIGEST}" "RUNNER_IMAGE_DIGEST"

REPORT_DIR="${REPORT_DIR:-${TMP_DIR}}"
mkdir -p "${REPORT_DIR}"

write_release_report "${REPORT_DIR}/build-result.json" \
  status "built" \
  run_id "${RUN_ID}" \
  git_sha_full "${GIT_SHA_FULL}" \
  git_sha "${GIT_SHA_SHORT}" \
  app_version "${APP_VERSION_RESOLVED}" \
  build_id "${BUILD_ID}" \
  app_image_digest "${APP_IMAGE_DIGEST}" \
  runner_image_digest "${RUNNER_IMAGE_DIGEST}" \
  remote_build_dir "${REMOTE_BUILD_DIR}"

log_info "Remote build succeeded: app=${APP_IMAGE_DIGEST}, runner=${RUNNER_IMAGE_DIGEST}"
