"""Exercise #101 with #100's disposable private PostgreSQL cluster and restricted logins."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import test_postgres_projects as sandbox
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_project_pg import BASE, PAYLOAD

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.pg_store import (
    _project,
    collect_release,
    verify_candidate,
    verify_release,
    write_candidate,
)
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job
from semantica_agent.modules.projects.pg_scope import authorize_scope, preflight, search_transaction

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
    from native_air import air_tree

    from semantica_agent.modules.semantics.mapping_types import build_assets

    pid, owner, reader, _ = stores
    ref = "concept:channel__android_native_client"
    concept = build_assets(air_tree())[ref].payload
    concept["ai_context"] = dict(synonyms=["安卓端", "安卓客户端"])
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


@contextmanager
def _release_session(engine, owner, pid, version, *, building):
    with Session(engine) as s, s.begin():
        authorize_scope(
            s,
            user_id=owner,
            project_id=pid,
            release_id=version,
            permission="builds:manage",
            building=building,
        )
        yield s


def _candidate(stores):
    data = _build(stores)
    write_candidate(stores[3], *data, lambda _: [[1, 0]])
    return data


def test_candidate_hidden_until_published_and_reusable_only_for_same_model(stores):
    pid, owner, reader, builder = stores
    job, version, inputs = _build(stores)

    def embed(texts):
        assert builder.pool.checkedout() == 0
        return [[0.3, -0.4] for _ in texts]

    assert write_candidate(builder, job, version, inputs, embed) == 0
    verify_candidate(builder, job, version, inputs)
    with _release_session(reader, owner, pid, version, building=False) as s:
        assert not s.scalar(text("SELECT count(*) FROM semantica_search.knowledge_release_items"))
        assert not s.scalar(text("SELECT count(*) FROM semantica_search.knowledge_embeddings"))
    _publish(stores, job, version, inputs)
    verify_release(reader, owner, pid, version, inputs)
    same = _build(stores, overlay={"b_version": "new-delivery"})
    card_writes = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "INSERT INTO semantica_search.knowledge_search_cards" in statement:
            card_writes.append(statement)

    event.listen(builder, "before_cursor_execute", record)
    try:
        assert write_candidate(builder, *same, lambda _: pytest.fail("unexpected inference")) == 1
    finally:
        event.remove(builder, "before_cursor_execute", record)
    assert not card_writes
    verify_candidate(builder, *same)
    newer = _build(stores, model="v2")
    assert write_candidate(builder, *newer, embed) == 0
    _publish(stores, *newer)
    verify_release(reader, owner, pid, version, inputs)
    with _release_session(reader, owner, pid, version, building=False) as s:
        assert s.scalars(
            text("SELECT model_version FROM semantica_search.knowledge_embeddings")
        ).all() == ["v1"]
        assert set(s.scalars(text("SELECT label FROM semantica_search.knowledge_dim_values"))) == {
            "安卓端",
            "安卓客户端",
        }


def test_empty_candidate_can_only_be_collected_after_failure_and_never_after_publish(stores):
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
    pid, owner, _, builder = stores
    data = _candidate(stores)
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


@pytest.mark.parametrize("form", ("newline", "space", "indent", "escape"))
def test_build_rechecks_exact_manifest_text_after_embedding(stores, form):
    _, _, reader, builder = stores
    job, version, inputs = _build(stores)

    def alter_manifest(_):
        with Session(reader) as db, db.begin():
            build = db.get(Build, job.job_id)
            raw = build.manifest
            build.manifest = {
                "newline": raw + "\n",
                "space": " " + raw,
                "indent": json.dumps(inputs, ensure_ascii=False, indent=2),
                "escape": json.dumps(inputs, sort_keys=True, separators=(",", ":")),
            }[form]
            assert raw != build.manifest and json.loads(build.manifest) == inputs
        return [[1, 0]]

    with pytest.raises(ValueError, match="Candidate not owned by this build"):
        write_candidate(builder, job, version, inputs, alter_manifest)


def test_recheck_detects_mutated_candidate_and_rolls_back_fence(stores):
    pid, _, reader, builder = stores
    job, version, inputs = _candidate(stores)
    with _release_session(builder, job.user_id, pid, version, building=True) as s:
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
    pid, owner, reader, _ = stores
    data = _candidate(stores)
    _publish(stores, *data)
    for permission in ("ask:chat", "knowledge:assets", "retrieval:debug"):
        verify_release(reader, owner, pid, data[1], data[2], permission=permission)
    with pytest.raises(AppError) as error:
        verify_release(reader, sandbox_pg[4], pid, data[1], data[2], permission="ask:chat")
    assert error.value.status_code == 403
    with pytest.raises(AppError):
        verify_release(reader, owner, pid, data[1], data[2], permission="unknown")


def test_only_reviewed_same_field_equalities_contribute_warehouse_values():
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
    pid, owner, reader, builder = stores
    data = _candidate(stores)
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
            with (
                pytest.raises(DBAPIError) as err,
                _release_session(other, owner, pid, data[1], building=True) as s,
            ):
                s.execute(text(statement), dict(pid=pid, rid=data[1]))
            assert err.value.orig.sqlstate == "42501"
        _publish(stores, *data)
    finally:
        other.dispose()


def test_join_proof_is_frozen_and_verified_in_the_same_rls_release(stores, sandbox_pg):
    from semantica_agent.modules.builds.pg_retention import pin_release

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
        assert client.put(
            DTB + "/config", json=dict(CONFIG, auto_deliver_and_publish=False)
        ).is_success
        yield client, gateway, factory, settings.resolved_zone_a_snapshot_root / "zone_b"


def test_pg_worker_publishes_structural_join_and_rechecks_release(pg_warehouse, monkeypatch):
    from test_build_incremental import submit
    from test_build_sources import prepare_warehouse
    from test_document_snapshots import configure_migration, publish_version
    from test_join_proofs import JOIN, METRIC, PID, approved, report
    from test_zone_a_policy import change

    from semantica_agent.modules.builds.views import read_release
    from semantica_agent.modules.jobs.usecases import run_claimed_job
    from semantica_agent.request_budget import ModelBudget

    client, _, factory, _ = pg_warehouse
    engine = client.app.state.engine
    settings = client.app.state.settings
    prepare_warehouse(pg_warehouse)
    approved(client)
    configure_migration(client)
    for model in ("qwen-plus", "qwen-max"):
        monkeypatch.setitem(
            settings.platform_model_budgets,
            model,
            ModelBudget(window=32000, output=4096, margin=1024),
        )
    publish_version(client, settings, project_id=PID)
    jobs = f"/api/v1/builds/{PID}/jobs"
    job = submit(client, "full", jobs)
    result = run_claimed_job(engine, job, settings=settings)
    with factory() as db:
        row = db.get(BackgroundJob, job)
        assert result == "succeeded", row.error_code
        uid = row.user_id
    view = read_release(engine, settings, PID, user_id=uid)
    assert view.storage_backend == "postgresql"
    assert JOIN in view.manifest["evidence"]
    assert view.manifest["evidence"][METRIC]["sql_eligible"]
    from test_mcp_metadata import URL, cli, search_warehouse
    from test_project_mcp import account, rpc
    from test_query_grain import SQL

    from semantica_agent.modules.builds import indexes

    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    headers = search_warehouse(
        client, account(client, project=PID)[0], "按安卓端统计 metric:air__ticket_count"
    )
    args = dict(sql=SQL + " AND d.os_platform_code = 'android'", dialect="Doris")

    def validate_original():
        return rpc(
            client, headers, "tools/call", dict(name="validate_sql", arguments=args), url=URL
        )

    check = validate_original().json()["result"]
    assert check["structuredContent"]["valid"], check
    # A policy release hides A in both views without losing an independently approved JOIN.
    assert any(c["zone"] == "A" for c in view.manifest["chunks"])
    policy = f"/api/v1/builds/{PID}/zone-a-policy"
    preview = client.get(policy).json()["data"]
    transition = client.post(policy, json=change(preview))
    assert transition.is_success, transition.text
    job = transition.json()["data"]["job_id"]
    assert run_claimed_job(engine, job, settings=settings) == "succeeded"
    frozen = read_release(engine, settings, PID, user_id=uid)
    assert frozen.release_id != view.release_id and frozen.manifest["documents"]
    assert all(c["zone"] != "A" for c in frozen.manifest["chunks"])
    for release in (view, frozen):
        query = dict(
            query="有效订单",
            release_id=release.release_id,
            zones=["A"],
            channels=["exact", "lexical", "vector"],
            rerank_enabled=False,
        )
        result = client.post(f"/api/v1/retrieval/{PID}/debug-search", json=query)
        assert result.is_success, result.text
        assert not result.json()["data"]["a_recall_enabled"]
        assert result.json()["data"]["hits"] == []
        assert release.manifest["evidence"][JOIN]["sql_eligible"]
        assert release.manifest["evidence"][METRIC]["sql_eligible"]
    fresh = cli(client, suffix="after", query="按安卓端统计 metric:air__ticket_count")
    # SQL confirmation may not cross a release even when its proof is still current.
    expired = validate_original()
    assert expired.status_code == 409 and expired.json()["error"]["message"] == "QUERY_PLAN_STALE"
    assert fresh("validate_sql", **args)["structuredContent"]["valid"]
    report(client, kind="sample")
    assert fresh("validate_sql", **args)["structuredContent"]["valid"]
    for version in (view.release_id, frozen.release_id):
        stale = read_release(engine, settings, PID, user_id=uid, release_id=version)
        assert stale.manifest["evidence"][METRIC]["sql_eligible"]


def test_initial_release_with_statistics_from_a_different_project(stores, sandbox_pg):
    client, admin, *_ = sandbox_pg
    pid, owner, reader, builder = stores
    other = "proj_" + uuid4().hex[:12]
    assert client.post(BASE, json={**PAYLOAD, "id": other}).is_success
    seed = (other, owner, reader, builder)
    prior = _candidate(seed)
    _publish(seed, *prior)
    with admin.begin() as db:
        db.exec_driver_sql("""
        ANALYZE semantica_search.knowledge_release_items(project_id,release_id),
                semantica_search.knowledge_search_cards(project_id,card_hash),
                semantica_search.knowledge_embeddings(project_id,embedding_hash,card_hash)
        """)

    ref = "concept:channel__android_native_client"
    chunks = [dict(id=f"{ref}:{i}", source=ref, zone="C", text=f"安卓端 {i}") for i in range(3000)]
    job, version, inputs = _build(stores, overlay=dict(chunks=chunks))
    assert write_candidate(builder, job, version, inputs, lambda rows: [[1, 0] for _ in rows]) == 0
    # Bound individual SQL statements only. The first release cannot wait for autoanalyze.
    for engine in (builder, reader):
        with engine.begin() as db:
            db.exec_driver_sql("SET statement_timeout = '3s'")
    _publish(stores, job, version, inputs)
    verify_release(reader, owner, pid, version, inputs)
    verify_release(reader, owner, other, *prior[1:])
