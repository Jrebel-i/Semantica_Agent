"""Real PostgreSQL only. Launch a disposable, private Unix-socket server, never use a caller DSN."""

import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import column, create_engine, select, text, update
from sqlalchemy import table as sql_table
from sqlalchemy.exc import DBAPIError
from test_project_pg import BASE, PAYLOAD
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.migrate import run_migrations
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.jobs.models import BackgroundJob

pytestmark = pytest.mark.skipif(
    not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL tools"
)


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    with pytest.MonkeyPatch.context() as env:
        for key in list(os.environ):
            if key.startswith("PG"):
                env.delenv(key)
        yield from _sandbox(tmp_path_factory)


def _sandbox(tmp_path_factory):
    root = tmp_path_factory.mktemp("pg")
    tools = Path(os.environ["SEMANTICA_TEST_PG_BIN"]).resolve(strict=True)

    def run(binary, *args):
        subprocess.run([tools / binary, *args], check=True, cwd=root, capture_output=True)

    run(
        "initdb",
        "-D",
        "data",
        "--no-locale",
        "-E",
        "UTF8",
        "--auth-host=reject",
        "--auth-local=trust",
    )
    run(
        "pg_ctl",
        "-D",
        "data",
        "-l",
        "server.log",
        "-o",
        f"-k {root} -c listen_addresses=''",
        "start",
    )

    def url(role):
        return f"postgresql+psycopg://{role}@/sandbox?host={root}"

    try:
        run(
            "psql",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            str(root),
            "-d",
            "postgres",
            "-c",
            "CREATE ROLE migration LOGIN; CREATE ROLE semantica_runtime LOGIN; "
            "CREATE ROLE semantica_builder LOGIN",
            "-c",
            "CREATE DATABASE sandbox OWNER migration",
        )
        run(
            "psql",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            str(root),
            "-d",
            "sandbox",
            "-c",
            "CREATE EXTENSION pg_trgm; CREATE EXTENSION vector",
        )
        from alembic import command

        from semantica_agent.db.migrate import build_alembic_config

        admin = create_engine(url("migration"))
        with admin.connect() as db:
            assert db.scalar(text("SELECT inet_server_addr() IS NULL"))
        command.upgrade(build_alembic_config(url("migration")), "0058_synthesis_tasks")
        run_migrations(url("migration"))
        run_migrations(url("migration"))
        with admin.begin() as db:
            db.exec_driver_sql(
                "GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES "
                "IN SCHEMA public TO semantica_runtime"
            )
            db.exec_driver_sql("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO semantica_runtime")
            # Public business grants precede search-grants.sql in the isolated deployment.
            db.exec_driver_sql("""
                GRANT SELECT ON public.projects, public.project_members, public.iam_users,
                    public.iam_roles, public.background_jobs, public.knowledge_builds,
                    public.knowledge_current, public.knowledge_disables, public.zone_a_documents,
                    public.zone_a_document_versions, public.zone_a_snapshot_events,
                    public.dtb_pull_configs, public.dtb_pull_batches, public.zone_b_table_snapshots,
                    public.infra_services, public.zone_c_commits, public.zone_c_files,
                    public.zone_c_entities, public.zone_c_commit_runs, public.alembic_version
                TO semantica_builder
            """)
            db.exec_driver_sql(
                Path(__file__).parents[2].joinpath("deploy/postgres/search-grants.sql").read_text()
            )
        settings = Settings(
            app_env="test", database_url=url("semantica_runtime"), zone_c_git_root=root / "git"
        )
        headers, user, uid = _setup_admin_and_member(settings)
        with TestClient(create_app(settings), headers=headers) as client:
            yield client, admin, url, user, uid
        admin.dispose()
    finally:
        run("pg_ctl", "-D", "data", "-m", "immediate", "stop")


@pytest.fixture
def evolution_pg(pg):
    from contextlib import ExitStack

    client, admin, url, _, _ = pg
    with ExitStack() as stack:
        engines = []
        for role in ("semantica_runtime", "semantica_builder"):
            engine = create_engine(url(role), pool_size=2, max_overflow=0)
            stack.callback(engine.dispose)
            engines.append(engine)
        yield client, admin, *engines


