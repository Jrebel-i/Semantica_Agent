#!/usr/bin/env bash
# Shared validation and remote execution helpers for Semantica release automation.
# Never invokes local docker; all container builds run over SSH on BUILD_HOST.

set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"

log_info() {
  printf '[semantica-release] %s\n' "$*" >&2
}

log_error() {
  printf '[semantica-release][ERROR] %s\n' "$*" >&2
}

# Callers supply ordered key/value pairs so quotes and multi-line values survive unchanged.
write_release_report() {
  "${PYTHON_BIN}" - "$@" <<'PYEOF'
import json
from pathlib import Path
import sys

payload = dict(zip(sys.argv[2::2], sys.argv[3::2], strict=True))
if "previous_images" in payload:
    payload.update(json.loads(payload.pop("previous_images")))
Path(sys.argv[1]).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PYEOF
}

require_env() {
  local missing=0
  local var_name
  for var_name in "$@"; do
    if [[ -z "${!var_name:-}" ]]; then
      log_error "Required target variable '${var_name}' is not set or empty."
      missing=1
    fi
  done
  if [[ "${missing}" -ne 0 ]]; then
    return 1
  fi
}

require_release_targets() {
  require_env \
    CLUSTER_CONTEXT \
    APP_NAMESPACE \
    BUILD_HOST \
    DEPLOY_HOST \
    IMAGE_REGISTRY \
    TEST_DOMAIN \
    APP_IMAGE_NAME \
    RUNNER_IMAGE_NAME
}

# Establish a single commit and run ID before invoking any remote commands.
resolve_release_commit() {
  TARGET_COMMIT="${TARGET_COMMIT:-HEAD}"
  GIT_SHA_FULL="$(git -C "${REPO_ROOT}" rev-parse --verify "${TARGET_COMMIT}^{commit}")"
  GIT_SHA_SHORT="$(git -C "${REPO_ROOT}" rev-parse --short=7 "${GIT_SHA_FULL}")"
  RUN_ID="${RUN_ID:-$(date -u +%Y%m%d%H%M%S)-${GIT_SHA_SHORT}}"
  REMOTE_DOCKER_CMD="${REMOTE_DOCKER_CMD:-sudo -n docker}"
}

# Read release metadata only from the resolved commit, including standalone commands.
archive_release_inputs() {
  local destination="$1"
  shift
  mkdir -p "${destination}"
  git -C "${REPO_ROOT}" archive "${GIT_SHA_FULL}" backend/pyproject.toml "$@" | tar -x -C "${destination}"
}

require_safe_namespace() {
  local ns="$1"
  if [[ ! "${ns}" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]]; then
    log_error "Invalid Kubernetes namespace '${ns}' (must be DNS-1123 lowercase label)."
    return 1
  fi
  case "${ns}" in
    default|kube-*|dataagent|semantica-dataagent|semantica-legacy)
      log_error "Forbidden target namespace '${ns}': refuses system or legacy namespaces."
      return 1
      ;;
  esac
}

validate_test_domain() {
  local domain="$1"
  if [[ ! "${domain}" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$ ]]; then
    log_error "Invalid TEST_DOMAIN '${domain}': provide bare hostname without scheme or path."
    return 1
  fi
}

validate_image_digest() {
  local ref="$1" label="${2:-image}" repo
  if [[ ! "$ref" =~ ^[[:space:]]*([^[:space:]]+)@sha256:[0-9a-f]{64}[[:space:]]*$ ]]; then
    log_error "$label '$ref' must be pinned with @sha256:<64-hex>."
    return 1
  fi
  repo="${BASH_REMATCH[1]}"
  if [[ -z "${repo##*/}" || "${repo##*/}" == *:* ]]; then
    log_error "$label '$ref' must not use mutable tags before @sha256."
    return 1
  fi
}

resolve_expected_migration_head() {
  "${PYTHON_BIN}" "$(dirname "${BASH_SOURCE[0]}")/migration_head.py" "$1"
}

read_app_version() {
  local repo_root="$1"
  if [[ -n "${APP_VERSION:-}" ]]; then
    printf '%s\n' "${APP_VERSION}"
    return 0
  fi
  "${PYTHON_BIN}" - "${repo_root}" <<'PYEOF'
import pathlib
import sys
import tomllib

pyproject = pathlib.Path(sys.argv[1]) / "backend" / "pyproject.toml"
data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
version = str(data.get("project", {}).get("version", "")).strip()
if not version:
    sys.stderr.write("[semantica-release][ERROR] Could not read project.version from pyproject.toml\n")
    sys.exit(1)
print(version)
PYEOF
}

run_remote_ssh() {
  local host="$1"
  local remote_cmd="$2"
  ssh -o BatchMode=yes -o ConnectTimeout="${SSH_CONNECT_TIMEOUT:-10}" "${host}" "${remote_cmd}"
}

run_cluster_kubectl() {
  run_remote_ssh "${DEPLOY_HOST}" "kubectl --context '${CLUSTER_CONTEXT}' $1"
}

run_namespace_kubectl() {
  run_cluster_kubectl "-n '${APP_NAMESPACE}' $1"
}

copy_remote_scp() {
  scp -o BatchMode=yes -o ConnectTimeout="${SSH_CONNECT_TIMEOUT:-10}" "$@"
}

extract_digest_sha() {
  local digest_ref="$1"
  printf '%s\n' "${digest_ref##*@}"
}
