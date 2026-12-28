"""Recheck leases and optimistic versions after PostgreSQL writers finish waiting."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest
from identity_helpers import seed_user_headers
from sqlalchemy import event, insert, select, text
from test_budget_ledger import _wait_until_blocked
from test_invariant_proofs import (
    _assert_remaining_generations,
    _check_recovery_pairs,
    _recovery_rows,
    _sweep_pairs,
)
from test_job_properties import EPOCH
from test_postgres_projects import pg as pg
from test_postgres_projects import pytestmark as pytestmark
from test_project_pg import BASE, PAYLOAD
from test_synthesis_worker import enqueue

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.builds import worker as builds
from semantica_agent.modules.distillation import evidence_ledger, feedback
from semantica_agent.modules.iam import rbac_usecases as roles
from semantica_agent.modules.iam.models import AuthAuditLog, AuthSession, IamRole
from semantica_agent.modules.iam.usecases import (
    SessionData,
    lock_membership_writes,
    resolve_job_actor,
)
from semantica_agent.modules.jobs import usecases as jobs
from semantica_agent.modules.projects import usecases as projects
from semantica_agent.modules.projects.models import Project, ProjectMember
from semantica_agent.modules.query.execution import Execution, QueryPlan


def test_renewal_never_shortens_a_longer_lease(pg):
    engine = pg[0].app.state.engine
    start = datetime.now(UTC)
    job = jobs.submit_job(engine, jobs.SubmitJobInput(kind="system.noop", dedupe_key="heartbeat"))
    claim = jobs.claim_job(engine, job.job_id, now=start, lease_seconds=120)
    deadline = claim.lease_until
    for elapsed, duration in ((1, 30), (2, 118), (90, 60), (120, 60), (145, 10)):
        now = start + timedelta(seconds=elapsed)
        assert jobs.renew_job_lease(
            engine,
            job.job_id,
            now=now,
            lease_token=claim.lease_token,
            attempt=claim.attempt,
            lease_seconds=duration,
        )
        deadline = max(deadline, now + timedelta(seconds=duration))
        with create_session_factory(engine)() as db:
            assert db.get(jobs.BackgroundJob, job.job_id).lease_until == deadline


@pytest.fixture
def worker(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    state = SimpleNamespace(engine=engine, pids=[], now=datetime.now(UTC))
    normalize = jobs._utc_now
    monkeypatch.setattr(jobs, "_utc_now", lambda value=None: normalize(value or state.now))
    monkeypatch.setattr(builds, "_utc_now", lambda: state.now)

    @event.listens_for(engine, "connect")
    def record_pid(connection, _):
        state.pids.append(connection.info.backend_pid)

    try:
        yield state
    finally:
        engine.dispose()


def _after_iam_write(factory, worker, first, second):
    """Stage an uncommitted write and release it only once the second writer is blocked."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as db:
            lock_membership_writes(db)
            first(db)
            db.flush()
            pending = pool.submit(second)
            # Either shared serialization or a physical write can be the first wait.
            stmt = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
            deadline = monotonic() + 5
            while not worker.pids or not db.scalar(stmt, {"pid": worker.pids[0]}):
                assert monotonic() < deadline and not pending.done()
        return pending.result(timeout=5)


@pytest.mark.parametrize("reader", ["profile", "permission", "job", "scoped_job"])
def test_platform_and_project_permissions_share_one_snapshot(pg, reader):
    client, owner = pg[:2]
    engine = client.app.state.engine
    user, pid = f"user_{reader}", f"scope_{reader}"
    platform, project = f"base_{reader}", f"project_{reader}"
    common = ["knowledge:assets"]
    extended = [*common, "ask:chat"]
    for role, grants in ((platform, extended), (project, common)):
        body = dict(id=role, name=role, permissions=grants)
        assert client.post("/api/v1/iam/roles", json=body).is_success
    headers = seed_user_headers(
        client.app.state.settings, user_id=user, username=user, role_id=platform
    )
    member = dict(user_id=user, role_id=project)
    assert client.post(BASE, json=dict(PAYLOAD, id=pid, initial_members=[member])).is_success

    def permissions():
        if reader == "permission":
            params = dict(project_id=pid, permission=common[0])
            response = client.get("/api/v1/auth/permissions/check", params=params, headers=headers)
            return response.json()["data"]["effective_permissions"]
        if reader == "profile":
            response = client.get("/api/v1/auth/session", headers=headers)
            actor = SessionData.model_validate(response.json()["data"])
        else:
            with create_session_factory(engine)() as db:
                actor = resolve_job_actor(
                    db,
                    user_id=user,
                    job_id=reader,
                    project_id=pid if reader == "scoped_job" else None,
                )
        (binding,) = actor.authorized_projects
        return binding["effective_permissions"]

    swapped = False

    def swap(conn, cursor, statement, params, context, many):
        nonlocal swapped
        if swapped or "iam_users" not in statement or not statement.lstrip().startswith("SELECT"):
            return
        # Neither committed state contains the additional effective permission.
        with create_session_factory(owner).begin() as db:
            a, b = db.get(IamRole, platform), db.get(IamRole, project)
            a.permissions_json, b.permissions_json = b.permissions_json, a.permissions_json
            a.version += 1
            b.version += 1
        swapped = True

    assert permissions() == common
    event.listen(engine, "after_cursor_execute", swap)
    try:
        observed = permissions()
    finally:
        event.remove(engine, "after_cursor_execute", swap)
    assert swapped and permissions() == common
    assert observed == common


