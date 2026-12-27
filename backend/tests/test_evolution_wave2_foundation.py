"""Wave 2 storage, authorization and feedback integration."""

import os
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import _seed_user
from test_chat_runs import setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_evolution_foundation import _revision
from test_feedback import GAP, MCP
from test_frozen_sources import publish
from test_investigation import worker as worker
from test_postgres_projects import evolution_pg as evolution_pg
from test_postgres_projects import pg as pg
from test_project_mcp import account, call, initialize
from test_project_pg import BASE, PAYLOAD
from test_regeneration import REQUEST
from test_regeneration import review as review

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import get_sqlite_file_path
from semantica_agent.db.migrate import build_alembic_config, get_expected_migration_head
from semantica_agent.modules.distillation import evolution_policy, investigation, synthesis
from semantica_agent.modules.distillation.evolution_models import (
    EvolutionCase,
    ProjectDailyBudget,
    ProjectEvolutionPolicy,
    ZoneBGrainDeclaration,
    ZoneCCommitGroup,
    ZoneCCommitGroupMember,
)
from semantica_agent.modules.distillation.feedback import Feedback
from semantica_agent.modules.distillation.models import (
    DistillationDecision,
    DistillationProposal,
    DistillationRevision,
)
from semantica_agent.modules.distillation.usecases import _maybe_auto_approve_in_session
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import (
    authorize_evolution_scope,
    authorize_job_budget_scope,
)

LATEST = "0070_mcp_knowledge_contributions"
HEAD = "0068_commit_groups_and_coldstart"
CASES = "0067_evolution_cases_and_clues"
GRAIN = "0066_grain_declaration_rls"


