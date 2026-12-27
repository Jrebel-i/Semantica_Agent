"""Run the actual downloader with a temporary home and a loopback MCP workspace."""

import hashlib
import json
import secrets
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fetch_query_workspace.py"
EXECUTION = "ab" * 16
FILES = {"csv": b"id\n123\n" * 30000, "parquet": b"PAR1\x00\xffPAR1"}
MIMES = {"csv": "text/csv; charset=utf-8", "parquet": "application/vnd.apache.parquet"}


@pytest.fixture
def cli(tmp_path):
    token = secrets.token_urlsafe()
    session = secrets.token_urlsafe()
    result = {
        "query_exec_id": EXECUTION,
        "status": "succeeded",
        "workspace_result_csv": "../remote",
    }
    for fmt, body in FILES.items():
        result[f"{fmt}_sha256"] = hashlib.sha256(body).hexdigest()
    case = SimpleNamespace(
        error=False,
        fault="",
        result=result,
        files=FILES.copy(),
        requests=[],
        workspace=tmp_path / "private",
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            case.requests.append(
                (
                    self.path,
                    self.headers.get("Authorization") == "Bearer " + token,
                    self.headers.get("Mcp-Session-Id") == session,
                )
            )
            fmt = self.path.split("=")[-1]
            data = case.files[fmt]
            status = {"redirect": 307, "revoked": 403, "partial": 206}.get(case.fault, 200)
            self.send_response(status)
            if status == 307:
                self.send_header("Location", "/redirect?format=parquet")
            if case.fault == "duplicate":
                self.send_header("X-Query-Exec-Id", EXECUTION)
            if case.fault == "mime":
                fmt = "parquet"
            self.send_header("Content-Type", MIMES[fmt])
            self.send_header("Content-Disposition", 'attachment; filename="../../evil"')
            self.send_header("Content-Length", str(len(data) + (case.fault == "truncated")))
            self.send_header("X-Query-Exec-Id", "bad" if case.fault == "execution" else EXECUTION)
            if case.fault != "missing":
                digest = "0" * 64 if case.fault == "header" else hashlib.sha256(data).hexdigest()
                self.send_header("X-Content-SHA256", digest)
            self.end_headers()
            if case.fault == "concurrent":
                (case.workspace / f"{EXECUTION}.csv").write_bytes(b"other")
            try:
                self.wfile.write(data[::-1] if case.fault == "body" else data)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    case.origin = f"http://127.0.0.1:{server.server_port}"

    def run(fmt="csv", *, direct=False, env_override=None, stdin_text=None):
        env = {
            "HOME": str(tmp_path),
            "SEMANTICA_SA_TOKEN": token,
            "SEMANTICA_MCP_SESSION_ID": session,
        }
        if env_override is not None:
            for key, value in env_override.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        payload = (
            stdin_text
            if stdin_text is not None
            else json.dumps(
                result
                if direct
                else {"result": {"isError": case.error, "structuredContent": result}}
            )
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                str(SCRIPT),
                "--origin",
                case.origin,
                "--project-id",
                "project-1",
                "--format",
                fmt,
                "--workspace",
                str(case.workspace),
            ],
            env=env,
            input=payload,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
            cwd=tmp_path,
        )
        secrets_to_hide = {token, session, "Traceback"}
        if env_override:
            secrets_to_hide.update(v for v in env_override.values() if v and len(v) >= 4)
        assert all(s not in proc.stdout + proc.stderr for s in secrets_to_hide)
        return proc

    case.token = token
    case.run = run
    thread = threading.Thread(target=server.serve_forever, args=(0.02,))
    thread.start()
    try:
        yield case
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("fmt", FILES)
@pytest.mark.parametrize("size", [None, 65535, 65536, 65537])
def test_fetch_original_session_and_verified_local_bytes(cli, fmt, size):
    """#64. The file published to the caller must not depend on the transfer boundaries."""
    if size is not None:
        data = FILES[fmt]
        cli.files[fmt] = (data * (size // len(data) + 1))[:size]
        cli.result[f"{fmt}_sha256"] = hashlib.sha256(cli.files[fmt]).hexdigest()
    proc = cli.run(fmt)
    assert proc.returncode == 0, proc.stderr
    path = cli.workspace / f"{EXECUTION}.{fmt}"
    assert proc.stdout.strip() == str(path)
    assert path.read_bytes() == cli.files[fmt]
    assert path.stat().st_mode & 0o777 == 0o600
    assert cli.workspace.stat().st_mode & 0o777 == 0o700
    url = f"/api/v1/chat/queries/{EXECUTION}/workspace?project_id=project-1&format={fmt}"
    assert cli.requests == [(url, True, True)]


@pytest.mark.parametrize(
    "fault",
    [
        "revoked",
        "partial",
        "redirect",
        "execution",
        "missing",
        "duplicate",
        "mime",
        "header",
        "truncated",
        "body",
        "wrong_mcp_digest",
    ],
)
def test_no_public_or_partial_file_on_untrusted_response(cli, fault):
    cli.fault = fault
    if fault == "wrong_mcp_digest":
        cli.result["csv_sha256"] = "f" * 64
    proc = cli.run()
    assert proc.returncode != 0 and not proc.stdout
    assert len(cli.requests) == 1
    assert not list(cli.workspace.glob("*"))


@pytest.mark.parametrize(
    "fault",
    [
        "error",
        "failed",
        "unsafe_id",
        "missing_digest",
        "credentials",
        "unexpected_path",
    ],
)
def test_invalid_origin_or_mcp_input_does_not_send_credentials(cli, fault):
    if fault == "error":
        cli.error = True
    if fault == "failed":
        cli.result["status"] = "failed"
    if fault == "unsafe_id":
        cli.result["query_exec_id"] = "../escape"
    if fault == "missing_digest":
        del cli.result["csv_sha256"]
    if fault == "credentials":
        cli.origin = cli.origin.replace("://", "://user@")
    if fault == "unexpected_path":
        cli.origin += "/mcp/unrelated"
    proc = cli.run()
    assert not cli.requests and proc.returncode != 0 and not proc.stdout


@pytest.mark.parametrize("case", ["file", "symlink", "parent", "shared"])
def test_existing_targets_and_unsafe_directories_are_untouched(cli, case, tmp_path):
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    if case == "parent":
        cli.workspace.symlink_to(other, target_is_directory=True)
        cli.workspace = cli.workspace / "nested"
    else:
        cli.workspace.mkdir(mode=0o700)
        path = cli.workspace / f"{EXECUTION}.csv"
        if case == "file":
            path.write_bytes(b"original")
        if case == "symlink":
            path.symlink_to(other / "absent")
        if case == "shared":
            cli.workspace.chmod(0o755)
    proc = cli.run()
    assert proc.returncode != 0 and not proc.stdout
    assert not list(other.iterdir())
    if case == "file":
        assert path.read_bytes() == b"original"
    elif case == "symlink":
        assert path.is_symlink()
    else:
        assert not list(cli.workspace.glob("*"))


def test_atomic_publish_loses_to_concurrent_creator_without_overwrite(cli):
    cli.workspace.mkdir(mode=0o700)
    cli.fault = "concurrent"
    proc = cli.run()
    assert proc.returncode != 0 and not proc.stdout
    path = cli.workspace / f"{EXECUTION}.csv"
    assert list(cli.workspace.iterdir()) == [path]
    assert path.read_bytes() == b"other"


def test_direct_structured_content_requires_success(cli):
    cli.result["isError"] = True
    assert cli.run(direct=True).returncode != 0 and not cli.requests
    del cli.result["isError"]
    assert cli.run(direct=True).returncode == 0


@pytest.mark.parametrize(
    "mcp_kind,sa_kind",
    [
        ("none", "valid"),
        ("valid", "none"),
        ("empty", "valid"),
        ("valid", "empty"),
        ("valid", "valid"),
    ],
)
def test_token_env_compat_accepts_mcp_and_legacy_sa_token(cli, mcp_kind, sa_kind):
    mapping = {"none": None, "empty": "", "valid": cli.token}
    proc = cli.run(
        env_override={
            "SEMANTICA_MCP_TOKEN": mapping[mcp_kind],
            "SEMANTICA_SA_TOKEN": mapping[sa_kind],
        }
    )
    assert proc.returncode == 0, proc.stderr
    path = cli.workspace / f"{EXECUTION}.csv"
    assert proc.stdout.strip() == str(path)
    assert path.read_bytes() == cli.files["csv"]
    assert len(cli.requests) == 1 and cli.requests[0][1:] == (True, True)


@pytest.mark.parametrize("stdin_text", [None, "not-valid-json"])
def test_conflicting_tokens_fail_fast_before_stdin_and_network(cli, stdin_text):
    other = secrets.token_urlsafe()
    proc = cli.run(
        env_override={"SEMANTICA_MCP_TOKEN": other, "SEMANTICA_SA_TOKEN": cli.token},
        stdin_text=stdin_text,
    )
    assert proc.returncode == 1
    assert not proc.stdout
    assert not cli.requests
    assert not list(cli.workspace.glob("*"))
    assert "SEMANTICA_MCP_TOKEN" in proc.stderr and "SEMANTICA_SA_TOKEN" in proc.stderr
    assert "冲突" in proc.stderr
    assert other not in proc.stderr


@pytest.mark.parametrize("bad_token", ["", "bad token", "invalid\nheader"])
def test_missing_or_invalid_tokens_rejected_without_leak(cli, bad_token):
    proc = cli.run(
        env_override={"SEMANTICA_MCP_TOKEN": bad_token, "SEMANTICA_SA_TOKEN": ""},
    )
    assert proc.returncode == 1
    assert not proc.stdout
    assert not cli.requests
    if bad_token:
        assert bad_token not in proc.stderr