def test_evolution_roles_scope_and_savepoint(evolution_pg):
    from sqlalchemy.orm import Session

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.evolution_models import (
        ProjectEvolutionPolicy,
        ZoneBGrainDeclaration,
    )
    from semantica_agent.modules.distillation.evolution_policy import (
        resolve_effective_approval_mode,
    )
    from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope, authorize_scope

    client, admin, runtime, builder = evolution_pg
    left, right = "evo_left", "evo_right"
    for pid in (left, right):
        assert client.post(BASE, json={**PAYLOAD, "id": pid}).is_success
    with admin.begin() as db:
        owner = db.scalar(text("SELECT created_by FROM projects WHERE project_id='evo_left'"))
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM pg_class WHERE "
                    "relnamespace='semantica_evolution'::regnamespace AND relkind='r' "
                    "AND relname IN ('zone_b_grain_declarations', 'project_evolution_policies', "
                    "'project_daily_budgets') AND relrowsecurity AND relforcerowsecurity"
                )
            )
            == 3
        )
        assert set(
            db.scalars(
                text("""SELECT column_name FROM information_schema.column_privileges
            WHERE table_schema='semantica_evolution' AND grantee='semantica_builder'
            AND privilege_type='SELECT' AND table_name='zone_b_grain_declarations'""")
            )
        ) == {
            "project_id",
            "declaration_id",
            "batch_id",
            "table_fqn",
            "scope_hash",
            "schema_core_hash",
            "grain_digest",
            "state",
            "version",
        }

    def bind(db, pid, action="read", uid=owner):
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action=action)

    def search(db, pid):
        authorize_scope(
            db,
            user_id=owner,
            project_id=pid,
            release_id="pinned",
            permission="ask:chat",
            building=False,
        )

    for pid in (left, right):
        with Session(runtime) as db, db.begin():
            assert not db.scalars(select(ProjectEvolutionPolicy)).all()
            for uid, action in (
                (None, "read"),
                ("usr_member_only_1", "read"),
                (owner, "unknown"),
                (owner, "build"),
            ):
                with pytest.raises(AppError):
                    bind(db, pid, action, uid)
            bind(db, pid, "write")
            db.add(ProjectEvolutionPolicy(project_id=pid))
            db.add(
                ZoneBGrainDeclaration(
                    declaration_id=pid,
                    project_id=pid,
                    batch_id="batch",
                    table_fqn="db.s.a",
                    scope_hash="scope",
                    schema_core_hash="schema",
                    grain_columns_json="[]",
                    grain_digest="grain",
                    state="CONFIRMED",
                    confirmed_by_user_id=owner,
                    confirmed_at=datetime.now(UTC),
                )
            )
            db.flush()
            assert db.scalars(select(ProjectEvolutionPolicy.project_id)).all() == [pid]
            with pytest.raises(AppError):
                search(db, right if pid == left else left)
        with Session(builder) as db, db.begin():
            assert not db.scalars(select(ZoneBGrainDeclaration.project_id)).all()
            with pytest.raises(AppError):
                bind(db, pid)
            bind(db, pid, "build")
            assert db.scalars(select(ZoneBGrainDeclaration.project_id)).all() == [pid]
            for stmt in (
                select(ZoneBGrainDeclaration.business_meaning),
                select(ProjectEvolutionPolicy),
                text("SELECT * FROM semantica_evolution.project_daily_budgets"),
            ):
                with pytest.raises(DBAPIError), db.begin_nested():
                    db.execute(stmt)
    with Session(runtime) as db, db.begin():
        search(db, left)
        db.execute(text("SELECT set_config('semantica.retiring','pinned',true)"))
        bind(db, left)
        with pytest.raises(AppError):
            bind(db, right)
        assert db.execute(
            text(
                "SELECT current_setting('semantica.release_id'),"
                "current_setting('semantica.retiring')"
            )
        ).one() == ("pinned", "pinned")
        with pytest.raises(DBAPIError), db.begin_nested():
            db.execute(
                text(
                    "UPDATE semantica_evolution.project_evolution_policies SET project_id='outside'"
                )
            )
    with Session(runtime) as db, db.begin():
        with pytest.raises(AppError):
            bind(db, "evo_missing")
    with admin.begin() as db:
        db.execute(text("UPDATE projects SET status='archived' WHERE project_id='evo_right'"))
    with Session(runtime) as db, db.begin():
        with pytest.raises(AppError):
            bind(db, right)
    with admin.begin() as db:
        db.execute(text("UPDATE projects SET status='active' WHERE project_id='evo_right'"))
        db.execute(
            text(
                "REVOKE SELECT ON semantica_evolution.project_evolution_policies "
                "FROM semantica_runtime"
            )
        )
    try:
        with Session(runtime) as db, db.begin():
            assert resolve_effective_approval_mode(
                db,
                Settings(distillation_require_manual_approval=False),
                left,
                actor_user_id=owner,
                revision_id="rev",
                proposal_source="gaps",
                risk_level="L0",
                has_topic_disclosure=False,
                is_user_correction_claim=False,
                is_evidence_only=False,
            ) == (False, "manual_all")
            assert db.scalar(text("SELECT 1")) == 1
    finally:
        with admin.begin() as db:
            db.execute(
                text(
                    "GRANT SELECT ON semantica_evolution.project_evolution_policies "
                    "TO semantica_runtime"
                )
            )


def test_evolution_ask_only_and_recall_cannot_cross_projects(evolution_pg):
    from sqlalchemy.orm import Session

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.evolution_models import ProjectEvolutionPolicy
    from semantica_agent.modules.evaluation.models import bind_recall
    from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope, authorize_scope

    client, admin, runtime, _ = evolution_pg
    pid, other = "evo_ask", "evo_recall"
    uid = "usr_member_only_1"
    for key in (pid, other):
        assert client.post(
            BASE,
            json={**PAYLOAD, "id": key, "initial_members": [dict(user_id=uid, role_id="user")]},
        ).is_success
    with admin.connect() as db:
        owner = db.scalar(text("SELECT created_by FROM projects WHERE project_id='evo_ask'"))
    with Session(runtime) as db, db.begin():
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="write")
        db.add(ProjectEvolutionPolicy(project_id=pid, daily_llm_call_budget=0))
        db.flush()
        with pytest.raises(AppError):
            bind_recall(db, other, "other", "postgresql")
        assert db.scalar(select(ProjectEvolutionPolicy.daily_llm_call_budget)) == 0
    with Session(runtime) as db, db.begin():
        authorize_scope(
            db, user_id=uid, project_id=pid, release_id="pin", permission="ask:chat", building=False
        )
        with pytest.raises(AppError):
            authorize_evolution_scope(db, project_id=pid, actor_user_id=uid)
        assert not db.scalars(select(ProjectEvolutionPolicy)).all()
        assert (
            db.execute(
                text(
                    "UPDATE semantica_evolution.project_evolution_policies "
                    "SET daily_llm_call_budget=200"
                )
            ).rowcount
            == 0
        )
        with pytest.raises(DBAPIError), db.begin_nested():
            db.execute(
                text(
                    "INSERT INTO semantica_evolution.project_daily_budgets"
                    "(project_id,budget_date,updated_at) VALUES ('evo_ask','today',now())"
                )
            )
        with pytest.raises(AppError):
            bind_recall(db, other, "wrong", "postgresql")
        assert db.scalar(text("SELECT current_setting('semantica.release_id')")) == "pin"
    with Session(runtime) as db, db.begin():
        bind_recall(db, pid, "recall", "postgresql")
        with pytest.raises(AppError):
            authorize_evolution_scope(db, project_id=other, actor_user_id=owner)
        assert not db.scalars(select(ProjectEvolutionPolicy)).all()
        assert db.scalar(text("SELECT current_setting('semantica.release_id')")) == "recall"


