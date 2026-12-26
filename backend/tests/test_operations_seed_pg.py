"""Exercise simultaneous first reads against private PostgreSQL and SQLite databases."""

from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
import test_postgres_projects as sandbox
from fastapi.testclient import TestClient
from identity_helpers import seed_user_headers
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import FakeModelProber, runner_catalog

from semantica_agent.app import create_app
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.operations import runners
from semantica_agent.modules.system.models import SystemState
from semantica_agent.modules.system.usecases import ensure_bootstrap_state

sandbox_pg = sandbox.pg


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=sandbox.pytestmark)])
def registry_client(request, migrated_settings_factory):
    if request.param == "postgresql":
        yield request.getfixturevalue("sandbox_pg")[0]
    else:
        settings, _ = migrated_settings_factory()
        headers = seed_user_headers(settings, user_id="ops", username="ops", role_id="admin")
        with TestClient(create_app(settings), headers=headers) as client:
            yield client


def _race(engine, hook, statement_part, call):
    reached = Event()
    gate = Barrier(2, action=reached.set, timeout=20)

    def synchronize(conn, cursor, statement, parameters, context, executemany):
        if not reached.is_set() and statement_part in statement:
            gate.wait()

    event.listen(engine, hook, synchronize)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            replies = list(workers.map(call, range(2)))
    finally:
        event.remove(engine, hook, synchronize)
    assert reached.is_set()
    return replies


def test_bootstrap_never_combines_fields_from_two_different_builds(registry_client):
    state = registry_client.app.state
    engine, settings = state.engine, state.settings
    later = settings.model_copy(update={"git_sha": "second"})
    waiting = Event()

    def before_write(conn, cursor, statement, params, context, many):
        if "FOR UPDATE" in statement or statement.startswith(
            ("BEGIN IMMEDIATE", "UPDATE system_state", "INSERT INTO system_state")
        ):
            waiting.set()

    # A prior process changes only the version. The next build changes only the SHA
    # relative to the last committed row. Writing only dirty fields mixes both builds.
    with ThreadPoolExecutor(max_workers=1) as worker:
        event.listen(engine, "before_cursor_execute", before_write)
        try:
            with Session(engine) as db, db.begin():
                db.get(SystemState, "bootstrap").app_version = "first"
                db.flush()
                waiting.clear()
                pending = worker.submit(ensure_bootstrap_state, engine, later)
                assert waiting.wait(10)
            pending.result(timeout=10)
            with Session(engine) as db:
                row = db.get(SystemState, "bootstrap")
                assert (row.app_version, row.git_sha) == (later.app_version, later.git_sha)
        finally:
            event.remove(engine, "before_cursor_execute", before_write)
            ensure_bootstrap_state(engine, settings)


@pytest.mark.parametrize(
    ("path", "table", "key", "expected"),
    [
        ("platform-sk", "platform_model_configs", None, []),
        ("agent-runners", "agent_runners", "agent_id", ["pi", "claude", "codex"]),
        ("infra/services", "infra_services", "service_id", ["embedding", "rerank", "langfuse"]),
    ],
)
def test_concurrent_first_reads_observe_the_same_seeded_registry(
    registry_client, path, table, key, expected
):
    engine = registry_client.app.state.engine
    # Pause each request once after reading the empty table, before either INSERT.
    replies = _race(
        engine,
        "after_cursor_execute",
        f"FROM {table}",
        lambda _: registry_client.get("/api/v1/admin/" + path),
    )
    assert [reply.status_code for reply in replies] == [200, 200]
    left, right = (reply.json()["data"] for reply in replies)
    if key is None:
        assert left == right and left["version"] == 1
        return
    if key == "service_id" and engine.dialect.name == "postgresql":
        expected = [*expected, "postgresql"]
    for data in (left, right):
        assert [item[key] for item in data["items"]] == expected
    # The live PostgreSQL check has its own timestamp. All persistent rows must agree.
    assert left["items"][:3] == right["items"][:3]


def test_concurrent_runner_registration_has_one_winner(registry_client):
    client = registry_client
    url = "/api/v1/admin/agent-runners"
    assert client.get(url).status_code == 200

    def create(i):
        return client.post(
            url,
            json=dict(
                agent_id="concurrent",
                display_name=f"choice-{i}",
                npm_package="fixture",
                pinned_version="1.0.0",
                protocol_family="pi_rpc",
            ),
        )

    replies = _race(
        client.app.state.engine, "before_cursor_execute", "INSERT INTO agent_runners", create
    )
    winner, duplicate = sorted(replies, key=lambda r: r.status_code)
    assert (winner.status_code, duplicate.status_code) == (201, 409)
    assert duplicate.json()["code"] == "AGENT_RUNNER_ALREADY_EXISTS"
    assert create(2).status_code == 409
    items = client.get(url).json()["data"]["items"]
    assert [r for r in items if r["agent_id"] == "concurrent"] == [winner.json()["data"]]
    with client.app.state.engine.connect() as conn:
        records = select(AuthAuditLog.request_id).where(
            AuthAuditLog.action == "agent_runner_registered", AuthAuditLog.target_id == "concurrent"
        )
        assert conn.scalars(records).all() == [winner.headers["X-Request-Id"]]


