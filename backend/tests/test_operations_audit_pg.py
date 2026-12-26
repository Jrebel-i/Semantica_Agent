from concurrent.futures import ThreadPoolExecutor

import pytest
import test_pg_store as store
from test_chat_sessions import data
from test_operations_audit import API, MEMBERS

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
pg_warehouse = store.pg_warehouse
stores = store.stores


@pytest.mark.parametrize("state", ("platform", "services", "partial", "policy"))
def test_admin_configuration_and_binding_share_one_snapshot(sandbox_pg, state):
    from datetime import UTC, datetime

    from sqlalchemy import delete, event, select
    from sqlalchemy.orm import Session

    from semantica_agent.modules.credentials.models import Credential
    from semantica_agent.modules.operations.models import InfraService, PlatformModelConfig
    from semantica_agent.modules.operations.usecases import (
        PURPOSE_PLATFORM_INFRA_SECRET,
        PURPOSE_PLATFORM_LLM_SK,
    )

    client, owner, *_ = sandbox_pg
    engine = client.app.state.engine
    platform = state in ("platform", "policy")
    if platform:
        path = "platform-sk"
        model, key = PlatformModelConfig, "default"
        owner_id, purpose = "platform", PURPOSE_PLATFORM_LLM_SK
    else:
        path = "infra/services"
        model, key = InfraService, "rerank"
        owner_id, purpose = "infra:rerank", PURPOSE_PLATFORM_INFRA_SECRET
        with Session(owner) as db:
            seeded = {"embedding", "rerank", "langfuse"} - set(
                db.scalars(select(InfraService.service_id))
            )

    def read():
        result = data(client.get("/api/v1/admin/" + path))
        if not platform:
            result = next(r for r in result["items"] if r["service_id"] == key)
        return result["version"], result["bound" if platform else "secret_bound"]

    version, bound = read()
    assert not bound
    if state == "policy":
        from semantica_agent.modules.operations.model_policy import read_policy_snapshot

        settings = client.app.state.settings
        before = data(client.get("/api/v1/admin/platform-sk"))["verification_policy"]
    if state == "partial":
        # Recreating a missing service forces a second read of the registry.
        with Session(owner) as db, db.begin():
            db.delete(db.get(InfraService, "langfuse"))
    committed = False

    def bind(conn, cursor, statement, params, context, many):
        nonlocal committed
        if committed or f"FROM {model.__tablename__}" not in statement:
            return
        now = datetime.now(UTC)
        with Session(owner) as db, db.begin():
            db.get(model, key).version += 1
            # The status endpoint only consumes metadata. This fixture has no secret.
            db.add(
                Credential(
                    credential_id=owner_id,
                    owner_type="platform",
                    owner_id=owner_id,
                    purpose=purpose,
                    key_version="test",
                    masked_preview="fixture",
                    nonce_b64="",
                    ciphertext_b64="",
                    created_at=now,
                    updated_at=now,
                )
            )
        committed = True

    event.listen(engine, "after_cursor_execute", bind)
    try:
        if state == "policy":
            with Session(engine) as db:
                assert read_policy_snapshot(db, settings).model_dump() == before
                assert committed
                after = data(client.get("/api/v1/admin/platform-sk"))["verification_policy"]
                assert read_policy_snapshot(db, settings, lock_read=True).model_dump() == after
        else:
            assert read() == ((version + 1, True) if state == "partial" else (version, False))
        assert committed and read() == (version + 1, True)
    finally:
        event.remove(engine, "after_cursor_execute", bind)
        with Session(owner) as db, db.begin():
            if committed:
                db.get(model, key).version = version
                db.delete(db.get(Credential, owner_id))
            if not platform:
                # The warehouse tests supply their own embedding fixture.
                db.flush()
                db.execute(delete(InfraService).where(InfraService.service_id.in_(seeded)))