def test_evolution_drift_blocks_authorization_and_reservation(evolution_pg):
    from sqlalchemy.orm import Session

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.evolution_models import (
        ProjectDailyBudget,
        ProjectEvolutionPolicy,
    )
    from semantica_agent.modules.distillation.evolution_policy import reserve_project_budget
    from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope

    client, admin, runtime, _ = evolution_pg
    pid = "evo_drift"
    assert client.post(BASE, json={**PAYLOAD, "id": pid}).is_success
    table = "semantica_evolution.project_evolution_policies"
    with admin.begin() as db:
        owner = db.scalar(text("SELECT created_by FROM projects WHERE project_id='evo_drift'"))
        using, check = db.execute(
            text("""
          SELECT qual,with_check FROM pg_policies WHERE schemaname='semantica_evolution'
          AND tablename='project_evolution_policies' AND policyname='evolution_project_scope'
        """)
        ).one()
    with Session(runtime) as db, db.begin():
        authorize_evolution_scope(db, project_id=pid, actor_user_id=owner, action="write")
        db.add(ProjectEvolutionPolicy(project_id=pid, daily_llm_call_budget=0))
    policy = f"POLICY evolution_project_scope ON {table}"
    for change, restore in (
        (f"DROP {policy}", f"CREATE {policy} USING ({using}) WITH CHECK ({check})"),
        (f"CREATE POLICY rogue ON {table} USING (true)", f"DROP POLICY rogue ON {table}"),
        (f"ALTER {policy} USING (true)", f"ALTER {policy} USING ({using})"),
        (f"ALTER {policy} WITH CHECK (true)", f"ALTER {policy} WITH CHECK ({check})"),
        (
            f"GRANT DELETE ON {table} TO semantica_runtime",
            f"REVOKE DELETE ON {table} FROM semantica_runtime",
        ),
        (
            f"GRANT SELECT (project_id) ON {table} TO semantica_builder",
            f"REVOKE SELECT (project_id) ON {table} FROM semantica_builder",
        ),
    ):
        with admin.begin() as db:
            db.exec_driver_sql(change)
        try:
            with Session(runtime) as db, db.begin():
                with pytest.raises(AppError):
                    authorize_evolution_scope(db, project_id=pid, actor_user_id=owner)
                with pytest.raises(AppError):
                    reserve_project_budget(db, pid, actor_user_id=owner)
                assert db.scalar(text("SELECT 1")) == 1
        finally:
            with admin.begin() as db:
                db.exec_driver_sql(restore)
        with Session(runtime) as db, db.begin():
            assert reserve_project_budget(db, pid, actor_user_id=owner) is None
            assert not db.scalars(select(ProjectDailyBudget)).all()


def test_evolution_concurrent_budget_and_first_policy(evolution_pg):
    from threading import Barrier, Event

    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation.evolution_models import (
        ProjectDailyBudget,
        ProjectEvolutionPolicy,
    )
    from semantica_agent.modules.distillation.evolution_policy import (
        mark_budget_unknown,
        reserve_project_budget,
        settle_project_budget,
    )
    from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope

    client, admin, runtime, _ = evolution_pg
    pid = "evo_budget"
    assert client.post(BASE, json={**PAYLOAD, "id": pid}).is_success
    with admin.begin() as db:
        owner = db.scalar(text("SELECT created_by FROM projects WHERE project_id='evo_budget'"))
    ready = Barrier(2)

    def compete(calls=1):
        with Session(runtime) as db, db.begin():
            ready.wait(timeout=15)
            return reserve_project_budget(db, pid, actor_user_id=owner, calls=calls)

    started = Event()
    release_policy = Event()
    pids: dict[str, int] = {}

    def first_policy():
        with Session(runtime) as db, db.begin():
            pids["policy"] = db.scalar(text("SELECT pg_backend_pid()"))
            authorize_evolution_scope(db, actor_user_id=owner, project_id=pid, action="write")
            db.add(ProjectEvolutionPolicy(project_id=pid, daily_llm_call_budget=11))
            db.flush()
            started.set()
            assert release_policy.wait(timeout=15)

    def compete_unbarriered(calls=1):
        with Session(runtime) as db, db.begin():
            pids["contender"] = db.scalar(text("SELECT pg_backend_pid()"))
            return reserve_project_budget(db, pid, actor_user_id=owner, calls=calls)

    with ThreadPoolExecutor(2) as pool:
        policy = pool.submit(first_policy)
        assert started.wait(timeout=15)
        contender = pool.submit(compete_unbarriered, 2)
        import time

        deadline = time.monotonic() + 10
        blocked = False
        while time.monotonic() < deadline:
            if "contender" in pids:
                with admin.connect() as conn:
                    blocked = bool(
                        conn.scalar(
                            text("SELECT :blocker = ANY(pg_blocking_pids(:waiter))"),
                            {"blocker": pids["policy"], "waiter": pids["contender"]},
                        )
                    )
                if blocked:
                    break
            time.sleep(0.02)
        assert blocked, "contender must be specifically blocked by first_policy's PID"
        assert not contender.done()
        release_policy.set()
        # Two calls would fit the unconfigured default, but not the new policy.
        assert contender.result(timeout=30) is None
        policy.result()
        with Session(runtime) as db, db.begin():
            ticket = reserve_project_budget(db, pid, actor_user_id=owner)
            assert ticket
            assert mark_budget_unknown(db, pid, actor_user_id=owner, reservation=ticket)
            assert not mark_budget_unknown(db, pid, actor_user_id=owner, reservation=ticket)
            assert settle_project_budget(db, pid, actor_user_id=owner, reservation=ticket)
            assert not settle_project_budget(db, pid, actor_user_id=owner, reservation=ticket)
            db.get(ProjectEvolutionPolicy, pid).daily_llm_call_budget = 12
        results = [pool.submit(compete) for _ in range(2)]
        assert sum(bool(f.result(timeout=30)) for f in results) == 1
    with Session(runtime) as db, db.begin():
        assert reserve_project_budget(db, pid, actor_user_id=owner, is_p0=True, calls=10)
        assert not reserve_project_budget(db, pid, actor_user_id=owner, is_p0=True)
        row = db.scalars(select(ProjectDailyBudget)).one()
        assert (row.settled_calls, row.reserved_calls, row.unknown_calls) == (1, 11, 0)


