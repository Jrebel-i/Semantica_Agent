#!/usr/bin/env bash
# Render pinned Kubernetes manifests into OUT_DIR and verify zero mutable tags or plaintext secrets.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

require_env \
  APP_IMAGE_DIGEST \
  RUNNER_IMAGE_DIGEST \
  APP_NAMESPACE \
  TEST_DOMAIN \
  APP_VERSION \
  GIT_SHA \
  RUN_ID \
  OUT_DIR

require_safe_namespace "${APP_NAMESPACE}"
validate_test_domain "${TEST_DOMAIN}"
validate_image_digest "${APP_IMAGE_DIGEST}" "APP_IMAGE_DIGEST"
validate_image_digest "${RUNNER_IMAGE_DIGEST}" "RUNNER_IMAGE_DIGEST"

BUILD_ID="${BUILD_ID:-${APP_VERSION}+${GIT_SHA}}"

rm -rf "${OUT_DIR}/k8s"
mkdir -p "${OUT_DIR}"
cp -r "${REPO_ROOT}/deploy/k8s" "${OUT_DIR}/k8s"
rm -f "${OUT_DIR}/k8s/base/secret.example.yaml"

"${PYTHON_BIN}" - \
  "${OUT_DIR}/k8s" \
  "${APP_NAMESPACE}" \
  "${APP_IMAGE_DIGEST}" \
  "${RUNNER_IMAGE_DIGEST}" \
  "${TEST_DOMAIN}" \
  "${APP_VERSION}" \
  "${GIT_SHA}" \
  "${BUILD_ID}" \
  "${RUN_ID}" \
  "${OUT_DIR}/manifests.sha256" <<'PYEOF'
import hashlib
from pathlib import Path
import re
import sys

k8s_root = Path(sys.argv[1])
replacements = {
    "__APP_NAMESPACE__": sys.argv[2],
    "__APP_IMAGE_DIGEST__": sys.argv[3],
    "__RUNNER_IMAGE_DIGEST__": sys.argv[4],
    "__TEST_DOMAIN__": sys.argv[5],
    "__APP_VERSION__": sys.argv[6],
    "__GIT_SHA__": sys.argv[7],
    "__BUILD_ID__": sys.argv[8],
    "__RUN_ID__": sys.argv[9],
}
checksum_file = Path(sys.argv[10])

base = k8s_root / "base"
(base / "migration-config.yaml").write_text(
    (base / "configmap.yaml").read_text(encoding="utf-8").replace("name: semantica-app-config", "name: semantica-migrate-__RUN_ID__"),
    encoding="utf-8",
)

yaml_files = sorted(k8s_root.rglob("*.yaml"))
checksum_lines: list[str] = []

for path in yaml_files:
    text = path.read_text(encoding="utf-8")
    for token, value in replacements.items():
        text = text.replace(token, value)

    leftover = re.findall(r"__[A-Z0-9_]+__", text)
    if leftover:
        sys.stderr.write(
            f"[semantica-release][ERROR] Unreplaced placeholders in {path}: {sorted(set(leftover))}\n"
        )
        sys.exit(1)

    if re.search(r"^\s*kind:\s*Secret\b", text, flags=re.MULTILINE):
        sys.stderr.write(f"[semantica-release][ERROR] Plaintext Secret manifest forbidden: {path}\n")
        sys.exit(1)

    for line in text.splitlines():
        img_match = re.match(r"^\s*image:\s*(\S+)\s*$", line)
        if img_match:
            img_ref = img_match.group(1)
            digest_match = re.fullmatch(r"([^\s]+)@sha256:([0-9a-f]{64})", img_ref)
            if not digest_match:
                sys.stderr.write(
                    f"[semantica-release][ERROR] Unpinned container image in {path}: {img_ref}\n"
                )
                sys.exit(1)
            last_seg = digest_match.group(1).rsplit("/", 1)[-1]
            if ":" in last_seg:
                sys.stderr.write(
                    f"[semantica-release][ERROR] Mutable tag forbidden in {path}: {img_ref}\n"
                )
                sys.exit(1)

    path.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    checksum_lines.append(f"{digest}  {path.relative_to(k8s_root).as_posix()}")

for kustom_name in ("base/kustomization.yaml", "overlays/test/kustomization.yaml"):
    kustom_text = (k8s_root / kustom_name).read_text(encoding="utf-8")
    for forbidden in ("secret.example.yaml", "migration-job.yaml"):
        if forbidden in kustom_text:
            sys.stderr.write(
                f"[semantica-release][ERROR] {kustom_name} must not reference {forbidden}\n"
            )
            sys.exit(1)

checksum_file.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
PYEOF

log_info "Rendered verified Kubernetes manifests into ${OUT_DIR}/k8s."