@pytest.mark.parametrize("invalidated", ["revoked_at", "expires_at"])
def test_role_creation_revalidates_the_session_after_wait(pg, worker, invalidated):
    client = pg[0]
    factory = create_session_factory(client.app.state.engine)
    uid = f"stale_{invalidated}"
    headers = seed_user_headers(
        client.app.state.settings, user_id=uid, username=uid, role_id="admin"
    )
    actor = SessionData.model_validate(
        client.get("/api/v1/auth/session", headers=headers).json()["data"]
    )

    def invalidate(db):
        setattr(db.get(AuthSession, actor.session_id), invalidated, worker.now)

    body = roles.CreateRoleInput(id=uid, name=uid, permissions=["ask:chat"])
    write = partial(roles.create_role, worker.engine, body, actor=actor, request_id=uid)
    with pytest.raises(AppError) as stale:
        _after_iam_write(factory, worker, invalidate, write)
    assert (stale.value.status_code, stale.value.code) == (401, "AUTH_TOKEN_EXPIRED")
    with factory() as db:
        assert db.get(IamRole, uid) is None
        assert db.scalar(select(AuthAuditLog).filter_by(request_id=uid, outcome="success")) is None


@pytest.mark.parametrize("union_id", ["external_1", "external_2"])
def test_concurrent_pending_registration_preserves_the_first_identity(pg, worker, union_id):
    from test_dingtalk_auth import _dingtalk_settings, _StubDingTalkClient

    from semantica_agent.db.engine import lock_write_scope
    from semantica_agent.modules.iam import dingtalk_usecases as dt
    from semantica_agent.modules.iam.dingtalk import DingTalkProfile
    from semantica_agent.modules.iam.models import IamUser

    app = pg[0].app
    factory = create_session_factory(app.state.engine)
    settings = _dingtalk_settings(app.state.settings)
    profile = DingTalkProfile(union_id=union_id, display_name="同名成员", corp_id="corp_allowed_1")
    start, nonce = dt.start_dingtalk_login(worker.engine, settings, request_id=union_id)
    provider = _StubDingTalkClient({"profile": profile})
    callback = partial(
        dt.complete_dingtalk_callback,
        worker.engine,
        settings,
        provider,
        dt.DingTalkCallbackInput(auth_code="profile", state=start.state),
        bind_nonce=nonce,
        request_id=union_id,
    )

    def register(db):
        lock_write_scope(db, "dingtalk", union_id)
        db.add(
            IamUser(
                user_id=union_id,
                username=union_id,
                display_name="首次登记",
                auth_method="dingtalk",
                status="pending",
                role_id="user",
                dingtalk_union_id=union_id,
                created_at=worker.now,
                updated_at=worker.now,
            )
        )

    result = _after_iam_write(factory, worker, register, callback)
    assert (result.user.user_id, result.user.display_name) == (union_id, profile.display_name)
    assert (
        result.status == "pending" and result.user.permissions == [] and result.access_token is None
    )
    with factory() as db:
        events = select(AuthAuditLog.action).filter_by(request_id=union_id, outcome="pending")
        assert db.scalars(events).all() == ["dingtalk_pending_revisit"]


@pytest.mark.parametrize("operation", ["rename", "retry"])
def test_project_changes_recheck_the_session_after_wait(pg, worker, operation):
    client = pg[0]
    settings = client.app.state.settings
    factory = create_session_factory(client.app.state.engine)
    pid = f"stale_{operation}"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid, name="First")).is_success
    headers = seed_user_headers(settings, user_id=pid, username=pid, role_id="admin")
    actor = SessionData.model_validate(
        client.get("/api/v1/auth/session", headers=headers).json()["data"]
    )

    def invalidate(db):
        db.get(Project, pid, with_for_update=True)
        db.get(AuthSession, actor.session_id).revoked_at = worker.now

    if operation == "retry":
        write = partial(projects.resume_project_provisioning, worker.engine, settings, pid)
    else:
        body = projects.UpdateProjectInput(name="Second")
        write = partial(projects.update_project, worker.engine, pid, body, settings=settings)
    with pytest.raises(AppError) as stale:
        _after_iam_write(factory, worker, invalidate, partial(write, actor=actor, request_id=pid))
    assert (stale.value.status_code, stale.value.code) == (401, "AUTH_TOKEN_EXPIRED")
    with factory() as db:
        assert db.get(Project, pid).name == "First"
        assert db.scalar(select(AuthAuditLog).filter_by(request_id=pid, outcome="success")) is None