def test_evolution_guarded_downgrade(tmp_path_factory, monkeypatch):
    from contextlib import closing

    from alembic import command
    from sqlalchemy.orm import Session

    from semantica_agent.db.migrate import build_alembic_config
    from semantica_agent.modules.distillation.evolution_models import ProjectEvolutionPolicy
    from semantica_agent.modules.distillation.feedback import Feedback, Mention
    from semantica_agent.modules.evaluation.models import Ticket, Transfer
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope

    for key in list(os.environ):
        if key.startswith("PG"):
            monkeypatch.delenv(key, raising=False)
    with closing(_sandbox(tmp_path_factory)) as sandbox:
        client, admin, url, _, _ = next(sandbox)
        pid = "evo_guard"
        assert client.post(BASE, json={**PAYLOAD, "id": pid}).is_success
        cfg = build_alembic_config(url("migration"))
        old = "0064_user_directory"
        now = datetime.now(UTC)
        with Session(client.app.state.engine) as db, db.begin():
            owner = db.scalar(text("SELECT created_by FROM projects WHERE project_id='evo_guard'"))
            db.add(
                BackgroundJob(
                    job_id="j",
                    project_id=pid,
                    kind="feedback.draft",
                    dedupe_key="i",
                    state="succeeded",
                    user_id=owner,
                    input_version="1",
                    payload_json="{}",
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                Ticket(
                    ticket_id="t",
                    project_id=pid,
                    release_id="r",
                    backend="postgresql",
                    question="question",
                    clarification="",
                    references=[],
                    created_at=now,
                    message_id="m",
                    voter_id=owner,
                    voter="owner",
                    tables=[],
                    status="approved",
                )
            )
            db.flush()
            db.add(
                Feedback(
                    item_id="i",
                    project_id=pid,
                    channel="correction",
                    scope_key="s",
                    release_id="r",
                    job_id="j",
                    status="open",
                    trigger_count=1,
                    details={},
                    created_at=now,
                )
            )
            db.flush()
            db.add(
                Mention(
                    fingerprint="f",
                    item_id="i",
                    user_id=owner,
                    source_ref="m",
                    fields={},
                    created_at=now,
                )
            )
            db.add(
                Transfer(
                    transfer_id="x",
                    ticket_id="t",
                    project_id=pid,
                    kind="evolution",
                    status="pending",
                    created_by=owner,
                    created_at=now,
                )
            )
        for model, key, field, value in (
            (Mention, "f", "receipt_id", "receipt"),
            (Mention, "f", "personal_disposition", "adopted"),
            (Mention, "f", "adopted_release_id", "r"),
            (Feedback, "i", "budget_epoch", -1),
            (Feedback, "i", "content_version", 0),
            (Feedback, "i", "budget_epoch", 1),
            (Feedback, "i", "content_version", 2),
            (Transfer, "x", "feedback_id", "i"),
        ):
            with Session(client.app.state.engine) as db, db.begin():
                row = db.get(model, key)
                previous = getattr(row, field)
                setattr(row, field, value)
            with pytest.raises(RuntimeError, match=model.__tablename__):
                command.downgrade(cfg, old)
            with Session(client.app.state.engine) as db, db.begin():
                row = db.get(model, key)
                assert getattr(row, field) == value
                setattr(row, field, previous)
        command.downgrade(cfg, old)
        command.upgrade(cfg, "head")
        command.stamp(cfg, old)
        command.upgrade(cfg, "head")
        with Session(client.app.state.engine) as db, db.begin():
            authorize_evolution_scope(db, actor_user_id=owner, project_id=pid, action="write")
            db.add(ProjectEvolutionPolicy(project_id=pid))
        with pytest.raises(RuntimeError, match="project_evolution_policies"):
            command.downgrade(cfg, old)
        with admin.connect() as db:
            assert db.scalar(
                text(
                    "SELECT relforcerowsecurity FROM pg_class "
                    "WHERE oid='semantica_evolution.project_evolution_policies'::regclass"
                )
            )


def test_migrated_schema_preserves_mapped_guarantees(pg):
    from sqlalchemy import inspect
    from test_migrations import assert_mapped_schema

    assert_mapped_schema(pg[1])
    schema = inspect(pg[1])
    primary = schema.get_multi_pk_constraint(schema="semantica_search")
    foreign = schema.get_multi_foreign_keys(schema="semantica_search")
    # An all() check alone would pass after dropping an entire table or a second FK.
    parents = {
        "projects": {"public.projects"},
        "releases": {"projects", "public.knowledge_builds"},
        "release_holders": {"releases", "knowledge_candidates"},
        "knowledge_candidates": {"projects", "public.knowledge_builds"},
        "knowledge_search_cards": {"projects"},
        "knowledge_embeddings": {"knowledge_search_cards"},
        "knowledge_release_items": {"knowledge_candidates", "knowledge_embeddings"},
        "knowledge_dim_values": {"knowledge_release_items"},
        "zone_c_approved_join_proofs": {"knowledge_release_items"},
    }
    assert primary.keys() == foreign.keys() == {("semantica_search", t) for t in parents}
    for table, key in primary.items():
        assert "project_id" in key["constrained_columns"], table
        expected = parents[table[1]]
        for ref in foreign[table]:
            pairs = zip(ref["constrained_columns"], ref["referred_columns"], strict=True)
            assert ("project_id", "project_id") in pairs, (table, ref)
            schema_name = ref["referred_schema"] or "public"
            parent = f"{schema_name}.{ref['referred_table']}"
            expected.remove(parent.removeprefix("semantica_search."))
        assert not expected, (table, expected)


@pytest.mark.parametrize(
    ("table", "columns", "statement"),
    [
        (
            "zone_a_migration_tasks",
            {"project_id", "status", "doc_id", "version_id", "stage"},
            "SELECT doc_id, version_id, stage FROM public.zone_a_migration_tasks "
            "WHERE project_id = 'probe' AND status IN ('pending', 'migrating')",
        ),
        (
            "distillation_decisions",
            {
                "decision_id",
                "project_id",
                "action",
                "evidence_sha256",
                "proposal_id",
                "revision",
                "reviewer_user_id",
                "manifest_sha256",
                "base_c_commit",
            },
            "SELECT decision_id FROM public.distillation_decisions "
            "WHERE project_id = 'probe' AND action = 'revoke_join' AND evidence_sha256 = 'probe'",
        ),
        (
            "distillation_revisions",
            {
                "project_id",
                "proposal_id",
                "revision",
                "evidence_sha256",
                "manifest_sha256",
                "base_c_commit",
            },
            "SELECT evidence_sha256 FROM public.distillation_revisions LIMIT 0",
        ),
    ],
)
def test_builder_can_check_publication_blockers_but_not_read_or_change_other_data(
    pg, table, columns, statement
):
    _, _, url, *_ = pg
    builder = create_engine(url("semantica_builder"))
    try:
        with builder.connect() as db:
            if table == "zone_a_migration_tasks":
                from semantica_agent.modules.builds.document_policy import pending_migrations

                assert pending_migrations(db, "probe") == 0
            else:
                from semantica_agent.modules.distillation.approved_evidence import approvals

                assert approvals(db, "probe") == []
            db.exec_driver_sql(statement).all()
            privileges = db.execute(
                text("""
                    SELECT column_name, privilege_type
                    FROM information_schema.column_privileges
                    WHERE table_schema = 'public' AND table_name = :table
                      AND grantee IN (current_user, 'PUBLIC')
                """),
                {"table": table},
            )
            assert set(privileges) == {(column, "SELECT") for column in columns}
            # #20, #111, #124. Check every physical column, including effective
            # rights inherited indirectly. A projection must not imply table access.
            effective = db.execute(
                text("""
                    SELECT a.attname, p.kind, has_column_privilege(c.oid, a.attnum, p.kind)
                    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
                    CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES')) p(kind)
                    WHERE c.relnamespace = 'public'::regnamespace AND c.relname = :table
                      AND a.attnum > 0 AND NOT a.attisdropped
                """),
                {"table": table},
            ).all()
            assert columns < {name for name, _, _ in effective}
            for name, privilege, allowed in effective:
                assert allowed == (name in columns and privilege == "SELECT"), (name, privilege)
            target = sql_table(table, column("project_id"), schema="public")
            for forbidden in (
                select(text("*")).select_from(target).limit(0),
                update(target).values(project_id="probe").where(False),
            ):
                with pytest.raises(DBAPIError) as exc, db.begin_nested():
                    db.execute(forbidden)
                assert exc.value.orig.sqlstate == "42501"
    finally:
        builder.dispose()


@pytest.mark.parametrize("workers", [1, 2, 5])
def test_pg_provisioning_ownership_and_retry(pg, workers):
    client, admin, _, member, _ = pg
    pid = "pg_one" if workers == 2 else f"pg_one_{workers}"
    project = BASE + "/" + pid
    resume = project + "/provision/retry"
    payload = {"id": pid, "name": "隔离验收", "type": "knowledge_only"}
    with admin.begin() as db:
        db.exec_driver_sql("ALTER TABLE semantica_search.projects NO FORCE ROW LEVEL SECURITY")
    try:
        response = client.post(BASE, json=payload)
        assert response.status_code == 502
        assert response.json()["code"] == "PROJECT_PG_CHECK_FAILED"
        for _ in range(workers - 1):
            assert client.post(resume).json()["code"] == "PROJECT_PG_CHECK_FAILED"
        item = next(
            row for row in client.get(BASE).json()["data"]["items"] if row["project_id"] == pid
        )
        assert item["status"] == "init_failed"
        assert item["provision_state"] == {"postgresql": "failed"}
        assert item["storage_backend"] == "postgresql"
        assert {"neo4j_db", "milvus_collection"}.isdisjoint(item)
        assert client.get(project + "/warehouse-overview").status_code == 409
        assert client.post(resume, headers=member).status_code == 403
        event = dict(project_id=pid, category="note", title="blocked", detail="blocked")
        assert client.post("/api/v1/system/events", json=event).status_code == 409
        with admin.connect() as db:
            owner = db.scalar(
                text("SELECT owner_token FROM projects WHERE project_id=:id"), {"id": pid}
            )
            assert not db.scalar(
                text("SELECT count(*) FROM semantica_search.projects WHERE project_id=:id"),
                {"id": pid},
            )
    finally:
        with admin.begin() as db:
            db.exec_driver_sql("ALTER TABLE semantica_search.projects FORCE ROW LEVEL SECURITY")

    with ThreadPoolExecutor(workers) as pool:
        retries = list(pool.map(lambda _: client.post(resume), range(workers)))
    retries.append(client.post(resume))
    for retry in retries:
        assert retry.is_success, retry.text
        result = retry.json()["data"]
        assert result["status"] == "active" and result["provision_state"] == {"postgresql": "done"}
    with client.app.state.engine.begin() as db:
        db.execute(text("SELECT set_config('semantica.project_id',:id,true)"), {"id": pid})
        assert db.scalars(
            text("SELECT owner_token FROM semantica_search.projects WHERE project_id=:id"),
            {"id": pid},
        ).all() == [owner]
        assert (
            db.scalar(
                text(
                    "SELECT count(*) FROM auth_audit_logs WHERE project_id=:id "
                    "AND action='project_provision_resumed'"
                ),
                {"id": pid},
            )
            == 1
        )
    build = client.post(
        f"/api/v1/builds/{pid}/jobs", json={"mode": "full", "trigger_reason": "test"}
    )
    assert build.json()["code"] == "BUILD_INPUT_INVALID"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid)).status_code == 409
    assert client.patch(project, json={"status": "archived"}).is_success
    assert client.post(resume).json()["code"] == "PROJECT_ARCHIVED"
    with admin.begin() as db:
        db.execute(
            text("UPDATE projects SET owner_token='wrong' WHERE project_id=:id"), {"id": pid}
        )
    restored = client.patch(project, json={"status": "active"})
    assert restored.status_code == 409 and restored.json()["code"] == "PROJECT_PG_OWNER_CONFLICT"


