"""Isolated Unix-socket PostgreSQL with the production runtime and builder grants."""

from datetime import timedelta
from uuid import uuid4

import pytest
import test_pg_store as store
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_project_pg import BASE, PAYLOAD

from semantica_agent.core.envelope import utc_now
from semantica_agent.modules.chat.journal import append
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.distillation import interaction_traces as traces
from semantica_agent.modules.distillation.interaction_traces import InteractionTrace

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
