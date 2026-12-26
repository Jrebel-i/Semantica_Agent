"""Tests for liveness, readiness outage/recovery, build alignment, and error envelopes."""

import json
import socket
import sys
from collections.abc import Callable
from io import StringIO
from itertools import product
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from semantica_agent import cli
from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.version import resolve_build_identity


def _unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_init_admin_exits_before_loading_settings_for_help_or_missing_input(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_settings", lambda: pytest.fail("Unexpected configuration read"))
    monkeypatch.delenv("SEMANTICA_BOOTSTRAP_ADMIN_PASSWORD", raising=False)
    user = ["--username", "cli"]
    flag = "--password-stdin"
    cases = (
        (["--help"], "", 0, "--reset-password"),
        ([], "", 2, "--username"),
        (user, "", 2, flag),
        *(([*user, flag], line, 2, flag) for line in ("", "\n", "\r\n")),
    )
    for flags, (args, stdin, code, marker) in product(([], ["--reset-password"]), cases):
        monkeypatch.setattr(sys, "argv", ["semantica-init-admin", *flags, *args])
        monkeypatch.setattr(sys, "stdin", StringIO(stdin))
        with pytest.raises(SystemExit) as exc:
            cli.init_admin_main()
        out, err = capsys.readouterr()
        assert exc.value.code == code and marker in (err if code else out)
        assert not (out if code else err)


def test_readyz_fails_when_db_disrupted_and_recovers(
    tmp_path: Path,
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    static_dist_factory: Callable[..., Path],
) -> None:
    dist_dir = static_dist_factory()
    settings, db_path = migrated_settings_factory(static_dir=dist_dir)
    displaced_path = tmp_path / "displaced.sqlite3"

    with TestClient(create_app(settings)) as client:
        ok_resp = client.get("/readyz")
        assert ok_resp.status_code == 200
        ok_body = ok_resp.json()
        assert ok_body["code"] == "OK"
        assert ok_body["data"]["ready"] is True
        assert ok_body["data"]["checks"] == {"database": "ok", "migrations": "ok"}

        # Simulate database storage interruption while process remains alive.
        db_path.rename(displaced_path)
        assert not db_path.exists()

        live_resp = client.get("/healthz")
        assert live_resp.status_code == 200
        assert live_resp.json()["data"]["status"] == "alive"

        degraded_resp = client.get("/readyz")
        assert degraded_resp.status_code == 503
        degraded_body = degraded_resp.json()
        assert degraded_body["code"] == "SERVICE_NOT_READY"
        assert degraded_body["data"]["ready"] is False
        assert degraded_body["request_id"].startswith("req_")
        assert not db_path.exists()

        # Restore database file; the same app instance must recover without restart.
        displaced_path.rename(db_path)
        recovered_resp = client.get("/readyz")
        assert recovered_resp.status_code == 200
        assert recovered_resp.json()["data"]["ready"] is True


def test_readyz_fails_on_unmigrated_database(tmp_path: Path) -> None:
    empty_db = tmp_path / "unmigrated.sqlite3"
    empty_db.touch()
    settings = Settings(app_env="test", database_url=f"sqlite:///{empty_db}")

    with TestClient(create_app(settings)) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json()["code"] == "SERVICE_NOT_READY"
        assert resp.json()["data"]["ready"] is False


def test_unreachable_postgres_keeps_healthz_alive_and_hides_credentials() -> None:
    port = _unused_tcp_port()
    secret_token = "super_secret_pg_pass_123"
    dsn = f"postgresql+psycopg://postgres:{secret_token}@127.0.0.1:{port}/semantica_test"
    settings = Settings(app_env="test", database_url=dsn)

    with TestClient(create_app(settings)) as client:
        health_resp = client.get("/healthz")
        assert health_resp.status_code == 200
        assert health_resp.json()["data"]["status"] == "alive"

        ready_resp = client.get("/readyz")
        assert ready_resp.status_code == 503
        raw_text = ready_resp.text
        assert secret_token not in raw_text
        assert "postgresql" not in raw_text
        assert ready_resp.json()["code"] == "SERVICE_NOT_READY"


def test_version_detects_frontend_backend_alignment_and_mismatch(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
    static_dist_factory: Callable[..., Path],
) -> None:
    aligned_dir = static_dist_factory(subdir="aligned", app_version="0.1.0", git_sha="abc1234")
    aligned_settings, _ = migrated_settings_factory(
        subdir="db1",
        static_dir=aligned_dir,
        app_version="0.1.0",
        git_sha="abc1234",
    )
    with TestClient(create_app(aligned_settings)) as client:
        resp = client.get("/api/v1/system/version")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["build_aligned"] is True
        assert data["alignment_status"] == "aligned"
        assert data["build_id"] == "0.1.0+abc1234"
        assert data["web_build"]["bundle_hash"] == "deadbeef1234"

    # Mismatched git_sha between backend and static manifest must report mismatch.
    mismatch_dir = static_dist_factory(subdir="mismatch", app_version="0.1.0", git_sha="oldsha")
    mismatch_settings, _ = migrated_settings_factory(
        subdir="db2",
        static_dir=mismatch_dir,
        app_version="0.1.0",
        git_sha="newsha",
    )
    with TestClient(create_app(mismatch_settings)) as client:
        resp = client.get("/api/v1/system/version")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["build_aligned"] is False
        assert data["alignment_status"] == "mismatch"

    # Corrupt build-meta.json must not be treated as aligned or empty valid data.
    corrupt_dir = static_dist_factory(subdir="corrupt", corrupt_manifest=True)
    corrupt_settings, _ = migrated_settings_factory(subdir="db3", static_dir=corrupt_dir)
    with TestClient(create_app(corrupt_settings)) as client:
        resp = client.get("/api/v1/system/version")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["build_aligned"] is False
        assert data["alignment_status"] == "web_manifest_missing"
        assert data["web_build"] is None


def test_build_identity_requires_each_field_even_when_build_id_is_reused(static_dist_factory):
    """A custom release label must not conceal a stale frontend commit."""
    for git_sha, label in (("dev", None), ("abc1234", None), ("abc1234", "canary")):
        dist = static_dist_factory(git_sha=git_sha)
        settings = Settings(app_env="test", static_dir=dist, git_sha=git_sha, build_id=label)
        path = dist / "build-meta.json"
        manifest = json.loads(path.read_text()) | {"build_id": settings.resolved_build_id}
        wrong = {"app_version": "9.9.9", "git_sha": "old", "build_id": "other", "bundle_hash": " "}
        for flags in product((False, True), repeat=len(wrong)):
            changed = {k: wrong[k] for k, flag in zip(wrong, flags, strict=True) if flag}
            path.write_text(json.dumps(manifest | changed))
            version = resolve_build_identity(settings, "tip")
            assert version.build_aligned == (not changed), changed
            assert version.alignment_status == ("mismatch" if changed else "aligned")
            assert all(field in version.alignment_reason for field in changed)


def test_unknown_api_route_returns_consistent_error_envelope_and_request_id(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    settings, _ = migrated_settings_factory()
    with TestClient(create_app(settings)) as client:
        first = client.get("/api/v1/nonexistent", headers={"X-Request-Id": "req_trace_abc_1"})
        second = client.get("/api/v1/nonexistent", headers={"X-Request-Id": "req_trace_abc_2"})
        third = client.get("/api/v1/nonexistent")

    assert first.status_code == 404
    assert second.status_code == 404
    assert first.json()["code"] == second.json()["code"] == "NOT_FOUND"
    assert first.json()["request_id"] == "req_trace_abc_1"
    assert first.headers["X-Request-Id"] == "req_trace_abc_1"
    assert third.json()["request_id"].startswith("req_")


def test_application_error_families_preserve_domain_fields_and_correlation():
    from fastapi import FastAPI

    from semantica_agent.core.errors import AppError, register_exception_handlers

    app = FastAPI()
    register_exception_handlers(app)
    families = {
        401: AppError.unauthorized,
        403: AppError.forbidden,
        404: AppError.not_found,
        409: AppError.conflict,
        412: AppError.precondition_failed,
        422: AppError.invalid,
        503: AppError.unavailable,
    }

    @app.get("/{status}")
    def fail(status: int, message: str):
        if status in (409, 422) and message:
            raise families[status](f"DOMAIN_{status}", message, data={"detail": [message, None]})
        raise families[status](f"DOMAIN_{status}", message)

    with TestClient(app) as client:
        for status, message in product(families, ("", "无法执行\n再试", "{}", "a/b?c")):
            rid = f"req_error_{status}"
            response = client.get(
                f"/{status}", params={"message": message}, headers={"X-Request-Id": rid}
            )
            assert response.status_code == status and response.headers["X-Request-Id"] == rid
            assert response.json() == dict(
                request_id=rid,
                trace_id=None,
                code=f"DOMAIN_{status}",
                message=message,
                data={"detail": [message, None]} if status in (409, 422) and message else None,
            )
