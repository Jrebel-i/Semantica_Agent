"""S03. Skill names, model preferences and account pagination have one meaning across APIs."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import product
from threading import Barrier, Event
from time import monotonic
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from hypothesis import example, given
from hypothesis import strategies as st
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_personal_model_pool import CLAUDE, CODEX, GENERAL, POOL, SYNC, bind, choose, runners
from test_personal_model_pool import pool as pool
from test_postgres_projects import pg as pg
from test_postgres_projects import pytestmark as pg_only
from test_project_mcp import ACCOUNTS, account
from test_workspace import _build_skill_zip

from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import SessionData
from semantica_agent.modules.workspace.model_pool import personal_models
from semantica_agent.modules.workspace.models import McpServiceAccount
from semantica_agent.modules.workspace.packaging import (
    build_single_skill_md_entry,
    parse_uploaded_skill_package,
    validate_skill_name,
)
from semantica_agent.modules.workspace.service_accounts import list_service_accounts
from semantica_agent.modules.workspace.usecases import _next_available_skill_name


@given(st.lists(st.binary(max_size=80), max_size=5), st.sampled_from((1, 3999, 4000, 4001)))
@example([b"text"], 4001)
def test_skill_manifest_is_independent_of_upload_format_and_member_order(extra, size):
    limits = SimpleNamespace(
        skill_max_upload_bytes=100_000,
        skill_max_uncompressed_bytes=100_000,
        skill_max_files=20,
        skill_max_file_bytes=30_000,
    )
    content = "甲" * size
    rows = [("SKILL.md", content.encode()), *((f"docs/{i}", raw) for i, raw in enumerate(extra))]
    wrapped = [(f"guide/{name}", raw) for name, raw in reversed(rows)]
    archive = _build_skill_zip([(name, raw, False) for name, raw in wrapped])
    package = parse_uploaded_skill_package(rows, settings=limits, custom_name="guide")
    for upload in (wrapped, [("guide.zip", archive)]):
        actual = parse_uploaded_skill_package(upload, settings=limits)
        assert actual.name == package.name and actual.files == package.files
        assert actual.content_sha256 == package.content_sha256
        assert actual.total_size_bytes == sum(len(raw) for _, raw in rows)
    if not extra:
        assert build_single_skill_md_entry(content) == (
            package.files,
            package.total_size_bytes,
            package.content_sha256,
        )


def test_environment_replacement_is_by_key_and_invalid_changes_are_atomic(kb):
    client, _ = kb
    url = "/api/v1/me/env-vars"
    prior = {}
    for count in (3, 1, 4, 0, 2):
        entries = [
            dict(key=f" MODE_{i} ", value=f" {count} ", secret=False)
            for i in reversed(range(count))
        ]
        response = client.put(url, json={"env_vars": entries})
        assert response.is_success
        saved = response.json()["data"]
        assert [(r["key"], r["value"]) for r in saved["items"]] == [
            (r["key"].strip(), r["value"]) for r in reversed(entries)
        ]
        current = {r["key"]: r["env_var_id"] for r in saved["items"]}
        assert all(current[k] == prior[k] for k in current.keys() & prior.keys())
        prior = current
        for bad in (dict(key="MODE_UNKNOWN", secret=True), dict(key="PATH", value="x")):
            invalid = [{"key": "MODE_0", "value": "edited", "secret": False}, bad]
            assert client.put(url, json={"env_vars": invalid}).status_code == 422
            assert client.get(url).json()["data"] == saved


@given(st.integers(1, 64), st.sets(st.integers(2, 60)))
def test_suggested_skill_name_is_the_first_free_valid_version(length, occupied):
    base = "x" * length
    prefix = base[:58]
    taken = {f"{prefix}-v{i}" for i in occupied}
    name = _next_available_skill_name(base, taken)
    assert name not in taken and validate_skill_name(name) == name
    assert name == f"{prefix}-v{min(set(range(2, 62)) - occupied)}"


def test_suggested_skill_name_fits_even_after_four_digit_versions():
    # #28. Every name returned to the upload form must be accepted on resubmission.
    for size in (58, 59, 64):
        base = "x" * size
        taken = {f"{base[:58]}-v{i}" for i in range(2, 10_000)}
        for i in (10_000, 10_001):
            name = _next_available_skill_name(base, taken)
            assert len(name) <= 64 and validate_skill_name(name) == name
            assert name.endswith(f"-v{i}") and name not in taken
            taken.add(name)


def test_model_preferences_are_intersected_and_never_replaced_by_a_resync(pool):
    # #40. Missing, empty and explicit preferences survive a changed catalogue and an outage.
    client, settings, gateway = pool
    bind(client)
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    assert client.post(
        f"/api/v1/admin/litellm/models/{GENERAL}/probe", json={"explicit_authorized": True}
    ).is_success
    catalog = list(gateway.ids)
    initial = runners(client.post(SYNC))
    for agent, saved in product(initial, (None, [], [GENERAL])):
        gateway.ids = catalog
        assert client.post(SYNC).is_success
        before = runners(choose(client, agent, saved))[agent]
        expected = initial[agent]["selected_model_ids"] if saved is None else saved
        for ids in ([CLAUDE, CODEX], [], catalog):
            gateway.ids = ids
            row = runners(client.post(SYNC))[agent]
            assert (row["mode"], row["model_ids"]) == (before["mode"], saved)
            assert row["selected_model_ids"] == [key for key in expected if key in ids]
            current = SimpleNamespace(agent_runner=agent, model_id=GENERAL)
            checked = personal_models(
                client.app.state.engine, settings, actor=actor, selection=current
            )
            assert [r.model_dump() for r in checked.runners] == [
                dict(
                    row,
                    selected_model_ids=[k for k in row["selected_model_ids"] if k == GENERAL],
                    models=[m for m in row["models"] if m["model_id"] == GENERAL],
                )
            ]
            gateway.fail = True
            assert client.post(SYNC).status_code == 502
            assert runners(client.get(POOL))[agent] == row
            gateway.fail = False


def test_account_pages_equal_ordered_filter_at_expiry_and_on_every_boundary(kb):
    # #29. Compare the HTTP projection with the business API and a Python sequence model.
    client, _ = kb
    engine = client.app.state.engine
    actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
    now = datetime(2026, 12, 1, tzinfo=UTC)
    for i in range(9):
        account(client, suffix=f"Cli_{i}")
    with Session(engine) as db, db.begin():
        ids = []
        for i, row in enumerate(
            db.scalars(select(McpServiceAccount).order_by(McpServiceAccount.sa_id))
        ):
            row.expires_at = now + timedelta(microseconds=i % 3 - 1)
            row.created_at = now - timedelta(days=i % 2 + 1)
            row.revoked_at = now if i % 4 == 0 else None
            status = "revoked" if i % 4 == 0 else "active" if i % 3 == 2 else "expired"
            ids.append((row.created_at, row.sa_id, status, row.client_id))
    ordered = sorted(ids, reverse=True)
    for status, search, size in product(
        ("all", "active", "expired", "revoked"),
        ("", " CLI_2 ", "_%", "proj_kb 知识库 仅知识", "仅知"),
        (0, 3, 101),
    ):
        needle = search.strip().lower()
        expected = [
            (sid, state)
            for _, sid, state, name in ordered
            if (status == "all" or state == status)
            and needle in f"{name} proj_kb 知识库 仅知识检索".lower()
        ]
        page_size = min(max(1, size), 100)
        for page in (0, 2, 3, 10**25):
            result = list_service_accounts(
                engine,
                actor=actor,
                search=search,
                status=status,
                now=now,
                page=page,
                page_size=size,
            )
            assert (result.total, result.page, result.page_size) == (
                len(expected),
                max(1, page),
                page_size,
            )
            start = (result.page - 1) * page_size
            assert [(r.sa_id, r.status) for r in result.items] == expected[
                start : start + page_size
            ]
    for pid, search in product(("proj_kb", "other", "proj\x00_kb"), ("", "_%", "知识库", "cli_1")):
        args = dict(search=search, project_id=pid, page_size=2, page=2)
        out = client.get(ACCOUNTS, params=args).json()["data"]
        assert out == list_service_accounts(engine, actor=actor, **args).model_dump()


@contextmanager
def _change_after_read(engine, sql, change):
    """Force a committed write after the first matching query, before the reader continues."""
    changed = Event()

    def apply(conn, cursor, statement, params, context, many):
        if sql in statement and not changed.is_set():
            changed.set()
            change()

    event.listen(engine, "after_cursor_execute", apply)
    try:
        yield
    finally:
        event.remove(engine, "after_cursor_execute", apply)
    assert changed.is_set()


@pg_only
def test_runtime_snapshot_never_combines_a_disabled_skill_with_its_later_environment(pg):
    from semantica_agent.modules.workspace.usecases import get_user_workspace_runtime_snapshot

    client, _, _, member, uid = pg
    engine, settings = client.app.state.engine, client.app.state.settings
    skills, env = "/api/v1/me/skills", "/api/v1/me/env-vars"
    created = client.post(skills, headers=member, json=dict(name="snapshot", content="test"))
    skill_id = created.json()["data"]["skill_id"]

    def disable():
        path = skills + "/" + skill_id
        assert client.patch(path, headers=member, json=dict(enabled=False)).is_success
        body = dict(env_vars=[dict(key="PHASE", value="after")])
        assert client.put(env, headers=member, json=body).is_success

    def read():
        snap = get_user_workspace_runtime_snapshot(engine, settings, user_id=uid)
        return skill_id in {s.skill_id for s in snap.enabled_skills}, snap.env_vars.get("PHASE")

    with _change_after_read(engine, "FROM personal_skills", disable):
        assert read() == (True, None)
    assert read() == (False, "after")


@pg_only
def test_resync_and_default_reset_cannot_offer_a_model_from_two_different_snapshots(
    pg, monkeypatch
):
    from test_agent_runners_and_probes import TEST_KEK, FakeRunnerVerifier, runner_catalog
    from test_personal_model_pool import KEY, setup

    from semantica_agent.app import create_app
    from semantica_agent.modules.chat.sandbox import PodSandbox

    monkeypatch.setattr(PodSandbox, "reap", lambda self: None)
    config = dict(
        credential_master_keys=TEST_KEK,
        credential_active_key_version="v1",
        chat_sandbox=runner_catalog(),
    )
    settings = pg[0].app.state.settings.model_copy(update=config)
    app = create_app(settings)
    app.state.agent_runner_verifier = FakeRunnerVerifier()
    with TestClient(app) as client:
        gateway = setup(client)
        bind(client)
        actor = SessionData.model_validate(client.get("/api/v1/auth/session").json()["data"])
        for saved in ([], [CODEX]):
            gateway.ids = [GENERAL, CODEX]
            assert client.post(SYNC).is_success
            initial = runners(choose(client, "pi", saved))["pi"]

            def reset():
                gateway.ids = [CODEX]
                assert GENERAL not in runners(client.post(SYNC))["pi"]["selected_model_ids"]
                assert not runners(choose(client, "pi", None))["pi"]["selected_model_ids"]

            engine = app.state.engine
            with _change_after_read(engine, "personal_model_catalogs", reset):
                pool = personal_models(engine, settings, actor=actor)
            pi = next(row for row in pool.runners if row.agent_id == "pi")
            assert pi.model_dump() == initial
        assert client.delete(KEY).is_success


@pg_only
@pytest.mark.parametrize("kind", ("online", "upload", "account"))
def test_racing_creates_keep_one_winner_and_report_a_name_conflict(pg, request, kind):
    # #28, #29. Both requests reach INSERT before either one commits.
    from test_project_pg import BASE, PAYLOAD

    source = pg[0]
    client = TestClient(source.app, headers=dict(source.headers), raise_server_exceptions=False)
    request.addfinalizer(client.close)
    name = f"race_{kind}"
    accounts = kind == "account"
    if accounts:
        assert client.post(BASE, json=dict(PAYLOAD, id=name)).status_code == 201
    path = ACCOUNTS if accounts else "/api/v1/me/skills"
    table = "mcp_service_accounts" if accounts else "personal_skills"
    writers = Barrier(2, timeout=20)

    def ready(conn, cursor, statement, params, context, many):
        if statement.startswith("INSERT INTO " + table):
            writers.wait()

    def create(i):
        if accounts:
            body = dict(project_id=name, name_suffix=name, scope="knowledge_read")
            return client.post(path, json=body)
        if kind == "online":
            return client.post(path, json=dict(name=name, content=str(i)))
        return client.post(
            path + "/upload", data={"custom_name": name}, files={"files": ("SKILL.md", str(i))}
        )

    engine = source.app.state.engine
    event.listen(engine, "before_cursor_execute", ready)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(create, range(2)))
    finally:
        event.remove(engine, "before_cursor_execute", ready)
    assert sorted(r.status_code for r in responses) == [200 if kind == "upload" else 201, 409]
    winner, conflict = sorted(responses, key=lambda r: r.status_code)
    assert conflict.json()["code"] == ("SA_NAME_CONFLICT" if accounts else "SKILL_NAME_CONFLICT")
    data = winner.json()["data"]
    saved = data["service_account"] if accounts else data.get("skill", data)
    items = client.get(path, params={"project_id": name} if accounts else {}).json()["data"][
        "items"
    ]
    assert [row for row in items if accounts or row["name"] == name] == [saved]
    with Session(pg[1]) as db:
        logged = db.scalars(
            select(AuthAuditLog.target_id).where(
                AuthAuditLog.request_id.in_([r.json()["request_id"] for r in responses]),
                AuthAuditLog.outcome == "success",
            )
        ).all()
    assert logged == [saved["sa_id" if accounts else "skill_id"]]


def _overlap(pg, statement_prefix, write):
    """Hold the first update until the second commits or waits on its transaction."""
    source, owner, *_ = pg
    engine = source.app.state.engine
    holder = {}
    staged, release = Event(), Event()

    def park(conn, cursor, statement, params, context, many):
        if statement.startswith(statement_prefix) and not staged.is_set():
            holder["pid"] = cursor.connection.info.backend_pid
            staged.set()
            assert release.wait(20)

    blocked = text(
        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
        "AND :pid = ANY(pg_blocking_pids(pid)))"
    )
    # Upload is an async route. Separate portals let both HTTP requests make progress.
    client = TestClient(source.app, headers=dict(source.headers))
    event.listen(engine, "after_cursor_execute", park)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                first = pool.submit(write, client, "first")
                assert staged.wait(20)
                second = pool.submit(write, client, "second")
                deadline = monotonic() + 10
                with Session(owner) as db:
                    while not second.done() and not db.scalar(blocked, holder):
                        assert monotonic() < deadline
            finally:
                release.set()
            return first.result(), second.result()
    finally:
        event.remove(engine, "after_cursor_execute", park)
        client.close()


@pg_only
@pytest.mark.parametrize("overwrite", (False, True))
def test_skill_content_writes_advance_one_version_each(pg, overwrite):
    client = pg[0]
    url = "/api/v1/me/skills"
    name = f"versions_{overwrite}"
    original = client.post(url, json=dict(name=name, content="original")).json()["data"]

    def write(client, content):
        if overwrite:
            return client.post(
                url + "/upload",
                data={"custom_name": name, "conflict_strategy": "overwrite"},
                files={"files": ("SKILL.md", content)},
            ).json()["data"]["skill"]
        return client.patch(url + "/" + original["skill_id"], json={"content": content}).json()[
            "data"
        ]

    pair = _overlap(pg, "UPDATE personal_skills", write)
    assert [(s["version"], s["skill_md_content"]) for s in pair] == [(2, "first"), (3, "second")]
    assert pair[-1] in client.get(url).json()["data"]["items"]


@pg_only
def test_environment_replacements_never_merge_disjoint_puts(pg):
    client = pg[0]
    url = "/api/v1/me/env-vars"

    def write(client, key):
        rows = [dict(key=key, value=key, secret=False)]
        return client.put(url, json=dict(env_vars=rows)).json()["data"]

    pair = _overlap(pg, "INSERT INTO personal_env_vars", write)
    assert [[r["key"] for r in p["items"]] for p in pair] == [["first"], ["second"]]
    assert client.get(url).json()["data"] == pair[-1]


@pg_only
def test_repeated_revocation_keeps_the_first_timestamp_and_one_audit(pg, monkeypatch):
    from test_project_pg import BASE, PAYLOAD

    from semantica_agent.modules.workspace import service_accounts

    client, owner, *_ = pg
    pid = "race_revoke"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid)).is_success
    _, sid = account(client, "repeated", pid)
    start = datetime.now(UTC) + timedelta(minutes=1)
    times = iter((start, start + timedelta(minutes=1)))
    monkeypatch.setattr(service_accounts, "_utc_now", lambda _: next(times))

    def revoke(client, _):
        return client.delete(ACCOUNTS + "/" + sid).json()["data"]

    first, second = _overlap(pg, "UPDATE mcp_service_accounts", revoke)
    assert not first["already_revoked"] and second == dict(first, already_revoked=True)
    assert first["revoked_at_utc"] == start.strftime("%Y-%m-%dT%H:%M:%SZ")
    with Session(owner) as db:
        assert db.get(McpServiceAccount, sid).revoked_at == start
        events = select(AuthAuditLog.audit_id).filter_by(target_id=sid, action="mcp_sa_revoked")
        assert len(db.scalars(events).all()) == 1


@pg_only
def test_account_count_and_page_share_a_snapshot_during_revocation(pg):
    from test_project_pg import BASE, PAYLOAD

    client, owner, *_ = pg
    engine = client.app.state.engine
    pid = "account_page"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid, name="İzmir Straße K%_ 项目")).is_success
    for i, keyword in enumerate(
        ("", "READ_", "i\u0307zmir straße", "k%_", "项目 仅知识", "page i")
    ):
        _, sid = account(client, f"read_{i}", pid)

        def revoke(sid=sid):
            with Session(owner) as db, db.begin():
                db.get(McpServiceAccount, sid).revoked_at = datetime.now(UTC)

        args = dict(project_id=pid, status="active", search=keyword)
        with _change_after_read(engine, "FROM mcp_service_accounts", revoke):
            page = client.get(ACCOUNTS, params=args).json()["data"]
        assert page["total"] == 1
        assert [row["sa_id"] for row in page["items"]] == [sid]
        assert client.get(ACCOUNTS, params=args).json()["data"]["total"] == 0


@pg_only
def test_full_length_client_ids_survive_listing_and_revocation(pg):
    from identity_helpers import seed_user_headers
    from test_project_pg import BASE, PAYLOAD

    client, *_ = pg
    pid, uid, name = "p" * 32, "usr_long", "u" * 64
    headers = seed_user_headers(client.app.state.settings, user_id=uid, username=name)
    project = dict(PAYLOAD, id=pid, initial_members=[dict(user_id=uid, role_id="user")])
    assert client.post(BASE, json=project).status_code == 201
    expected = {}
    for size in (26, 27, 28, 32):
        suffix = "s" * size
        payload = dict(project_id=f" {pid} ", name_suffix=f" {suffix} ", scope=" knowledge_read ")
        response = client.post(ACCOUNTS, json=payload, headers=headers)
        assert response.status_code == 201
        item = response.json()["data"]["service_account"]
        expected[item["sa_id"]] = f"sa_{pid}_{name}_{suffix}"
        assert item["client_id"] == expected[item["sa_id"]]
    for project in ("other", pid + "\x00"):
        data = client.get(ACCOUNTS, headers=headers, params=dict(project_id=project)).json()["data"]
        assert data["total"] == 0 and data["items"] == []
    assert client.get(ACCOUNTS, headers=headers, params=dict(page=10**25)).status_code == 422
    for page in (1, 2_147_483_647):
        data = client.get(ACCOUNTS, headers=headers, params=dict(page=page)).json()["data"]
        assert (data["total"], data["page"]) == (len(expected), page)
        assert {r["sa_id"]: r["client_id"] for r in data["items"]} == (
            expected if page == 1 else {}
        )
    for sid, client_id in expected.items():
        assert (
            client.delete(f"{ACCOUNTS}/{sid}", headers=headers).json()["data"]["client_id"]
            == client_id
        )


@pg_only
def test_maximum_length_skill_round_trip_and_audit(pg, request):
    # Real PostgreSQL enforces the audit length even for an otherwise valid Skill.
    owner_client, owner, *_ = pg
    client = TestClient(
        owner_client.app, headers=dict(owner_client.headers), raise_server_exceptions=False
    )
    request.addfinalizer(client.close)
    url = "/api/v1/me/skills"
    for size in (46, 47, 63, 64):
        for online in (False, True):
            name = ("s" if online else "u") * size
            if online:
                body = dict(name=f" {name} ", description=" 说明 ", content="  # 说明\n")
                response = client.post(url, json=body)
            else:
                response = client.post(
                    url + "/upload",
                    files={"files": ("SKILL.md", b"# help")},
                    data={"custom_name": name},
                )
            assert response.is_success, response.text
            saved = response.json()["data"]
            skill = saved if online else saved["skill"]
            assert skill["name"] == name
            if online:
                assert (
                    skill["description"] == "说明" and skill["skill_md_content"] == body["content"]
                )
            assert client.delete(url + "/" + skill["skill_id"]).is_success
            with Session(owner) as db:
                reasons = db.scalars(
                    select(AuthAuditLog.reason_code).where(
                        AuthAuditLog.target_id == skill["skill_id"]
                    )
                ).all()
            assert len(reasons) == 2 and all(
                r.startswith(skill["skill_id"]) and len(r) <= 64 for r in reasons
            )