@pytest.mark.parametrize("action", ["create", "guarded", "unguarded"])
def test_role_edit_serializes_version_check_with_update(pg, worker, action):
    client = pg[0]
    engine = client.app.state.engine
    factory = create_session_factory(engine)
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    role_id = f"edit_{action}"
    request_id = f"second_{action}"
    payload = roles.CreateRoleInput(id=role_id, name="Second", permissions=["ask:chat"])
    if action == "create":
        second = partial(
            roles.create_role, worker.engine, payload, actor=actor, request_id=request_id
        )
    else:
        original = payload.model_copy(update={"name": "Original"})
        roles.create_role(engine, original, actor=actor, request_id="original")
        update = roles.UpdateRoleInput(
            name="Second", expected_version=1 if action == "guarded" else None
        )
        second = partial(
            roles.update_role, worker.engine, role_id, update, actor=actor, request_id=request_id
        )

    def first(db):
        if action == "create":
            db.add(
                IamRole(
                    role_id=role_id,
                    name="First",
                    description="",
                    permissions_json='["ask:chat"]',
                    is_builtin=False,
                    enabled=True,
                    version=1,
                    created_at=worker.now,
                    updated_at=worker.now,
                )
            )
        else:
            row = db.get(IamRole, role_id, with_for_update=True)
            row.name, row.version = "First", 2

    if action == "unguarded":
        assert _after_iam_write(factory, worker, first, second).version == 3
    else:
        with pytest.raises(AppError) as conflict:
            _after_iam_write(factory, worker, first, second)
        assert (conflict.value.status_code, conflict.value.code) == (409, "CONFLICT")
        if action == "guarded":
            assert conflict.value.data["current_version"] == 2
            assert conflict.value.data["role"]["name"] == "First"
    with factory() as db:
        row = db.get(IamRole, role_id)
        expected = {"create": ("First", 1), "guarded": ("First", 2), "unguarded": ("Second", 3)}
        assert (row.name, row.version) == expected[action]
        audits = select(AuthAuditLog.action).filter_by(request_id=request_id, outcome="success")
        assert db.scalars(audits).all() == (["role_updated"] if action == "unguarded" else [])


@pytest.mark.parametrize("project_id", ["p0", "p" + "0" * 31])
def test_concurrent_project_creation_reports_the_existing_id(pg, worker, project_id):
    client = pg[0]
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    factory = create_session_factory(client.app.state.engine)
    payload = projects.CreateProjectInput(**dict(PAYLOAD, id=project_id))

    def first(db):
        db.add(
            Project(
                project_id=payload.id,
                name="First",
                project_type=payload.type,
                status="provisioning",
                provision_state_json="{}",
                owner_token="own_first",
                created_by=actor.user.user_id,
                created_at=worker.now,
                updated_at=worker.now,
            )
        )

    second = partial(
        projects.create_project,
        worker.engine,
        payload,
        actor=actor,
        request_id="second_project",
        settings=client.app.state.settings,
    )
    try:
        with pytest.raises(AppError) as conflict:
            _after_iam_write(factory, worker, first, second)
        assert (conflict.value.status_code, conflict.value.code) == (409, "PROJECT_ID_CONFLICT")
        with factory() as db:
            row = db.get(Project, payload.id)
            assert (row.owner_token, row.name, row.status) == ("own_first", "First", "provisioning")
            assert db.scalar(select(AuthAuditLog).filter_by(request_id="second_project")) is None
    finally:
        with factory.begin() as db:
            row = db.get(Project, payload.id)
            if row and row.owner_token == "own_first":
                db.delete(row)


@pytest.mark.parametrize("action", ["archive", "grant", "replace"])
def test_project_writes_recheck_status_and_manager_after_wait(pg, worker, action):
    client, _, _, _, target = pg
    factory = create_session_factory(client.app.state.engine)
    pid, rid, uid = f"project_{action}", f"role_{action}", f"manager_{action}"
    role = dict(id=rid, name="Manager", permissions=["iam:grant_users", "ask:chat"])
    assert client.post("/api/v1/iam/roles", json=role).is_success
    headers = seed_user_headers(
        client.app.state.settings, user_id=uid, username=uid, role_id="maintainer"
    )
    manager = dict(user_id=uid, role_id=rid)
    assert client.post(BASE, json=dict(PAYLOAD, id=pid, initial_members=[manager])).is_success
    if action == "archive":
        headers = {}
    actor = SessionData.model_validate(
        client.get("/api/v1/auth/session", headers=headers).json()["data"]
    )
    version = client.get(f"{BASE}/{pid}/members", headers=headers).json()["data"]["members_version"]
    user = dict(user_id=target, role_id="user")
    if action == "grant":
        payload = roles.GrantUserAccessInput(**user, authorized_projects=[pid])
        write = partial(roles.grant_user_access, worker.engine, payload)
    else:
        payload = projects.UpdateProjectMembersInput(
            expected_version=version, members=[manager, user]
        )
        write = partial(projects.update_project_members, worker.engine, pid, payload)

    def first(db):
        if action == "archive":
            project = db.get(Project, pid)
            project.status, project.archived_at = "archived", worker.now
        else:
            # A role edit does not change the project's membership version.
            row = db.get(IamRole, rid)
            row.permissions_json = '["ask:chat"]'
            row.version += 1

    request_id = f"after_{action}"
    second = partial(write, actor=actor, request_id=request_id)
    with pytest.raises(AppError) as blocked:
        _after_iam_write(factory, worker, first, second)
    expected = (409, "PROJECT_ARCHIVED") if action == "archive" else (403, "IAM_PERMISSION_DENIED")
    assert (blocked.value.status_code, blocked.value.code) == expected
    with factory() as db:
        assert db.get(Project, pid).members_version == version
        assert db.get(ProjectMember, (pid, uid)).role_id == rid
        assert db.get(ProjectMember, (pid, target)) is None
        audits = select(AuthAuditLog).filter_by(request_id=request_id, outcome="success")
        assert db.scalar(audits) is None