def test_policy_fingerprint_and_model_key_refer_to_the_same_binding_revision(sandbox_pg):
    from datetime import UTC, datetime
    from secrets import token_urlsafe

    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from semantica_agent.modules.credentials.usecases import (
        PURPOSE_PLATFORM_LLM_SK,
        _upsert_credential_row,
    )
    from semantica_agent.modules.operations.model_policy import resolve_model_policy
    from semantica_agent.request_budget import ModelBudget

    client, owner, *_ = sandbox_pg
    engine = client.app.state.engine
    budget = ModelBudget(window=30000, margin=500, output=12000)
    settings = client.app.state.settings.model_copy(
        update={"platform_model_budgets": {"p": budget}}
    )
    path = "/api/v1/admin/platform-sk"
    initial = data(client.get(path))
    assert not initial["bound"]
    data(client.put(path, json=dict(default_distill_model="p", api_key=token_urlsafe(24))))
    changed = False

    def rotate(conn, cursor, statement, params, context, many):
        nonlocal changed
        if changed or "FROM credentials" not in statement:
            return
        with Session(owner) as db, db.begin():
            _upsert_credential_row(
                db,
                settings=settings,
                owner_type="platform",
                owner_id="platform",
                purpose=PURPOSE_PLATFORM_LLM_SK,
                plaintext=token_urlsafe(24),
                metadata={"base_url": initial["base_url"]},
                ts=datetime.now(UTC),
            )
        changed = True

    try:
        before = resolve_model_policy(engine, settings)
        event.listen(engine, "after_cursor_execute", rotate)
        try:
            during = resolve_model_policy(engine, settings)
        finally:
            event.remove(engine, "after_cursor_execute", rotate)
        after = resolve_model_policy(engine, settings)
        same_key = before.key == during.key and before.key != after.key
        assert changed and same_key
        assert before.credential_fingerprint == during.credential_fingerprint
        assert before.credential_fingerprint != after.credential_fingerprint
    finally:
        restore = dict(
            default_distill_model=initial["default_distill_model"], secret_action="clear"
        )
        data(client.put(path, json=restore))


@pytest.mark.parametrize("change", ("remove", "replace"))
def test_eval_cannot_pin_an_old_catalog_to_a_changed_binding(
    sandbox_pg, stores, monkeypatch, change
):
    import json
    from secrets import token_urlsafe

    from sqlalchemy import event, select
    from sqlalchemy.orm import Session
    from test_agent_runners_and_probes import DIGEST_PI_V1, FakeRunnerVerifier, runner_catalog
    from test_personal_model_pool import GENERAL, KEY, SYNC, PersonalGateway, bind
    from test_pg_retrieval import _view

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds.models import CurrentRelease
    from semantica_agent.modules.chat.models import ChatConfiguration
    from semantica_agent.modules.credentials.models import Credential
    from semantica_agent.modules.credentials.usecases import PURPOSE_USER_LITELLM_SK
    from semantica_agent.modules.evaluation.run_router import snapshot
    from semantica_agent.modules.evaluation.tickets import authorize

    client, owner, *_ = sandbox_pg
    state = client.app.state
    monkeypatch.setattr(state.settings, "chat_sandbox", runner_catalog())
    monkeypatch.setattr(
        state.agent_runner_verifier, "verify_runner", FakeRunnerVerifier().verify_runner
    )
    monkeypatch.setattr(state.personal_model_gateway, "list_models", PersonalGateway().list_models)
    url = "/api/v1/admin/agent-runners/pi/verify"
    assert data(client.post(url, json=dict(candidate_image_digest=DIGEST_PI_V1)))["runner"][
        "selectable"
    ]
    pid, uid, *_ = stores
    view = _view(stores, "国内")
    config = ChatConfiguration(agent_runner="pi", model_id=GENERAL)
    with Session(owner) as session, session.begin():
        session.add(CurrentRelease(project_id=pid, release_id=view.release_id))
    bind(client, key=token_urlsafe(24))
    changed = False

    def before_read(conn, cursor, statement, params, context, many):
        nonlocal changed
        if changed or "FROM credentials" not in statement:
            return
        with Session(owner) as db, db.begin():
            row = db.scalars(
                select(Credential).filter_by(
                    owner_type="user", owner_id=uid, purpose=PURPOSE_USER_LITELLM_SK
                )
            ).one()
            if change == "remove":
                db.delete(row)
            else:
                row.metadata_json = json.dumps(
                    dict(json.loads(row.metadata_json), binding_ref="new")
                )
        changed = True

    try:
        data(client.post(SYNC))
        with Session(state.engine) as db:
            project, actor = authorize(db, uid, pid, "eval:manage")
            assert snapshot(state, db, actor, project, config, view)["model_id"] == GENERAL
        with Session(state.engine) as db:
            project, actor = authorize(db, uid, pid, "eval:manage")
            # Change the binding immediately before the batch transaction reads it.
            connection = db.connection()
            event.listen(connection, "before_cursor_execute", before_read)
            try:
                with pytest.raises(AppError) as error:
                    snapshot(state, db, actor, project, config, view)
            finally:
                event.remove(connection, "before_cursor_execute", before_read)
            assert changed and error.value.code == (
                "CREDENTIAL_MISSING_USER_LITELLM_SK"
                if change == "remove"
                else "MODEL_NOT_AVAILABLE"
            )
    finally:
        data(client.delete(KEY))


