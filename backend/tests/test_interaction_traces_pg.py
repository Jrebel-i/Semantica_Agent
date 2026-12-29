"""Isolated Unix-socket PostgreSQL with the production runtime and builder grants."""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
import test_pg_store as store
from sqlalchemy import event, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_project_pg import BASE, PAYLOAD

from semantica_agent.core.envelope import utc_now
from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.chat.journal import append
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.distillation import interaction_traces as traces
from semantica_agent.modules.distillation.feedback import Feedback, Mention, check_scan_sources
from semantica_agent.modules.distillation.interaction_traces import InteractionTrace
from semantica_agent.modules.distillation.scheduler import run_once
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import ProjectMember

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
stores = store.stores


def test_project_scope_retention_and_builder_exclusion(stores, sandbox_pg):
    pid, uid, runtime, builder = stores
    client, _, _, member, _ = sandbox_pg
    other = "other_" + uuid4().hex[:8]
    assert client.post(BASE, json={**PAYLOAD, "id": other}).is_success
    key = uuid4().hex
    now = utc_now()
    with Session(runtime) as db, db.begin():
        session = ChatSession(
            session_id=key,
            project_id=pid,
            owner_user_id=uid,
            title="私有",
            agent_runner="pi",
            model_id="local",
            lifecycle="active",
            updated_at=now,
        )
        db.add(session)
        db.flush()
        run = ChatRun(
            session_id=key,
            run_id=key,
            message_id=key,
            project_id=pid,
            user_id=uid,
            content="统计订单",
            release_id="v1",
            agent_runner="pi",
            model_id="local",
            backend="postgresql",
            status="running",
            created_at=now,
            expires_at=now + timedelta(minutes=5),
            login_session_id=key,
            client_request_id=key,
            fingerprint=key,
            mcp_hash=key,
            model_hash=key,
        )
        db.add(run)
        traces.start_web_trace(db, run, key)
        append(db, run, "message.delta", delta="按订单号")
        append(db, run, "message.delta", delta="去重。")
        append(db, run, "run.completed")
    root = f"/api/v1/distillation/{pid}/traces"
    url = root + "/" + key
    assert client.get(root, headers=member).status_code == 403
    assert client.get(url, headers=member).status_code == 403
    assert client.get(url.replace(pid, other)).status_code == 404
    assert client.get(url).json()["data"]["answer"] == "按订单号去重。"
    with Session(builder) as db, pytest.raises(DBAPIError):
        db.scalar(select(InteractionTrace))
    with Session(runtime) as db, db.begin():
        assert db.scalar(select(InteractionTrace)) is None
        traces.bind_trace_scope(db, other, uid)
        assert db.scalar(select(InteractionTrace)) is None
    with Session(runtime) as db, db.begin():
        traces.bind_trace_scope(db, pid, "wrong_owner")
        assert db.scalar(select(InteractionTrace)) is None
    with Session(runtime) as db, db.begin():
        traces.bind_trace_scope(db, pid, uid)
        assert db.scalar(select(InteractionTrace)).trace_id == key
        with pytest.raises(DBAPIError):
            db.execute(update(InteractionTrace).values(project_id=other))
        db.rollback()
    with Session(runtime) as db, db.begin():
        traces.bind_trace_scope(db, pid, uid)
        db.execute(update(InteractionTrace).values(expires_at=now - timedelta(seconds=1)))
    assert client.get(url).status_code == 404
    assert client.get(root).json()["data"]["items"] == []
    with Session(runtime) as db, db.begin():
        assert not traces.conversation_traces(db, pid, "v1")


def test_postgres_external_turn_concurrent_replay_and_revocation(stores, sandbox_pg):
    from concurrent.futures import ThreadPoolExecutor

    from test_project_mcp import account, call, initialize

    pid, _, _, _ = stores
    client = sandbox_pg[0]
    root = f"/api/v1/distillation/{pid}"
    policy = root + "/governance/policy"
    assert client.put(policy, json={"allow_interaction_upload": True}).is_success
    url = "/mcp/" + pid
    h = initialize(client, account(client, project=pid, upload=True)[0], url)
    body = dict(
        client_turn_id="local-1",
        version=1,
        consent=True,
        complete=True,
        question="订单数",
        answer="去重",
        completed_at=utc_now().isoformat(),
        sql_attempts=[],
    )

    def upload():
        return call(client, h, "submit_completed_interaction", url, **body)

    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(upload) for _ in range(2)]
        receipts = [task.result()["structuredContent"] for task in tasks]
    assert sorted(r["duplicate"] for r in receipts) == [False, True]
    assert receipts[0]["trace_id"] == receipts[1]["trace_id"]
    assert client.get(root + "/traces").json()["data"]["total"] == 1
    assert client.put(policy, json={"allow_interaction_upload": False}).is_success
    assert upload()["isError"]