def test_real_rls_pooled_scope_cache_revocation_and_release_boundary(pg):

    from sqlalchemy.orm import Session

    from semantica_agent.core.errors import AppError
    from semantica_agent.db.pg_scope_v1 import protect_table
    from semantica_agent.modules.projects.pg_scope import search_transaction

    client, admin, url, _, uid = pg
    with admin.begin() as db:
        db.exec_driver_sql(
            "CREATE TABLE semantica_search.cache(project_id text, k text, "
            "PRIMARY KEY(project_id,k))"
        )
        protect_table(db, "cache", release_bound=False)
        db.exec_driver_sql("GRANT SELECT,INSERT ON semantica_search.cache TO semantica_builder")
    for pid in ("pg_left", "pg_right"):
        response = client.post(
            BASE,
            json={**PAYLOAD, "id": pid, "initial_members": [{"user_id": uid, "role_id": "user"}]},
        )
        assert response.is_success, response.text
    with Session(admin) as s, s.begin():
        owner = s.scalar(text("SELECT created_by FROM projects WHERE project_id='pg_left'"))
        for pid, rid in (("pg_left", "l1"), ("pg_right", "r1"), ("pg_right", "r2")):
            _release(s, pid, rid, owner)
    reader = create_engine(url("semantica_runtime"), pool_size=1, max_overflow=0)
    writer = create_engine(url("semantica_builder"), pool_size=1, max_overflow=0)

    def scope(pid, rid, write=False):
        return search_transaction(
            writer if write else reader,
            user_id=owner if write else uid,
            project_id=pid,
            release_id=rid,
            permission="builds:manage" if write else "ask:chat",
        )

    try:
        for pid, rid in (("pg_left", "l1"), ("pg_right", "r1"), ("pg_right", "r2")):
            with scope(pid, rid, True) as s:
                s.execute(
                    text("INSERT INTO semantica_search.releases VALUES (:pid,:rid)"),
                    dict(pid=pid, rid=rid),
                )
                s.execute(
                    text(
                        "INSERT INTO semantica_search.cache VALUES (:pid,'shared') "
                        "ON CONFLICT DO NOTHING"
                    ),
                    dict(pid=pid),
                )
                assert s.scalars(text("SELECT project_id FROM semantica_search.cache")).all() == [
                    pid
                ]
        # #100. Alternating absent, foreign, and valid releases on a pool of
        # size one must neither reuse the last good binding nor poison the next.
        for pid, own, foreign in (("pg_left", "l1", "r1"), ("pg_right", "r2", "l1")):
            for missing in ("", foreign, "absent", foreign):
                with pytest.raises(AppError), scope(pid, missing):
                    pytest.fail("An unknown release must not produce a read transaction")
                with scope(pid, own) as s:
                    assert s.execute(text("SELECT * FROM semantica_search.releases")).all() == [
                        (pid, own)
                    ]
        for db in (reader, writer):
            with db.begin() as conn:
                assert not conn.execute(text("SELECT * FROM semantica_search.projects")).all()
                assert not conn.execute(text("SELECT * FROM semantica_search.releases")).all()
            with pytest.raises(DBAPIError) as err, db.begin() as conn:
                conn.execute(text("INSERT INTO semantica_search.releases VALUES ('pg_left','l1')"))
            assert err.value.orig.sqlstate == "42501"
        with pytest.raises(DBAPIError) as err, scope("pg_right", "r2", True) as s:
            s.execute(text("INSERT INTO semantica_search.releases VALUES ('pg_right','r1')"))
        assert err.value.orig.sqlstate == "42501"
        with pytest.raises(DBAPIError) as err, scope("pg_left", "l1", True) as s:
            s.execute(text("INSERT INTO semantica_search.cache VALUES ('pg_right','forbidden')"))
        assert err.value.orig.sqlstate == "42501"
        with pytest.raises(AppError), scope("pg_left", "unknown", True):
            pytest.fail("unknown release")
        with pytest.raises(AppError), scope("pg_left", "r1", True):
            pytest.fail("wrong project")
        with pytest.raises(DBAPIError), scope("pg_left", "l1") as s:
            s.execute(text("SELECT * FROM semantica_search.cache"))
        with pytest.raises(RuntimeError), scope("pg_left", "l1") as s:
            assert s.scalars(text("SELECT release_id FROM semantica_search.releases")).all() == [
                "l1"
            ]
            raise RuntimeError("rollback")
        with scope("pg_right", "r2") as s:
            assert s.scalars(text("SELECT release_id FROM semantica_search.releases")).all() == [
                "r2"
            ]
        with reader.begin() as conn:
            assert not conn.execute(text("SELECT * FROM semantica_search.projects")).all()
        with admin.begin() as db:
            db.execute(
                text("DELETE FROM project_members WHERE project_id='pg_right' AND user_id=:uid"),
                {"uid": uid},
            )
        with pytest.raises(AppError) as denied, scope("pg_right", "r2"):
            pytest.fail("revoked")
        assert denied.value.status_code == 403
    finally:
        writer.dispose()
        reader.dispose()