@pytest.mark.parametrize("path", ["订单", "订单/口径/子表"])
def test_folder_creation_observes_archiving_while_waiting_for_the_project(pg, worker, path):
    from semantica_agent.modules.documents import usecases as documents

    client = pg[0]
    factory = create_session_factory(client.app.state.engine)
    pid = f"archive_folder_{len(path)}"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid)).is_success
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])

    def archive(db):
        project = db.get(Project, pid)
        project.status, project.archived_at = "archived", worker.now

    write = partial(
        documents.create_zone_a_folder,
        worker.engine,
        pid,
        documents.CreateFolderInput(folder_path=path),
        actor=actor,
        request_id=pid,
    )
    with pytest.raises(AppError) as blocked:
        _after_iam_write(factory, worker, archive, write)
    assert blocked.value.code == "PROJECT_ARCHIVED_READ_ONLY"
    with factory() as db:
        assert db.scalar(select(documents.ZoneAFolder).filter_by(project_id=pid)) is None
        assert db.scalar(select(AuthAuditLog).filter_by(request_id=pid)) is None


def _upload_document(client, pid):
    assert client.post(BASE, json=dict(PAYLOAD, id=pid)).is_success
    url = f"/api/v1/knowledge/{pid}/zone-a"
    files = [("files", ("example.md", "# 月结\n业务口径".encode(), "text/markdown"))]
    uploaded = client.post(url + "/documents", files=files)
    uploaded.raise_for_status()
    (doc,) = uploaded.json()["data"]["items"]
    return url, doc


def test_imported_documents_do_not_rescan_versions_and_tasks_per_hit(pg, monkeypatch):
    """Measure reads before PostgreSQL's statistics cover the latest import."""
    from contextlib import nullcontext

    from semantica_agent.modules.documents import usecases as documents

    client, owner, _, _, uid = pg
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    n = 1024

    def seed(db, pid):
        client.post(BASE, json=dict(PAYLOAD, id=pid)).raise_for_status()
        common = dict(project_id=pid, created_by=uid, created_at=EPOCH)
        keys = [f"{pid}_{i:04}" for i in range(n)]
        docs = insert(documents.ZoneADocument).values(
            **common, file_format="markdown", latest_version_number=1, updated_at=EPOCH
        )
        versions = insert(documents.ZoneADocumentVersion).values(
            **common,
            file_format="markdown",
            version_number=1,
            parser_version="v1",
            file_size_bytes=9,
            content_sha256="0" * 64,
            normalized_text="A类 ΟΣ",
            lines_json="[]",
            sections_json="[]",
        )
        tasks = insert(documents.ZoneAMigrationTask).values(**common, updated_at=EPOCH)
        db.execute(
            docs,
            [
                dict(
                    doc_id=k,
                    title=k,
                    filename=k + ".md",
                    latest_version_id="v" + k,
                    latest_task_id="t" + k,
                )
                for k in keys
            ],
        )
        db.execute(versions, [dict(doc_id=k, version_id="v" + k) for k in keys])
        db.execute(
            tasks, [dict(doc_id=k, version_id="v" + k, task_id="t" + k, dedupe_key=k) for k in keys]
        )
        return keys

    reads = text("""
        SELECT relname, seq_tup_read + idx_tup_fetch FROM pg_stat_xact_user_tables
        WHERE relname IN ('zone_a_document_versions', 'zone_a_migration_tasks')
    """)
    with create_session_factory(owner)() as db:
        prior = seed(db, "prior_tree")
        db.execute(
            text("ANALYZE zone_a_documents, zone_a_document_versions, zone_a_migration_tasks")
        )
        keys = seed(db, "new_tree")
        # Broken cross-project pointers must not supply either a body or a review.
        stray = db.get(documents.ZoneADocument, keys[850])
        stray.latest_version_id, stray.latest_task_id = "v" + prior[0], "t" + prior[0]
        foreign = db.get(documents.ZoneAMigrationTask, stray.latest_task_id)
        foreign.verification_payload_json = '{"partial_quarantine":true}'
        db.flush()
        # Keep the import invisible to autovacuum and use this transaction's own counters.
        monkeypatch.setattr(documents, "read_snapshot", lambda *_: nullcontext(db))
        for q in ("a类", "ος", ""):
            before = dict(db.execute(reads).all())
            data = documents.get_zone_a_tree(
                owner, "new_tree", actor=actor, search=q, page_size=100, page=9
            )
            expected = [k for k in keys if not q or k != stray.doc_id]
            assert data.total == len(expected)
            assert [item.doc_id for item in data.items] == expected[800:900]
            assert len(before) == 2
            for table, value in db.execute(reads):
                # Leave room for alternate plans, but reject a full rescan on every hit.
                assert value - before[table] < 16 * n, table