def _insert_trace(runtime, pid, uid, release, *, expired=False):
    key = uuid4().hex
    now = utc_now()
    with Session(runtime) as db, db.begin():
        traces.bind_trace_scope(db, pid, uid)
        db.add(
            InteractionTrace(
                trace_id=key,
                project_id=pid,
                user_id=uid,
                release_id=release,
                session_id=key,
                turn_id=key,
                version=1,
                source="external",
                complete=True,
                question="核对特定客户的私有订单数量",
                answer="按订单号去重",
                references_json=[],
                sql_attempts=[],
                completed_at=now - timedelta(days=31 if expired else 1),
                expires_at=now + timedelta(days=-1 if expired else 29),
            )
        )
    return key


def test_purge_scope_can_only_delete_its_own_expired_rows(stores, sandbox_pg):
    pid, uid, runtime, _ = stores
    other = "other_" + uuid4().hex[:8]
    assert sandbox_pg[0].post(BASE, json={**PAYLOAD, "id": other}).is_success
    expired = _insert_trace(runtime, pid, uid, "v1", expired=True)
    live = _insert_trace(runtime, pid, uid, "v1")
    _insert_trace(runtime, other, uid, "v1", expired=True)
    other_live = _insert_trace(runtime, other, uid, "v1")
    with Session(runtime) as db, db.begin():
        traces.bind_trace_scope(db, pid, mode="purge")
        assert db.scalars(select(InteractionTrace).filter_by(trace_id=expired)).all() == []
        assert db.scalars(select(InteractionTrace.question)).all() == []
        assert traces.purge_expired_traces(db, pid) == 1
        assert traces.purge_expired_traces(db, pid) == 0
        traces.bind_trace_scope(db, pid, mode="review")
        assert db.scalars(select(InteractionTrace.trace_id)).all() == [live]
    with Session(runtime) as db, db.begin():
        traces.bind_trace_scope(db, other, mode="review")
        assert db.scalars(select(InteractionTrace.trace_id)).all() == [other_live]
        assert traces.purge_expired_traces(db, other) == 1