@pytest.mark.parametrize(
    "grant,revoke",
    [
        (
            "GRANT UPDATE (owner_token) ON semantica_search.projects TO semantica_runtime",
            "REVOKE UPDATE (owner_token) ON semantica_search.projects FROM semantica_runtime",
        ),
        (
            "REVOKE UPDATE (sealed) ON semantica_search.knowledge_candidates "
            "FROM semantica_builder",
            "GRANT UPDATE (sealed) ON semantica_search.knowledge_candidates TO semantica_builder",
        ),
        (
            "CREATE POLICY extra ON semantica_search.releases USING (true)",
            "DROP POLICY extra ON semantica_search.releases",
        ),
    ],
)
def test_preflight_refuses_privilege_drift(pg, grant, revoke):
    client, admin, _, _, _ = pg
    pid = "drift_" + grant.split()[0].lower()
    with admin.begin() as db:
        db.exec_driver_sql(grant)
    try:
        result = client.post(BASE, json={**PAYLOAD, "id": pid})
        assert result.status_code == 502
        assert result.json()["code"] == "PROJECT_PG_CHECK_FAILED"
    finally:
        with admin.begin() as db:
            db.exec_driver_sql(revoke)
    assert client.post(f"{BASE}/{pid}/provision/retry").is_success


def _release(s, pid, rid, owner):
    now = datetime.now(UTC)
    s.add(
        BackgroundJob(
            job_id=rid,
            project_id=pid,
            kind="s07_build",
            dedupe_key=rid,
            state="succeeded",
            user_id=owner,
            input_version=rid,
            payload_json="{}",
            created_at=now,
            updated_at=now,
        )
    )
    s.flush()
    manifest = json.dumps({"id": rid})
    s.add(
        Build(
            storage_backend="postgresql",
            job_id=rid,
            project_id=pid,
            trigger_reason="test",
            release_id=rid,
            c_commit="empty_tree",
            manifest=manifest,
            published_digest=digest(manifest),
            stage="published",
            graph_total=0,
            graph_count=0,
            chunk_total=0,
            chunk_count=0,
        )
    )


def test_pg_runtime_causes_and_withdrawals_are_project_local(pg):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.builds.impacts import active_blocks, cause, impact_snapshot, save
    from semantica_agent.modules.builds.visibility import withdrawals
    from semantica_agent.modules.documents.models import ZoneASnapshotEvent

    client, _, url, _, uid = pg
    reader = create_engine(url("semantica_runtime"), pool_size=1, max_overflow=0)
    ref = "metric:air__gmv"
    view = dict(project_id="impact_a", b_version="b1", evidence={ref: dict(sources=[], payload={})})
    for pid in ("impact_a", "impact_b"):
        assert client.post(BASE, json={**PAYLOAD, "id": pid}).is_success
    try:
        with Session(reader) as db, db.begin():
            _release(db, "impact_a", "impact126", uid)
            db.flush()
            item = cause(view, ref, "business_conflict", "review126")
            save(db, db.get(Build, "impact126"), {item["id"]: item})
            withdrawal = dict(
                project_id="impact_a",
                doc_id="shared",
                kind="withdrawn",
                snapshot_sha256="a" * 64,
                created_at=datetime.now(UTC),
            )
            first = ZoneASnapshotEvent(**withdrawal, version_id="v1")
            db.add(first)
            db.flush()
            older = first.event_id
        for pid in ("impact_b", "impact_a", "impact_b"):
            with Session(reader) as db:
                assert (ref in active_blocks(db, dict(view, project_id=pid), {})) == (
                    pid == "impact_a"
                )
                assert bool(withdrawals(db, pid, {"shared": {"event_id": 0}})) == (
                    pid == "impact_a"
                )
        with impact_snapshot(reader) as db:
            assert not withdrawals(db, "impact_a", {"shared": {"event_id": older}})
            with Session(client.app.state.engine) as writer, writer.begin():
                second = ZoneASnapshotEvent(**withdrawal, version_id="v2")
                writer.add(second)
                writer.flush()
                newer = second.event_id
            for pid in ("impact_a", "impact_b", "impact_a"):
                for cutoff in (older + 1, older - 1, older, 0):
                    docs = {"shared": {"event_id": cutoff}}
                    expected = {"shared": older} if pid == "impact_a" and cutoff < older else {}
                    assert withdrawals(db, pid, docs) == expected
        with impact_snapshot(reader) as db:
            assert withdrawals(db, "impact_a", docs) == {"shared": newer}
    finally:
        reader.dispose()


