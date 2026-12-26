"""Governance and recovery timings on a fresh socket-only PostgreSQL instance.

From backend/, set SEMANTICA_TEST_PG_BIN to a PostgreSQL bin directory with
pgvector installed, then run
PYTHONPATH=src:tests python -m pytest -s -q ../scripts/bench_operations.py
"""

from datetime import UTC, datetime

from bench_common import measure
from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.distillation.synthesis_tasks import Task
from semantica_agent.modules.iam.authz import check_grant_bounds
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.iam.usecases import SessionData, SessionUser
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import BUSINESS_KINDS, scan_and_recover_jobs
from semantica_agent.modules.projects.models import Project, ProjectMember
from sqlalchemy import insert, update
from sqlalchemy.orm import Session
from test_postgres_projects import pg as pg
from test_project_pg import BASE, PAYLOAD

NOW = datetime(2026, 12, 14, tzinfo=UTC)


def test_batch_grant():
    permissions = ["ask:chat", "iam:grant_users"]
    user = SessionUser(
        user_id="manager",
        username="manager",
        display_name="manager",
        auth_method="dingtalk",
        status="active",
        role_id="maintainer",
        role_name="maintainer",
        permissions=permissions,
    )
    for n in (1, 100, 5000):
        projects = [f"proj_{i}" for i in range(n)]
        actor = SessionData(
            user=user,
            session_id="bench",
            expires_at_utc="2026-12-15T00:00:00Z",
            authorized_projects=[
                dict(project_id=p, effective_permissions=permissions) for p in projects
            ],
        )

        def check(ids, actor=actor):
            try:
                return check_grant_bounds(
                    actor,
                    target_user_id="recipient",
                    target_role_permissions=["ask:chat"],
                    target_project_ids=ids,
                )
            except AppError as exc:
                return exc.status_code, exc.code, exc.message

        batch = max(1, 500 // n)
        assert (
            measure(f"grant_bounds_{n}", lambda ids=projects, f=check: f(ids), batch=batch) is None
        )
        rejected = [*projects[:-1], "outside"]
        failure = measure(
            f"grant_last_denied_{n}", lambda ids=rejected, f=check: f(ids), batch=batch
        )
        assert failure[:2] == (403, "IAM_PERMISSION_DENIED") and "outside" in failure[2]


def test_management(pg):
    client, owner, _, _, _ = pg
    assert client.post(BASE, json=PAYLOAD).status_code == 201
    url = f"{BASE}/{PAYLOAD['id']}/members"
    engine = client.app.state.engine
    assert engine.dialect.name == "postgresql"
    kinds = sorted(BUSINESS_KINDS)
    with Session(owner) as db, db.begin():
        db.add_all(
            BackgroundJob(
                job_id=f"j{i}",
                project_id=PAYLOAD["id"],
                kind=kinds[i % len(kinds)],
                state="pending_dispatch",
                dedupe_key=str(i),
                user_id="user",
                input_version="1",
                payload_json="{}",
                created_at=NOW,
                updated_at=NOW,
            )
            for i in range(1200)
        )

    def scan():
        sent = []
        report = scan_and_recover_jobs(engine, sent.append)
        assert not sent and not report.recovered_job_ids
        return report.model_dump()

    measure("unconfigured_recovery_1200", scan)
    initial = client.get("/api/v1/iam/users").json()["data"]["total"]
    before = 0
    for n in (100, 30_000):
        with Session(owner) as db, db.begin():
            db.add_all(
                IamUser(
                    user_id=f"u{i:06d}",
                    username=f"usr{i:06d}",
                    display_name=f"成员{i}",
                    auth_method="dingtalk",
                    status="active",
                    role_id="user",
                    created_at=NOW,
                    updated_at=NOW,
                )
                for i in range(before, n)
            )
        before = n
        with owner.begin() as db:
            db.exec_driver_sql("ANALYZE iam_users")

        def page(n=n):
            response = client.get("/api/v1/iam/users?page=2&page_size=10")
            data = response.json()["data"]
            assert data["total"] == initial + n
            assert [u["user_id"] for u in data["items"]] == [
                f"u{i:06d}" for i in range(10 - initial, 20 - initial)
            ]
            return data["items"]

        def members():
            response = client.get(url)
            assert response.status_code == 200 and response.json()["data"]["items"] == []
            return response.json()["data"]

        def search(term, expected):
            params = dict(search=term, page=2, page_size=10)
            response = client.get("/api/v1/iam/users", params=params)
            response.raise_for_status()
            data = response.json()["data"]
            assert data["total"] == len(expected)
            assert [row["user_id"] for row in data["items"]] == expected[10:20]
            return data

        measure(f"directory_http_{n}", page)
        for kind, term in (("username", "USR0000"), ("display", "成员2"), ("literal", "%_")):
            selected = [
                f"u{i:06d}"
                for i in range(n)
                if term.lower() in f"usr{i:06d}" or term.lower() in f"成员{i}"
            ]
            measure(
                f"directory_search_{kind}_http_{n}",
                lambda term=term, selected=selected: search(term, selected),
            )
        measure(f"empty_project_members_http_{n}", members)

    version = client.get(url).json()["data"]["members_version"]
    rows = [{"user_id": f"u{i:06d}", "role_id": "user"} for i in range(500)]

    def replace():
        nonlocal version
        response = client.put(url, json=dict(expected_version=version, members=rows))
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["members_version"] == version + 1
        assert [u["user_id"] for u in data["items"]] == [u["user_id"] for u in rows]
        version += 1
        return [(u["user_id"], u["role_id"]) for u in data["items"]]

    measure("replace_members_http_500", replace)


def test_expired_and_history(pg):
    """A concurrent-safe outbox sweep, paginated history and an individual job read."""
    client, owner, *_ = pg
    engine = client.app.state.engine
    jobs = "/api/v1/system/jobs"
    for size in (1, 1200):
        pid = f"history_{size}"
        scope = BackgroundJob.project_id == pid
        rows = [
            dict(
                job_id=f"{pid}_{n:04d}",
                project_id=pid,
                dedupe_key=str(n),
                kind="external.submit",
                state="running",
                idempotent=False,
                attempt=1 + n % 3,
                lease_token="expired",
                lease_until=NOW,
                user_id="test",
                input_version="1",
                payload_json='{"context":"' + "测" * 10000 + '"}',
                created_at=NOW,
                updated_at=NOW,
            )
            for n in range(size)
        ]
        with owner.begin() as db:
            db.execute(insert(BackgroundJob), rows)

        def reset(scope=scope):
            with owner.begin() as db:
                db.execute(
                    update(BackgroundJob)
                    .where(scope)
                    .values(state="running", lease_token="expired", lease_until=NOW)
                )

        def sweep(scope=scope, size=size):
            sent = []
            report = scan_and_recover_jobs(engine, sent.append, job_filter=scope, now=NOW)
            assert not sent and report.marked_needs_reconcile == size
            return report.reconcile_job_ids

        def history(pid=pid, size=size):
            page = client.get(jobs, params=dict(project_id=pid, page_size=50)).json()["data"]
            assert page["total"] == size and len(page["items"]) == min(50, size)
            assert all(
                row["state"] == "needs_reconcile" and row["business_effect_count"] == 0
                for row in page["items"]
            )
            return page

        def detail(jid=rows[-1]["job_id"]):
            item = client.get(f"{jobs}/{jid}").json()["data"]
            assert item["job_id"] == jid and len(item["payload"]["context"]) == 10000
            return item

        ids = measure(f"expired_non_idempotent_{size}", sweep, prepare=reset, result=sorted)
        assert ids == [row["job_id"] for row in rows]
        measure(f"job_page_http_{size}", history)
        measure(f"job_detail_http_{size}", detail)


def test_synthesis_task_list(pg):
    client, owner, _, _, uid = pg
    pid = "synthesis_history"
    assert client.post(BASE, json=dict(PAYLOAD, id=pid)).is_success
    tasks = [
        dict(
            project_id=pid,
            task_id=f"history_{i:03d}",
            key=str(i),
            user_id=uid,
            mode="full",
            request_digest=str(i),
            frozen={"release_id": str(i)},
            dependencies={"refs": [str(j) for j in range(50)]},
            created_at=NOW,
        )
        for i in range(200)
    ]
    with owner.begin() as db:
        db.execute(insert(Task), tasks)
        db.execute(
            insert(Run),
            [
                dict(
                    project_id=pid,
                    task_id=task["task_id"],
                    run_id=f"{task['task_id']}_{j}",
                    phase=("merged", "blocked", "discovered")[j % 3],
                    user_id=uid,
                    source="migration",
                    target=f"field_{j}",
                    frozen={},
                    created_at=NOW,
                    updated_at=NOW,
                )
                for task in tasks
                for j in range(12)
            ],
        )
        db.exec_driver_sql("ANALYZE distillation_synthesis_runs")
    for limit in (1, 20, 100):

        def fetch(limit=limit):
            response = client.get(
                f"/api/v1/distillation/{pid}/synthesis-tasks", params={"page_size": limit}
            )
            response.raise_for_status()
            data = response.json()["data"]
            assert data["total"] == len(tasks) and len(data["items"]) == limit
            for index, item in enumerate(data["items"]):
                assert item["task_id"] == tasks[index]["task_id"]
                assert (item["total"], item["merged"], item["blocked"]) == (12, 4, 4)
            return data

        measure(f"synthesis_tasks_http_{limit}", fetch)


def test_permission_reads(pg):
    """Single-scope requests versus a complete session for an admin and a member."""
    client, owner, _, member, uid = pg
    start = 0
    for size in (10, 1000, 10000):
        projects = [
            dict(
                project_id=f"scope_{n:05d}",
                name=f"scope_{n:05d}",
                project_type="knowledge_only",
                status="active",
                provision_state_json="{}",
                owner_token=f"scope_{n:05d}",
                created_at=NOW,
                updated_at=NOW,
            )
            for n in range(start, size)
        ]
        with owner.begin() as db:
            db.execute(insert(Project), projects)
            db.execute(
                insert(ProjectMember),
                [
                    dict(
                        project_id=p["project_id"],
                        user_id=uid,
                        role_id="user",
                        created_at=NOW,
                        updated_at=NOW,
                    )
                    for p in projects
                ],
            )
            db.exec_driver_sql("ANALYZE projects, project_members")
        start = size
        for role, headers in (("admin", {}), ("member", member)):

            def check(headers=headers, pid=projects[-1]["project_id"]):
                data = client.get(
                    "/api/v1/auth/permissions/check",
                    headers=headers,
                    params=dict(permission="ask:chat", project_id=pid),
                ).json()["data"]
                assert data["allowed"] and data["project_id"] == pid
                return data

            def global_check(headers=headers):
                data = client.get(
                    "/api/v1/auth/permissions/check",
                    headers=headers,
                    params={"permission": "personal:workspace"},
                ).json()["data"]
                assert data["allowed"] and data["project_id"] is None
                return data

            def profile(headers=headers, size=size):
                data = client.get("/api/v1/auth/session", headers=headers).json()["data"]
                scopes = [
                    p for p in data["authorized_projects"] if p["project_id"].startswith("scope_")
                ]
                assert len(scopes) == size
                assert all("ask:chat" in p["effective_permissions"] for p in scopes)
                return scopes

            measure(f"permission_http_{role}_{size}", check)
            measure(f"platform_permission_http_{role}_{size}", global_check)
            measure(f"profile_http_{role}_{size}", profile)