def test_wave2_replay_and_data_guards(kb):
    assert get_expected_migration_head() == LATEST
    url = kb[1].database_url
    cfg = build_alembic_config(url)
    command.downgrade(cfg, GRAIN)
    command.upgrade(cfg, HEAD)
    command.stamp(cfg, GRAIN)
    command.upgrade(cfg, HEAD)
    with sqlite3.connect(get_sqlite_file_path(url)) as db:
        db.execute("pragma foreign_keys=on")
        for table, parent, key in (
            ("evolution_case_signals", "evolution_cases", "case_id"),
            ("evolution_case_signals", "evolution_signals", "signal_id"),
            ("evolution_revision_sources", "distillation_revisions", "proposal_id revision_id"),
            ("zone_c_commit_group_members", "zone_c_commit_groups", "group_id"),
            (
                "zone_c_commit_group_members",
                "distillation_revisions",
                "proposal_id revision revision_id",
            ),
            (
                "zone_c_commit_group_members",
                "distillation_decisions",
                "proposal_id revision decision_id",
            ),
        ):
            links = db.execute(
                'SELECT id,seq,"from","to" FROM pragma_foreign_key_list(?) '
                'WHERE "table"=? ORDER BY seq',
                (table, parent),
            ).fetchall()
            assert links == [
                (links[0][0], i, field, field)
                for i, field in enumerate(["project_id", *key.split()])
            ]
        db.execute("""insert into zone_c_commit_groups(
            project_id,group_id,state,requested_by_user_id,idempotency_key,request_digest,
            delivery_mode,base_c_commit,created_at,updated_at)
            values('proj_kb','g','OPEN','u','k','hash','none','base',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        db.commit()
        with pytest.raises(RuntimeError, match="zone_c_commit_groups"):
            command.downgrade(cfg, CASES)
        db.execute("delete from zone_c_commit_groups")
        db.commit()
        command.downgrade(cfg, CASES)
        assert {fk[2] for fk in db.execute("pragma foreign_key_list(cli_evolution_clues)")} == {
            "projects"
        }
        insert = """insert into evolution_cases(
            case_id,project_id,subject_key,state,created_at,updated_at)
        values (?, 'proj_kb','key',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"""
        for state in ("CLOSED", "VERIFIED_RESOLVED", "OPEN"):
            db.execute(insert, (state, state))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(insert, ("other", "DEFERRED"))
        db.commit()
        with pytest.raises(RuntimeError, match="evolution_cases"):
            command.downgrade(cfg, GRAIN)
        assert db.execute("select count(*) from evolution_cases").fetchone() == (3,)


@pytest.mark.skipif(
    not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL tools"
)
def test_wave2_postgres_permissions_scope_and_downgrade(evolution_pg, pg):
    client, admin, runtime, builder = evolution_pg
    pid, other = "wave_left", "wave_right"
    for key in (pid, other):
        assert client.post(BASE, json={**PAYLOAD, "id": key}).is_success
    with admin.connect() as db:
        owner = db.scalar(text("select created_by from projects where project_id='wave_left'"))
        tables = set(
            db.scalars(
                text(
                    """select relname from pg_class
                    where relnamespace='semantica_evolution'::regnamespace
                    and relkind='r' and relrowsecurity and relforcerowsecurity"""
                )
            )
        )
        assert tables == {
            "zone_b_grain_declarations",
            "project_evolution_policies",
            "project_daily_budgets",
            "evolution_cases",
            "evolution_signals",
            "evolution_case_signals",
            "evolution_revision_sources",
            "evolution_rejections",
            "domain_assignments",
            "cli_evolution_clues",
            "zone_c_commit_groups",
            "zone_c_commit_group_members",
            "coldstart_sql_templates",
            "evolution_verification_runs",
            "evolution_governance_audits",
        }
        privileges = db.execute(
            text(
                """select table_name, column_name, privilege_type
                from information_schema.column_privileges
                where table_schema='semantica_evolution' and grantee='semantica_builder'
                and table_name<>'zone_b_grain_declarations'"""
            )
        )
        groups = (
            "project_id group_id state base_c_commit committed_sha sealed_digest member_count"
        ).split()
        members = (
            "project_id group_id proposal_id revision revision_id decision_id "
            "approved_by_user_id manifest_sha256 evidence_sha256 state"
        ).split()
        assert set(privileges) == {("zone_c_commit_groups", c, "SELECT") for c in groups} | {
            ("zone_c_commit_group_members", c, "SELECT") for c in members
        }

    def bind(db, project=pid, action="write"):
        authorize_evolution_scope(db, project_id=project, actor_user_id=owner, action=action)

    now = datetime.now(UTC)
    with Session(runtime) as db, db.begin():
        bind(db)
        db.add(
            ZoneCCommitGroup(
                project_id=pid,
                group_id="g",
                state="OPEN",
                requested_by_user_id=owner,
                idempotency_key="k",
                request_digest="hash",
                delivery_mode="none",
                base_c_commit="base",
                created_at=now,
                updated_at=now,
            )
        )
    with Session(runtime) as db:
        bind(db, other)
        assert db.scalar(select(ZoneCCommitGroup)) is None
        with pytest.raises(DBAPIError, match="row-level security"):
            db.execute(
                text(
                    "insert into semantica_evolution.domain_assignments "
                    "values ('wave_left','d','path',null,null,null,now())"
                )
            )
    with Session(builder) as db:
        query = select(ZoneCCommitGroup.group_id)
        assert db.scalar(query) is None
        bind(db, action="build")
        assert db.scalar(query) == "g"
        with pytest.raises(DBAPIError, match="permission denied"):
            db.scalar(select(ZoneCCommitGroup.request_digest))
    target = "semantica_evolution.zone_c_commit_groups"
    with admin.begin() as db:
        db.exec_driver_sql(f"GRANT SELECT(request_digest) ON {target} TO semantica_builder")
    try:
        with Session(runtime) as db, pytest.raises(AppError):
            bind(db)
    finally:
        with admin.begin() as db:
            db.exec_driver_sql(f"REVOKE SELECT(request_digest) ON {target} FROM semantica_builder")
    for grant, revoke in (
        (
            f"GRANT SELECT(group_id) ON {target} TO semantica_builder WITH GRANT OPTION",
            f"REVOKE GRANT OPTION FOR SELECT(group_id) ON {target} FROM semantica_builder",
        ),
        (
            "CREATE TABLE semantica_evolution.unmanaged(id int)",
            "DROP TABLE semantica_evolution.unmanaged",
        ),
    ):
        with admin.begin() as db:
            db.exec_driver_sql(grant)
        try:
            with Session(runtime) as db, pytest.raises(AppError):
                bind(db)
        finally:
            with admin.begin() as db:
                db.exec_driver_sql(revoke)
    cfg = build_alembic_config(pg[2]("migration"))
    with pytest.raises(RuntimeError, match="zone_c_commit_groups"):
        command.downgrade(cfg, CASES)
    with Session(runtime) as db:
        bind(db)
        assert db.scalar(select(ZoneCCommitGroup.group_id)) == "g"


@pytest.mark.parametrize(
    "scenario",
    [
        "empty",
        "floor",
        "race",
        "retry_settlement",
        "timeout",
        "transport",
        "known",
        "success",
        "chat_only",
        "freeze",
        "missing_usage",
        "lost",
    ],
)
def test_worker_budget_and_write_lock_order(chat, monkeypatch, scenario):
    client, _, _ = setup(chat)
    settings = chat[1].model_copy(update={"distillation_require_manual_approval": False})
    engine = client.app.state.engine
    headers = initialize(client, account(client, project="kb_gamma")[0], MCP)
    assert not call(client, headers, url=MCP, query="订单口径")["isError"]
    # The fixture's 有效订单 mention has a pending child. Use the literal 订单 in the
    # published sentence for the resolved path, without bypassing evidence checks.
    gap = dict(GAP, missing_concepts=["订单"])
    key = call(client, headers, "report_knowledge_gap", MCP, **gap)["structuredContent"]["gap_id"]
    if scenario == "chat_only":
        _seed_user(settings, user_id="viewer", username="viewer", role_id="user")
        assert client.put(
            "/api/v1/projects/kb_gamma/members",
            json=dict(expected_version=1, members=[dict(user_id="viewer", role_id="user")]),
        ).is_success
    with Session(engine) as db, db.begin():
        row = db.get(Feedback, key)
        job = row.job_id
        initial_details = dict(row.details)
        if scenario in ("empty", "floor"):
            db.add(
                ProjectEvolutionPolicy(
                    project_id=row.project_id,
                    daily_llm_call_budget=0 if scenario == "empty" else 11,
                )
            )
        if scenario == "chat_only":
            db.get(BackgroundJob, job).user_id = "viewer"
    seen = []

    def complete(self, **kwargs):
        with Session(engine) as db:
            ledger = db.scalar(select(ProjectDailyBudget))
            assert ledger.reserved_calls == 1 and ledger.settled_calls == len(seen)
            seen.append(next(iter(ledger.reservations.values()))[3])
        usage = dict(prompt_tokens=100, completion_tokens=20)
        if scenario in ("floor", "timeout"):
            if len(seen) == 1:
                return synthesis.Answer(dict(search=[dict(zone="A", query="补充条款")]), usage)
            raise TimeoutError
        if scenario == "transport":
            raise ConnectionResetError
        if scenario == "known":
            raise AppError.conflict("SOURCE_UNAVAILABLE", "不可用")
        answer = dict(definition="有效订单需已出票且非测试单。初版", citations=[1])
        return answer if scenario == "missing_usage" else synthesis.Answer(answer, usage)

    if scenario == "race":
        check = evolution_policy.has_available_project_budget

        def exhaust_after_read(db, pid, **kwargs):
            assert check(db, pid, **kwargs)
            with Session(engine) as other, other.begin():
                other.add(ProjectEvolutionPolicy(project_id=pid, daily_llm_call_budget=0))
            return True

        monkeypatch.setattr(evolution_policy, "has_available_project_budget", exhaust_after_read)
    if scenario == "retry_settlement":
        settle = evolution_policy.settle_project_budget
        attempts = []

        def transient(db, pid, **kwargs):
            attempts.append(kwargs["reservation"])
            if len(attempts) == 1:
                raise OSError("temporary failure")
            return settle(db, pid, **kwargs)

        monkeypatch.setattr(evolution_policy, "settle_project_budget", transient)
    if scenario == "freeze":

        def unavailable(*args, **kwargs):
            raise AppError.conflict("SOURCE_UNAVAILABLE", "不可用")

        monkeypatch.setattr(investigation.frozen_sources, "freeze_sources", unavailable)
    monkeypatch.setattr(investigation.HttpInvestigator, "complete", complete)
    locks = []

    def record_lock(state):
        if state.is_select and getattr(state.statement, "_for_update_arg", None) is not None:
            entity = state.bind_mapper.class_ if state.bind_mapper else None
            locks.append((state.session, entity))
            if (
                scenario == "lost"
                and entity is BackgroundJob
                and (state.session, Feedback) in locks
            ):
                state.session.connection().execute(
                    text("update background_jobs set attempt=attempt+1 where job_id=:id"),
                    {"id": job},
                )

    event.listen(Session, "do_orm_execute", record_lock)
    try:
        outcome = run_claimed_job(engine, job, settings=settings)
        if scenario != "lost":
            assert outcome == "succeeded"
    finally:
        event.remove(Session, "do_orm_execute", record_lock)
    writer = next(session for session, entity in locks if entity is Feedback)
    drafted = scenario in ("success", "lost", "missing_usage", "retry_settlement")
    if scenario == "retry_settlement":
        assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert [entity for session, entity in locks if session is writer] == [
        Project,
        Feedback,
        *([EvolutionCase, DistillationRevision, DistillationProposal] if drafted else []),
        BackgroundJob,
    ]
    with Session(engine) as db:
        row = db.get(Feedback, key)
        budget = db.scalar(select(ProjectDailyBudget))
        if scenario in ("empty", "race", "freeze"):
            assert seen == [] and budget is None
            assert (
                row.status
                == row.error_code
                == ("SOURCE_UNAVAILABLE" if scenario == "freeze" else "BUDGET_EXHAUSTED")
            )
            if scenario == "race":
                assert row.details["rounds"] == 0
                assert (row.details.get("budget") or {}).get("unknown", 0) == 0
            return
        if scenario == "lost":
            assert db.scalar(select(DistillationProposal)) is None
            assert row.details == initial_details
        elif drafted:
            assert row.status == "RESOLVED" and row.details["proposal_id"]
        elif scenario == "chat_only":
            assert row.status == "UNRESOLVED" and not row.details.get("proposal_id")
            assert row.details["remaining"] == ["blocked: 待维护者确认业务域归属"]
        elif scenario in ("floor", "timeout"):
            assert row.status == row.error_code == "BUDGET_EXHAUSTED"
            if scenario == "floor":
                assert row.details["remaining"] == ["项目今日调查额度已用尽。"]
        else:
            assert row.status == "SOURCE_UNAVAILABLE"
        if scenario == "chat_only":
            assert seen == ["viewer"]
        assert len(seen) == (2 if scenario == "timeout" else 1)
        unknown = int(scenario in ("timeout", "transport", "missing_usage"))
        assert (budget.reserved_calls, budget.settled_calls, budget.unknown_calls) == (
            0,
            len(seen) - unknown,
            unknown,
        )


def test_regeneration_obeys_daily_budget(review):
    client, path, run, hints = review
    with Session(client.app.state.engine) as db, db.begin():
        db.add(ProjectEvolutionPolicy(project_id="kb_gamma", daily_llm_call_budget=0))
    before = list(hints)
    url = path + "/re-reason"
    assert data(client.post(url, json=REQUEST))["status"] == "queued"
    assert run() == "failed"
    assert hints == before
    assert data(client.get(url))["status"] == "failed"


def test_member_rejects_unrelated_proposal_revision_and_decision(review):
    client, _, _, _ = review
    now = datetime.now(UTC)
    with Session(client.app.state.engine) as db:
        first, second = db.scalars(
            select(DistillationRevision).order_by(DistillationRevision.revision)
        ).all()
        pid = first.project_id
        proposal = first.proposal_id
        group = ZoneCCommitGroup(
            project_id=pid,
            group_id="group",
            state="OPEN",
            requested_by_user_id="user",
            idempotency_key="key",
            request_digest="digest",
            delivery_mode="none",
            base_c_commit="base",
            created_at=now,
            updated_at=now,
        )
        db.add(group)
        for rev in (first, second):
            db.add(
                DistillationDecision(
                    project_id=pid,
                    proposal_id=proposal,
                    revision=rev.revision,
                    decision_id=f"d{rev.revision}",
                    action="approve",
                    reviewer_user_id="user",
                    reviewer_username="user",
                    manifest_sha256=rev.manifest_sha256,
                    created_at=now,
                )
            )
        db.flush()
        # Both projects and the proposal exist. Only the project/proposal pair is invalid.
        assert db.get(Project, "dw_alpha")
        with pytest.raises(IntegrityError, match="FOREIGN KEY"), db.begin_nested():
            db.add(
                EvolutionCase(
                    project_id="dw_alpha",
                    case_id="foreign",
                    subject_key="foreign",
                    active_proposal_id=proposal,
                    state="OPEN",
                    created_at=now,
                    updated_at=now,
                )
            )
            db.flush()
        member = dict(
            project_id=pid,
            group_id="group",
            proposal_id=proposal,
            revision=1,
            revision_id=first.revision_id,
            decision_id="d1",
            approved_by_user_id="user",
            manifest_sha256=first.manifest_sha256,
            evidence_sha256=first.evidence_sha256,
            added_at=now,
        )
        for wrong in (
            dict(revision_id=second.revision_id),
            dict(decision_id="d2"),
            dict(revision=2),
            dict(proposal_id="other"),
        ):
            with pytest.raises(IntegrityError, match="FOREIGN KEY"), db.begin_nested():
                db.add(ZoneCCommitGroupMember(**(member | wrong)))
                db.flush()
        db.add(ZoneCCommitGroupMember(**member))
        db.flush()


@pytest.mark.skipif(
    not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL tools"
)
def test_job_budget_scope_is_narrow_and_reconciles_after_revocation(evolution_pg):
    client, admin, runtime, _ = evolution_pg
    pid, uid = "job_budget_project", "usr_member_only_1"
    assert client.post(
        BASE, json={**PAYLOAD, "id": pid, "initial_members": [dict(user_id=uid, role_id="user")]}
    ).is_success
    now = datetime.now(UTC)
    lease = ("budget_job", "lease_token", 1)
    with Session(runtime) as db, db.begin():
        owner = db.get(Project, pid).created_by
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="write")
        db.add(ProjectEvolutionPolicy(project_id=pid, daily_llm_call_budget=11))
        db.add(
            BackgroundJob(
                job_id=lease[0],
                lease_token=lease[1],
                attempt=1,
                project_id=pid,
                kind="feedback.draft",
                dedupe_key="k",
                state="running",
                lease_until=now + timedelta(minutes=5),
                user_id=uid,
                input_version="1",
                payload_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
        protected = [
            EvolutionCase(
                project_id=pid,
                case_id="secret",
                subject_key="secret",
                state="OPEN",
                created_at=now,
                updated_at=now,
            ),
            ZoneCCommitGroup(
                project_id=pid,
                group_id="private",
                state="OPEN",
                requested_by_user_id=owner,
                idempotency_key="k",
                request_digest="hash",
                delivery_mode="none",
                base_c_commit="base",
                created_at=now,
                updated_at=now,
            ),
            ZoneBGrainDeclaration(
                declaration_id="grain",
                project_id=pid,
                batch_id="batch",
                table_fqn="db.s.t",
                scope_hash="scope",
                schema_core_hash="schema",
                grain_columns_json="[]",
                grain_digest="digest",
                state="CONFIRMED",
                confirmed_by_user_id=owner,
                confirmed_at=now,
            ),
        ]
        db.add_all(protected)
        db.flush()
        inserts = [
            (item.__table__, {col.name: getattr(item, col.name) for col in item.__table__.columns})
            for item in protected
        ]
    with Session(runtime) as db:
        with pytest.raises(AppError):
            authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action="budget")
        for token, attempt in [("wrong", 1), (lease[1], 2), (lease[1], True)]:
            with pytest.raises((AppError, ValueError)):
                authorize_job_budget_scope(
                    db, project_id=pid, job_id=lease[0], lease_token=token, attempt=attempt
                )

    def status(user, value):
        with admin.begin() as db:
            db.execute(
                text("update iam_users set status=:value where user_id=:user"),
                dict(value=value, user=user),
            )

    try:
        status(owner, "disabled")
        with Session(runtime) as db, db.begin():
            ticket = evolution_policy.reserve_project_budget(db, pid, job_lease=lease)
            assert ticket is not None
            assert (
                db.scalar(text("select current_setting('semantica.budget_scope',true)"))
                == "job_budget"
            )
            assert not db.scalar(text("select current_setting('semantica.evolution_scope',true)"))
            assert db.scalar(select(ProjectEvolutionPolicy.daily_llm_call_budget)) == 11
            assert (
                db.execute(
                    text(
                        "update semantica_evolution.project_evolution_policies "
                        "set daily_llm_call_budget=999"
                    )
                ).rowcount
                == 0
            )
            assert evolution_policy.reserve_project_budget(db, pid, job_lease=lease) is None
            for table, values in inserts:
                assert db.scalar(select(table.c.project_id)) is None
                with pytest.raises(DBAPIError, match="row-level security"), db.begin_nested():
                    db.execute(table.insert().values(**values))
        status(uid, "disabled")
        with Session(runtime) as db, pytest.raises(AppError):
            evolution_policy.reserve_project_budget(db, pid, job_lease=lease, is_p0=True)
        with admin.begin() as db:
            # Simulate real scan_and_recover_jobs() clearing lease_token and advancing attempt.
            db.execute(
                text(
                    "update background_jobs "
                    "set lease_until=null, lease_token=null, attempt=attempt+1 "
                    "where job_id=:job"
                ),
                dict(job=lease[0]),
            )
        with Session(runtime) as db, db.begin():
            # Old attempt cannot settle with a forged token, nor touch another attempt.
            assert not evolution_policy.settle_project_budget(
                db, pid, job_lease=(lease[0], "forged", 1), reservation=ticket
            )
            # Original worker settles its own reclaimed attempt idempotently even after token clear.
            assert evolution_policy.settle_project_budget(
                db, pid, job_lease=lease, reservation=ticket
            )
            # Second settlement is idempotent no-op (False) without double counting.
            assert not evolution_policy.settle_project_budget(
                db, pid, job_lease=lease, reservation=ticket
            )
            budget = db.scalar(select(ProjectDailyBudget))
            assert (budget.reserved_calls, budget.settled_calls, budget.reservations) == (0, 1, {})

        # Crashed worker recovery via real scan_and_recover_jobs() (even with disabled actor):
        # 1) retry-requeue branch (attempt < max_attempts) + malformed 5-item reservation entry
        status(uid, "active")
        status(owner, "active")
        lease2 = (lease[0], "tok2", 2)
        with admin.begin() as db:
            db.execute(
                text(
                    "update background_jobs "
                    "set state='running', lease_token='tok2', "
                    "lease_until=now() + interval '5 minutes', attempt=2, max_attempts=3 "
                    "where job_id=:job"
                ),
                dict(job=lease[0]),
            )
        with Session(runtime) as db, db.begin():
            ticket2 = evolution_policy.reserve_project_budget(db, pid, job_lease=lease2, is_p0=True)
            assert ticket2 is not None
            # Attempt 1 worker cannot touch attempt 2's reservation.
            assert not evolution_policy.mark_budget_unknown(
                db, pid, job_lease=lease, reservation=ticket2
            )
            # Inject a malformed 5-element entry to prove boundary guard never raises ValueError.
            budget = db.scalar(select(ProjectDailyBudget))
            budget.reservations = {
                **budget.reservations,
                "malformed_5": ["reserved", 1, lease[0], uid, 2],
            }
        # Expire lease and disable actor before running production scan_and_recover_jobs().
        status(uid, "disabled")
        with admin.begin() as db:
            db.execute(
                text(
                    "update background_jobs "
                    "set lease_until=now() - interval '5 minutes' "
                    "where job_id=:job"
                ),
                dict(job=lease[0]),
            )
        from semantica_agent.modules.jobs.usecases import scan_and_recover_jobs

        summary = scan_and_recover_jobs(
            runtime,
            lambda _jid: True,
            include_business=True,
        )
        assert summary.marked_failed == 0
        with Session(runtime) as db, db.begin():
            recovered_job = db.get(BackgroundJob, lease[0], populate_existing=True)
            assert recovered_job.state == "pending_dispatch"
            assert recovered_job.lease_token is None
            authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="budget")
            budget = db.scalar(select(ProjectDailyBudget))
            assert (budget.reserved_calls, budget.settled_calls, budget.unknown_calls) == (0, 1, 1)
            # Idempotent explicit pass moves 0.
            assert (
                evolution_policy.reconcile_reclaimed_job_budget(
                    db,
                    pid,
                    job_id=lease[0],
                    attempt=2,
                    budget_date=ticket2.budget_date,
                    actor_user_id=owner,
                )
                == 0
            )

        # 2) terminal-failed branch (attempt == max_attempts) via real scan_and_recover_jobs()
        status(uid, "active")
        lease3 = (lease[0], "tok3", 3)
        with admin.begin() as db:
            db.execute(
                text(
                    "update background_jobs "
                    "set state='running', lease_token='tok3', "
                    "lease_until=now() + interval '5 minutes', attempt=3, max_attempts=3 "
                    "where job_id=:job"
                ),
                dict(job=lease[0]),
            )
        with Session(runtime) as db, db.begin():
            ticket3 = evolution_policy.reserve_project_budget(db, pid, job_lease=lease3, is_p0=True)
            assert ticket3 is not None
        with admin.begin() as db:
            db.execute(
                text(
                    "update background_jobs "
                    "set lease_until=now() - interval '5 minutes' "
                    "where job_id=:job"
                ),
                dict(job=lease[0]),
            )
        summary_fail = scan_and_recover_jobs(
            runtime,
            lambda _jid: True,
            include_business=True,
        )
        assert summary_fail.marked_failed == 1
        with Session(runtime) as db, db.begin():
            authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="budget")
            budget = db.scalar(select(ProjectDailyBudget))
            assert (budget.reserved_calls, budget.settled_calls, budget.unknown_calls) == (0, 1, 2)
    finally:
        status(uid, "active")
        status(owner, "active")


def test_presend_timeout_and_project_reject_void_without_phantom_consumption(chat, monkeypatch):
    from semantica_agent.modules.distillation import synthesis

    client, _, _ = setup(chat)
    engine = client.app.state.engine
    headers = initialize(client, account(client, project="kb_gamma")[0], MCP)
    assert not call(client, headers, url=MCP, query="订单口径")["isError"]
    key = call(
        client, headers, "report_knowledge_gap", MCP, **dict(GAP, missing_concepts=["订单"])
    )["structuredContent"]["gap_id"]
    with Session(engine) as db, db.begin():
        row = db.get(Feedback, key)
        job = db.get(BackgroundJob, row.job_id)
        job.state = "running"
        job.lease_token = "tok_presend"
        job.attempt = 1
        job.lease_until = datetime(2099, 1, 1, tzinfo=UTC)
        pid = row.project_id
        job_id = job.job_id

    lease = (job_id, "tok_presend", 1)
    project_calls = investigation._ProjectCalls(engine, pid, lease, is_p0=True)

    class FakeLedger:
        def __init__(self):
            self.reserved = 0
            self.settled: list[dict] = []
            self.voided = 0

        def reserve(self, *args, **kwargs):
            self.reserved += 1
            return 10.0

        def settle(self, _key, **kwargs):
            self.settled.append(kwargs)

        def void_unsent(self, _key, **kwargs):
            self.voided += 1

    # 1) Project budget rejects BEFORE entering attempt.model(): task ledger stays untouched.
    with Session(engine) as db, db.begin():
        db.add(ProjectEvolutionPolicy(project_id=pid, daily_llm_call_budget=0))
    ledger = FakeLedger()
    attempt = synthesis.Attempt(job_id, ledger)
    config = investigation._platform(engine, chat[1])
    budget = investigation._Budget(0.0)
    monkeypatch.setattr(budget, "left", lambda: 10.0)
    with pytest.raises(investigation.ProjectBudgetExhausted):
        investigation._ask(
            investigation.HttpInvestigator(),
            config,
            budget,
            {"question": "订单口径"},
            attempt,
            project_calls,
        )
    assert (ledger.reserved, ledger.settled, ledger.voided) == (0, [], 0)

    # 2) Project reserves, then 2nd budget.left() expires pre-model -> both ledgers clean.
    with Session(engine) as db, db.begin():
        db.get(ProjectEvolutionPolicy, pid).daily_llm_call_budget = 50

    def _seq(items):
        it = iter(items)

        def _next():
            val = next(it)
            if isinstance(val, Exception):
                raise val
            return val

        return _next

    monkeypatch.setattr(budget, "left", _seq([10.0, TimeoutError()]))
    with pytest.raises(TimeoutError):
        investigation._ask(
            investigation.HttpInvestigator(),
            config,
            budget,
            {"question": "订单口径"},
            attempt,
            project_calls,
        )
    assert (ledger.reserved, ledger.settled, ledger.voided) == (0, [], 0)
    with Session(engine) as db:
        row = db.scalar(select(ProjectDailyBudget))
        assert (row.reserved_calls, row.settled_calls, row.unknown_calls, row.reservations) == (
            0,
            0,
            0,
            {},
        )

    # 3) 3rd budget.left() expires INSIDE attempt.model() pre-dispatch -> voided on BOTH ledgers.
    monkeypatch.setattr(budget, "left", _seq([10.0, 10.0, TimeoutError()]))
    with pytest.raises(TimeoutError):
        investigation._ask(
            investigation.HttpInvestigator(),
            config,
            budget,
            {"question": "订单口径"},
            attempt,
            project_calls,
        )
    assert (ledger.reserved, ledger.settled, ledger.voided) == (1, [], 1)
    with Session(engine) as db:
        row = db.scalar(select(ProjectDailyBudget))
        assert (row.reserved_calls, row.settled_calls, row.unknown_calls, row.reservations) == (
            0,
            0,
            0,
            {},
        )

    # 4) PreDispatchError inside client.complete() -> voided on BOTH ledgers (zero unknown).
    class PreDispatchClient:
        def complete(self, **kwargs):
            raise synthesis.PreDispatchError("blocked before send")

    monkeypatch.setattr(budget, "left", lambda: 10.0)
    with pytest.raises(synthesis.PreDispatchError):
        investigation._ask(
            PreDispatchClient(),
            config,
            budget,
            {"question": "订单口径"},
            attempt,
            project_calls,
        )
    assert (ledger.reserved, ledger.settled, ledger.voided) == (2, [], 2)
    with Session(engine) as db:
        row = db.scalar(select(ProjectDailyBudget))
        assert (row.reserved_calls, row.settled_calls, row.unknown_calls, row.reservations) == (
            0,
            0,
            0,
            {},
        )

    # 5) Valid usage accounted before InvalidResponse -> BOTH task and project ledgers settle!
    class ParseFailClient:
        def complete(self, **kwargs):
            attempt.account(
                synthesis.Answer({}, {"prompt_tokens": 3, "completion_tokens": 2}), 128, 64
            )
            raise synthesis.InvalidResponse("bad json")

    with pytest.raises(synthesis.InvalidResponse):
        investigation._ask(
            ParseFailClient(),
            config,
            budget,
            {"question": "订单口径"},
            attempt,
            project_calls,
        )
    assert ledger.reserved == 3
    assert ledger.settled == [{"input_tokens": 3, "output_tokens": 2}]
    assert ledger.voided == 2
    with Session(engine) as db:
        row = db.scalar(select(ProjectDailyBudget))
        assert (row.reserved_calls, row.settled_calls, row.unknown_calls, row.reservations) == (
            0,
            1,
            0,
            {},
        )


def test_d1_gate_uses_verified_revision_and_fails_closed(kb, worker, monkeypatch):
    from test_investigation import CLAIM

    published = publish_version(*kb, text=CLAIM)
    load = worker.load

    def read_published(*args, **kwargs):
        batch = load(*args, **kwargs)
        for item in batch["items"]:
            if item["zone"] == "A":
                item["anchor"].update(
                    doc_id=published["doc_id"], version_id=published["version_id"]
                )
        return batch

    worker.load = read_published
    release = publish(kb[0])["release_id"]
    settings = kb[1].model_copy(update={"distillation_require_manual_approval": False})
    with Session(kb[0].app.state.engine) as db:
        project = db.get(Project, "proj_kb")
        owner = project.created_by
        rev, _, _, feedback = _revision(db, owner, worker, release)
        actor = resolve_job_actor(
            db, user_id=owner, job_id=feedback.job_id, project_id=project.project_id
        )
        proposal = db.get(DistillationProposal, rev.proposal_id)

        def approve():
            return _maybe_auto_approve_in_session(
                db,
                project=project,
                actor=actor,
                proposal_id=proposal.proposal_id,
                request_id=feedback.job_id,
                settings=settings,
                ts=datetime.now(UTC),
            )

        assert not approve()
        db.add(
            ProjectEvolutionPolicy(
                project_id="proj_kb", approval_mode="tiered_auto", tier0_auto_enabled=True
            )
        )
        seen = []

        def unavailable(*args, **kwargs):
            seen.append(kwargs)
            raise RuntimeError("unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(evolution_policy, "resolve_effective_approval_mode", unavailable)
            for source in (
                "gaps",
                "correction",
                "coldstart",
                "conversation",
                "b_zone_alignment",
                "evolution",
            ):
                proposal.source = source
                assert not approve()
                assert seen[-1] == dict(
                    proposal_source=source,
                    actor_user_id=owner,
                    revision_id=rev.revision_id,
                    has_topic_disclosure=False,
                    is_evidence_only=False,
                    is_user_correction_claim=source == "correction",
                    risk_level=None,
                )
                assert proposal.status == "pending_review"
        proposal.source = "gaps"
        assert approve()
        assert proposal.status == "approved"