def _damaged_release(pg, pid, rid):
    from sqlalchemy.orm import Session

    client, _, _, _, uid = pg
    engine = client.app.state.engine
    ref = "metric:air__amount"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid)).is_success
    review = dict(
        proposal_id="p", revision=1, entity_ref=ref, evidence_sha256="e", source_evidence_sha256="s"
    )
    view = dict(
        project_id=pid, b_version=None, evidence={ref: dict(sources=[])}, evidence_manifest=[review]
    )
    with Session(engine) as db, db.begin():
        _release(db, pid, rid, uid)
        db.flush()
        row = db.get(Build, rid)
        row.manifest = json.dumps(view, sort_keys=True, separators=(",", ":"))
        row.published_digest = digest(row.manifest)
    return engine, view, ref


@pytest.mark.parametrize("boundary", ["commit", "close", "rollback", "inner", "outer"])
def test_damage_survives_business_transaction_boundaries(pg, boundary):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.builds.impacts import entries, impacts

    rid = f"damage_{boundary}"
    _, original, ref = _damaged_release(pg, f"tx_{boundary}", rid)
    # Only one connection is available, even when the caller holds the project lock.
    engine = create_engine(pg[2]("semantica_runtime"), pool_size=1, max_overflow=0, pool_timeout=2)
    try:
        with Session(engine) as db:
            transaction = db.begin_nested() if boundary in ("inner", "outer") else db.begin()
            build = db.get(Build, rid)
            build.trigger_reason = "business"
            db.flush()
            view = json.loads(build.manifest)
            (damage,) = impacts(db, view, {ref: [("evidence_damaged", "s")]})[ref]
            # SQL eligibility changes the projection before the caller accepts or rejects it.
            view["evidence"][ref]["sql_eligible"] = False
            if boundary in ("inner", "rollback"):
                transaction.rollback()
            if boundary == "outer":
                transaction.commit()
                db.rollback()
            if boundary in ("inner", "commit"):
                db.commit()
        with Session(engine) as db:
            expected = "business" if boundary == "commit" else "test"
            assert db.get(Build, rid).trigger_reason == expected
            assert set(entries(db, original)) == {damage["id"]}
            assert impacts(db, original, {})[ref] == [damage]
    finally:
        engine.dispose()


def test_impact_snapshot_merges_new_damage_with_a_later_review(pg):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.builds.impacts import (
        cause,
        entries,
        impact_snapshot,
        impacts,
        save,
    )

    rid = "damage"
    engine, view, ref = _damaged_release(pg, "impact_merge", rid)
    with impact_snapshot(engine) as reader:
        for failed in (True, False, True):
            failures = {ref: [("evidence_damaged", "s")]} if failed else {}
            (damage,) = impacts(reader, view, failures)[ref]
            assert damage["cause_code"] == "evidence_damaged"
        with Session(engine) as writer, writer.begin():
            item = cause(view, ref, "business_conflict", "review")
            save(writer, writer.get(Build, rid), {item["id"]: item})
        # This read still sees its original snapshot and its own pending finding only.
        assert entries(reader, view) == {}
        assert impacts(reader, view, {})[ref] == [damage]
    with Session(engine) as db:
        assert set(entries(db, view)) == {item["id"], damage["id"]}


def test_commit_visibility_intersects_every_sealed_release_with_bounded_queries(pg, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds import impacts
    from semantica_agent.modules.builds.models import CurrentRelease

    client, admin, _, _, uid = pg
    engine = client.app.state.engine
    pid = "impact_commit"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid)).is_success
    names = {"stable", "occasional", "missing"}
    assets = {name: SimpleNamespace(kind="knowledge") for name in names}
    assets["not-a-topic"] = SimpleNamespace(kind="metric")
    seen, statements = {}, []
    original = impacts.source_failures

    def inspect(db, view, *, online_recall):
        seen[view["version"]] = online_recall
        return original(db, view, online_recall=online_recall)

    def count(conn, cursor, sql, *args):
        if sql.startswith("SELECT"):
            statements.append(sql)

    def read(commit="head"):
        seen.clear()
        statements.clear()
        with impacts.impact_snapshot(engine) as db:
            return impacts.commit_blocks(db, pid, commit, assets)

    monkeypatch.setattr(impacts, "source_failures", inspect)
    versions = {f"scope_{i}": bool(i % 2) for i in range(8)}
    with Session(admin) as db, db.begin():
        for rid, flag in versions.items():
            _release(db, pid, rid, uid)
            db.flush()
            row = db.get(Build, rid)
            row.c_commit = "other" if rid == "scope_7" else "head"
            row.manifest = json.dumps(
                dict(
                    project_id=pid,
                    version=rid,
                    evidence={},
                    documents={},
                    topics={"stable": {}, "occasional": {}} if flag else {"stable": {}},
                    a_policy={"online_recall": flag},
                )
            )
            row.published_digest = digest(row.manifest)
    assert read("unpublished") == (None, {}, names)
    for current in (None, "scope_7", "scope_0", "scope_1"):
        if current:
            with Session(admin) as db, db.begin():
                db.merge(CurrentRelease(project_id=pid, release_id=current))
        event.listen(engine, "before_cursor_execute", count)
        try:
            selected, blocked, hidden = read()
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert hidden == {"occasional", "missing"} and not blocked
        assert seen == {
            rid: flag and versions.get(current, False)
            for rid, flag in versions.items()
            if rid != "scope_7"
        }
        assert (selected and selected["version"]) == (current if current in seen else None)
        assert len(statements) <= 4
    # Even a noncurrent release still has to pass manifest verification.
    with Session(admin) as db, db.begin():
        db.get(Build, "scope_5").manifest += " "
    with pytest.raises(AppError) as invalid:
        read()
    assert invalid.value.code == "BUILD_BASE_INVALID"


