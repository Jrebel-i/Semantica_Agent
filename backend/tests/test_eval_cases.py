from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_tickets import ROOT, prepare

URL = "/api/v1/eval/kb_gamma/cases"
GOLD = dict(question="什么是有效订单？", expected_answer="已出票且非测试单")


def test_preview_and_atomic_import(chat):
    client, _ = chat
    invalid = [GOLD, {}, None, dict(GOLD, gold_sql="SELECT 1"), dict(GOLD, unknown=True)]
    for preview in (True, False):
        report = data(client.post(URL, json=dict(preview=preview, items=invalid)))
        assert report["valid_count"] == 1 and [e["row"] for e in report["errors"]] == [2, 3, 4, 5]
        assert not report["items"] and not data(client.get(URL))["total"]
    assert data(client.post(URL, json=dict(preview=True, items=[GOLD])))["valid_count"] == 1
    assert not data(client.get(URL))["total"]
    report = data(client.post(URL, json=dict(preview=False, items=[GOLD, GOLD])))
    assert len(report["items"]) == 2
    assert data(client.get(URL + "?page_size=1&keyword=有效"))["total_pages"] == 2
    assert client.post(URL, content=b"x" * 1048577).status_code == 413


def test_promoted_ticket_requires_review_and_retains_old_gold(chat):
    client, _, vote = prepare(chat)
    ticket = ROOT + "/" + data(client.post(vote))["ticket_id"]
    data(client.post(ticket + "/approve"))
    ids = [data(client.post(ticket + "/promote-to-eval"))["case_id"] for _ in range(2)]
    (row,) = data(client.get(URL))["items"]
    assert ids == [row["case_id"]] * 2 and row["status"] == "pending_review"
    assert row["gold"]["references"] and not row["gold"]["gold_sql"]
    url = URL + "/" + ids[0]

    def change(rev, action, **kw):
        return client.put(url, json=dict(expected_revision=rev, action=action, **kw))

    assert change(1, "enable").status_code == 409
    assert data(change(1, "approve"))["reviewer_id"]
    assert change(1, "edit", gold=GOLD).status_code == 409
    assert data(change(2, "disable"))["status"] == "disabled"
    assert data(change(3, "enable"))["status"] == "approved"
    updated = data(change(4, "edit", gold=GOLD))
    assert updated["status"] == "pending_review" and updated["revision"] == 5
    assert not updated["reviewer_id"] and not data(client.get(URL + "?status=approved"))["items"]
    assert (
        client.put(
            url.replace("kb_gamma", "dw_alpha"), json=dict(expected_revision=5, action="approve")
        ).status_code
        == 404
    )
    from sqlalchemy.orm import Session

    from semantica_agent.modules.evaluation.cases import CaseRevision, select_enabled

    with Session(client.app.state.engine) as db:
        original = db.get(CaseRevision, (ids[0], 2))
        assert original.gold == row["gold"] and original.status == "approved"
        assert select_enabled(db, "kb_gamma", None) == []
    data(change(5, "approve"))
    with Session(client.app.state.engine) as db:
        assert [r.revision for r in select_enabled(db, "kb_gamma", ids[:1])] == [6]
        assert not select_enabled(db, "dw_alpha", None)


def test_upgrade_imports_existing_transfers_once(chat):
    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    client, _, vote = prepare(chat)
    endpoint = ROOT + "/" + data(client.post(vote))["ticket_id"]
    data(client.post(endpoint + "/approve"))
    key = data(client.post(endpoint + "/promote-to-eval"))["case_id"]
    cfg = build_alembic_config(chat[1].database_url)
    command.downgrade(cfg, "0044_source_scans")
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")
    (row,) = data(client.get(URL))["items"]
    assert row["case_id"] == key and row["status"] == "pending_review"
    assert row["gold"]["references"] and not row["gold"]["gold_sql"]


def test_unauthorized_and_ineligible_selection(chat):
    import pytest
    from sqlalchemy.orm import Session
    from test_agent_runners_and_probes import _seed_user

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.evaluation.cases import select_enabled

    client, settings = chat
    outsider = _seed_user(settings, user_id="peer", username="guest", role_id="user")
    body = dict(preview=False, items=[dict(question="需要澄清什么")])
    assert client.post(URL, json=body, headers=outsider).status_code == 403
    assert client.get(URL, headers=outsider).status_code == 403
    (row,) = data(client.post(URL, json=body))["items"]
    key = row["case_id"]
    approval = dict(action="approve", expected_revision=1)
    assert client.put(URL + "/" + key, json=approval, headers=outsider).status_code == 403
    assert client.put(URL + "/" + key, json=approval).status_code == 422
    with Session(client.app.state.engine) as db:
        for ids in ([key], [], [key, key], ["foreign"]):
            with pytest.raises(AppError):
                select_enabled(db, "kb_gamma", ids)


