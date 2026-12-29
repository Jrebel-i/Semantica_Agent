"""Exercise private interactions through real chat, query and project scoped reads."""

from datetime import timedelta

from identity_helpers import seed_user_headers
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_document_snapshots import kb as kb
from test_mcp_knowledge_contributions import ok, policy
from test_project_mcp import account, initialize
from test_query_execution import card as card
from test_query_worker import confirmed as confirmed
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.envelope import utc_now
from semantica_agent.modules.distillation.interaction_traces import (
    InteractionTrace,
    conversation_traces,
)
from semantica_agent.modules.iam.models import AuthAuditLog

ROOT = "/api/v1/distillation/"
WEB = ROOT + "kb_gamma/traces"


def test_full_stream_private_until_authorized_and_purged_on_expiry(chat):
    client, _, path = setup(chat)
    response = client.post(path + "/messages", json=BODY)
    events(response)
    key = response.headers["X-Langfuse-Trace-Id"]
    page = data(client.get(WEB))
    assert page["total"] == 1
    assert page["items"][0]["trace_id"] == key
    assert "已出票" not in str(page) and BODY["content"] not in str(page)
    url = WEB + "/" + key
    assert client.get(ROOT + "dw_alpha/traces/" + key).status_code == 404
    assert client.get(url, headers={"Authorization": "Bearer invalid"}).status_code == 401
    denied = seed_user_headers(chat[1], user_id="usr_denied", username="denied", role_id="user")
    for endpoint in (WEB, url):
        assert client.get(endpoint, headers=denied).status_code == 403
    response = client.get(url)
    assert "no-store" in response.headers["cache-control"]
    detail = data(response)
    assert detail["question"] == BODY["content"]
    assert detail["answer"] == "已出票且非测试单。"
    assert detail["sql_attempts"] == [] and detail["complete"]
    with Session(client.app.state.engine) as db:
        read = db.scalar(
            select(AuthAuditLog).filter_by(target_id=key, action="interaction_trace_read")
        )
        assert read and read.project_id == "kb_gamma"
        rid = detail["release_id"]
        assert len(conversation_traces(db, "kb_gamma", rid)) == 1
        assert conversation_traces(db, "kb_gamma", rid, exclude_ids=[key]) == []
        assert conversation_traces(db, "dw_alpha", rid) == []
        db.get(InteractionTrace, key).expires_at = utc_now() - timedelta(seconds=1)
        db.commit()
    assert client.get(url).status_code == 404
    assert data(client.get(WEB))["total"] == 0
    with Session(client.app.state.engine) as db:
        assert db.get(InteractionTrace, key) is None


def test_client_attempts_order_missing_fields_and_unverified_execution(kb):
    client, _ = kb
    policy(client, allow_interaction_upload=True)
    h = initialize(client, account(client, upload=True)[0])
    body = dict(
        client_turn_id="turn-1",
        version=1,
        consent=True,
        complete=True,
        question="统计订单数",
        answer="按订单去重",
        completed_at=utc_now().isoformat(),
        sql_attempts=[
            dict(sql="SELECT", status="validation_failed"),
            dict(sql="SELECT 1", status="executed"),
        ],
    )

    def upload(**fields):
        result = ok(client, h, "submit_completed_interaction", **dict(body, **fields))
        return data(client.get(ROOT + "proj_kb/traces/" + result["trace_id"]))

    detail = upload()
    assert detail["complete"] and detail["source"] == "external"
    assert [a["sql"] for a in detail["sql_attempts"]] == ["SELECT", "SELECT 1"]
    assert all(a["verified_status"] is None for a in detail["sql_attempts"])
    missing = upload(version=2, answer=None, sql_attempts=None)
    assert missing["answer"] is None and missing["sql_attempts"] is None and not missing["complete"]
    with Session(client.app.state.engine) as db:
        assert not conversation_traces(db, "proj_kb", detail["release_id"])
    masked = upload(version=3, answer="Bearer private-credential", question="| 原始结果 |\n| --- |")
    assert not masked["complete"] and masked["answer"] is None and masked["question"] is None


def test_web_edit_retains_failed_sql_and_previous_attempt(card):
    client, base, event, factory = card
    url = base + "/revalidate-sql"
    assert client.post(url, json=dict(sql="SELECT", dialect="Doris")).status_code == 422
    data(client.post(url, json=dict(sql=event["sql"], dialect="Doris")))
    with factory() as db:
        row = db.scalars(select(InteractionTrace)).one()
        assert [a["status"] for a in row.sql_attempts] == [
            "validated",
            "validation_failed",
            "validated",
        ]
        assert row.sql_attempts[1]["sql"] == "SELECT"
        assert row.sql_attempts[2]["sql"] == event["sql"]


def test_postgres_migration_grants_runtime_only_and_disables_existing_uploads():
    import io

    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    cfg = build_alembic_config("postgresql+psycopg:///db")
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, "0071_zone_bc_reconcile_schema:0072_interaction_traces", sql=True)
    ddl = cfg.output_buffer.getvalue()
    assert ddl.count("allow_interaction_upload BOOLEAN DEFAULT false NOT NULL") == 2
    assert "ON public.interaction_traces" in ddl and "TO semantica_runtime" in ddl
    assert "TO semantica_builder" not in ddl


def test_query_rejection_records_only_version_and_state(confirmed):
    from semantica_agent.modules.warehouse.gateway import DtbGatewayError

    _, gateway, factory, run = confirmed

    def reject(**kwargs):
        raise DtbGatewayError(
            category="business_error", code="REJECTED", message="private-response"
        )

    gateway.submit_personal_query = reject
    with factory() as db:
        before = db.scalars(select(InteractionTrace)).one().sql_attempts[-1]
        assert before["status"] == "confirmed"
    run()
    with factory() as db:
        after = db.scalars(select(InteractionTrace)).one().sql_attempts[-1]
        assert after == dict(before, status="execution_failed", verified_status="execution_failed")


def test_interrupted_stream_keeps_only_delivered_text_and_is_ineligible(chat):
    client, pi, path = setup(chat)

    def interrupted(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "text", "text": "核对订单。"}
        raise RuntimeError("private-response")

    pi.stream = interrupted
    response = client.post(path + "/messages", json=BODY)
    frames = events(response)
    key = response.headers["X-Langfuse-Trace-Id"]
    assert "run.failed" in response.text
    visible = "".join(frame.get("delta", "") for frame in frames)
    detail = data(client.get(WEB + "/" + key))
    assert detail["answer"] == (visible or None) and not detail["complete"]
    assert "private-response" not in str(detail)
    with Session(client.app.state.engine) as db:
        assert not conversation_traces(db, "kb_gamma", detail["release_id"])