@pytest.mark.parametrize("kind", ("events", "cases", "tickets", "runs"))
def test_list_totals_and_rows_share_a_snapshot_during_a_concurrent_append(sandbox_pg, stores, kind):
    from datetime import UTC, datetime

    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from test_eval_cases import GOLD

    from semantica_agent.modules.evaluation.cases import CaseRevision
    from semantica_agent.modules.evaluation.models import Ticket
    from semantica_agent.modules.evaluation.runs import Batch
    from semantica_agent.modules.system.models import SystemEvent

    client, owner, *_ = sandbox_pg
    engine = client.app.state.engine
    pid, uid, *_ = stores
    values = dict(project_id=pid, created_at=datetime.now(UTC))
    path = f"/api/v1/eval/{pid}/{kind}"
    if kind == "events":
        path = f"/api/v1/system/events?project_id={pid}"
        model, key = SystemEvent, "id"
        values.update(
            category="note", severity="info", title="事件记录", detail="记录", request_id=pid
        )
    elif kind == "tickets":
        path = f"/api/v1/tickets/{pid}"
        model, key = Ticket, "ticket_id"
        values.update(
            release_id=pid,
            backend="postgresql",
            question="订单",
            clarification="",
            references=[],
            voter_id=uid,
            voter="user",
            tables=[],
            status="pending",
        )
    elif kind == "cases":
        model, key = CaseRevision, "case_id"
        values.update(
            actor_id=uid, revision=1, status="approved", gold=GOLD, updated_at=values["created_at"]
        )
    else:
        model, key = Batch, "run_id"
        values.update(
            user_id=uid,
            login_id=pid,
            fingerprint=pid,
            snapshot=dict(
                release_id=pid,
                backend="postgresql",
                data_version="v1",
                agent_runner="pi",
                model_id="test",
                k=8,
            ),
        )

    def append(suffix):
        fields = {key: pid + suffix}
        if model is Ticket:
            fields["message_id"] = pid + suffix
        with Session(owner) as db, db.begin():
            db.add(model(**values, **fields))

    append("a")
    committed = False

    def after_count(conn, cursor, statement, params, context, many):
        nonlocal committed
        if not committed and "count(" in statement and f"FROM {model.__tablename__}" in statement:
            append("b")
            committed = True

    event.listen(engine, "after_cursor_execute", after_count)
    try:
        page = data(client.get(path))
    finally:
        event.remove(engine, "after_cursor_execute", after_count)
    assert committed and page["total"] == 1 and [row[key] for row in page["items"]] == [pid + "a"]
    current = data(client.get(path))
    assert current["total"] == 2 and {row[key] for row in current["items"]} == {
        pid + "a",
        pid + "b",
    }


