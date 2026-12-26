#!/usr/bin/env bash
# End-to-end smoke check verifying /healthz, /readyz, /api/v1/system/version, /build-meta.json, and SPA HTML meta tags.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

require_env TEST_URL EXPECTED_GIT_SHA EXPECTED_MIGRATION_HEAD

REPORT_JSON="$(
  "${PYTHON_BIN}" - "${TEST_URL%/}" "${EXPECTED_GIT_SHA}" "${EXPECTED_MIGRATION_HEAD}" \
    "${EXPECTED_APP_VERSION:-}" "${EXPECTED_BUILD_ID:-}" "${SMOKE_TIMEOUT_SECONDS:-10}" <<'PYEOF'
import hashlib
from html.parser import HTMLParser
import json
import re
import sys
import urllib.error
import urllib.request

base_url, git_sha, migration_head, app_version, build_id, seconds = sys.argv[1:]
timeout = float(seconds)
checked_routes = []


def fetch(path):
    checked_routes.append(path)
    try:
        response = urllib.request.urlopen(base_url + path, timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        headers = {k.lower(): v for k, v in response.headers.items()}
        return response.status, headers, response.read().decode("utf-8", errors="replace")


def fetch_json(path, *, envelope=True):
    status, _, body = fetch(path)
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"{path} did not return valid JSON (HTTP {status}): {body[:200]}") from exc
    if not isinstance(parsed, dict):
        raise AssertionError(f"{path} returned non-object JSON (HTTP {status})")
    if status != 200 or (envelope and parsed.get("code") != "OK"):
        raise AssertionError(f"{path} check failed (HTTP {status}): {parsed}")
    return (parsed.get("data") or {}) if envelope else parsed


health = fetch_json("/healthz")
if health.get("status") != "alive":
    raise AssertionError(f"/healthz check failed: {health}")
ready = fetch_json("/readyz")
if ready.get("ready") is not True or ready.get("migration_head") != migration_head:
    raise AssertionError(f"/readyz check failed (expected head={migration_head}): {ready}")

ver_data = fetch_json("/api/v1/system/version")
for field, expected in (
    ("git_sha", git_sha),
    ("app_version", app_version),
    ("build_id", build_id),
    ("migration_head", migration_head),
):
    if expected and ver_data.get(field) != expected:
        raise AssertionError(f"{field} mismatch: expected {expected!r}, got {ver_data.get(field)!r}")
if ver_data.get("build_aligned") is not True:
    raise AssertionError(
        f"frontend/backend build not aligned: {ver_data.get('alignment_status')} ({ver_data.get('alignment_reason')})"
    )
web_build = ver_data.get("web_build") or {}
bundle_hash = str(web_build.get("bundle_hash") or "").strip()
if not bundle_hash:
    raise AssertionError("/api/v1/system/version missing web_build.bundle_hash")

bm = fetch_json("/build-meta.json", envelope=False)
# The two requests can hit different replicas during a rollout.
for field in ("git_sha", "app_version", "build_id", "bundle_hash"):
    expected = bundle_hash if field == "bundle_hash" else ver_data[field]
    if web_build.get(field) != expected or bm.get(field) != expected:
        raise AssertionError(f"/build-meta.json mismatch (expected {field}={expected!r}): {bm}")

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

# Root and deep-link HTML include matching semantica-bundle-hash meta tag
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
js = {"/" + name for name in entries if name.endswith(".js")}
css = {"/" + name for name in entries if name.endswith(".css")}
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
    "checked_routes": checked_routes,
}
print(json.dumps(summary, indent=2))
PYEOF
)"

if [[ -n "${REPORT_FILE:-}" ]]; then
  mkdir -p "$(dirname "${REPORT_FILE}")"
  printf '%s\n' "${REPORT_JSON}" > "${REPORT_FILE}"
fi
printf '%s\n' "${REPORT_JSON}"
