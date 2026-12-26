"""S02 grant, directory, and session properties (including #114, #116, #118)."""

import os
import sqlite3
from datetime import UTC, datetime
from itertools import product

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy.orm import Session
from test_postgres_projects import pg as pg
from test_postgres_projects import pytestmark as pg_only
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app
from semantica_agent.core.errors import AppError
from semantica_agent.modules.iam import rbac_usecases
from semantica_agent.modules.iam.authz import (
    check_grant_bounds,
    compute_effective_project_permissions,
)
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.iam.permissions import ALL_PERMISSIONS
from semantica_agent.modules.iam.rbac_usecases import list_users
from semantica_agent.modules.iam.usecases import SessionData, SessionUser
from semantica_agent.modules.projects.models import ProjectMember


def _manager(projects):
    return SessionData(
        session_id="local",
        expires_at_utc="2030-01-01T00:00:00Z",
        user=SessionUser(
            user_id="manager",
            username="manager",
            display_name="管理员",
            auth_method="dingtalk",
            status="active",
            role_id="maintainer",
            role_name="维护者",
            permissions=["iam:grant_users", "ask:chat"],
        ),
        authorized_projects=[
            {"project_id": pid, "effective_permissions": ["iam:grant_users"] if owns else []}
            for pid, owns in projects
        ],
    )


def test_all_pairs_of_permission_sets_have_the_exact_effective_grants():
    codes = ALL_PERMISSIONS
    assert len(codes) == len(set(codes)) == 9
    roles = [[p for i, p in enumerate(codes) if mask & (1 << i)] for mask in range(1 << len(codes))]
    for platform, project in product(roles, repeat=2):
        expected = (
            platform if "admin:platform" in platform else [p for p in platform if p in project]
        )
        assert compute_effective_project_permissions(platform, project) == expected


project = st.sampled_from(("alpha", "beta", "gamma", "delta"))


@settings(derandomize=True, max_examples=200)
@given(st.lists(st.tuples(project, st.booleans())), st.lists(project))
def test_bulk_grants_match_individual_scope_checks(memberships, requested):
    actor = _manager(memberships)
    # In a malformed snapshot with duplicate entries the first binding wins.
    denied = [
        pid for pid in requested if not next((ok for key, ok in memberships if key == pid), False)
    ]
    kwargs = dict(target_user_id="reader", target_role_permissions=["ask:chat"])
    if denied:
        with pytest.raises(AppError) as exc:
            check_grant_bounds(actor, target_project_ids=requested, **kwargs)
        assert exc.value.code == "IAM_PERMISSION_DENIED" and denied[0] in exc.value.message
    else:
        check_grant_bounds(actor, target_project_ids=requested, **kwargs)


