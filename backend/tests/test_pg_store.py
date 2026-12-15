"""Exercise #101 with #100's disposable private PostgreSQL cluster and restricted logins."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import test_postgres_projects as sandbox
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from test_project_pg import BASE, PAYLOAD

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job
from semantica_agent.modules.projects.pg_scope import preflight

pytestmark = sandbox.pytestmark
sandbox_pg = sandbox.pg


def test_every_relation_requires_forced_rls_and_detects_policy_drift(sandbox_pg):
    _, admin, url, _, _ = sandbox_pg
    with admin.begin() as db:
        rows = db.execute(
            text("""
            SELECT relname,relrowsecurity AND relforcerowsecurity
              FROM pg_class WHERE relnamespace='semantica_search'::regnamespace
              AND relkind='r'
        """)
        ).all()
        assert (
            db.scalar(
                text("""
            SELECT storage_backend FROM public.knowledge_builds WHERE release_id='old_v1'
        """)
            )
            == "legacy"
        )
    assert {name for name, secure in rows if secure} >= {
        "knowledge_release_items",
        "knowledge_search_cards",
        "knowledge_embeddings",
        "knowledge_dim_values",
        "zone_c_approved_join_proofs",
        "knowledge_candidates",
    }
    reader = create_engine(url("semantica_runtime"))
    try:
        with admin.begin() as db:
            db.execute(
                text("CREATE POLICY rogue ON semantica_search.knowledge_embeddings USING (true)")
            )
        with Session(reader) as s, pytest.raises(AppError):
            preflight(s, "semantica_runtime")
    finally:
        with admin.begin() as db:
            db.execute(text("DROP POLICY rogue ON semantica_search.knowledge_embeddings"))
        reader.dispose()


@pytest.fixture
def stores(sandbox_pg):
    client, admin, url, _, _ = sandbox_pg
    pid = "proj_" + uuid4().hex[:12]
    assert client.post(BASE, json={**PAYLOAD, "id": pid}).is_success
    with admin.begin() as db:
        owner = db.scalar(
            text("SELECT created_by FROM projects WHERE project_id=:pid"), {"pid": pid}
        )
    reader = create_engine(url("semantica_runtime"), pool_size=1, max_overflow=0)
    builder = create_engine(url("semantica_builder"), pool_size=1, max_overflow=0)
    try:
        yield pid, owner, reader, builder
    finally:
        reader.dispose()
        builder.dispose()


def _build(stores, *, model="v1", empty=False, overlay=None):
    from pathlib import Path

    from semantica_agent.modules.semantics.validator import load_strict_yaml

    pid, owner, reader, _ = stores
    path = Path(__file__).parents[2] / "init/c_zone/ontology/air.yaml"
    concept = load_strict_yaml(path.read_text())["concepts"][-1]
    ref = concept["ref"]
    inputs = {
        "project_id": pid,
        "dictionary": ["安卓端"],
        "a_policy": {"mode": "bootstrap", "online_recall": True},
        "policy": {"project_type": "knowledge_only"},
        "quarantine": {},
        "evidence": {},
        "graph": []
        if empty
        else [
            dict(
                id=ref,
                zone="C",
                kind="concept",
                name=concept["display_name"],
                payload=concept,
                sources=[],
                reverse_refs=[],
                sql_eligible=False,
            )
        ],
        "chunks": []
        if empty
        else [
            dict(
                id=ref + ":0",
                zone="C",
                source=ref,
                text=json.dumps(concept, ensure_ascii=False, sort_keys=True),
            )
        ],
        "index_config": dict(
            backend="postgresql",
            model="sample",
            model_version=model,
            dim=2,
            preprocessing_version="v1",
            batch_size=2,
            services={},
            tokenizer_version="simple",
            card_version="v1",
        ),
    }
    if overlay:
        inputs.update(overlay)
    raw = json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    job_id = uuid4().hex
    now = datetime.now(UTC)
    with Session(reader) as s, s.begin():
        s.add(
            BackgroundJob(
                job_id=job_id,
                project_id=pid,
                kind="s07_build",
                dedupe_key=job_id,
                state="queued",
                user_id=owner,
                input_version=digest(raw),
                payload_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
        s.flush()
        s.add(
            Build(
                storage_backend="postgresql",
                job_id=job_id,
                project_id=pid,
                trigger_reason="test",
                c_commit="empty_tree",
                manifest=raw,
                stage="verify",
                graph_total=len(inputs["graph"]),
                graph_count=len(inputs["graph"]),
                chunk_total=len(inputs["chunks"]),
                chunk_count=len(inputs["chunks"]),
            )
        )
    return claim_job(reader, job_id), uuid4().hex, inputs


def _publish(stores, job, version, inputs):
    from semantica_agent.modules.builds.pg_store import publish, verify_candidate

    verify_candidate(stores[3], job, version, inputs)
    from semantica_agent.modules.builds.worker import _fence

    with Session(stores[3]) as s, s.begin():
        _fence(s, job, state="succeeded", lease_token=None, lease_until=None)
        build = s.get(Build, job.job_id)
        build.stage = "published"
        build.published_digest = job.input_version
        build.release_id = version
        s.flush()
        publish(s, job, version, inputs)


def test_candidate_hidden_until_published_and_reusable_only_for_same_model(stores):
    from semantica_agent.modules.builds.pg_store import (
        verify_candidate,
        verify_release,
        write_candidate,
    )
    from semantica_agent.modules.projects.pg_scope import authorize_scope

    pid, owner, reader, builder = stores
    job, version, inputs = _build(stores)

    def embed(texts):
        assert builder.pool.checkedout() == 0
        return [[0.3, -0.4] for _ in texts]

    assert write_candidate(builder, job, version, inputs, embed) == 0
    verify_candidate(builder, job, version, inputs)
    with Session(reader) as s, s.begin():
        authorize_scope(
            s,
            user_id=owner,
            project_id=pid,
            release_id=version,
            permission="builds:manage",
            building=False,
        )
        assert not s.scalar(text("SELECT count(*) FROM semantica_search.knowledge_release_items"))
        assert not s.scalar(text("SELECT count(*) FROM semantica_search.knowledge_embeddings"))
    _publish(stores, job, version, inputs)
    verify_release(reader, owner, pid, version, inputs)
    same = _build(stores)
    assert write_candidate(builder, *same, lambda _: pytest.fail("unexpected inference")) == 1
    newer = _build(stores, model="v2")
    assert write_candidate(builder, *newer, embed) == 0
    _publish(stores, *newer)
    verify_release(reader, owner, pid, version, inputs)
    with Session(reader) as s, s.begin():
        authorize_scope(
            s,
            user_id=owner,
            project_id=pid,
            release_id=version,
            permission="builds:manage",
            building=False,
        )
        assert s.scalars(
            text("SELECT model_version FROM semantica_search.knowledge_embeddings")
        ).all() == ["v1"]
        assert set(s.scalars(text("SELECT label FROM semantica_search.knowledge_dim_values"))) == {
            "安卓端",
            "安卓客户端",
        }


def test_empty_candidate_can_only_be_collected_after_failure_and_never_after_publish(stores):
    from semantica_agent.modules.builds.pg_store import (
        collect_release,
        verify_candidate,
        verify_release,
        write_candidate,
    )

    pid, owner, reader, builder = stores
    job, version, inputs = _build(stores, empty=True)
    assert write_candidate(builder, job, version, inputs, None) == 0
    verify_candidate(builder, job, version, inputs)
    assert not collect_release(builder, owner, pid, version)
    with Session(reader) as s, s.begin():
        s.get(BackgroundJob, job.job_id).state = "failed"
    assert collect_release(builder, owner, pid, version)
    assert not collect_release(builder, owner, pid, version)
    fresh = _build(stores, empty=True)
    write_candidate(builder, *fresh, None)
    _publish(stores, *fresh)
    assert not collect_release(builder, owner, pid, fresh[1])
    verify_release(reader, owner, pid, fresh[1], fresh[2])


def test_builder_cannot_append_to_published_or_different_project(stores):
    from sqlalchemy.exc import DBAPIError

    from semantica_agent.modules.builds.pg_store import write_candidate
    from semantica_agent.modules.projects.pg_scope import search_transaction

    pid, owner, _, builder = stores
    data = _build(stores)
    write_candidate(builder, *data, lambda _: [[1, 0]])
    _publish(stores, *data)
    for project in ("other", pid):
        with (
            pytest.raises(DBAPIError) as err,
            search_transaction(
                builder,
                user_id=owner,
                project_id=pid,
                release_id=data[1],
                permission="builds:manage",
            ) as s,
        ):
            s.execute(
                text("""
                INSERT INTO semantica_search.knowledge_release_items
                (project_id,release_id,partition,item_id,source)
                VALUES (:pid,:rid,'graph','extra','{}')
            """),
                dict(pid=project, rid=data[1]),
            )
        assert err.value.orig.sqlstate == "42501"


def test_lease_recheck_after_inference_and_invalid_vectors_leave_no_candidate(stores):
    from semantica_agent.modules.builds.pg_store import collect_release, write_candidate

    pid, owner, reader, builder = stores
    job, version, inputs = _build(stores)
    for vector in ([0, 0], [1, float("nan")], [1], [1e-80, 0]):
        with pytest.raises(ValueError):
            write_candidate(builder, job, version, inputs, lambda _, v=vector: [v])

    def lose_lease(_):
        with Session(reader) as s, s.begin():
            s.get(BackgroundJob, job.job_id).state = "failed"
        return [[1, 0]]

    with pytest.raises(AppError) as error:
        write_candidate(builder, job, version, inputs, lose_lease)
    assert error.value.code == "BUILD_LEASE_LOST"
    assert not collect_release(builder, owner, pid, version)


def test_recheck_detects_mutated_candidate_and_rolls_back_fence(stores):
    from semantica_agent.modules.builds.pg_store import write_candidate

    pid, _, reader, builder = stores
    job, version, inputs = _build(stores)
    write_candidate(builder, job, version, inputs, lambda _: [[1, 0]])
    from semantica_agent.modules.projects.pg_scope import authorize_scope

    with Session(builder) as s, s.begin():
        authorize_scope(
            s,
            user_id=job.user_id,
            project_id=pid,
            release_id=version,
            permission="builds:manage",
            building=True,
        )
        s.execute(
            text("""
            INSERT INTO semantica_search.knowledge_release_items
            (project_id,release_id,partition,item_id,source)
            VALUES (:pid,:rid,'graph','extra','{}')
        """),
            dict(pid=pid, rid=version),
        )
    with pytest.raises(ValueError, match="Unexpected release member"):
        _publish(stores, job, version, inputs)
    with Session(reader) as s:
        assert s.get(BackgroundJob, job.job_id).state == "running"
        assert s.get(Build, job.job_id).release_id is None


def test_read_permission_is_bound_to_the_current_user_and_project(sandbox_pg, stores):
    from semantica_agent.modules.builds.pg_store import verify_release, write_candidate

    pid, owner, reader, builder = stores
    data = _build(stores)
    write_candidate(builder, *data, lambda _: [[1, 0]])
    _publish(stores, *data)
    for permission in ("ask:chat", "knowledge:assets", "retrieval:debug"):
        verify_release(reader, owner, pid, data[1], data[2], permission=permission)
    with pytest.raises(AppError) as error:
        verify_release(reader, sandbox_pg[4], pid, data[1], data[2], permission="ask:chat")
    assert error.value.status_code == 403
    with pytest.raises(AppError):
        verify_release(reader, owner, pid, data[1], data[2], permission="unknown")


def test_only_reviewed_same_field_equalities_contribute_warehouse_values():
    from semantica_agent.modules.builds.pg_store import _project

    def binding(name, condition, eligible=True):
        return dict(
            id=name,
            kind="binding",
            zone="C",
            sql_eligible=eligible,
            payload=dict(field="device", filter_predicate=condition, role_alias="sales"),
        )

    source = dict(
        index_config=dict(
            backend="postgresql",
            model="test",
            model_version="1",
            dim=2,
            preprocessing_version="1",
            tokenizer_version="1",
            card_version="1",
        ),
        policy={"project_type": "warehouse"},
        chunks=[],
        graph=[
            binding("approved", "device = 'Android'"),
            binding("other", "wrong = 'iOS'"),
            binding("disabled", "device = 'disabled'", False),
            binding("compound", "device = 'iOS' OR other = 'X'"),
        ],
    )
    assert _project(source).dimensions == {("approved", "sales", "Android", "android")}
    source["policy"]["project_type"] = "knowledge_only"
    assert not _project(source).dimensions


def test_sealed_candidate_rejects_second_writer_before_pointer_switch(stores):
    from sqlalchemy.exc import DBAPIError

    from semantica_agent.modules.builds.pg_store import verify_candidate, write_candidate
    from semantica_agent.modules.projects.pg_scope import authorize_scope

    pid, owner, reader, builder = stores
    data = _build(stores)
    write_candidate(builder, *data, lambda _: [[1, 0]])
    verify_candidate(builder, *data)
    other = create_engine(builder.url)
    try:
        for statement in (
            """INSERT INTO semantica_search.knowledge_release_items
                (project_id,release_id,partition,item_id,source)
                VALUES (:pid,:rid,'graph','late','{}')""",
            """UPDATE semantica_search.knowledge_candidates SET sealed=false
                 WHERE project_id=:pid AND release_id=:rid""",
        ):
            with pytest.raises(DBAPIError) as err, Session(other) as s, s.begin():
                authorize_scope(
                    s,
                    user_id=owner,
                    project_id=pid,
                    release_id=data[1],
                    permission="builds:manage",
                    building=True,
                )
                s.execute(text(statement), dict(pid=pid, rid=data[1]))
            assert err.value.orig.sqlstate == "42501"
        _publish(stores, *data)
    finally:
        other.dispose()


def test_join_proof_is_frozen_and_verified_in_the_same_rls_release(stores, sandbox_pg):
    from semantica_agent.modules.builds.pg_retention import pin_release
    from semantica_agent.modules.builds.pg_store import verify_release, write_candidate

    pid, owner, reader, builder = stores
    _, admin, *_ = sandbox_pg
    ref = "join:air__ticket_terminal"
    proof = dict(
        scope=dict(project_id=pid, ref=ref),
        revision=3,
        proposal_id="prop_example",
        decision_id="ddec_example",
        report_sha256="1" * 64,
    )
    node = dict(
        id=ref,
        zone="C",
        kind="join",
        payload=dict(quality_report_sha256="1" * 64),
        sql_eligible=True,
    )
    data = _build(stores, overlay=dict(graph=[node], chunks=[], join_proofs={ref: proof}))
    write_candidate(builder, *data, lambda _: [])
    _publish(stores, *data)
    _, version, inputs = data
    verify_release(reader, owner, pid, version, inputs)
    with Session(reader) as s, s.begin():
        query = text("SELECT proof FROM semantica_search.zone_c_approved_join_proofs")
        assert not s.scalar(query)
        pin_release(s, owner, pid, version)
        assert s.scalar(query) == proof
    with admin.begin() as conn:
        # Simulate a lost proof in the disposable DB. Return ownership protections
        # in this transaction before the runtime reconnects.
        conn.execute(
            text(
                "ALTER TABLE semantica_search.zone_c_approved_join_proofs "
                "NO FORCE ROW LEVEL SECURITY"
            )
        )
        assert (
            conn.execute(
                text("""DELETE FROM semantica_search.zone_c_approved_join_proofs
          WHERE project_id=:pid AND release_id=:rid"""),
                dict(pid=pid, rid=version),
            ).rowcount
            == 1
        )
        conn.execute(
            text(
                "ALTER TABLE semantica_search.zone_c_approved_join_proofs FORCE ROW LEVEL SECURITY"
            )
        )
    with pytest.raises(ValueError, match="join proof"):
        verify_release(reader, owner, pid, version, inputs)


@pytest.fixture
def pg_warehouse(sandbox_pg, tmp_path, monkeypatch):
    import secrets

    from fastapi.testclient import TestClient
    from test_dtb_pull import TEST_KEK, FakeDtbGatewayClient
    from test_join_proofs import PID
    from test_zone_b_publication import BASE as DTB
    from test_zone_b_publication import CONFIG

    from semantica_agent.app import create_app
    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.builds import worker
    from semantica_agent.modules.operations.models import InfraService

    owner, admin, url, *_ = sandbox_pg
    settings = owner.app.state.settings.model_copy(
        update=dict(
            builder_database_url=url("semantica_builder"),
            zone_a_snapshot_root=tmp_path / "snapshots",
            zone_c_git_root=tmp_path / "git",
            credential_master_keys=TEST_KEK,
            dtb_pull_max_sync_polls=1,
            credential_active_key_version="v1",
        )
    )
    now = datetime.now(UTC)
    with Session(admin) as db, db.begin():
        db.add(
            InfraService(
                service_id="embedding",
                display_name="fixture",
                component="test",
                created_at=now,
                updated_at=now,
                version=1,
                endpoint="https://fixture.invalid",
                params_json=json.dumps(
                    dict(model="fixture", model_version="v1", dim=3, batch_size=2)
                ),
            )
        )
    monkeypatch.setattr(
        worker, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    with TestClient(create_app(settings), headers=owner.headers) as client:
        gateway = FakeDtbGatewayClient()
        client.app.state.dtb_gateway_client = gateway
        engine = client.app.state.engine
        factory = create_session_factory(engine)
        create = client.post(
            BASE, json=dict(PAYLOAD, id=PID, type="warehouse", default_dialect="Doris")
        )
        assert create.is_success, create.text
        assert client.put(
            f"{BASE}/{PID}/credentials/dtb-pull-key", json=dict(pull_key=secrets.token_urlsafe(30))
        ).is_success
        assert client.put(DTB + "/config", json=CONFIG).is_success
        yield client, gateway, factory, settings.resolved_zone_a_snapshot_root / "zone_b"


def test_pg_worker_publishes_authorized_join_and_rechecks_quality(pg_warehouse, monkeypatch):
    from test_build_incremental import submit
    from test_build_sources import prepare_warehouse
    from test_join_proofs import JOIN, METRIC, PID, approved, report

    from semantica_agent.modules.builds.views import read_release
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, _, factory, _ = pg_warehouse
    engine = client.app.state.engine
    settings = client.app.state.settings
    prepare_warehouse(pg_warehouse)
    digest, _ = approved(client)
    jobs = f"/api/v1/builds/{PID}/jobs"
    job = submit(client, "full", jobs)
    result = run_claimed_job(engine, job, settings=settings)
    with factory() as db:
        row = db.get(BackgroundJob, job)
        assert result == "succeeded", row.error_code
        uid = row.user_id
    view = read_release(engine, settings, PID, user_id=uid)
    assert view.storage_backend == "postgresql"
    assert view.manifest["join_proofs"][JOIN]["report_sha256"] == digest
    assert view.manifest["evidence"][METRIC]["sql_eligible"]
    from test_mcp_metadata import cli
    from test_query_grain import SQL

    from semantica_agent.modules.builds import indexes

    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    ask = cli(client, query="安卓端 os_platform_code")
    args = dict(sql=SQL + " AND d.os_platform_code = 'android'", dialect="Doris")
    assert ask("validate_sql", **args)["structuredContent"]["valid"]
    report(client, kind="sample")
    assert not ask("validate_sql", **args)["structuredContent"]["valid"]
    stale = read_release(engine, settings, PID, user_id=uid)
    assert not stale.manifest["evidence"][METRIC]["sql_eligible"]