def test_document_tree_matches_python_substrings_and_exact_folder_segments(pg):
    from semantica_agent.modules.documents.models import ZoneADocument, ZoneADocumentVersion

    client, owner = pg[:2]
    pid = "pg_tree_substrings"
    url, uploaded = _upload_document(client, pid)
    paths = ("", "Ab%_", "Ab%_/子", "ab%_", "Ab%_2", "Ab00", "Ab%_/子/次")
    rows = []
    with create_session_factory(owner).begin() as db:
        for i, path in enumerate(paths):
            if not i:
                entry = uploaded
            else:
                files = [("files", (f"{i}.md", f"record {i}".encode(), "text/markdown"))]
                result = client.post(url + "/documents", data=dict(folder_path=path), files=files)
                result.raise_for_status()
                (entry,) = result.json()["data"]["items"]
            doc = db.get(ZoneADocument, entry["doc_id"])
            version = db.get(ZoneADocumentVersion, doc.latest_version_id)
            doc.updated_at = EPOCH
            doc.migration_status = "failed" if i % 2 else "synced"
            doc.title = "月末"
            version.normalized_text = "订单İK ΟΣ" if i % 2 else "A类\\%_"
            if i == 6:
                doc.latest_version_id = None
            body = version.normalized_text if doc.latest_version_id else ""
            value = "\n".join([doc.filename, doc.title, path, body]).lower()
            rows.append((doc.doc_id, path, doc.migration_status, value))
    rows.sort()
    for query in (
        "",
        "月末",
        "  a类 ",
        "末\nab",
        "子\nA",
        "i\u0307",
        "\u0307k",
        "i",
        "k",
        "ik",
        "单i",
        "ος",
        "\\%_",
        "\0",
    ):
        for folder, status, page in (
            ("", "", 1),
            ("Ab%_", "", 2),
            ("Ab%_", "synced", 1),
            ("", "failed", 10**30),
            ("", "bad\0status", 1),
        ):
            params = dict(search=query, folder_path=folder, status=status, page=page, page_size=1)
            response = client.get(url + "/tree", params=params)
            response.raise_for_status()
            data = response.json()["data"]
            hits = [
                (uid, path)
                for uid, path, state, text in rows
                if (not status or status == state) and query.strip().lower() in text
            ]
            selected = [
                uid
                for uid, path in hits
                if not folder or path == folder or path.startswith(folder + "/")
            ]
            assert data["status_counts"]["all"] == len(rows)
            assert data["total"] == data["total_pages"] == len(selected)
            assert [item["doc_id"] for item in data["items"]] == selected[page - 1 : page]
            for node in data["folders"]:
                assert node["matching_count"] == sum(
                    path.split("/")[0] == node["path"] for _, path in hits
                )
    detail = url + "/documents/" + uploaded["doc_id"]
    missing = client.get(detail, params={"version_id": "missing\0version"})
    assert missing.status_code == 404 and missing.json()["code"] == "DOC_VERSION_NOT_FOUND"


@pytest.mark.parametrize("flag", ["is_frozen", "is_deprecated"])
def test_document_flags_return_the_version_written_by_this_request(pg, flag):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.documents import usecases as documents

    client, owner = pg[:2]
    engine = client.app.state.engine
    pid = f"flags_{flag}"
    url, doc = _upload_document(client, pid)
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    changed = False

    def revert(db):
        nonlocal changed
        if db.get_bind() is engine and not changed:
            with create_session_factory(owner).begin() as writer:
                row = writer.get(documents.ZoneADocument, doc["doc_id"])
                assert getattr(row, flag)
                setattr(row, flag, False)
            changed = True

    event.listen(Session, "after_commit", revert)
    try:
        written = documents.update_zone_a_document_flags(
            engine,
            pid,
            doc["doc_id"],
            documents.UpdateDocumentFlagsInput(**{flag: True}),
            actor=actor,
            request_id=pid,
        )
    finally:
        event.remove(Session, "after_commit", revert)
    (latest,) = client.get(url + "/tree").json()["data"]["items"]
    assert changed and not latest[flag]
    assert getattr(written, flag) and written.migration_status == latest["migration_status"]


@pytest.mark.parametrize("search", ["", "口径"])
def test_document_page_shares_one_snapshot_with_its_review_summary(pg, search):
    import json

    from semantica_agent.modules.documents.models import ZoneADocument, ZoneAMigrationTask

    client, owner = pg[:2]
    engine = client.app.state.engine
    url, doc = _upload_document(client, f"review_page_{len(search)}")
    source = dict(section_id="s", source_id="a", code="SCOPE_DRIFT", start_line=2, end_line=2)
    payload = json.dumps(dict(partial_quarantine=True, quarantined_sources=[source]))
    changed = False

    def review(conn, cursor, statement, *args):
        nonlocal changed
        if not changed and "FROM zone_a_documents" in statement:
            with create_session_factory(owner).begin() as db:
                db.get(ZoneADocument, doc["doc_id"]).migration_status = "verify_warning"
                db.get(ZoneAMigrationTask, doc["task_id"]).verification_payload_json = payload
            changed = True

    def page():
        data = client.get(url + "/tree", params=dict(search=search)).json()["data"]
        (item,) = data["items"]
        return item["migration_status"], item["quarantined_count"]

    initial = page()
    event.listen(engine, "after_cursor_execute", review)
    try:
        observed = page()
    finally:
        event.remove(engine, "after_cursor_execute", review)
    assert changed and page() == ("verify_warning", 1)
    assert observed == initial and initial[1] == 0