def test_pg_only_upgrade_preserves_registration_and_rejects_other_backends(pg):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    from semantica_agent.db.base import Base
    from semantica_agent.db.migrate import build_alembic_config

    client, admin, *_ = pg
    assert client.post(BASE, json={**PAYLOAD, "id": "pg_upgrade"}).is_success
    scripts = ScriptDirectory.from_config(build_alembic_config())
    revision = scripts.get_revision("0059_pg_only").module
    # Exercise populated-table DDL in a rollback-only transaction on the isolated server.
    with (
        admin.connect() as db,
        Operations.context(MigrationContext.configure(db, opts={"target_metadata": Base.metadata})),
    ):
        owner = db.scalar(text("SELECT owner_token FROM projects WHERE project_id='pg_upgrade'"))
        revision.downgrade()
        db.execute(
            text("""
            UPDATE projects SET provision_state_json=:state WHERE project_id='pg_upgrade'
        """),
            {
                "state": json.dumps(
                    {"postgresql": "done", "graph_db": "pending", "vector_collection": "pending"}
                )
            },
        )
        with db.begin_nested() as savepoint:
            db.exec_driver_sql("""
                UPDATE projects SET storage_backend='legacy', neo4j_db='sda_old',
                    milvus_collection='sda_old_chunks' WHERE project_id='pg_upgrade'
            """)
            with pytest.raises(RuntimeError, match="PostgreSQL"):
                revision.upgrade()
            savepoint.rollback()
        revision.upgrade()
        row = db.execute(
            text("""
            SELECT storage_backend, owner_token, provision_state_json
            FROM projects WHERE project_id='pg_upgrade'
        """)
        ).one()
        assert (row.storage_backend, row.owner_token) == ("postgresql", owner)
        assert json.loads(row.provision_state_json) == {"postgresql": "done"}
        with pytest.raises(DBAPIError, match="ck_projects_storage_backend"):
            db.exec_driver_sql(
                "UPDATE projects SET storage_backend='legacy' WHERE project_id='pg_upgrade'"
            )


def test_service_account_upgrade_and_downgrade_do_not_truncate_existing_ids(pg):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from test_project_mcp import account, initialize, rpc

    from semantica_agent.db.migrate import build_alembic_config

    client, admin, *_ = pg
    pid = "pg_account_upgrade"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid)).is_success
    token, sid = account(client, project=pid)
    url = "/mcp/" + pid
    headers = initialize(client, token, url)
    scripts = ScriptDirectory.from_config(build_alembic_config())
    revision = scripts.get_revision("0063_service_account_pages").module
    directory = scripts.get_revision("0064_user_directory").module
    bind = dict(sid=sid)
    with admin.connect() as db, Operations.context(MigrationContext.configure(db)):
        reference = text("SELECT client_id FROM mcp_service_accounts WHERE sa_id=:sid")
        original = db.scalar(reference, bind)
        users = text("SELECT user_id FROM iam_users ORDER BY created_at DESC, username")
        expected = db.scalars(users).all()
        for _ in range(2):
            directory.downgrade()
            assert not db.scalar(text("SELECT to_regclass('ix_iam_users_directory')"))
            revision.downgrade()
            revision.upgrade()
            revision.upgrade()
            directory.upgrade()
            directory.upgrade()
            ddl = db.scalar(text("SELECT pg_get_indexdef('ix_iam_users_directory'::regclass)"))
            assert "(created_at DESC, username)" in ddl
            assert db.scalars(users).all() == expected
            assert db.scalar(reference, bind) == original
        for length in (129, 133, 149):
            full = "m" * length
            db.execute(
                text("UPDATE mcp_service_accounts SET client_id=:value WHERE sa_id=:sid"),
                dict(bind, value=full),
            )
            with pytest.raises(DBAPIError) as error, db.begin_nested():
                revision.downgrade()
            assert error.value.orig.sqlstate == "22001"
            assert db.scalar(reference, bind) == full
            assert db.scalar(text("SELECT to_regclass('ix_mcp_service_accounts_owner_page')"))
        db.rollback()
    tools = rpc(client, headers, "tools/list", url=url).json()["result"]["tools"]
    assert len(tools) == 11 and tools[-1]["name"] == "get_feedback_status"


@pytest.mark.parametrize("size", [1, 17, 129])
def test_bulk_damage_keeps_approval_owners_and_uses_bounded_ledger_reads(pg, size):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from semantica_agent.modules.builds.impacts import entries, impacts, publication_proofs

    pid = f"damage_many_{size}"
    engine, view, _ = _damaged_release(pg, pid, pid)
    refs = [f"metric:air__m{i}" for i in range(size)]
    # Both digest fields can select the same approval. Preserve order and duplicates.
    records = [
        dict(
            proposal_id=proposal,
            revision=i + 1,
            entity_ref=ref,
            evidence_sha256=proof,
            source_evidence_sha256=source,
        )
        for proposal, proof, source in [
            ("b", "shared", "shared"),
            ("a", "other", "shared"),
            ("b", "shared", "other"),
            ("c", "other", "other"),
        ]
        for i, ref in enumerate(refs)
    ]
    view.update(evidence={ref: dict(sources=[]) for ref in refs}, evidence_manifest=records)
    with Session(engine) as db, db.begin():
        row = db.get(Build, pid)
        row.manifest = json.dumps(view, sort_keys=True, separators=(",", ":"))
        row.published_digest = digest(row.manifest)

    reads = []

    def count_reads(conn, cursor, sql, params, context, many):
        if sql.startswith("SELECT") and "FROM knowledge_disables" in sql:
            reads.append(sql)

    for failed in (refs[::2], refs, list(reversed(refs)), []):
        reads.clear()
        event.listen(engine, "after_cursor_execute", count_reads)
        try:
            with Session(engine) as db, db.begin():
                failures = {ref: [("evidence_damaged", "shared")] for ref in failed}
                report = impacts(db, view, failures)
        finally:
            event.remove(engine, "after_cursor_execute", count_reads)
        assert 1 <= len(reads) <= 3
        assert set(report) == set(failed or refs)
        for ref, (item,) in report.items():
            assert item["approvals"] == [
                [r["proposal_id"], r["revision"]]
                for r in records
                if r["entity_ref"] == ref
                and "shared" in (r["evidence_sha256"], r["source_evidence_sha256"])
            ]
            assert item["ref"] == ref and item["recovery_basis"] is None

    # Evidence omitted or still backed by any old approval cannot recover a cause.
    updated = [
        dict(
            r,
            revision=r["revision"] + size
            if r["revision"] % 3 == 1 or r["proposal_id"] != "a"
            else r["revision"],
        )
        for r in reversed(records)
        if r["revision"] % 3
    ]
    candidate = dict(view, evidence_manifest=updated, evidence_sha256="renewed")
    with Session(engine) as db:
        assert len(entries(db, view)) == size
        publication_proofs(db, view, candidate, {"disabled": {}}, {})
    assert candidate["recovery_proofs"] == {
        report[ref][0]["id"]: dict(definition=report[ref][0]["definition_sha256"], basis="renewed")
        for ref in refs[::3]
    }
