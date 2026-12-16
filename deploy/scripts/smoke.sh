#!/usr/bin/env bash
# End-to-end smoke check verifying /healthz, /readyz, /api/v1/system/version, /build-meta.json, and SPA HTML meta tags.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

require_env TEST_URL EXPECTED_GIT_SHA EXPECTED_MIGRATION_HEAD

TIMEOUT_SECONDS="${SMOKE_TIMEOUT_SECONDS:-10}"
EXPECTED_APP_VERSION="${EXPECTED_APP_VERSION:-}"
EXPECTED_BUILD_ID="${EXPECTED_BUILD_ID:-}"
REPORT_FILE="${REPORT_FILE:-}"

REPORT_JSON="$(
  "${PYTHON_BIN}" - \
    "${TEST_URL%/}" \
    "${EXPECTED_GIT_SHA}" \
    "${EXPECTED_MIGRATION_HEAD}" \
    "${EXPECTED_APP_VERSION}" \
    "${EXPECTED_BUILD_ID}" \
    "${TIMEOUT_SECONDS}" <<'PYEOF'
import hashlib
from html.parser import HTMLParser
import json
import re
import sys
import urllib.error
import urllib.request

base_url = sys.argv[1]
expected_git_sha = sys.argv[2]
expected_migration_head = sys.argv[3]
expected_app_version = sys.argv[4]
expected_build_id = sys.argv[5]
timeout = float(sys.argv[6])


def fetch(path: str) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(f"{base_url}{path}", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read().decode("utf-8", errors="replace")
            return status, headers, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


def fetch_json(path: str) -> tuple[int, dict]:
    status, _headers, body = fetch(path)
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"{path} did not return valid JSON (HTTP {status}): {body[:200]}") from exc
    if not isinstance(parsed, dict):
        raise AssertionError(f"{path} returned non-object JSON (HTTP {status})")
    return status, parsed


# 1. /healthz
hz_status, hz = fetch_json("/healthz")
if hz_status != 200 or hz.get("code") != "OK" or (hz.get("data") or {}).get("status") != "alive":
    raise AssertionError(f"/healthz check failed (HTTP {hz_status}): {hz}")

# 2. /readyz
rz_status, rz = fetch_json("/readyz")
rz_data = rz.get("data") or {}
if (
    rz_status != 200
    or rz.get("code") != "OK"
    or rz_data.get("ready") is not True
    or rz_data.get("migration_head") != expected_migration_head
):
    raise AssertionError(
        f"/readyz check failed (HTTP {rz_status}, expected head={expected_migration_head}): {rz}"
    )

# 3. /api/v1/system/version
ver_status, ver = fetch_json("/api/v1/system/version")
ver_data = ver.get("data") or {}
if ver_status != 200 or ver.get("code") != "OK":
    raise AssertionError(f"/api/v1/system/version failed (HTTP {ver_status}): {ver}")
if ver_data.get("git_sha") != expected_git_sha:
    raise AssertionError(
        f"git_sha mismatch: expected {expected_git_sha!r}, got {ver_data.get('git_sha')!r}"
    )
if expected_app_version and ver_data.get("app_version") != expected_app_version:
    raise AssertionError(
        f"app_version mismatch: expected {expected_app_version!r}, got {ver_data.get('app_version')!r}"
    )
if expected_build_id and ver_data.get("build_id") != expected_build_id:
    raise AssertionError(
        f"build_id mismatch: expected {expected_build_id!r}, got {ver_data.get('build_id')!r}"
    )
if ver_data.get("migration_head") != expected_migration_head:
    raise AssertionError(
        f"version migration_head mismatch: expected {expected_migration_head!r}, got {ver_data.get('migration_head')!r}"
    )
if ver_data.get("build_aligned") is not True:
    raise AssertionError(
        f"frontend/backend build not aligned: {ver_data.get('alignment_status')} ({ver_data.get('alignment_reason')})"
    )