@pytest.mark.parametrize("seeded", [False, True], ids=["first-open", "existing"])
def test_pull_overview_is_one_committed_configuration(pg, seeded):
    from semantica_agent.modules.warehouse import usecases as warehouse

    client, owner = pg[:2]
    engine, settings = client.app.state.engine, client.app.state.settings
    pid = f"pull_overview_{int(seeded)}"
    client.post(
        BASE, json=dict(PAYLOAD, id=pid, name="initial", type="warehouse")
    ).raise_for_status()
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    changed = False

    def overview():
        view = warehouse.get_dtb_pull_overview(engine, settings, pid, actor=actor)
        return view.project_name, view.config.max_deletions

    def replace(conn, cursor, statement, *args):
        nonlocal changed
        table = "projects" if seeded else "dtb_pull_configs"
        if not changed and f"FROM {table}" in statement:
            with create_session_factory(owner).begin() as db:
                db.get(Project, pid).name = "updated"
                config = warehouse._ensure_default_config(
                    db, pid, settings=settings, ts=datetime.now(UTC)
                )
                config.max_deletions = 12
            changed = True

    if seeded:
        assert overview() == ("initial", 0)
    event.listen(engine, "after_cursor_execute", replace)
    try:
        observed = overview()
    finally:
        event.remove(engine, "after_cursor_execute", replace)
    assert changed and overview() == ("updated", 12)
    assert observed == (("initial", 0) if seeded else ("updated", 12))


@pytest.mark.parametrize("view", ["files", "entities", "commits"])
def test_catalog_head_and_contents_never_mix_reviewed_revisions(pg, view):
    from native_air import ONTOLOGY, air_docs, reviewed

    from semantica_agent.modules.semantics import usecases as catalog

    client = pg[0]
    engine = client.app.state.engine
    pid = f"catalog_{view}"
    client.post(BASE, json=dict(PAYLOAD, id=pid)).raise_for_status()
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    original = air_docs()[ONTOLOGY]
    reviewed(client, pid, {ONTOLOGY: original})
    read, params = {
        "files": (catalog.get_zone_c_files, dict(path=ONTOLOGY)),
        "entities": (catalog.get_zone_c_entities, dict(entity_ref="concept:air__carrier_code")),
        "commits": (catalog.list_zone_c_commits, {}),
    }[view]
    changed = False

    def revise(conn, cursor, statement, *args):
        nonlocal changed
        if not changed and "FROM projects" in statement:
            changed = True
            updated = original.replace("航司二字码", "航司编码")
            reviewed(client, pid, {ONTOLOGY: updated}, "update")

    initial = read(engine, pid, actor=actor, **params)
    event.listen(engine, "after_cursor_execute", revise)
    try:
        observed = read(engine, pid, actor=actor, **params)
    finally:
        event.remove(engine, "after_cursor_execute", revise)
    assert changed and read(engine, pid, actor=actor, **params) != initial
    assert observed == initial


@pytest.mark.parametrize("ack", ["accepted", "refused", "lost"])
@pytest.mark.parametrize("state", ["succeeded", "failed", "needs_reconcile", "pending_dispatch"])
def test_two_dispatches_cannot_overwrite_a_fast_consumer(pg, worker, ack, state):
    engine = pg[0].app.state.engine
    payload = jobs.SubmitJobInput(kind="system.noop", dedupe_key=f"dispatch_{state}_{ack}")
    jid = jobs.submit_job(engine, payload).job_id
    outcome = jobs.JobExecutionOutcome(
        status={"needs_reconcile": "unknown_external", "pending_dispatch": "failed"}.get(
            state, state
        ),
        retryable=state == "pending_dispatch",
        effect={},
    )
    delivered = []

    def deliver(job_id):
        delivered.append(job_id)
        jobs.run_claimed_job(worker.engine, job_id, handlers={payload.kind: lambda _: outcome})

    reserved_dispatched_at = []

    def delayed(job_id):
        # A second dispatcher loses the reservation while the worker can already consume.
        reserved_dispatched_at.append(jobs.get_job_detail(engine, job_id).dispatched_at_utc)
        assert not jobs.dispatch_pending_job(worker.engine, job_id, deliver)
        deliver(job_id)
        if ack == "lost":
            raise ConnectionError
        return ack == "accepted"

    if ack == "lost":
        with pytest.raises(ConnectionError):
            jobs.dispatch_pending_job(engine, jid, delayed)
    else:
        assert jobs.dispatch_pending_job(engine, jid, delayed) is (ack == "accepted")
    assert delivered == [jid]
    after = jobs.get_job_detail(engine, jid)
    assert (after.state, after.attempt) == (state, 1)
    assert reserved_dispatched_at == [after.dispatched_at_utc]
    assert after.dispatched_at_utc is not None
    assert after.business_effect_count == int(state == "succeeded")
    if state == "pending_dispatch":
        assert jobs.run_claimed_job(engine, jid) == "succeeded"
        after = jobs.get_job_detail(engine, jid)
        assert (after.attempt, after.business_effect_count) == (2, 1)
    assert jobs.run_claimed_job(engine, jid) == "not_claimed"
    assert jobs.get_job_detail(engine, jid) == after


