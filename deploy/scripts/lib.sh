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
  local ref="$1"
  local label="${2:-image}"
  "${PYTHON_BIN}" - "${ref}" "${label}" <<'PYEOF'
import re
import sys

ref = sys.argv[1].strip()
label = sys.argv[2]
match = re.fullmatch(r"([^\s]+)@(sha256:[0-9a-f]{64})", ref)
if not match:
    sys.stderr.write(
        f"[semantica-release][ERROR] {label} '{ref}' must be pinned with @sha256:<64-hex>.\n"
    )
    sys.exit(1)

repo_part = match.group(1)
last_segment = repo_part.rsplit("/", 1)[-1]
if ":" in last_segment or not last_segment:
    sys.stderr.write(
        f"[semantica-release][ERROR] {label} '{ref}' must not use mutable tags before @sha256.\n"
    )
    sys.exit(1)
PYEOF
}

resolve_expected_migration_head() {
  local repo_root="$1"
  "${PYTHON_BIN}" - "${repo_root}" <<'PYEOF'
import ast
from pathlib import Path
import sys

versions_dir = Path(sys.argv[1]) / "backend" / "migrations" / "versions"
if not versions_dir.is_dir():
    sys.stderr.write(f"[semantica-release][ERROR] Missing migrations dir: {versions_dir}\n")
    sys.exit(1)

revisions: set[str] = set()
referenced_parents: set[str] = set()

for py_file in sorted(versions_dir.glob("*.py")):
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    rev = None
    down = None
    for node in tree.body:
        target_name = None
        value_node = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name = node.targets[0].id
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value_node = node.value
        if target_name == "revision" and isinstance(value_node, ast.Constant) and isinstance(value_node.value, str):
            rev = value_node.value
        elif target_name == "down_revision" and value_node is not None:
            val = ast.literal_eval(value_node)
            down = val
    if rev is None:
        continue
    revisions.add(rev)
    if isinstance(down, str) and down:
        referenced_parents.add(down)
    elif isinstance(down, (tuple, list)):
        referenced_parents.update(item for item in down if isinstance(item, str) and item)

heads = sorted(revisions - referenced_parents)
if len(heads) != 1:
    sys.stderr.write(
        f"[semantica-release][ERROR] Expected single Alembic head, found {len(heads)}: {heads}\n"
    )
    sys.exit(1)

print(heads[0])
PYEOF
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

copy_remote_scp() {
  scp -o BatchMode=yes -o ConnectTimeout="${SSH_CONNECT_TIMEOUT:-10}" "$@"
}

extract_digest_sha() {
  local digest_ref="$1"
  printf '%s\n' "${digest_ref##*@}"
}