def test_membership_changes_serialize_before_snapshot(pg_warehouse):
    from threading import Barrier

    client = pg_warehouse[0]

    def race(n):
        version = data(client.get(MEMBERS))["members_version"]
        gate = Barrier(n, timeout=20)

        def save(_):
            gate.wait()
            return client.put(MEMBERS, json=dict(expected_version=version, members=[])).status_code

        with ThreadPoolExecutor(max_workers=n) as workers:
            assert sorted(workers.map(save, range(n))) == [200] + [409] * (n - 1)
        assert data(client.get(MEMBERS))["members_version"] == version + 1

    params = dict(project_id="proj_dw", action="project_members_updated")
    for count, writers in enumerate((2, 3), 1):
        race(writers)
        page = data(client.get(API, params=params))
        assert page["total"] == len(page["items"]) == count
        response = client.get(API + "/export", params=dict(params, cutoff=page["cutoff"]))
        assert response.status_code == 200
        assert all(row["audit_id"] in response.text for row in page["items"])


def test_legal_runner_names_and_versions_fit_durable_audit(sandbox_pg):
    """The 64-character runner fields are each legal independently and together."""
    from sqlalchemy import select

    from semantica_agent.modules.iam.models import AuthAuditLog

    client, admin, *_ = sandbox_pg
    url = "/api/v1/admin/agent-runners"
    for size in (1, 34, 35, 44, 45, 63, 64):
        name = "x" * size
        version = "1.0.0" if size < 63 else "1.0.0-" + "b" * 58
        payload = dict(
            agent_id=name,
            display_name=name,
            npm_package="test-runner",
            protocol_family="pi_rpc",
            pinned_version=version,
        )
        response = client.post(url, json=payload)
        created = data(response)
        assert created["agent_id"] == name and created["pinned_version"] == version
        result = client.patch(f"{url}/{name}", json=dict(expected_version=1, enabled=False))
        assert data(result)["enabled"] is False
        with admin.connect() as db:
            for reply, label in (
                (response, f"agent={name};version={version}"),
                (result, f"agent={name};version=2;enabled=False"),
            ):
                reason, target = db.execute(
                    select(AuthAuditLog.reason_code, AuthAuditLog.target_id).where(
                        AuthAuditLog.request_id == reply.headers["X-Request-Id"]
                    )
                ).one()
                assert reason and len(reason) == min(len(label), 64)
                if len(label) <= 64:
                    assert reason == label
                assert target == name


def test_published_profile_requires_exact_embedding_configuration(stores):
    """#103. Match the pinned manifest including preprocessing and credential version."""
    import json

    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from test_pg_admin import _publish

    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.policy import digest
    from semantica_agent.modules.operations.embedding import embedding_config
    from semantica_agent.modules.operations.models import InfraService
    from semantica_agent.modules.operations.search import search_backends

    pid, _, reader, _ = stores
    rid = _publish(stores, "v1")
    params = dict(model="sample", dim=2, model_version="v1", batch_size=2)
    service = InfraService(
        service_id="embedding",
        endpoint="https://tei.invalid",
        params_json=json.dumps(params),
        version=4,
    )
    pinned = embedding_config(params, {"embedding": 4})
    with Session(reader) as db:
        row = db.scalar(select(Build).filter_by(release_id=rid))
        original = json.loads(row.manifest)
        for changed in (
            {},
            {"dim": 3},
            {"model": "alternate"},
            {"model_version": "v2"},
            {"preprocessing_version": "v2"},
            {"dictionary_version": "v2"},
            {"services": {"embedding": 5}},
            {"batch_size": 1},
        ):
            row.manifest = json.dumps(dict(original, index_config=pinned | changed))
            row.published_digest = digest(row.manifest)
            db.flush()
            result = next(p for p in search_backends(db, [service]) if p.project_id == pid)
            assert result.release_id == rid and not result.error
            assert result.requires_rebuild is bool(changed), changed
            assert result.required_services == ["embedding", "postgresql"]
        for bad in (True, 0, 16001, 2.0):
            row.manifest = json.dumps(dict(original, index_config=dict(pinned, dim=bad)))
            row.published_digest = digest(row.manifest)
            db.flush()
            result = next(p for p in search_backends(db, [service]) if p.project_id == pid)
            assert result.error and result.backend == "unknown"