def test_synthesis_exhaustion_rolls_back_when_a_renewal_wins(pg, worker):
    client = pg[0]
    engine, settings = client.app.state.engine, client.app.state.settings
    factory = create_session_factory(engine)
    rid, jid = enqueue((engine, settings, factory), max_attempts=1)
    with factory.begin() as db:
        run = db.get(evidence_ledger.Run, rid)
        run.frozen = dict(run.frozen, project_type="warehouse")
        run.usage = {"calls": 4}
        sibling = evidence_ledger.create(
            db,
            user_id=run.user_id,
            task_id=run.task_id,
            frozen=run.frozen,
            target="收入",
            source=run.source,
        )
        sibling.phase = "merged"
    claim = jobs.claim_job(engine, jid)
    later = claim.lease_until + timedelta(seconds=30)

    def sweep(now):
        return jobs.scan_and_recover_jobs(
            worker.engine, pytest.fail, job_filter=jobs.BackgroundJob.job_id == jid, now=now
        ).marked_failed

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as db:
            holder = [db.scalar(text("SELECT pg_backend_pid()"))]
            db.get(jobs.BackgroundJob, jid, with_for_update=True).lease_until = later
            db.flush()
            pending = pool.submit(sweep, claim.lease_until)
            _wait_until_blocked(factory, holder, "transactionid", pending, "exhaust", worker.pids)
        assert pending.result(timeout=5) == 0
    barriers = select(jobs.BackgroundJob).filter_by(
        project_id="p", kind="synthesis", state="pending_dispatch"
    )
    with factory() as db:
        run = db.get(evidence_ledger.Run, rid)
        assert (run.phase, run.version, run.blocker) == ("queued", 1, None)
        assert db.scalar(barriers) is None
    assert sweep(later) == 1
    assert sweep(later) == 0
    with factory() as db:
        run = db.get(evidence_ledger.Run, rid)
        assert (run.phase, run.version, run.usage) == ("blocked", 2, {"calls": 4})
        assert run.blocker and db.get(evidence_ledger.Run, sibling.run_id).phase == "merged"
        barrier = db.scalars(barriers).one()
        assert jobs._safe_json_loads(barrier.payload_json) == dict(
            run_id=sibling.run_id, barrier_task_id=run.task_id
        )


def test_recovery_rechecks_the_exact_scanned_pairs_after_lock_wait(pg, worker):
    engine = pg[0].app.state.engine
    _check_recovery_pairs(engine)
    rows, flags = _recovery_rows()
    factory = create_session_factory(engine)
    with factory.begin() as db:
        db.execute(insert(jobs.BackgroundJob), rows)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as db:
            holder = [db.scalar(text("SELECT pg_backend_pid()"))]
            for row, (replaced, renewed, moved) in zip(rows[:-1], flags, strict=True):
                target = db.get(jobs.BackgroundJob, row["job_id"], with_for_update=True)
                target.attempt += replaced
                if renewed:
                    target.lease_until = EPOCH + timedelta(seconds=1)
                if moved:
                    target.user_id = "other"
            db.flush()
            pending = pool.submit(_sweep_pairs, worker.engine)
            _wait_until_blocked(factory, holder, "transactionid", pending, "scan", worker.pids)
        _assert_remaining_generations(worker.engine, pending.result(timeout=5))


def test_exhaustion_projects_only_unfinished_queries_and_open_feedback(pg, worker):
    engine = worker.engine
    factory = create_session_factory(engine)
    pid, uid, now = "exhaust", pg[4], worker.now
    queries = ("queued", "submitting", "polling", "unknown", "completed", "failed")
    drafts = ("open", "RESOLVED", "UNRESOLVED", "BUDGET_EXHAUSTED")
    scope = dict(project_id=pid, user_id=uid, slot="exhaust", release_id="r")
    with factory.begin() as db:
        db.add(QueryPlan(**scope, selected_refs=[]))
        for status in queries:
            payload = jobs.SubmitJobInput(
                project_id=pid,
                kind="query.execute",
                dedupe_key=status,
                max_attempts=1,
                payload={"query_exec_id": status},
            )
            job = jobs.submit_job_in_session(db, payload, user_id=uid)
            db.add(
                Execution(
                    **scope,
                    query_exec_id=status,
                    job_id=job.job_id,
                    version=status,
                    status=status,
                    validation={},
                    credential_digest="digest",
                    origin_request_id=f"origin_{status}",
                    error_code="existing" if status in ("failed", "unknown") else None,
                    created_at=now,
                    updated_at=now,
                )
            )
        for status in drafts:
            item = feedback.Feedback(
                item_id=status,
                project_id=pid,
                scope_key=status,
                release_id="r",
                channel="gaps",
                trigger_count=1,
                details={},
                created_at=now,
            )
            feedback.enqueue(db, item, uid)
            item.status = status
            db.add(item)
    project = jobs.BackgroundJob.project_id == pid
    with factory() as db:
        ids = db.scalars(select(jobs.BackgroundJob.job_id).where(project)).all()
    for key in ids:
        assert jobs.claim_job(engine, key, now=now)
    for delta, expected in ((-1, 0), (0, len(queries) + len(drafts)), (1, 0)):
        summary = jobs.scan_and_recover_jobs(
            engine,
            pytest.fail,
            job_filter=project,
            now=now + timedelta(seconds=30, microseconds=delta),
        )
        assert summary.marked_failed == expected
    with factory() as db:
        for job in db.scalars(select(jobs.BackgroundJob).where(project)):
            assert (job.state, job.error_code) == ("failed", "MAX_ATTEMPTS_EXCEEDED")
            assert job.lease_until is job.lease_token is None
        audits = select(AuthAuditLog).filter_by(project_id=pid, action="query_fail")
        events = [(r.target_id, r.request_id, r.outcome) for r in db.scalars(audits)]
        assert sorted(events) == [
            ("polling", "origin_polling", "failed"),
            ("queued", "origin_queued", "failed"),
            ("submitting", "origin_submitting", "unknown"),
        ]
        for status in queries:
            row = db.get(Execution, status)
            if status == "submitting":
                assert (row.status, row.error_code) == ("unknown", "QUERY_SUBMIT_UNKNOWN")
            elif status in ("queued", "polling"):
                assert (row.status, row.error_code) == ("failed", "QUERY_RECOVERY_EXHAUSTED")
            else:
                assert (row.status, row.error_code) == (
                    status,
                    None if status == "completed" else "existing",
                )
        for status in drafts:
            assert db.get(feedback.Feedback, status).status == (
                "SOURCE_UNAVAILABLE" if status == "open" else status
            )