def test_revoked_manager_never_reads_trace_and_purge_leaves_no_copy(stores, sandbox_pg):
    from identity_helpers import seed_user_headers

    pid, owner, runtime, _ = stores
    settings = sandbox_pg[0].app.state.settings
    uid = "mgr_" + uuid4().hex[:10]
    seed_user_headers(settings, user_id=uid, username=uid, role_id="maintainer")
    candidate = store._build(stores, overlay={"b_version": None})
    store.write_candidate(stores[3], *candidate, lambda _: [[1, 0]])
    store._publish(stores, *candidate)
    release = candidate[1]
    with Session(runtime) as db, db.begin():
        db.add(CurrentRelease(project_id=pid, release_id=release))
        db.add(
            ProjectMember(
                project_id=pid,
                user_id=uid,
                role_id="maintainer",
                created_at=utc_now(),
                updated_at=utc_now(),
            )
        )
    key = _insert_trace(runtime, pid, owner, release)
    legacy_key = _insert_trace(runtime, pid, owner, release)
    report = run_once(
        runtime, settings, project_id=pid, user_id=uid, source="interaction", authorized=True
    )
    assert report.registered == report.queued == 2
    reads = []

    @event.listens_for(runtime, "before_cursor_execute")
    def capture(conn, cursor, statement, params, context, many):
        if "from interaction_traces" in statement.lower():
            reads.append(statement)

    try:
        with Session(runtime) as db, db.begin():
            item = db.scalars(
                select(Feedback).join(Mention).where(Mention.source_ref == "trace:" + key)
            ).one()
            job_id = item.job_id
            check_scan_sources(db, item)
            private_columns = ("question", "answer", "sql_attempts")
            assert reads and all(field not in sql for sql in reads for field in private_columns)
            reads.clear()
            db.get(ProjectMember, (pid, uid)).role_id = "user"
        run_claimed_job(runtime, job_id, settings=settings)
    finally:
        event.remove(runtime, "before_cursor_execute", capture)
    assert not reads
    with Session(runtime) as db, db.begin():
        item, mention = db.execute(
            select(Feedback, Mention).join(Mention).where(Feedback.job_id == job_id)
        ).one()
        assert item.status == "SOURCE_UNAVAILABLE"
        assert "核对特定客户的私有订单数量" not in str((item.details, mention.fields))
        # Simulate a feedback row registered before this change as well.
        item, mention = db.execute(
            select(Feedback, Mention)
            .join(Mention)
            .where(Mention.source_ref == "trace:" + legacy_key)
        ).one()
        legacy = dict(question="旧版交互问题", missing_concepts=["旧版交互问题"])
        item.details = dict(item.details, **legacy)
        item.details.pop("trace_id")
        mention.fields = dict(mention.fields, **legacy)
        db.flush()
        assert traces.purge_expired_traces(db, pid) == 0
        db.refresh(item)
        db.refresh(mention)
        assert "旧版交互问题" not in str((item.details, mention.fields))
        traces.bind_trace_scope(db, pid, owner)
        now = utc_now()
        # A column predicate would also require the expired row to pass SELECT RLS.
        expiry = update(InteractionTrace).values(
            completed_at=now - timedelta(days=31), expires_at=now - timedelta(days=1)
        )
        assert db.execute(expiry).rowcount == 2
        assert traces.purge_expired_traces(db, pid) == 2
    with Session(runtime) as db:
        traces.bind_trace_scope(db, pid, mode="review")
        assert db.scalars(select(InteractionTrace)).all() == []
        rows = db.execute(
            select(Feedback.details, Mention.fields).join(Mention).where(Feedback.project_id == pid)
        ).all()
        assert len(rows) == 2
        assert {details["source_refs"][0] for details, _ in rows} == {
            "trace:" + key,
            "trace:" + legacy_key,
        }
        for details, fields in rows:
            persisted = json.dumps([details, fields], ensure_ascii=False)
            assert "核对特定客户的私有订单数量" not in persisted
            assert "旧版交互问题" not in persisted
            assert details["missing_concepts"] == fields["missing_concepts"] == []


