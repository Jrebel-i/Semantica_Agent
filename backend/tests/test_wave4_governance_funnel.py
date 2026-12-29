"""Wave 4 governance through HTTP, restricted PG logins and leased jobs."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import native_governance_helpers as native
import pytest
import test_postgres_projects as sandbox
from alembic import command
from fastapi.testclient import TestClient
from native_adp_helpers import build_release
from native_governance_helpers import prepare_warehouse
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from test_commit_group_s07_v2 import batch, decision, draft
from test_document_snapshots import TEST_KEK, configure_migration
from test_evidence_only_release import approve
from test_evolution_foundation import _revision
from test_investigation import worker as worker
from test_native_knowledge_topics import bind, commit, propose, topic
from test_native_knowledge_topics import sources as sources
from test_pg_store import pg_warehouse as pg_warehouse
from test_project_pg import BASE, PAYLOAD
from warehouse_build_helpers import _next

from semantica_agent.app import create_app
from semantica_agent.config import ModelBudget
from semantica_agent.core.errors import AppError
from semantica_agent.db.migrate import build_alembic_config
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.chat.models import ChatEvent, ChatRun, ChatSession
from semantica_agent.modules.distillation import alignment
from semantica_agent.modules.distillation.evolution_models import (
    EvolutionCase,
    EvolutionGovernanceAudit,
    EvolutionVerificationRun,
    ProjectDailyBudget,
    ProjectEvolutionPolicy,
)
from semantica_agent.modules.distillation.evolution_policy import resolve_effective_approval_mode
from semantica_agent.modules.distillation.feedback import Feedback, Mention
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.jobs.business import ready
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import dispatch_pending_job, run_claimed_job
from semantica_agent.modules.projects.models import Project, ProjectMember
from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope
from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.query.plans import QueryPlan

pytestmark = sandbox.pytestmark
pg = sandbox.pg
evolution_pg = sandbox.evolution_pg


@pytest.fixture
def sandbox_pg(tmp_path_factory):
    yield from sandbox._sandbox(tmp_path_factory)


def data(response):
    assert response.is_success, response.text
    return response.json()["data"]


@pytest.fixture
def project(evolution_pg):
    client, _, runtime, _ = evolution_pg
    pid = "gov_" + uuid4().hex[:10]
    data(client.post(BASE, json=dict(PAYLOAD, id=pid)))
    with runtime.connect() as db:
        owner = db.scalar(text("SELECT created_by FROM projects WHERE project_id=:p"), dict(p=pid))
    return client, pid, owner, f"/api/v1/distillation/{pid}"


def test_governance_rls(evolution_pg, project, pg):
    client, admin, runtime, builder = evolution_pg
    _, pid, owner, root = project
    other = pid + "_other"
    data(client.post(BASE, json=dict(PAYLOAD, id=other)))
    with admin.connect() as db:
        head = db.scalar(text("SELECT version_num FROM alembic_version"))
        assert head == "0071_zone_bc_reconcile_schema"
    policy = root + "/governance/policy"
    data(client.put(policy, json={"daily_llm_call_budget": 12}))
    now = datetime.now(UTC)
    with Session(runtime) as db, db.begin():
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="write")
        sandbox._release(db, pid, "rls_release", owner)
        db.add(
            EvolutionCase(
                case_id="rls_case",
                project_id=pid,
                subject_key="rls",
                state="PUBLISHED_UNVERIFIED",
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        db.add(
            EvolutionVerificationRun(
                verification_id="rls",
                case_id="rls_case",
                project_id=pid,
                release_id="rls_release",
                status="VERIFIED_RESOLVED",
            )
        )
    data(client.put(policy, json={"daily_llm_call_budget": 12}))
    assert (
        client.get(f"/api/v1/distillation/{other}/cases/rls_case/verifications").status_code == 404
    )
    with pytest.raises(RuntimeError, match="contains governance data"):
        command.downgrade(
            build_alembic_config(pg[2]("migration")), "0068_commit_groups_and_coldstart"
        )
    for name in ("evolution_governance_audits", "evolution_verification_runs"):
        with Session(builder) as db, pytest.raises(DBAPIError):
            db.execute(text(f"SELECT project_id FROM semantica_evolution.{name}"))
        with Session(runtime) as db:
            assert not db.scalar(text(f"SELECT count(*) FROM semantica_evolution.{name}"))
            authorize_evolution_scope(db, project_id=other, actor_user_id=owner)
            assert not db.scalar(
                text(f"SELECT count(*) FROM semantica_evolution.{name} WHERE project_id=:p"),
                dict(p=pid),
            )
            db.rollback()
            authorize_evolution_scope(db, project_id=pid, actor_user_id=owner)
            expected = 2 if name.endswith("audits") else 1
            assert db.scalar(text(f"SELECT count(*) FROM semantica_evolution.{name}")) == expected
            with pytest.raises(DBAPIError):
                db.execute(
                    text(f"UPDATE semantica_evolution.{name} SET project_id=:other"),
                    dict(other=other),
                )
        with admin.begin() as conn:
            conn.exec_driver_sql(
                f"GRANT SELECT(project_id) ON semantica_evolution.{name} TO semantica_builder"
            )
        try:
            assert client.get(policy).json()["code"] == "PROJECT_PG_CHECK_FAILED"
        finally:
            with admin.begin() as conn:
                conn.exec_driver_sql(
                    f"REVOKE SELECT(project_id) ON semantica_evolution.{name} "
                    "FROM semantica_builder"
                )
        assert data(client.get(policy))["daily_llm_call_budget"] == 12


def test_grants_replay_and_constraints(project, evolution_pg):
    client, pid, owner, root = project
    _, admin, runtime, _ = evolution_pg
    policy = root + "/governance/policy"
    tables = (
        "semantica_evolution.evolution_verification_runs, "
        "semantica_evolution.evolution_governance_audits"
    )
    with admin.begin() as db:
        db.exec_driver_sql(f"REVOKE ALL ON {tables} FROM semantica_runtime")
        db.exec_driver_sql(f"GRANT SELECT ON {tables} TO semantica_builder")
    try:
        assert client.get(policy).json()["code"] == "PROJECT_PG_CHECK_FAILED"
    finally:
        with admin.begin() as db:
            db.exec_driver_sql(
                Path(__file__).parents[2].joinpath("deploy/postgres/search-grants.sql").read_text()
            )
    data(client.put(policy, json={"auto_alignment_daily_cap": 2}))
    other = pid + "_fk"
    data(client.post(BASE, json=dict(PAYLOAD, id=other)))
    now = datetime.now(UTC)
    with Session(runtime) as db, db.begin():
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="write")
        sandbox._release(db, other, "foreign_release", owner)
        sandbox._release(db, pid, "local_release", owner)
        db.add(
            EvolutionCase(
                case_id="fk_case",
                project_id=pid,
                subject_key="fk",
                state="OPEN",
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        for key, value in [("auto_alignment_daily_cap", -1), ("auto_alignment_enabled", True)]:
            with pytest.raises(IntegrityError) as failure, db.begin_nested():
                setattr(db.get(ProjectEvolutionPolicy, pid), key, value)
                db.flush()
            assert failure.value.orig.sqlstate == "23514"
        for release, count, code in [
            ("foreign_release", 0, "23503"),
            ("local_release", -1, "23514"),
        ]:
            with pytest.raises(IntegrityError) as failure, db.begin_nested():
                db.add(
                    EvolutionVerificationRun(
                        verification_id="invalid",
                        project_id=pid,
                        case_id="fk_case",
                        release_id=release,
                        recurrence_count=count,
                        status="REGRESSED",
                    )
                )
                db.flush()
            assert failure.value.orig.sqlstate == code


@pytest.mark.parametrize(
    "table",
    ["project_evolution_policies", "evolution_governance_audits", "evolution_verification_runs"],
)
def test_each_governance_change_blocks_downgrade(sandbox_pg, table):
    client, _, url, *_ = sandbox_pg
    pid = "isolated"
    data(client.post(BASE, json=dict(PAYLOAD, id=pid)))
    with Session(client.app.state.engine) as db, db.begin():
        owner = db.get(Project, pid).created_by
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="write")
        if table == "project_evolution_policies":
            db.add(ProjectEvolutionPolicy(project_id=pid, tier0_auto_enabled=True))
        elif table == "evolution_governance_audits":
            db.add(
                EvolutionGovernanceAudit(
                    project_id=pid,
                    audit_id="only",
                    actor_user_id=owner,
                    action="domain.assign",
                    target_key="air",
                )
            )
        else:
            now = datetime.now(UTC)
            sandbox._release(db, pid, "isolated_release", owner)
            db.add(
                EvolutionCase(
                    case_id="only",
                    project_id=pid,
                    subject_key="only",
                    state="OPEN",
                    created_at=now,
                    updated_at=now,
                )
            )
            db.flush()
            db.add(
                EvolutionVerificationRun(
                    verification_id="only",
                    project_id=pid,
                    case_id="only",
                    release_id="isolated_release",
                    status="REGRESSED",
                )
            )
    with pytest.raises(RuntimeError, match=table + " contains governance data"):
        command.downgrade(
            build_alembic_config(url("migration")), "0068_commit_groups_and_coldstart"
        )


def maintainer(db, pid):
    uid = "member_" + uuid4().hex[:12]
    now = datetime.now(UTC)
    db.add(
        IamUser(
            user_id=uid,
            username=uid,
            display_name=uid,
            auth_method="dingtalk",
            status="active",
            role_id="maintainer",
            created_at=now,
            updated_at=now,
        )
    )
    db.flush()
    db.add(
        ProjectMember(
            project_id=pid, user_id=uid, role_id="maintainer", created_at=now, updated_at=now
        )
    )
    return uid


def test_policy_domains_and_permissions(project, pg):
    client, pid, owner, root = project
    policy = root + "/governance/policy"
    domains = root + "/governance/domains"
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        uid = maintainer(db, pid)
    assert data(client.get(policy))["approval_mode"] == "manual_all"
    assert client.get(policy, headers=pg[3]).status_code == 403
    for bad in (
        {"daily_llm_call_budget": -1},
        {"auto_alignment_enabled": True},
        {"daily_llm_call_budget": True},
    ):
        assert client.put(policy, json=bad).status_code == 422
    for invalid in ("unknown", pg[4]):
        assert (
            client.put(
                policy, json=dict(auto_alignment_enabled=True, auto_alignment_actor_user_id=invalid)
            ).status_code
            == 403
        )
        assert client.put(domains + "/air", json=dict(owner_user_id=invalid)).status_code == 403
    body = dict(
        approval_mode="tiered_auto",
        tier0_auto_enabled=True,
        daily_llm_call_budget=10,
        auto_alignment_enabled=True,
        auto_alignment_actor_user_id=uid,
        auto_alignment_daily_cap=3,
    )
    stored = data(client.put(policy, json=body))
    assert stored.items() >= body.items() and stored["updated_by_user_id"] == owner
    assert data(client.get(policy)) == stored
    domain = data(
        client.put(
            domains + "/air",
            json=dict(owner_user_id=uid, ontology_file_path="ontology/air.ontology.yaml"),
        )
    )
    assert data(client.get(domains))["items"] == [domain]
    with Session(engine) as db, db.begin():
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner)
        assert sorted(db.scalars(select(EvolutionGovernanceAudit.action))) == [
            "domain.assign",
            "policy.update",
        ]
        settings = client.app.state.settings.model_copy(
            update=dict(distillation_require_manual_approval=False)
        )
        opts = dict(
            proposal_source="gaps",
            has_topic_disclosure=False,
            is_user_correction_claim=False,
            is_evidence_only=False,
            risk_level="L0",
            revision_id="untrusted",
            actor_user_id=uid,
        )
        for change in (
            {},
            {"is_user_correction_claim": True},
            {"has_topic_disclosure": True},
            {"risk_level": "L1"},
            {"proposal_source": "b_zone_alignment"},
            {"is_evidence_only": True},
        ):
            assert resolve_effective_approval_mode(db, settings, pid, **(opts | change)) == (
                False,
                "manual_all",
            )
        db.get(ProjectMember, (pid, uid)).role_id = "user"
    assert client.put(policy, json=body).status_code == 403
    assert client.put(domains + "/air", json=dict(owner_user_id=uid)).status_code == 403
    assert (
        data(client.put(domains + "/air", json=dict(owner_user_id=None)))["owner_user_id"] is None
    )
    assert data(client.get(domains))["items"][0]["owner_user_id"] is None
    with Session(engine) as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner)
        assert db.scalar(
            select(EvolutionGovernanceAudit).filter_by(action="domain.unassign", target_key="air")
        )
    disabled = data(client.put(policy, json=dict(auto_alignment_enabled=False)))
    assert not disabled["auto_alignment_enabled"] and disabled["daily_llm_call_budget"] == 10


@pytest.fixture
def kb(evolution_pg):
    # The investigation fixture must resolve the same frozen C tree as the PG reviewer.
    owner = evolution_pg[0]
    settings = owner.app.state.settings.model_copy(
        update=dict(
            credential_master_keys=TEST_KEK,
            credential_active_key_version="v1",
            platform_model_budgets={
                name: ModelBudget(window=32000, output=4096, margin=1024)
                for name in ("qwen-plus", "qwen-max")
            },
        )
    )
    with TestClient(create_app(settings), headers=owner.headers) as client:
        configure_migration(client)
        yield client, settings


def test_tier_zero_requires_both_switches_and_frozen_evidence(evolution_pg, worker):
    client, _, runtime, _ = evolution_pg
    pid = "proj_kb"
    data(client.post(BASE, json=dict(PAYLOAD, id=pid)))
    policy = f"/api/v1/distillation/{pid}/governance/policy"
    settings = client.app.state.settings.model_copy(
        update=dict(distillation_require_manual_approval=False)
    )
    # The sample concept has no scope. A scope change must not qualify as a spacing edit.
    load = worker.load

    def unscoped_source(*args, **kwargs):
        batch = load(*args, **kwargs)
        for item in batch["items"]:
            for mention in item.get("mentions", []):
                mention.pop("applicable_scope", None)
        return batch

    worker.load = unscoped_source
    with Session(runtime) as db:
        uid = db.get(Project, pid).created_by
        sandbox._release(db, pid, "tier0_release", uid)
        rev, _, _, _ = _revision(db, uid, worker, "tier0_release")
        revision_id = rev.revision_id
        db.commit()

    def resolve(**overrides):
        opts = dict(
            proposal_source="gaps",
            has_topic_disclosure=False,
            is_user_correction_claim=False,
            is_evidence_only=False,
            risk_level="L0",
            revision_id=revision_id,
            actor_user_id=uid,
        )
        with Session(runtime) as db:
            return resolve_effective_approval_mode(db, settings, pid, **(opts | overrides))

    data(client.put(policy, json=dict(approval_mode="tiered_auto")))
    assert resolve() == (False, "manual_all")
    data(client.put(policy, json=dict(tier0_auto_enabled=True)))
    assert resolve() == (True, "tiered_auto")
    assert resolve(is_user_correction_claim=True) == (False, "manual_all")
    assert resolve(has_topic_disclosure=True) == (False, "manual_all")
    assert resolve(is_evidence_only=True) == (False, "manual_all")
    data(client.put(policy, json=dict(approval_mode="manual_all")))
    assert resolve() == (False, "manual_all")


def seed_turns(db, pid, uid, rid, ts):
    sid = uuid4().hex
    db.add(
        ChatSession(
            session_id=sid,
            project_id=pid,
            owner_user_id=uid,
            title="验证",
            agent_runner="test",
            model_id="test",
            lifecycle="active",
            updated_at=ts,
        )
    )
    db.flush()
    for i in range(5):
        key = uuid4().hex
        db.add(
            ChatRun(
                run_id=key,
                session_id=sid,
                login_session_id=key,
                message_id=key,
                client_request_id=key,
                fingerprint=key,
                content="销售额",
                user_id=uid,
                project_id=pid,
                release_id=rid,
                backend="test",
                agent_runner="test",
                model_id="test",
                mcp_hash=key,
                model_hash=key,
                status="failed" if i == 3 else "completed",
                is_evaluation=i == 2,
                created_at=ts - timedelta(days=3 if i == 4 else 0),
                expires_at=ts,
            )
        )
        db.flush()
        if i == 1:
            db.add(ChatEvent(run_id=key, seq=1, event="tool.result", payload={"citations": []}))
            continue
        for seq, kind in enumerate(
            ["tool.result", "tool.result", "hitl.clarification", "sql.validated"], 1
        ):
            db.add(
                ChatEvent(
                    run_id=key,
                    seq=seq,
                    event=kind,
                    payload=dict(citations=[dict(id="cite-1")]) if kind == "tool.result" else {},
                )
            )
        db.add(
            QueryPlan(
                slot=key,
                project_id=pid,
                user_id=uid,
                release_id=rid,
                chat_session=sid,
                message_id=key,
                selected_refs=[],
                validation={},
            )
        )
        db.flush()
        for _ in range(2):
            exec_id = uuid4().hex
            db.add(
                Execution(
                    query_exec_id=exec_id,
                    slot=key,
                    version=exec_id,
                    user_id=uid,
                    project_id=pid,
                    job_id=exec_id,
                    credential_digest=key,
                    validation={},
                    status="completed",
                    created_at=ts,
                    updated_at=ts,
                )
            )
    db.add(
        Feedback(
            item_id=rid,
            project_id=pid,
            channel="correction",
            scope_key=rid,
            release_id=rid,
            job_id=db.scalar(select(Build.job_id).filter_by(project_id=pid, release_id=rid)),
            status="RESOLVED",
            trigger_count=2,
            details={},
            created_at=ts,
        )
    )
    db.flush()
    for _ in range(2):
        db.add(
            Mention(
                fingerprint=uuid4().hex,
                item_id=rid,
                user_id=uid,
                source_ref=rid,
                fields={},
                created_at=ts,
            )
        )


@pytest.fixture
def warehouse(pg_warehouse, monkeypatch):
    from native_adp_helpers import prepare

    prepare(pg_warehouse)
    for model in ("qwen-plus", "qwen-max"):
        monkeypatch.setitem(
            pg_warehouse[0].app.state.settings.platform_model_budgets,
            model,
            ModelBudget(window=32000, output=4096, margin=1024),
        )
    return pg_warehouse


def test_single_and_evidence_only_require_exact_release(warehouse, sources):
    client, _, factory, _ = warehouse
    pid = "proj_dw"
    root = f"/api/v1/distillation/{pid}"
    first, second = sources("初版"), sources("修订")
    original = propose(client, [topic()], bind([first]))
    commit(client, original)
    r1 = build_release(client)
    evidence = propose(client, [topic(operation="update")], bind([second]))
    approve(client, evidence)
    now = datetime.now(UTC)
    with factory.begin() as db:
        owner = db.get(Project, pid).created_by
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="write")
        for name, item, state in [
            ("single", original, "COMMITTED"),
            ("evidence", evidence, "APPROVED"),
        ]:
            db.add(
                EvolutionCase(
                    case_id=name,
                    project_id=pid,
                    subject_key=name,
                    active_proposal_id=item["proposal_id"],
                    state=state,
                    created_at=now,
                    updated_at=now,
                )
            )
    payload = dict(outcome="VERIFIED_RESOLVED", release_id=r1, basis="核实段落依据")
    url = root + "/cases/evidence/verify"
    assert client.post(url, json=payload).status_code == 409
    r2 = build_release(client)
    with factory.begin() as db:
        builds = list(db.scalars(select(Build).where(Build.release_id.in_([r1, r2]))))
        first_job = next(b.job_id for b in builds if b.release_id == r1)
        db.get(BackgroundJob, first_job).updated_at = now - timedelta(days=3)
        assert len(builds) == 2 and builds[0].c_commit == builds[1].c_commit
        assert db.get(DistillationProposal, evidence["proposal_id"]).build_job_id != next(
            b.job_id for b in builds if b.release_id == r2
        )
    assert client.post(url, json=payload).status_code == 409
    stats = data(client.get(root + "/governance/funnel?days=1"))
    assert (stats["proposals_published"], stats["published_unverified_count"]) == (1, 1)
    assert (
        data(client.post(root + "/cases/single/verify", json=payload))["proposal_id"]
        == original["proposal_id"]
    )
    assert data(client.get(root + "/cases/evidence"))["status"] == "PUBLISHED_UNVERIFIED"
    assert (
        data(client.post(url, json=dict(payload, release_id=r2)))["proposal_id"]
        == evidence["proposal_id"]
    )


@pytest.fixture
def published_cases(pg_warehouse, sandbox_pg):
    client, _, factory, _ = pg_warehouse
    headers, uid = sandbox_pg[3:]
    pid = "proj_dw"
    root = f"/api/v1/distillation/{pid}"
    prepare_warehouse(pg_warehouse)
    item = draft(client, pid, 18)
    group = batch(client, pid, [decision(item)])
    assert (
        run_claimed_job(
            client.app.state.engine, group["commit_job_id"], settings=client.app.state.settings
        )
        == "succeeded"
    )
    rid = build_release(client)
    now = datetime.now(UTC)
    with factory.begin() as db:
        owner = db.get(Project, pid).created_by
        db.add(
            ProjectMember(
                project_id=pid, user_id=uid, role_id="user", created_at=now, updated_at=now
            )
        )
        db.add(
            ChatSession(
                session_id="s1",
                owner_user_id=uid,
                project_id=pid,
                title="测试",
                agent_runner="pi",
                model_id="model",
                updated_at=now,
                lifecycle="active",
            )
        )
        db.flush()
        db.add(
            ChatRun(
                session_id="s1",
                run_id="r1",
                project_id=pid,
                user_id=uid,
                login_session_id="login",
                message_id="m1",
                client_request_id="first",
                fingerprint="abc",
                content="有效订单",
                release_id=rid,
                backend="postgresql",
                agent_runner="pi",
                model_id="model",
                mcp_hash="abc",
                model_hash="abc",
                status="completed",
                created_at=now,
                expires_at=now,
            )
        )

    def correct(definition):
        return data(
            client.post(
                "/api/v1/chat/sessions/s1/corrections",
                headers=headers,
                json=dict(message_id="m1", reason="纠错", expected_definition=definition),
            )
        )

    correct("排除退票")
    (key,) = [
        row["case_id"] for row in data(client.get(root + "/inbox"))["items"] if row["case_id"]
    ]
    with factory.begin() as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="write")
        case = db.get(EvolutionCase, key)
        case.state = "PUBLISHED_UNVERIFIED"
        case.active_proposal_id = item["proposal_id"]
        db.add(
            EvolutionCase(
                case_id="sibling",
                project_id=pid,
                subject_key="sibling",
                state="COMMITTED",
                active_proposal_id=item["proposal_id"],
                created_at=now,
                updated_at=now,
            )
        )
    payload = dict(outcome="VERIFIED_RESOLVED", release_id=rid, basis="同题复验")
    return client, root, key, payload, correct, item["proposal_id"]


def test_verify_syncs_pending_user_conflict(published_cases):
    client, root, key, payload, correct, _ = published_cases
    correct("包含退票")
    url = f"{root}/cases/{key}"
    response = client.post(url + "/verify", json=payload)
    assert response.status_code == 409 and response.json()["code"] == "CASE_NOT_PUBLISHED"
    assert data(client.get(url + "/verifications"))["items"] == []
    assert data(client.get(url))["status"] == "CONFLICTED"


def test_shared_published_proposal_projection(published_cases):
    client, root, key, payload, _, proposal = published_cases
    before = [r for r in data(client.get(root + "/inbox"))["items"] if r["proposal_id"] == proposal]
    assert {r["case_id"]: r["status"] for r in before} == {
        key: "PUBLISHED_UNVERIFIED",
        "sibling": "PUBLISHED_UNVERIFIED",
    }
    assert data(client.get(root + "/governance/funnel?days=1"))["published_unverified_count"] == 2
    data(client.post(f"{root}/cases/{key}/verify", json=payload))
    rows = [r for r in data(client.get(root + "/inbox"))["items"] if r["proposal_id"] == proposal]
    expected = {key: "VERIFIED_RESOLVED", "sibling": "PUBLISHED_UNVERIFIED"}
    assert {r["case_id"]: r["status"] for r in rows} == expected
    for case_id, status in expected.items():
        detail = data(client.get(f"{root}/cases/{case_id}"))
        assert (detail["status"], detail["proposal_id"]) == (status, proposal)
    assert data(client.get(root + "/governance/funnel?days=1"))["published_unverified_count"] == 1


def test_verification_reopen_and_funnel(pg_warehouse):
    client, gateway, factory, _ = pg_warehouse
    pid = "proj_dw"
    root = f"/api/v1/distillation/{pid}"
    prepare_warehouse(pg_warehouse)
    old = build_release(client)
    item = draft(client, pid, 17)
    proposal_id = item["proposal_id"]
    group = batch(client, pid, [decision(item)])
    engine = client.app.state.engine
    assert (
        run_claimed_job(engine, group["commit_job_id"], settings=client.app.state.settings)
        == "succeeded"
    )
    with factory() as db:
        uid = db.get(Project, pid).created_by
    ts = datetime.now(UTC)
    url = root + "/cases/one/verify"
    funnel = root + "/governance/funnel?days=1"
    assert data(client.get(funnel))["recurrence_rate"] == 0.0
    with Session(engine) as db, db.begin():
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action="write")
        assert db.get(DistillationProposal, proposal_id).commit_status == "committed"
        db.add(
            EvolutionCase(
                case_id="one",
                project_id=pid,
                subject_key=proposal_id,
                state="COMMITTED",
                active_proposal_id=proposal_id,
                created_at=ts,
                updated_at=ts,
            )
        )
        db.add(
            EvolutionCase(
                case_id="open",
                project_id=pid,
                subject_key="open",
                state="OPEN",
                created_at=ts,
                updated_at=ts,
            )
        )
        seed_turns(db, pid, uid, old, ts)
        db.add(
            ProjectDailyBudget(
                project_id=pid,
                budget_date=(ts + timedelta(hours=8)).date().isoformat(),
                settled_calls=3,
                reserved_calls=2,
                unknown_calls=1,
            )
        )
    payload = dict(outcome="VERIFIED_RESOLVED", release_id=old, basis="同题复验")
    assert client.post(url, json=payload).status_code == 409
    rid = build_release(client)
    assert rid != old and client.post(url, json=payload).status_code == 409
    payload["release_id"] = rid
    with factory.begin() as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action="write")
        db.get(EvolutionCase, "one").state = "NEEDS_REVIEW"
    assert client.post(url, json=payload).status_code == 409
    with factory.begin() as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action="write")
        db.get(EvolutionCase, "one").state = "COMMITTED"

    def projected(status):
        assert data(client.get(root + "/cases/one"))["status"] == status
        assert (
            next(r for r in data(client.get(root + "/inbox"))["items"] if r["case_id"] == "one")[
                "status"
            ]
            == status
        )

    projected("PUBLISHED_UNVERIFIED")
    outstanding = data(client.get(root + "/inbox"))["outstanding_total"]
    assert client.post(url, json=payload | dict(release_id="missing")).status_code == 422
    assert client.post(root + "/cases/open/verify", json=payload).status_code == 409
    assert data(client.get(funnel))["published_unverified_count"] == 1
    assert data(client.post(url, json=payload))["status"] == "VERIFIED_RESOLVED"
    projected("VERIFIED_RESOLVED")
    inbox = data(client.get(root + "/inbox?view=waiting_system"))
    assert not any(i["case_id"] == "one" for i in inbox["items"])
    assert inbox["outstanding_total"] == outstanding - 1
    assert data(client.get(funnel))["published_unverified_count"] == 0
    failed = data(client.post(url, json=payload | dict(outcome="REGRESSED")))
    assert failed["recurrence_count"] == 1
    with factory() as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid)
        case = db.get(EvolutionCase, "one")
        assert case.active_proposal_id is None
        assert (case.state, case.priority, case.generation) == ("NEEDS_REVIEW", "P1", 3)
    assert client.post(url, json=payload).status_code == 409
    items = data(client.get(url.removesuffix("verify") + "verifications"))["items"]
    assert len(items) == 2 and items[0] == failed
    levels = []

    def observe(conn, cursor, statement, *args):
        if "FROM chat_runs" in statement:
            levels.append(conn.get_isolation_level())

    event.listen(engine, "before_cursor_execute", observe)
    try:
        stats = data(client.get(funnel))
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert levels == ["REPEATABLE READ"]
    assert stats == dict(
        days=1,
        total_turns=2,
        retrieval_hit=1,
        clarification_triggered=1,
        sql_validated=1,
        sql_executed=1,
        corrections_submitted=2,
        cases_clustered=3,
        proposals_drafted=2,
        proposals_published=2,
        verified_resolved=1,
        published_unverified_count=0,
        regressed_count=1,
        recurrence_rate=0.5,
        daily_budget=dict(limit=200, used=3, inflight=3, remaining=194),
    )
    with factory.begin() as db:
        for build in db.scalars(select(Build).filter_by(project_id=pid, stage="published")):
            db.get(BackgroundJob, build.job_id).updated_at = ts - timedelta(days=3)
    gateway.tables_rows[0]["column_comment"] = "更新字段说明"
    _next(pg_warehouse)
    assert build_release(client) != rid
    assert data(client.get(funnel))["proposals_published"] == 0


def drift_job(warehouse, cap=3):
    client, gateway, factory, _ = warehouse
    root = "/api/v1/distillation/proj_dw/governance"
    with factory.begin() as db:
        owner = db.get(Project, "proj_dw").created_by
        uid = maintainer(db, "proj_dw")
    data(
        client.put(
            root + "/policy",
            json=dict(
                auto_alignment_enabled=True,
                auto_alignment_actor_user_id=uid,
                auto_alignment_daily_cap=cap,
            ),
        )
    )
    column = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    column["column_name"] = "refunded_ticket_cnt"
    _next(warehouse)
    return owner, uid, data(client.get(root + "/auto-alignment"))


LATEST = "/api/v1/distillation/proj_dw/governance/auto-alignment"


def run_alignment(client, job):
    assert (
        run_claimed_job(client.app.state.engine, job["job_id"], settings=client.app.state.settings)
        == "succeeded"
    ), data(client.get(LATEST))


@pytest.mark.parametrize("queued", [False, True])
def test_new_import_supersedes_unstarted_scan(pg_warehouse, queued):
    client, gateway, factory, _ = pg_warehouse
    prepare_warehouse(pg_warehouse)
    _, _, first = drift_job(pg_warehouse, cap=1)
    if queued:
        assert dispatch_pending_job(
            client.app.state.engine,
            first["job_id"],
            lambda _: True,
            settings=client.app.state.settings,
        )
    gateway.tables_rows[0]["column_comment"] = "第二次导入"
    version = _next(pg_warehouse)["b_version"]
    second = data(client.get(LATEST))
    assert second["b_version"] == version != first["b_version"]
    run_alignment(client, second)
    with factory() as db:
        old = db.get(BackgroundJob, first["job_id"])
        assert (old.state, old.error_code, old.attempt) == (
            "failed",
            "AUTO_ALIGNMENT_SUPERSEDED",
            0,
        )
        assert db.get(alignment.Scan, ("proj_dw", "c_head")).inputs["b_version"] == version


def test_new_import_stages_latest_while_stale_scan_is_running(pg_warehouse, monkeypatch):
    client, gateway, factory, _ = pg_warehouse
    prepare_warehouse(pg_warehouse)
    owner, _, first = drift_job(pg_warehouse, cap=1)
    original = alignment.candidates
    imported = []

    def import_mid_scan(*args):
        items = list(original(*args))
        if not imported:
            with factory() as db:
                row = db.get(BackgroundJob, first["job_id"])
                assert (row.state, row.attempt) == ("running", 1)
            gateway.tables_rows[0]["column_comment"] = "并发新导入"
            imported.append(_next(pg_warehouse)["b_version"])
        return items

    monkeypatch.setattr(alignment, "candidates", import_mid_scan)
    outcome = run_claimed_job(
        client.app.state.engine, first["job_id"], settings=client.app.state.settings
    )
    assert outcome == "failed" and len(imported) == 1
    version = imported[0]
    second = data(client.get(LATEST))
    assert second["job_id"] != first["job_id"]
    assert second["b_version"] == version != first["b_version"]
    assert second["state"] == "pending_dispatch"
    with factory() as db:
        old = db.get(BackgroundJob, first["job_id"])
        assert (old.state, old.error_code, old.attempt) == ("failed", "ALIGNMENT_STALE", 1)
        assert db.get(alignment.Scan, ("proj_dw", "c_head")) is None
        assert db.scalar(select(alignment.Target)) is None
        authorize_evolution_scope(db, project_id="proj_dw", actor_user_id=owner)
        assert (
            db.scalar(
                select(EvolutionGovernanceAudit).filter_by(
                    action="alignment.completed", target_key=first["job_id"]
                )
            )
            is None
        )
    run_alignment(client, second)
    with factory() as db:
        assert db.get(alignment.Scan, ("proj_dw", "c_head")).inputs["b_version"] == version
        assert db.scalar(select(alignment.Target)) is not None


def prepare_many(warehouse, monkeypatch):
    _, gateway, _, _ = warehouse
    docs = native.documents()
    fields = docs[native.MODEL]["datasets"][0]["fields"]
    fields.extend(dict(name=f"legacy{i}", expression={"sql": f"legacy{i}"}) for i in range(60))
    monkeypatch.setattr(native, "documents", lambda: docs)
    prepare_warehouse(warehouse)
    # Keep the delivery above the column-count breaker while drifting 60 mappings.
    for row in gateway.tables_rows:
        if row["column_name"].startswith("legacy"):
            row["column_name"] = "unrelated_" + row["column_name"][6:]


def test_continuation_waits_for_daily_reset(pg_warehouse, monkeypatch):
    from semantica_agent.modules.builds import dispatch as build_dispatch

    client, _, factory, _ = pg_warehouse
    prepare_many(pg_warehouse, monkeypatch)
    owner, _, first = drift_job(pg_warehouse, cap=1)
    run_alignment(client, first)
    second = data(client.get(LATEST))
    assert second["state"] == "pending_dispatch"
    engine, settings = client.app.state.engine, client.app.state.settings
    sent = []
    monkeypatch.setattr(build_dispatch, "dispatch_job_via_celery", lambda _, jid: sent.append(jid))
    with factory() as db:
        row = db.get(BackgroundJob, second["job_id"])
        assert row.dedupe_key == f"alignment:{first['b_version']}:batch:2"
        assert json.loads(db.get(BackgroundJob, first["job_id"]).result_json)["processed"] == 60
        assert not ready(engine, row, settings)
        build_dispatch.dispatch(engine, settings)
        assert second["job_id"] not in sent
        assert run_claimed_job(engine, row.job_id, settings=settings) == "not_claimed"
        db.refresh(row)
        assert row.attempt == 0 and row.state == "pending_dispatch"
        sent.clear()
        with factory.begin() as writer:
            authorize_evolution_scope(
                writer, project_id="proj_dw", actor_user_id=owner, action="write"
            )
            audit = writer.scalar(
                select(EvolutionGovernanceAudit).filter_by(
                    action="alignment.completed", target_key=first["job_id"]
                )
            )
            audit.created_at -= timedelta(days=1)
        assert ready(engine, row, settings)
        build_dispatch.dispatch(engine, settings)
    assert sent == [second["job_id"]]
    run_alignment(client, second)
    final = data(client.get(LATEST))
    assert final["processed"] == 1 and not final["partial"]


def test_persistent_failures_stop_until_manual_recovery(pg_warehouse, monkeypatch):
    client, _, factory, _ = pg_warehouse
    prepare_warehouse(pg_warehouse)
    owner, _, first = drift_job(pg_warehouse, cap=4)
    candidates = alignment.candidates

    def many(*args):
        sample = next(c for c in candidates(*args) if c.patch)
        for i in range(61):
            yield replace(sample, target=f"{sample.target}{i}")

    def reject(*args, **kwargs):
        raise AppError.conflict("SOURCE_CHANGED", "校验暂不可用")

    monkeypatch.setattr(alignment, "candidates", many)
    with monkeypatch.context() as patch:
        patch.setattr(alignment, "validate_ledger_draft", reject)
        run_alignment(client, first)
        second = data(client.get(LATEST))
        run_alignment(client, second)
    assert data(client.get(LATEST))["job_id"] == second["job_id"]
    with factory() as db:
        authorize_evolution_scope(db, project_id="proj_dw", actor_user_id=owner)
        for job, size in [(first, 60), (second, 1)]:
            result = json.loads(db.get(BackgroundJob, job["job_id"]).result_json)
            assert result["processed"] == result["failed"] == size
        assert result["failed_count"] == 61 and result["remaining_untried"] == 0
        assert result["failed_recovery_required"] is True
        receipt = db.scalar(
            select(EvolutionGovernanceAudit).filter_by(
                action="alignment.completed", target_key=second["job_id"]
            )
        )
        assert json.loads(receipt.details_json) == result
    retry = data(client.post(LATEST + "/trigger"))
    run_alignment(client, retry)
    last = data(client.get(LATEST))
    run_alignment(client, last)
    final = data(client.get(LATEST))
    assert final["processed"] == 1 and not final["partial"]
    assert data(client.post(LATEST + "/trigger"))["job_id"] == last["job_id"]
    with factory() as db:
        targets = list(db.scalars(select(alignment.Target)))
        assert len(targets) == 61 and all(t.proposal_id and not t.failed for t in targets)
        assert (
            len(list(db.scalars(select(DistillationProposal).filter_by(source="b_zone_alignment"))))
            == 61
        )


def test_batch_continuation_and_partial_recovery(pg_warehouse, monkeypatch):
    client, _, factory, _ = pg_warehouse
    prepare_many(pg_warehouse, monkeypatch)
    _, _, first = drift_job(pg_warehouse)
    latest = LATEST
    run_alignment(client, first)
    second = data(client.get(latest))
    assert second["job_id"] != first["job_id"]
    with factory() as db:
        result = json.loads(db.get(BackgroundJob, first["job_id"]).result_json)
        assert (result["processed"], result["remaining"], result["failed"]) == (60, 1, 0)
        assert (
            db.get(BackgroundJob, second["job_id"]).dedupe_key
            == f"alignment:{first['b_version']}:batch:2"
        )
    assert data(client.post(latest + "/trigger"))["job_id"] == second["job_id"]

    def reject(*args, **kwargs):
        raise AppError.conflict("SOURCE_CHANGED", "校验暂不可用")

    with monkeypatch.context() as patch:
        patch.setattr(alignment, "validate_ledger_draft", reject)
        run_alignment(client, second)
    receipt = data(client.get(latest))
    assert receipt["partial"] and receipt["failed"] == 1 and receipt["remaining"] == 0
    retry = data(client.post(latest + "/trigger"))
    assert retry["job_id"] != second["job_id"]
    run_alignment(client, retry)
    final = data(client.get(latest))
    assert final["processed"] == 1 and not final["partial"] and not final["failed"]
    assert data(client.post(latest + "/trigger"))["job_id"] == retry["job_id"]
    with factory() as db:
        rows = list(db.scalars(select(alignment.Target)))
        assert len(rows) == 61 and not any(row.failed for row in rows)
        assert len([row for row in rows if row.proposal_id]) == 1


@pytest.mark.parametrize("change", ["disable", "revoke", "lease"])
def test_alignment_race_rolls_back_candidates(pg_warehouse, monkeypatch, change):
    client, _, factory, _ = pg_warehouse
    prepare_warehouse(pg_warehouse)
    owner, uid, job = drift_job(pg_warehouse)
    engine = client.app.state.engine
    job_id = job["job_id"]
    original = alignment.candidates
    changed = []

    def after_scan(*args):
        yield from original(*args)
        if change == "disable":
            data(
                client.put(
                    "/api/v1/distillation/proj_dw/governance/policy",
                    json={"auto_alignment_enabled": False},
                )
            )
        elif change == "revoke":
            with factory.begin() as db:
                db.delete(db.get(ProjectMember, ("proj_dw", uid)))
        else:
            return
        changed.append(change)

    def expire(conn, cursor, sql, *args):
        if change == "lease" and not changed and "INSERT INTO alignment_targets" in sql:
            with factory.begin() as db:
                db.get(BackgroundJob, job_id).lease_until = datetime.now(UTC) - timedelta(minutes=1)
            changed.append(change)

    monkeypatch.setattr(alignment, "candidates", after_scan)
    event.listen(engine, "after_cursor_execute", expire)
    try:
        outcome = run_claimed_job(engine, job_id, settings=client.app.state.settings)
    finally:
        event.remove(engine, "after_cursor_execute", expire)
    assert changed == [change]
    assert outcome == ("stale_lease_rejected" if change == "lease" else "failed")
    with factory() as db:
        authorize_evolution_scope(db, project_id="proj_dw", actor_user_id=owner)
        assert db.scalar(select(alignment.Target)) is None
        assert db.scalar(select(alignment.Scan)) is None
        assert db.scalar(select(DistillationProposal).filter_by(source="b_zone_alignment")) is None
        assert db.scalar(select(ProjectDailyBudget)) is None
        receipts = list(
            db.scalars(
                select(EvolutionGovernanceAudit)
                .filter_by(target_key=job_id)
                .where(EvolutionGovernanceAudit.action != "alignment.enqueued")
            )
        )
        if change == "lease":
            assert not receipts
        else:
            assert [r.action for r in receipts] == ["alignment.failed"]
            assert json.loads(receipts[0].details_json) == dict(
                attempt=1,
                error_code="AUTO_ALIGNMENT_POLICY_BLOCKED"
                if change == "disable"
                else "AUTO_ALIGNMENT_ACTOR_REVOKED",
            )


def test_e2e05_static_drift_cap_and_revocation(pg_warehouse):
    client, gateway, factory, _ = pg_warehouse
    prepare_warehouse(pg_warehouse)
    pid = "proj_dw"
    root = f"/api/v1/distillation/{pid}"
    policy = root + "/governance/policy"
    latest = root + "/governance/auto-alignment"
    trigger = latest + "/trigger"
    with factory.begin() as db:
        owner = db.get(Project, pid).created_by
        uid = maintainer(db, pid)
    body = dict(
        auto_alignment_enabled=True,
        auto_alignment_actor_user_id=uid,
        auto_alignment_daily_cap=1,
        daily_llm_call_budget=0,
    )
    data(client.put(policy, json=body))
    column = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    column["column_name"] = "refunded_ticket_cnt"
    view = _next(pg_warehouse)
    job = data(client.get(latest))
    assert job and job["b_version"] == view["b_version"]

    def run(job):
        return run_claimed_job(
            client.app.state.engine, job["job_id"], settings=client.app.state.settings
        )

    assert run(job) == "succeeded", data(client.get(latest))
    assert data(client.get(latest))["state"] == "succeeded"
    assert data(client.post(trigger))["job_id"] == job["job_id"]
    report = data(client.get(root + "/alignment"))
    proposal = next(
        item["proposal_id"]
        for item in report["items"]
        if item["target"] == "field:air_order.orders.refunded"
    )
    assert data(client.get(root + "/items/" + proposal))["status"] == "pending_review"
    with factory() as db:
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner)
        assert db.scalar(select(ProjectDailyBudget)) is None
        assert db.get(BackgroundJob, job["job_id"]).user_id == uid
    column["column_name"] = "refunded_ticket_count"
    _next(pg_warehouse)
    assert client.post(trigger).json()["code"] == "AUTO_ALIGNMENT_DAILY_CAP"
    data(client.put(policy, json={"auto_alignment_daily_cap": 2}))
    gate = Barrier(2)

    def compete():
        gate.wait(timeout=10)
        return data(client.post(trigger))

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(compete) for _ in range(2)]
        job = jobs[0].result()
        assert jobs[1].result()["job_id"] == job["job_id"]
    data(client.put(policy, json={"auto_alignment_enabled": False}))
    assert client.post(trigger).json()["code"] == "AUTO_ALIGNMENT_POLICY_BLOCKED"
    assert run(job) == "failed"
    assert data(client.get(latest))["error_code"] == "AUTO_ALIGNMENT_POLICY_BLOCKED"
    data(client.put(policy, json={"auto_alignment_enabled": True}))
    job = data(client.post(trigger))
    with factory.begin() as db:
        db.delete(db.get(ProjectMember, (pid, uid)))
    assert run(job) == "failed"
    assert data(client.get(latest))["error_code"] == "AUTO_ALIGNMENT_ACTOR_REVOKED"
    column["column_name"] = "refund_qty"
    imported = _next(pg_warehouse)
    assert data(client.get(latest))["job_id"] == job["job_id"]
    with factory() as db:
        from semantica_agent.modules.warehouse.models import DtbPullBatch

        batch_row = db.get(DtbPullBatch, imported["b_version"])
        assert batch_row.snapshot_status == "imported"
        assert db.get(BackgroundJob, batch_row.build_job_id).kind == "s07_build"
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner)
        assert db.scalar(select(ProjectDailyBudget)) is None
        actions = list(db.scalars(select(EvolutionGovernanceAudit.action)))
        assert actions.count("alignment.completed") == 1 and actions.count("alignment.failed") == 2


def test_published_summary_cache_skips_manifest_reload_and_detects_tampering(pg_warehouse):
    """Warm summary cache avoids reloading full manifests while still catching DB tampering."""
    from sqlalchemy import text

    from semantica_agent.modules.builds.policy import (
        _PARSE_LOCK,
        clear_manifest_summary_cache,
        iter_published_summaries,
    )
    from semantica_agent.modules.builds.policy import digest as manifest_digest

    client, _, factory, _ = pg_warehouse
    pid = "proj_dw"
    prepare_warehouse(pg_warehouse)
    rid = build_release(client)
    assert rid
    engine = client.app.state.engine

    clear_manifest_summary_cache()
    manifest_fetches: list[str] = []

    def track(conn, cursor, statement, *args):
        if "knowledge_builds.manifest" in statement and "sha256(" not in statement:
            manifest_fetches.append(statement)

    event.listen(engine, "before_cursor_execute", track)
    try:
        # Cold iteration must never hold _PARSE_LOCK while yielded to consumers.
        with factory() as db:
            gen = iter_published_summaries(db, pid, order_by_job_updated=True)
            first_row, first_summary = next(gen)
            assert _PARSE_LOCK.acquire(blocking=False)
            _PARSE_LOCK.release()
            cold = [(first_row, first_summary), *gen]
        assert len(cold) >= 1
        assert len(manifest_fetches) == len(cold)
        for _, summary in cold:
            assert "graph" not in summary.delivery
            assert "chunks" not in summary.delivery
            assert "mentions" not in summary.delivery
            assert summary.delivery["project_id"] == pid

        # Mutating a returned summary must not pollute subsequent cached reads.
        cold[0][1].delivery["scope_hash"] = "mutated_locally"

        # Warm hit: PG verifies sha256(manifest) in SQL and downloads zero raw manifest rows.
        manifest_fetches.clear()
        with factory() as db:
            gen = iter_published_summaries(db, pid, order_by_job_updated=True)
            warm_row, warm_summary = next(gen)
            assert _PARSE_LOCK.acquire(blocking=False)
            _PARSE_LOCK.release()
            warm = [(warm_row, warm_summary), *gen]
        assert len(warm) == len(cold)
        assert warm[0][1].delivery.get("scope_hash") != "mutated_locally"
        assert manifest_fetches == []

        # Tampering manifest in DB without updating published_digest must fail closed immediately.
        target_job = cold[0][0].job_id
        with factory.begin() as db:
            orig_manifest = db.execute(
                text("SELECT manifest FROM knowledge_builds WHERE job_id = :jid"),
                {"jid": target_job},
            ).scalar_one()
            db.execute(
                text("UPDATE knowledge_builds SET manifest = manifest || ' ' WHERE job_id = :jid"),
                {"jid": target_job},
            )
        with factory() as db:
            after_tamper = list(iter_published_summaries(db, pid, order_by_job_updated=True))
        assert all(row.job_id != target_job for row, _ in after_tamper)
        assert manifest_fetches == []

        # Updating both manifest business content and digest refreshes the cached summary.
        parsed = json.loads(orig_manifest)
        parsed["scope_hash"] = "refreshed_scope_hash_v2"
        updated_manifest = json.dumps(parsed, ensure_ascii=False)
        with factory.begin() as db:
            db.execute(
                text(
                    "UPDATE knowledge_builds SET manifest = :m, published_digest = :d "
                    "WHERE job_id = :jid"
                ),
                {"m": updated_manifest, "d": manifest_digest(updated_manifest), "jid": target_job},
            )
        with factory() as db:
            refreshed = list(iter_published_summaries(db, pid, order_by_job_updated=True))
        matched = [s for row, s in refreshed if row.job_id == target_job]
        assert len(matched) == 1
        assert matched[0].delivery["scope_hash"] == "refreshed_scope_hash_v2"
        assert len(manifest_fetches) == 1
    finally:
        event.remove(engine, "before_cursor_execute", track)
