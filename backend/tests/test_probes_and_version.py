"""Tests for liveness, readiness outage/recovery, build alignment, and error envelopes."""

import socket
from collections.abc import Callable
from pathlib import Path

from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings


def _unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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