def test_parallel_admin_changes_can_consume_one_previous_value_only_once(registry_client):
    client = registry_client
    settings, engine = client.app.state.settings, client.app.state.engine
    uid, previous = "ops_parallel", token_urlsafe(24)
    headers = seed_user_headers(
        settings, user_id=uid, username=uid, role_id="admin", password=previous
    )

    def change(_):
        return client.put(
            "/api/v1/admin/password",
            headers=headers,
            json=dict(old_password=previous, new_password=token_urlsafe(24)),
        )

    # Both requests have observed the same live session before either can commit.
    replies = _race(engine, "after_cursor_execute", "auth_sessions.session_id", change)
    winner, denied = sorted(replies, key=lambda r: r.status_code)
    assert (winner.status_code, denied.status_code) == (200, 401)
    assert winner.json()["data"]["revoked_sessions_count"] == 1
    assert denied.json()["code"] == "AUTH_INVALID_CREDENTIALS"
    with engine.connect() as conn:
        outcomes = select(AuthAuditLog.outcome).filter_by(actor_user_id=uid)
        assert sorted(conn.scalars(outcomes)) == ["denied", "success"]


def test_overlapping_probes_cannot_replace_a_newer_snapshot(registry_client, monkeypatch):
    client = registry_client
    gate = Barrier(2, timeout=20)

    class PairedProbe(FakeModelProber):
        def probe_model(self, **kwargs):
            result = super().probe_model(**kwargs)
            gate.wait()
            return result

    monkeypatch.setattr(
        client.app.state.model_capability_prober, "probe_model", PairedProbe().probe_model
    )
    monkeypatch.setattr(
        runners, "resolve_credential_secret", lambda *a, **k: SimpleNamespace(secret="fixture")
    )
    url = "/api/v1/admin/litellm/models"

    for name in ("concurrent", "same-clock"):
        if name == "same-clock":
            fixed = runners._utc_now()
            monkeypatch.setattr(runners, "_utc_now", lambda now=None, fixed=fixed: fixed)
        # Run first without a snapshot, and again against an existing one.
        for _ in range(2):
            with ThreadPoolExecutor(max_workers=2) as workers:
                probes = [
                    workers.submit(client.post, f"{url}/{name}/probe", json={}) for _ in range(2)
                ]
                replies = [future.result() for future in probes]
            assert [reply.status_code for reply in replies] == [200, 200]
            results = [reply.json()["data"] for reply in replies]
            assert sorted((r["persisted"], r["stale_ignored"]) for r in results) == [
                (False, True),
                (True, False),
            ], name
            saved = client.get(url + "/capabilities").json()["data"]["items"]
            same_model = [r for r in saved if r["model_id"] == name]
            assert all([r["snapshot"]] == same_model for r in results)

    # Deployment IDs can be malformed even though custom registrations validate IDs.
    # PostgreSQL cannot bind NUL-containing text, including in an IN clause.
    catalog = runner_catalog()
    bad = catalog.runner_images[-1].model_copy(update={"agent_id": "unknown\x00"})
    catalog.runner_images = (bad,)
    engine = client.app.state.engine
    config = client.app.state.settings.model_copy(update={"chat_sandbox": catalog})
    _, full = runners.list_ready_runners_and_capabilities(engine, config)
    for target in ("concurrent", "same-clock", "absent", "invalid\x00"):
        selection = SimpleNamespace(agent_runner="unknown\x00", model_id=target)
        expected = full if "\x00" in target else [r for r in full if r.model_id == target]
        assert runners.list_ready_runners_and_capabilities(engine, config, selection=selection) == (
            [],
            expected,
        )


def test_delayed_infra_probe_cannot_roll_back_the_latest_service_health(
    registry_client, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from semantica_agent.modules.operations import usecases
    from semantica_agent.modules.operations.healthcheck import InfraProbeResult
    from semantica_agent.modules.operations.models import InfraService

    client, url = registry_client, "/api/v1/admin/infra/services"
    assert client.get(url).status_code == 200
    with Session(client.app.state.engine) as db, db.begin():
        db.get(InfraService, "rerank").endpoint = "https://rerank.invalid"

    def check():
        result = client.post(url + "/rerank/healthcheck")
        assert result.status_code == 200
        return result.json()["data"]

    now = datetime.now(UTC)
    monkeypatch.setattr(usecases, "_utc_now", lambda now_arg=None: now)
    started, resume = Event(), Event()

    def probe(**kwargs):
        if started.is_set():
            return InfraProbeResult(True, "healthy", test_resource_id="newer")
        started.set()
        assert resume.wait(10)
        return InfraProbeResult(False, "unhealthy", test_resource_id="older")

    monkeypatch.setattr(client.app.state.infra_health_checker, "probe_service", probe)
    for delay in (1, 0):
        started.clear()
        resume.clear()
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(check)
            try:
                assert started.wait(10)
                now += timedelta(seconds=delay)
                latest = check()
            finally:
                resume.set()
            assert pending.result(timeout=10) == latest
        saved = client.get(url).json()["data"]["items"]
        assert [item for item in saved if item["service_id"] == "rerank"] == [latest]
        assert latest["health_status"] == "healthy" and latest["last_probe_resource"] == "newer"
        now += timedelta(seconds=2)


def test_registry_initialization_does_not_commit_the_callers_transaction(registry_client):
    from sqlalchemy import delete
    from test_chat_sessions import data
    from test_personal_model_pool import POOL, RUNNERS

    from semantica_agent.modules.operations.models import AgentRunner, PlatformModelConfig

    client = registry_client
    state = client.app.state
    expected = data(client.get(RUNNERS))
    pool = data(client.get(POOL))
    with Session(state.engine) as db:
        db.get(PlatformModelConfig, "default").version += 1
        db.execute(delete(AgentRunner).where(AgentRunner.agent_id == "codex"))
        db.flush()
        assert not db.get(AgentRunner, "codex")
        runners.list_ready_runners_and_capabilities(
            state.engine, state.settings, registry_session=db
        )
        assert db.in_transaction()
        assert db.get(AgentRunner, "codex")
        db.rollback()
    assert data(client.get(RUNNERS)) == expected
    assert data(client.get(POOL)) == pool