def test_directory_filters_pages_and_redacts_only_unmanaged_memberships(migrated_settings_factory):
    config, _ = migrated_settings_factory()
    admin, _, _ = _setup_admin_and_member(config)
    stamp = datetime(2026, 12, 4, tzinfo=UTC)
    cases = list(product(("active", "pending", "disabled"), ((), ("p1",), ("p2",), ("p2", "p1"))))
    with TestClient(create_app(config), headers=admin) as client:
        for pid in ("p1", "p2"):
            result = client.post("/api/v1/projects", json=dict(id=pid, name=pid, type="warehouse"))
            assert result.status_code == 201
        engine = client.app.state.engine
        with Session(engine) as db, db.begin():
            for i, (status, projects) in enumerate(cases):
                uid = f"staff_{i:02d}"
                db.add(
                    IamUser(
                        user_id=uid,
                        username=uid,
                        display_name=f"Équipe_%{i}",
                        auth_method="dingtalk",
                        role_id="eval_auditor",
                        status=status,
                        created_at=stamp,
                        updated_at=stamp,
                    )
                )
                db.flush()
                for pid in projects:
                    db.add(
                        ProjectMember(
                            project_id=pid,
                            user_id=uid,
                            role_id="eval_auditor",
                            created_at=stamp,
                            updated_at=stamp,
                        )
                    )

        for managed in ([], ["p1"], ["p2", "p1"]):
            actor = _manager([(pid, True) for pid in managed])
            for status, query in product((None, "active", "disabled"), ("", " ÉQUIPE_% ", "%1")):
                expected = [
                    (f"staff_{n:02d}", sorted(set(pids).intersection(managed)))
                    for n, (s, pids) in enumerate(cases)
                    if managed
                    and (s != "disabled" or set(pids).intersection(managed))
                    and (status is None or status == s)
                    and query.lower().strip() in f"équipe_%{n}"
                ]
                got = []
                for page in range(1, len(expected) // 3 + 3):
                    data = list_users(
                        engine,
                        actor=actor,
                        role_id="eval_auditor",
                        status=status,
                        search=query,
                        page=page,
                        page_size=3,
                    )
                    assert data.total == len(expected)
                    assert data.total_pages == (len(expected) + 2) // 3
                    assert len(data.items) <= 3
                    got.extend((u.user_id, u.authorized_projects) for u in data.items)
                assert got == expected


@pytest.mark.parametrize("revoked", ["disabled", "pending"])
def test_grant_and_readmission_are_atomic_even_within_one_second(
    migrated_settings_factory, revoked, monkeypatch
):
    config, path = migrated_settings_factory()
    admin, original, uid = _setup_admin_and_member(config)
    stamp = datetime.now(UTC)
    monkeypatch.setattr(rbac_usecases, "_utc_now", lambda now: stamp)
    with TestClient(create_app(config), raise_server_exceptions=False) as client:
        url = "/api/v1/auth/session"
        assert client.get(url, headers=original).status_code == 200
        # Reject each of the three writes in turn. The others must roll back,
        # including revocation if recording the grant fails at the end.
        with sqlite3.connect(path, isolation_level=None) as db:
            for trigger in (
                "BEFORE UPDATE OF revoked_at ON auth_sessions",
                "BEFORE UPDATE OF status ON iam_users",
                "BEFORE INSERT ON auth_audit_logs WHEN NEW.action='user_grant_updated'",
            ):
                db.execute(
                    f"CREATE TRIGGER fail_grant {trigger} "
                    "BEGIN SELECT RAISE(ABORT, 'interrupted grant'); END"
                )
                response = client.post(
                    "/api/v1/iam/dingtalk-grants",
                    headers=admin,
                    json=dict(user_id=uid, status=revoked, role_id="user"),
                )
                assert response.is_server_error
                db.execute("DROP TRIGGER fail_grant")
                assert client.get(url, headers=original).status_code == 200
        for state in (revoked, "active", "active", revoked, "active"):
            result = client.post(
                "/api/v1/iam/dingtalk-grants",
                headers=admin,
                json=dict(user_id=uid, status=state, role_id="user", authorized_projects=[]),
            )
            assert result.status_code == 200 and result.json()["data"]["status"] == state
            assert client.get(url, headers=original).status_code == 401
            for kind in ("events", "jobs"):
                response = client.get(f"/api/v1/system/{kind}", headers=original)
                assert response.status_code == 401
                assert response.json()["request_id"] == response.headers["x-request-id"]
                assert response.json()["trace_id"] == response.headers["x-langfuse-trace-id"]


def test_only_changed_bindings_increment_their_project_version(migrated_settings_factory):
    """#118/#141. Retry, reordering and duplicates leave unchanged memberships alone."""
    config, _ = migrated_settings_factory()
    admin, _, uid = _setup_admin_and_member(config)
    with TestClient(create_app(config), headers=admin) as client:
        projects = ("alpha", "beta", "gamma")
        endpoint = "/api/v1/projects"
        for pid in projects:
            result = client.post(endpoint, json=dict(id=pid, name=pid, type="knowledge_only"))
            assert result.status_code == 201

        def versions():
            rows = client.get(endpoint).json()["data"]["items"]
            return {row["project_id"]: row["members_version"] for row in rows}

        expected, old = versions(), {}
        for mask, status in product(range(8), ("active", "active", "disabled", "active")):
            selected = [p for i, p in enumerate(projects) if mask & (1 << i)]
            role = "user" if mask % 2 else "eval_auditor"
            current = dict.fromkeys(selected, role) if status == "active" else {}
            response = client.post(
                "/api/v1/iam/dingtalk-grants",
                json=dict(
                    user_id=uid,
                    role_id=role,
                    status=status,
                    expected_memberships=old,
                    authorized_projects=selected[::-1] + selected,
                ),
            )
            response.raise_for_status()
            assert response.json()["data"]["authorized_projects"] == sorted(current)
            for pid in projects:
                expected[pid] += old.get(pid) != current.get(pid)
            assert versions() == expected
            old = current


def test_membership_batches_keep_order_atomicity_and_version(migrated_settings_factory):
    config, _ = migrated_settings_factory()
    admin, _, uid = _setup_admin_and_member(config)
    with TestClient(create_app(config), headers=admin) as client:
        stamp = datetime.now(UTC)
        with Session(client.app.state.engine) as db, db.begin():
            db.add_all(
                IamUser(
                    user_id=f"p{i}",
                    username=f"p{i}",
                    display_name=str(i),
                    auth_method="dingtalk",
                    status="active",
                    role_id="user",
                    created_at=stamp,
                    updated_at=stamp,
                )
                for i in range(513)
            )
        users = [dict(user_id=f"p{i}", role_id="user") for i in range(513)]
        projects = "/api/v1/projects"
        payload = dict(id="cohort", name="cohort", type="knowledge_only")
        for bad in (users[:1], [dict(user_id=uid, role_id="absent")]):
            assert (
                client.post(projects, json=dict(payload, initial_members=users + bad)).status_code
                == 422
            )
        assert client.post(projects, json=dict(payload, initial_members=users)).status_code == 201
        members = projects + "/cohort/members"
        before = client.get(members).json()["data"]
        assert [r["user_id"] for r in before["items"]] == sorted(u["user_id"] for u in users)
        version = before["members_version"]
        for bad in (users[:1], [dict(user_id="missing", role_id="user")]):
            assert (
                client.put(
                    members, json=dict(expected_version=version, members=users + bad)
                ).status_code
                == 422
            )
            assert client.get(members).json()["data"] == before
        changed = list(reversed(users[1:]))
        body = dict(expected_version=version, members=changed)
        after = client.put(members, json=body).json()["data"]
        assert after["members_version"] == version + 1
        assert [r["user_id"] for r in after["items"]] == sorted(u["user_id"] for u in changed)
        assert client.put(members, json=body).status_code == 409
        assert client.get(members).json()["data"] == after


@settings(derandomize=True, max_examples=60)
@given(st.text(alphabet="a语言:🙂_- ", max_size=160), st.sampled_from((0, 1, 63, 64, 65, 127)))
def test_audit_reasons_fit_column_without_changing_existing_codes(prefix, size):
    """#108. Long resource names are legal even when a compound reason exceeds 64."""
    from semantica_agent.modules.iam.usecases import _record_audit

    def record(code):
        with Session() as session:
            _record_audit(
                session,
                action="user_grant_updated",
                outcome="success",
                request_id="readmission",
                target_id="member",
                reason_code=code,
                now=datetime.now(UTC),
            )
            (entry,) = session.new
            assert entry.target_id == "member"
            return entry.reason_code

    reason = (prefix + "员" * size)[:size]
    stored = record(reason)
    if len(reason) <= 64:
        assert stored == reason
    else:
        assert len(stored) <= 64
        assert record(reason) == stored
        assert record(reason + "2") != stored


def test_scoped_checks_match_complete_profile_and_observe_membership_changes(
    migrated_settings_factory,
):
    from sqlalchemy import event

    from semantica_agent.modules.iam.rbac_usecases import check_user_permission

    config, _ = migrated_settings_factory()
    admin, member, uid = _setup_admin_and_member(config)
    pids = ["project_a", "project_b", "project_c"]
    with TestClient(create_app(config), headers=admin) as client:
        engine = client.app.state.engine
        for pid in pids:
            members = [] if pid == pids[-1] else [dict(user_id=uid, role_id="user")]
            payload = dict(id=pid, name=pid, type="knowledge_only", initial_members=members)
            assert client.post("/api/v1/projects", json=payload).status_code == 201
        url = "/api/v1/auth/permissions/check"
        requests = []

        def observe(conn, cursor, sql, params, context, many):
            if sql.lstrip().startswith("SELECT"):
                requests.append(sql)

        event.listen(engine, "before_cursor_execute", observe)
        try:
            for query in ("", "Admin", "a", " _% "):
                requests.clear()
                page = client.get("/api/v1/iam/users", params={"search": query})
                assert page.is_success
                assert all(
                    column not in sql
                    for column in (
                        "password_hash",
                        "external_subject",
                        "dingtalk_open_id",
                        "dingtalk_union_id",
                    )
                    for sql in requests
                )
            for headers, visible in ((admin, pids), (member, pids[:2])):
                result = client.get("/api/v1/auth/session", headers=headers)
                actor = SessionData.model_validate(result.json()["data"])
                assert [p["project_id"] for p in actor.authorized_projects] == visible
                accounts = client.get("/api/v1/me/service-accounts", headers=headers)
                choices = accounts.json()["data"]["issuable_projects"]
                assert {p["project_id"] for p in choices} == set(visible)
                for pid, permission in product((None, *pids, "missing", "\0", ""), ALL_PERMISSIONS):
                    args = dict(project_id=pid, permission=permission)
                    expected = check_user_permission(actor, **args)
                    requests.clear()
                    params = {k: v for k, v in args.items() if v is not None}
                    response = client.get(url, params=params, headers=headers)
                    assert response.json()["data"] == expected.model_dump()
                    # A permission check has no reason to retrieve credential metadata.
                    assert len(requests) == 1
                    assert all(
                        field not in requests[0] for field in ("credentials", "password_hash")
                    )
                    if pid is None:
                        assert "project_members" not in requests[0]
                for path in ("skills", "env-vars", "credentials"):
                    requests.clear()
                    assert client.get(f"/api/v1/me/{path}", headers=headers).is_success
                    assert all("project_members" not in sql for sql in requests)
            for present in (False, True, False):
                with Session(engine) as db, db.begin():
                    if present:
                        db.add(
                            ProjectMember(
                                project_id=pids[0],
                                user_id=uid,
                                role_id="user",
                                created_at=datetime.now(UTC),
                                updated_at=datetime.now(UTC),
                            )
                        )
                    else:
                        db.delete(db.get(ProjectMember, (pids[0], uid)))
                for pid, allowed in ((pids[0], present), (pids[1], True), (pids[2], False)):
                    params = dict(project_id=pid, permission="ask:chat")
                    response = client.get(url, params=params, headers=member)
                    assert response.json()["data"]["allowed"] is allowed
        finally:
            event.remove(engine, "before_cursor_execute", observe)


@pytest.mark.parametrize("store", ["sqlite", "postgresql"])
def test_live_job_grants_ignore_cached_roles_without_mutating_ongoing_work(
    store, request, migrated_settings_factory
):
    from sqlalchemy import update

    from semantica_agent.db.engine import create_db_engine, create_session_factory
    from semantica_agent.modules.iam.models import IamRole
    from semantica_agent.modules.iam.usecases import resolve_job_actor

    if store == "postgresql":
        if not os.getenv("SEMANTICA_TEST_PG_BIN"):
            pytest.skip("requires isolated PostgreSQL")
        client, owner, _, _, uid = request.getfixturevalue("pg")
        engine = client.app.state.engine
    else:
        config, _ = migrated_settings_factory()
        _, _, uid = _setup_admin_and_member(config)
        engine = owner = create_db_engine(config.database_url)
        request.addfinalizer(engine.dispose)

    with create_session_factory(engine)() as db:
        user = db.get(IamUser, uid)
        role = db.get(IamRole, user.role_id)
        rid = role.role_id

        def change(enabled, status):
            with owner.begin() as writer:
                writer.execute(update(IamRole).filter_by(role_id=rid).values(enabled=enabled))
                writer.execute(update(IamUser).filter_by(user_id=uid).values(status=status))

        request.addfinalizer(lambda: change(True, "active"))
        user.display_name = "pending local edit"
        for enabled, status in ((False, "active"), (True, "pending"), (True, "disabled")):
            change(enabled, status)
            for pid in (None, "absent"):
                with pytest.raises(AppError) as err:
                    resolve_job_actor(db, user_id=uid, job_id="worker", project_id=pid)
                assert (
                    err.value.code
                    == {
                        "active": "IAM_PERMISSION_DENIED",
                        "pending": "IAM_USER_PENDING_GRANT",
                        "disabled": "AUTH_TOKEN_EXPIRED",
                    }[status]
                )
                assert user in db.dirty and user.display_name == "pending local edit"
                assert db.in_transaction()


@pg_only
def test_job_directory_rechecks_both_roles_if_an_admin_is_demoted_between_reads(pg):
    from identity_helpers import seed_user_headers
    from sqlalchemy import delete, event, update

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.iam.usecases import resolve_job_actor

    client, owner, *_ = pg
    uid = "changed_admin"
    engine = client.app.state.engine
    seed_user_headers(client.app.state.settings, user_id=uid, username=uid, role_id="admin")
    for pid in ("member_scope", "admin_scope"):
        members = [dict(user_id=uid, role_id="user")] if pid == "member_scope" else []
        payload = dict(id=pid, name=pid, type="knowledge_only", initial_members=members)
        assert client.post("/api/v1/projects", json=payload).status_code == 201
    changed = False

    def demote(conn, cursor, sql, params, context, many):
        nonlocal changed
        if not changed and "iam_users" in sql:
            with owner.begin() as writer:
                writer.execute(update(IamUser).filter_by(user_id=uid).values(role_id="maintainer"))
            changed = True

    with create_session_factory(engine)() as db:
        event.listen(engine, "after_cursor_execute", demote)
        try:
            actor = resolve_job_actor(db, user_id=uid, job_id="read_directory")
        finally:
            event.remove(engine, "after_cursor_execute", demote)
            with owner.begin() as writer:
                writer.execute(delete(IamUser).filter_by(user_id=uid))
    assert changed and actor.user.role_id == "maintainer"
    (entry,) = actor.authorized_projects
    assert entry["project_id"] == "member_scope" and entry["project_role_id"] == "user"
    assert entry["effective_permissions"] == ["ask:chat", "personal:workspace"]


@pg_only
@pytest.mark.parametrize("write", [False, True], ids=["list", "replace"])
def test_membership_version_always_describes_the_returned_rows(pg, write):
    from sqlalchemy import delete, event, update

    from semantica_agent.modules.projects.models import Project

    client, owner, _, _, uid = pg
    engine = client.app.state.engine
    pid = "members_put" if write else "members_get"
    members = [dict(user_id=uid, role_id="user")]
    project = dict(
        id=pid, name=pid, type="knowledge_only", initial_members=[] if write else members
    )
    assert client.post("/api/v1/projects", json=project).is_success
    url = f"/api/v1/projects/{pid}/members"
    version = client.get(url).json()["data"]["members_version"]
    changed = False

    def remove_member():
        nonlocal changed
        if changed:
            return
        with owner.begin() as writer:
            writer.execute(delete(ProjectMember).filter_by(project_id=pid))
            writer.execute(
                update(Project)
                .filter_by(project_id=pid)
                .values(members_version=Project.members_version + 1)
            )
        changed = True

    def after_commit(db):
        if db.get_bind() is engine:
            remove_member()

    def after_query(conn, cursor, sql, *args):
        if "projects.members_version" in sql:
            remove_member()

    hook = (
        (Session, "after_commit", after_commit)
        if write
        else (engine, "after_cursor_execute", after_query)
    )
    event.listen(*hook)
    try:
        response = (
            client.put(url, json=dict(expected_version=version, members=members))
            if write
            else client.get(url)
        )
    finally:
        event.remove(*hook)
    assert response.is_success and changed
    current = response.json()["data"]
    assert current["members_version"] == version + int(write)
    assert [item["user_id"] for item in current["items"]] == [uid]
    later = client.get(url).json()["data"]
    assert later["members_version"] == current["members_version"] + 1 and later["items"] == []


@pytest.mark.parametrize("store", ["sqlite", "postgresql"])
def test_role_seeding_converges_without_overwriting_customizations(
    store, request, migrated_settings_factory
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import delete, event, select, update

    from semantica_agent.db.engine import create_db_engine
    from semantica_agent.modules.iam.models import IamRole
    from semantica_agent.modules.iam.permissions import BUILTIN_ROLES
    from semantica_agent.modules.iam.usecases import ensure_builtin_roles

    if store == "postgresql":
        if not os.getenv("SEMANTICA_TEST_PG_BIN"):
            pytest.skip("requires isolated PostgreSQL")
        engine = create_db_engine(request.getfixturevalue("pg")[2]("semantica_runtime"))
    else:
        engine = create_db_engine(migrated_settings_factory()[0].database_url)
    ids = ("eval_auditor", "maintainer")
    with engine.begin() as db:
        db.execute(delete(IamRole).where(IamRole.role_id.in_(ids)))
        db.execute(
            update(IamRole).filter_by(role_id="user").values(name="Customization", version=9)
        )

    writes = Barrier(4, timeout=15)

    def wait_before_insert(conn, cursor, sql, params, context, many):
        if sql.startswith("INSERT INTO iam_roles"):
            writes.wait()

    event.listen(engine, "before_cursor_execute", wait_before_insert)
    try:
        with ThreadPoolExecutor(max_workers=writes.parties) as pool:
            futures = [pool.submit(ensure_builtin_roles, engine) for _ in range(writes.parties)]
            for future in futures:
                future.result(timeout=30)
        event.remove(engine, "before_cursor_execute", wait_before_insert)
        ensure_builtin_roles(engine)
        with Session(engine) as db:
            assert set(db.scalars(select(IamRole.role_id))) == set(BUILTIN_ROLES)
            role = db.get(IamRole, "user")
            assert (role.name, role.version) == ("Customization", 9)
            assert all(db.get(IamRole, rid).name == BUILTIN_ROLES[rid]["name"] for rid in ids)
    finally:
        engine.dispose()


@pg_only
def test_directory_search_matches_each_label_and_username_separately(pg):
    client, admin = pg[:2]
    pid, stamp = "literal_search", datetime(2026, 2, 7, tzinfo=UTC)
    staff = {
        f"literal{n}": name
        for n, name in enumerate(("订单İK", "ORDER_%", "ordered", "Σ ΟΣ", "i", "k", "iK", "K_1"))
    }
    with Session(admin) as db, db.begin():
        for uid, label in staff.items():
            db.add(
                IamUser(
                    user_id=uid,
                    username=f"name{uid[-1]}",
                    display_name=label,
                    auth_method="dingtalk",
                    role_id="user",
                    status="active",
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
    members = [dict(user_id=uid, role_id="user") for uid in staff]
    payload = dict(id=pid, name=pid, type="knowledge_only", initial_members=members)
    assert client.post("/api/v1/projects", json=payload).is_success
    for term in (
        "order",
        "NAME",
        "literal",
        "0订",
        "0\n订",
        "订",
        "i",
        "i\u0307",
        "\u0307k",
        "i\u0307k",
        "0 订",
        "ik",
        "k",
        "K_",
        "ΟΣ",
        "%_",
        "%",
        " % ",
        "\0",
    ):
        q = term.strip().lower()
        expected = [
            uid for uid, name in staff.items() if q in f"name{uid[-1]}" or q in name.lower()
        ]
        for page in (1, 2, 10**25):
            params = dict(search=term, project_id=pid, page=page, page_size=3)
            response = client.get("/api/v1/iam/users", params=params)
            assert response.status_code == 200, (term, page, response.text)
            data = response.json()["data"]
            assert data["total"] == len(expected)
            assert [item["user_id"] for item in data["items"]] == expected[
                3 * (page - 1) : 3 * page
            ]


@pg_only
@pytest.mark.parametrize("field", ("status", "role_id", "project_id"))
def test_directory_unrepresentable_filter_has_no_matches(pg, field):
    client = pg[0]
    for page in (1, 10**25):
        response = client.get("/api/v1/iam/users", params={field: "invalid\0value", "page": page})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["total"] == data["total_pages"] == 0 and not data["items"]