def test_b_only_ticket_does_not_lose_warehouse_references():
    from types import SimpleNamespace

    from semantica_agent.modules.evaluation.cases import promote

    rows = []
    ticket = SimpleNamespace(
        question="销量怎么计算",
        case_id="c",
        ticket_id="t",
        references=[],
        tables=["shop.orders.items"],
        clarification="",
    )
    project = SimpleNamespace(project_type="warehouse", project_id="dw")
    promote(SimpleNamespace(add=rows.append), project, "actor", ticket)
    assert rows[0].gold["references"] == ticket.tables
    ticket.tables *= 2
    ticket.references = [f"doc-{i}" for i in range(32)]
    promote(SimpleNamespace(add=rows.append), project, "actor", ticket)
    assert rows[1].gold["references"] == []


def _numeric_document(chat, monkeypatch):
    from uuid import UUID, uuid4

    from semantica_agent.modules.documents import usecases

    # A UUID4 prefix can contain an uninterrupted run of eleven or more digits.
    first = UUID("12345678-9012-4abc-8123-456789abcdef")
    with monkeypatch.context() as patch:
        ids = iter([first])
        patch.setattr(usecases, "uuid4", lambda: next(ids, None) or uuid4())
        client, _, vote = prepare(chat)
    ticket = ROOT + "/" + data(client.post(vote))["ticket_id"]
    ref = "doc_" + first.hex[:14]
    assert ref in data(client.post(ticket + "/approve"))["references"]
    return client, ticket, ref


def test_numeric_document_survives_transfer_review_and_recall(chat, monkeypatch):
    from test_eval_runs import ROOT as RUNS
    from test_eval_runs import START, process

    from semantica_agent.modules.chat import sandbox

    client, ticket, ref = _numeric_document(chat, monkeypatch)
    key = data(client.post(ticket + "/promote-to-eval"))["case_id"]
    url = URL + "/" + key
    for revision, action in enumerate(("approve", "disable", "enable", "edit", "approve"), 1):
        payload = dict(expected_revision=revision, action=action)
        if action == "edit":
            payload["gold"] = dict(question="订单口径", references=[ref, ref])
        row = data(client.put(url, json=payload))
        assert row["revision"] == revision + 1 and ref in row["gold"]["references"]
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: client.app.state.chat_sandbox)
    run = data(client.post(RUNS, json=START))
    assert process(client) == "succeeded"
    report = data(client.get(RUNS + "/" + run["run_id"]))
    assert report["recall"] == dict(denominator=1, value=1)
    assert report["items"][0]["missing_refs"] == []


def test_numeric_document_exemption_is_project_and_field_specific(chat, monkeypatch):
    client, _, ref = _numeric_document(chat, monkeypatch)
    same = dict(GOLD, references=[ref])
    other = URL.replace("kb_gamma", "dw_alpha")
    altered = [ref[:-1] + "b", ref.upper(), "ｄ" + ref[1:], "x" + ref, ref + "x", "13800000000"]
    mixed = [
        same,
        None,
        *(dict(same, references=[ref, value]) for value in altered),
        dict(same, question=ref),
        dict(same, expected_answer=ref),
        dict(same, clarifications=[ref]),
        same,
    ]
    for preview in (True, False):
        report = data(client.post(URL, json=dict(preview=preview, items=mixed)))
        assert report["valid_count"] == 2
        assert [e["row"] for e in report["errors"]] == list(range(2, len(mixed)))
        assert not report["items"] and not data(client.get(URL))["total"]
        foreign = data(client.post(other, json=dict(preview=preview, items=[same])))
        assert foreign["valid_count"] == 0 and not foreign["items"]
        assert [e["row"] for e in foreign["errors"]] == [1]
        imported = data(client.post(URL, json=dict(preview=preview, items=[same])))
        assert imported["valid_count"] == 1 and len(imported["items"]) == int(not preview)
    (item,) = imported["items"]
    assert item["gold"]["references"] == [ref]
    approved = client.put(
        URL + "/" + item["case_id"], json=dict(action="approve", expected_revision=1)
    )
    assert data(approved)["status"] == "approved"

    from sqlalchemy import event

    reads = []

    @event.listens_for(client.app.state.engine, "before_cursor_execute")
    def track(conn, cursor, statement, params, context, many):
        if "zone_a_documents" in statement:
            reads.append(statement)

    for gold, expected in ((GOLD, 0), (dict(GOLD, references=[ref] * 32), 1)):
        reads.clear()
        batch = data(client.post(URL, json=dict(preview=True, items=[gold] * 100)))
        assert batch["valid_count"] == 100 and len(reads) == expected
