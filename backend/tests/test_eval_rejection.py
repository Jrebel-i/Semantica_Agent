"""Review real S08 and S09 refusals through the evaluation API, with a local runner."""

import pytest
from native_query_helpers import chat_path
from sqlalchemy import select
from test_build_sources import prepare_warehouse
from test_chat_sessions import data
from test_cli_execution import ARGS
from test_eval_runs import START, approve, process
from test_join_proofs import approved, release
from test_mcp_validation_parity import QUESTION
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import REFUND, _next

from semantica_agent.modules.chat import sandbox
from semantica_agent.modules.query.execution import Execution


@pytest.fixture
def card(warehouse):
    client, _, factory, _ = warehouse
    chat_path(client)
    prepare_warehouse(warehouse)
    return client, factory


def evaluate(card, monkeypatch, view, question, expected, frame=None):
    client, factory = card
    state = client.app.state
    root = "/api/v1/eval/proj_dw"
    case = approve(
        client,
        dict(question=question, expected_answer=expected, references=["missing"]),
        root + "/cases",
    )

    def stream(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        if frame:
            yield frame
            yield {"type": "completed"}

    monkeypatch.setattr(state.chat_sandbox, "stream", stream)
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: state.chat_sandbox)
    args = dict(START, case_ids=[case["case_id"]], client_request_id=case["case_id"])
    started = data(client.post(root + "/runs", json=args))
    assert process(client) == "succeeded"
    report = data(client.get(root + "/runs/" + started["run_id"]))
    assert report["release_id"] == view.release_id
    (item,) = report["items"]
    assert item["query"] is None and not item["query_exec_ids"]
    with factory() as db:
        assert db.scalar(select(Execution)) is None
    return item


def test_missing_physical_column_is_an_auditable_expected_refusal(card, warehouse, monkeypatch):
    gateway = warehouse[1]
    field = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    field["column_name"] = "refund_new"
    _next(warehouse)
    view = release(warehouse)()
    assert REFUND not in view.manifest["quarantine"]
    assert view.manifest["evidence"][REFUND]["sql_eligible"]
    for expected in ("EVAL_MAPPING_UNAVAILABLE", "EVAL_JOIN_FANOUT", "常规回答"):
        item = evaluate(card, monkeypatch, view, REFUND, expected)
        assert item["error_code"] == "EVAL_MAPPING_UNAVAILABLE"
        passed = expected == "EVAL_MAPPING_UNAVAILABLE"
        assert item["status"] == ("completed" if passed else "failed")
        assert item["answer_ok"] is passed and item["missing_refs"] == ["missing"]


def test_duplicate_aggregation_refusal_must_match_the_reviewed_reason(card, warehouse, monkeypatch):
    approved(warehouse[0])
    view = release(warehouse)()
    wrong = ARGS["sql"].replace("COUNT(t.ticket_no)", "COUNT(d.terminal_id)")
    frame = dict(type="sql", sql=wrong)
    code = "EVAL_JOIN_FANOUT"
    for expected in (code, "EVAL_MAPPING_UNAVAILABLE", "常规回答"):
        item = evaluate(card, monkeypatch, view, QUESTION, expected, frame)
        assert item["error_code"] == code
        assert item["status"] == ("completed" if expected == code else "failed")
        assert item["answer_ok"] is (expected == code)
    interrupted = evaluate(card, monkeypatch, view, QUESTION, code)
    assert interrupted["status"] == "failed" and not interrupted["answer_ok"]
    for expected in (code, "EVAL_MAPPING_UNAVAILABLE"):
        echoed = evaluate(
            card, monkeypatch, view, QUESTION, expected, dict(type="text", text=expected)
        )
        assert echoed["answer_ok"] is False and echoed["status"] == "failed"
        assert echoed["error_code"] == "EVAL_EXPECTED_REJECTION_MISSING"