@pytest.mark.parametrize("scenario", ["retry", "late", "canonical", "ownership", "new_plan"])
def test_external_repeated_sql_uses_each_execution_once(stores, sandbox_pg, scenario):
    from test_project_mcp import account, initialize

    from semantica_agent.modules.mcp.models import McpSession
    from semantica_agent.modules.query.execution import Execution
    from semantica_agent.modules.query.plans import QueryPlan

    pid, uid, runtime, _ = stores
    client = sandbox_pg[0]
    root = f"/api/v1/distillation/{pid}"
    policy = root + "/governance/policy"
    assert client.put(policy, json={"allow_interaction_upload": True}).is_success
    initialize(client, account(client, project=pid, upload=True)[0], "/mcp/" + pid)
    now = utc_now()
    ids = [uuid4().hex, uuid4().hex]
    versions = [uuid4().hex, uuid4().hex]
    sql = "SELECT SUM(price) AS p FROM sales WHERE price <> 7"
    with Session(runtime) as db, db.begin():
        ctx = db.scalars(select(McpSession).filter_by(project_id=pid)).one()
        ctx.release_id = ctx.searched_release = "v1"
        plan = QueryPlan(
            slot=uuid4().hex,
            project_id=pid,
            user_id=uid,
            release_id="v1",
            mcp_session=ctx.session_hash,
            selected_refs=[],
        )
        db.add(plan)
        db.flush()
        if scenario != "retry":
            # Relative to upload at 10:15, A finished at 10:00 and B executed at 10:10.
            executed = now - timedelta(minutes=5)
            plan.validation = dict(sql=sql, version=versions[0], dialect="Doris")
            if scenario == "new_plan":
                plan.validation = dict(plan.validation, updated_at=executed.isoformat())
            else:
                db.add(
                    Execution(
                        query_exec_id=ids[0],
                        slot=plan.slot,
                        version=versions[0],
                        user_id=uid,
                        project_id=pid,
                        release_id="v1",
                        job_id=uuid4().hex,
                        credential_digest=uuid4().hex,
                        validation=plan.validation,
                        status="completed",
                        created_at=executed,
                        updated_at=executed,
                    )
                )
            db.flush()

            def upload(turn, completed_at, version=1, query=sql):
                result = traces.submit_external_trace(
                    db,
                    ctx,
                    dict(
                        client_turn_id=turn,
                        version=version,
                        consent=True,
                        complete=True,
                        question="复核",
                        answer="完成",
                        completed_at=completed_at,
                        sql_attempts=[dict(sql=query, status="executed")],
                    ),
                )
                return db.get(InteractionTrace, result["trace_id"]).sql_attempts[0]

            if scenario in ("late", "new_plan"):
                assert upload("A", now - timedelta(minutes=15))["verified_status"] is None
            elif scenario == "canonical":
                query = "select sum(price) p from sales where price != 7"
                assert upload("B", now, query=query)["verified_status"] == "executed"
            else:
                assert upload("B", now)["query_exec_id"] == ids[0]
                assert upload("B", now, version=2)["query_exec_id"] == ids[0]
                assert upload("C", now)["verified_status"] is None
            return
        for i, status in enumerate(("failed", "completed")):
            plan.validation = dict(sql=sql, version=versions[i], dialect="Doris")
            db.add(
                Execution(
                    query_exec_id=ids[i],
                    slot=plan.slot,
                    version=versions[i],
                    user_id=uid,
                    project_id=pid,
                    release_id="v1",
                    job_id=uuid4().hex,
                    credential_digest=uuid4().hex,
                    validation=plan.validation,
                    status=status,
                    created_at=now - timedelta(seconds=2 - i),
                    updated_at=now,
                )
            )
        db.flush()
        statuses = ["execution_failed", "executed"]
        body = dict(
            client_turn_id="retry",
            version=1,
            consent=True,
            complete=True,
            question="复核",
            answer="完成",
            completed_at=now,
            sql_attempts=[dict(sql=sql, status=s) for s in statuses],
        )
        receipt = traces.submit_external_trace(db, ctx, body)
        single = traces.submit_external_trace(
            db, ctx, dict(body, version=3, sql_attempts=[dict(sql=sql, status="executed")])
        )
        plan.validation = dict(sql="SELECT 2", version=uuid4().hex, dialect="Doris")
        db.flush()
        latest = traces.submit_external_trace(
            db,
            ctx,
            dict(body, version=4, sql_attempts=[dict(sql=" select  2;", status="executed")]),
        )
    attempts = client.get(root + "/traces/" + receipt["trace_id"]).json()["data"]["sql_attempts"]
    assert [a["status"] for a in attempts] == statuses
    assert [a["verified_status"] for a in attempts] == statuses
    assert [a["attempt_seq"] for a in attempts] == [1, 2]
    assert [a["version"] for a in attempts] == versions
    assert [a["query_exec_id"] for a in attempts] == ids
    ambiguous = client.get(root + "/traces/" + single["trace_id"]).json()["data"]["sql_attempts"]
    assert ambiguous[0]["verified_status"] is None
    verified = client.get(root + "/traces/" + latest["trace_id"]).json()["data"]["sql_attempts"]
    assert verified[0]["status"] == "executed" and verified[0]["verified_status"] == "validated"
    assert verified[0]["query_exec_id"] is None
    with Session(runtime) as db, db.begin():
        ctx = db.scalars(select(McpSession).filter_by(project_id=pid)).one()
        # A different turn cannot reuse the already-claimed validation version.
        other_turn = traces.submit_external_trace(
            db,
            ctx,
            dict(
                body,
                client_turn_id="other_turn_val",
                version=1,
                sql_attempts=[dict(sql="SELECT 2", status="validated")],
            ),
        )
        # An unsubmitted draft cannot claim an earlier unclaimed execution either.
        unclaimed_draft = traces.submit_external_trace(
            db,
            ctx,
            dict(
                body,
                client_turn_id="draft_turn",
                version=1,
                sql_attempts=[dict(sql=sql, status="draft")],
            ),
        )
    other_attempts = client.get(root + "/traces/" + other_turn["trace_id"]).json()["data"][
        "sql_attempts"
    ]
    assert other_attempts[0]["verified_status"] is None
    draft_attempts = client.get(root + "/traces/" + unclaimed_draft["trace_id"]).json()["data"][
        "sql_attempts"
    ]
    assert draft_attempts[0]["verified_status"] is None
    with Session(runtime) as db, db.begin():
        ctx = db.scalars(select(McpSession).filter_by(project_id=pid)).one()
        assert traces.submit_external_trace(db, ctx, body)["duplicate"]
        with pytest.raises(AppError) as exc:
            traces.submit_external_trace(db, ctx, dict(body, version=2))
        assert exc.value.code == "TRACE_VERSION_CONFLICT"