@pytest.mark.parametrize("dispatch", [True, False])
@pytest.mark.parametrize("delay", [1, 31])
def test_claim_starts_the_lease_after_the_row_wait(pg, worker, dispatch, delay):
    engine = pg[0].app.state.engine
    factory = create_session_factory(engine)
    payload = jobs.SubmitJobInput(kind="system.noop", dedupe_key=f"claim:{dispatch}:{delay}")
    jid = jobs.submit_job(engine, payload).job_id
    received = []

    def handler(claim):
        received.append(claim)
        return jobs.JobExecutionOutcome(status="succeeded")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as db:
            holder = [db.scalar(text("SELECT pg_backend_pid()"))]
            db.get(jobs.BackgroundJob, jid, with_for_update=True)
            if dispatch:
                pending = pool.submit(
                    jobs.run_claimed_job,
                    worker.engine,
                    jid,
                    handlers={payload.kind: handler},
                    now_fn=lambda: worker.now,
                )
            else:
                pending = pool.submit(jobs.claim_job, worker.engine, jid)
            _wait_until_blocked(factory, holder, "transactionid", pending, "claim", worker.pids)
            worker.now += timedelta(seconds=delay)
        result = pending.result(timeout=5)
    if dispatch:
        assert result == "succeeded"
    (claim,) = received if dispatch else [result]
    assert claim.lease_until == worker.now + timedelta(seconds=30)


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize(
    "action", ["renew", "fail", "complete", "publish", "succeeded", "failed", "unknown_external"]
)
def test_writes_require_live_lease_after_row_wait(pg, worker, action, offset):
    engine = pg[0].app.state.engine
    factory = create_session_factory(engine)
    ready, finish = Event(), Event()

    def wait_for_lock():
        ready.set()
        assert finish.wait(timeout=15)

    def handler(_):
        wait_for_lock()
        return jobs.JobExecutionOutcome(status=action, effect={})

    direct = {
        "renew": (jobs.renew_job_lease, {}, "running"),
        "fail": (jobs.fail_job, dict(error_code="STOP", error_message="wait"), "failed"),
        "complete": (jobs.complete_job, dict(result_payload={}, effect_payload={}), "succeeded"),
    }

    def write():
        if action in ("succeeded", "failed", "unknown_external"):
            return jobs.run_claimed_job(
                worker.engine, jid, handlers={"system.noop": handler}, now_fn=lambda: worker.now
            )
        claim = jobs.claim_job(worker.engine, jid)
        wait_for_lock()
        if action == "publish":
            try:
                with create_session_factory(worker.engine).begin() as db:
                    builds._fence(db, claim, state="succeeded", lease_token=None, lease_until=None)
            except AppError as exc:
                assert exc.code == "BUILD_LEASE_LOST"
                return "stale_lease_rejected"
            return "succeeded"
        change, kwargs, _ = direct[action]
        return change(
            worker.engine, jid, lease_token=claim.lease_token, attempt=claim.attempt, **kwargs
        )

    kind = "s07_build" if action == "publish" else "system.noop"
    payload = jobs.SubmitJobInput(kind=kind, dedupe_key=f"{action}:{offset}")
    jid = jobs.submit_job(engine, payload).job_id
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(write)
        assert ready.wait(timeout=5)
        before = jobs.get_job_detail(engine, jid)
        with factory.begin() as db:
            holder = [db.scalar(text("SELECT pg_backend_pid()"))]
            row = db.get(jobs.BackgroundJob, jid, with_for_update=True)
            worker.now = row.lease_until - timedelta(seconds=1)
            finish.set()
            _wait_until_blocked(factory, holder, "transactionid", pending, action, worker.pids)
            worker.now = row.lease_until + timedelta(microseconds=offset)
        result = pending.result(timeout=5)
    after = jobs.get_job_detail(engine, jid)
    if offset >= 0:
        assert after == before
        assert result == (False if action in direct else "stale_lease_rejected")
    else:
        state = {"unknown_external": "needs_reconcile", "publish": "succeeded"}.get(action, action)
        assert after.state == (direct[action][2] if action in direct else state)
        assert result == (True if action in direct else state)
        assert after.business_effect_count == int(action in ("complete", "succeeded"))
