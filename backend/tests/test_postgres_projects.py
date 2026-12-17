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


def test_pg_provisioning_ownership_and_retry(pg):
    client, admin, _, _, _ = pg
    with admin.begin() as db:
        db.exec_driver_sql("ALTER TABLE semantica_search.projects NO FORCE ROW LEVEL SECURITY")
    response = client.post(
        BASE, json={"id": "pg_one", "name": "隔离验收", "type": "knowledge_only"}
    )
    assert response.status_code == 502
    assert response.json()["code"] == "PROJECT_PG_CHECK_FAILED"
    item = next(
        row for row in client.get(BASE).json()["data"]["items"] if row["project_id"] == "pg_one"
    )
    assert item["status"] == "init_failed"
    assert item["provision_state"] == {"postgresql": "failed"}
    assert item["storage_backend"] == "postgresql"
    assert {"neo4j_db", "milvus_collection"}.isdisjoint(item)
    assert client.get(BASE + "/pg_one/warehouse-overview").status_code == 409
    assert (
        client.post(
            "/api/v1/system/events",
            json={
                "project_id": "pg_one",
                "category": "note",
                "title": "blocked",
                "detail": "blocked",
            },
        ).status_code
        == 409
    )
    with admin.begin() as db:
        db.exec_driver_sql("ALTER TABLE semantica_search.projects FORCE ROW LEVEL SECURITY")
    with ThreadPoolExecutor(2) as pool:
        retries = list(pool.map(lambda _: client.post(BASE + "/pg_one/provision/retry"), range(2)))
    assert all(r.is_success for r in retries)
    retry = retries[0]
    build = client.post(
        "/api/v1/builds/pg_one/jobs", json={"mode": "full", "trigger_reason": "test"}
    )
    assert build.json()["code"] == "BUILD_INPUT_INVALID"
    assert retry.is_success, retry.text
    assert retry.json()["data"]["provision_state"]["postgresql"] == "done"
    assert client.post(BASE, json=PAYLOAD).status_code == 409
    assert client.patch(BASE + "/pg_one", json={"status": "archived"}).is_success
    with admin.begin() as db:
        db.exec_driver_sql("UPDATE projects SET owner_token='wrong' WHERE project_id='pg_one'")
    assert client.patch(BASE + "/pg_one", json={"status": "active"}).status_code == 409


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

    from semantica_agent.modules.builds.impacts import active_blocks, cause, save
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
            db.add(
                ZoneASnapshotEvent(
                    project_id="impact_a",
                    doc_id="shared",
                    version_id="v1",
                    kind="withdrawn",
                    snapshot_sha256="a" * 64,
                    created_at=datetime.now(UTC),
                )
            )
        for pid in ("impact_b", "impact_a", "impact_b"):
            with Session(reader) as db:
                assert (ref in active_blocks(db, dict(view, project_id=pid), {})) == (
                    pid == "impact_a"
                )
                assert bool(withdrawals(db, pid, {"shared": {"event_id": 0}})) == (
                    pid == "impact_a"
                )
    finally:
        reader.dispose()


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