web_build = ver_data.get("web_build") or {}
bundle_hash = str(web_build.get("bundle_hash") or "").strip()
if not bundle_hash:
    raise AssertionError("/api/v1/system/version missing web_build.bundle_hash")

# 4. /build-meta.json
bm_status, bm = fetch_json("/build-meta.json")
if bm_status != 200:
    raise AssertionError(f"/build-meta.json failed with HTTP {bm_status}")
if bm.get("bundle_hash") != bundle_hash or bm.get("git_sha") != expected_git_sha:
    raise AssertionError(
        f"/build-meta.json mismatch (expected bundle_hash={bundle_hash!r}, git_sha={expected_git_sha!r}): {bm}"
    )

# Read the exact bytes served by this deployment, independently of declared hashes.
entries = bm.get("entry_files")
if (
    not isinstance(entries, list)
    or not entries
    or entries != web_build.get("entry_files")
    or not all(isinstance(name, str) and re.fullmatch(r"assets/[\w.-]+\.(js|css)", name) for name in entries)
    or entries != sorted(set(entries))
):
    raise AssertionError("invalid or inconsistent entry_files")
digest = hashlib.sha256()
for name in entries:
    digest.update(name.encode("utf-8"))
    url = f"{base_url}/{name}"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        if response.status != 200 or response.geturl() != url:
            raise AssertionError(f"asset unavailable: {name}")
        while chunk := response.read(65536):
            digest.update(chunk)
if digest.hexdigest()[:12] != bundle_hash:
    raise AssertionError("asset digest mismatch")

# 5. Root and deep-link HTML include matching semantica-bundle-hash meta tag
class PageBuild(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inline = []
        self.scripts = []
        self.styles = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script":
            self.in_script = "src" not in values
            if not self.in_script:
                self.scripts.append(values["src"])
        elif tag == "link" and values.get("rel") == "stylesheet":
            self.styles.append(values.get("href"))

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script and data.strip().startswith("window.__SEMANTICA_BUILD__"):
            self.inline.append(json.loads(data.partition("=")[2].strip().removesuffix(";")))


meta_pattern = re.compile(
    rf'<meta\s+name="semantica-bundle-hash"\s+content="{re.escape(bundle_hash)}"\s*/?>'
)
for spa_path in ("/", "/p/air-dw/knowledge/semantics"):
    html_status, html_headers, html_body = fetch(spa_path)
    content_type = html_headers.get("content-type", "")
    if html_status != 200 or "text/html" not in content_type:
        raise AssertionError(f"SPA route {spa_path} failed: HTTP {html_status}, content-type={content_type}")
    if not meta_pattern.search(html_body):
        raise AssertionError(f"SPA route {spa_path} missing meta semantica-bundle-hash={bundle_hash}")

    page = PageBuild()
    page.feed(html_body)
    page.close()
    js = {"/" + name for name in entries if name.endswith(".js")}
    css = {"/" + name for name in entries if name.endswith(".css")}
    if (
        page.inline != [bm]
        or not page.scripts
        or not set(page.scripts) <= js
        or not set(page.styles) <= css
        or (css and not page.styles)
    ):
        raise AssertionError(f"SPA build mismatch: {spa_path}")

summary = {
    "status": "passed",
    "base_url": base_url,
    "git_sha": ver_data["git_sha"],
    "app_version": ver_data["app_version"],
    "build_id": ver_data["build_id"],
    "migration_head": ver_data["migration_head"],
    "bundle_hash": bundle_hash,
    "build_aligned": True,
    "verified_assets": len(entries),
    "checked_routes": ["/healthz", "/readyz", "/api/v1/system/version", "/build-meta.json", "/", "/p/air-dw/knowledge/semantics"],
}
print(json.dumps(summary, indent=2))
PYEOF
)"

if [[ -n "${REPORT_FILE}" ]]; then
  mkdir -p "$(dirname "${REPORT_FILE}")"
  printf '%s\n' "${REPORT_JSON}" > "${REPORT_FILE}"
fi
printf '%s\n' "${REPORT_JSON}"
