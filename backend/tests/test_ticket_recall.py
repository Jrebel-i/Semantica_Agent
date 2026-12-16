"""S12 approved examples supplement a pinned S08 search."""

import pytest
from test_chat_sessions import chat as chat
from test_document_snapshots import kb as kb

from semantica_agent.modules.evaluation.recall import EvaluationExclusions
from semantica_agent.modules.evaluation.sanitize import variant_key


@pytest.mark.parametrize(
    "ticket_id,question,excluded",
    [
        ("source", "旧问题已修改", True),
        ("other", "  安卓 端 ＡＰＰ 有效订单？", True),
        ("other", "净出票数", True),
        ("other", "按机型分组的有效订单", False),
    ],
)
def test_case_exclusions_precede_ranking(ticket_id, question, excluded):
    case = EvaluationExclusions(
        frozenset({"source"}), frozenset({"安卓端 app 有效订单", "净出票数"})
    )
    assert case.excludes(ticket_id, question) is excluded


def test_pinned_keyword_examples_and_case_exclusions(kb):
    from types import SimpleNamespace

    from sqlalchemy.orm import Session
    from test_build_incremental import execute, submit
    from test_document_snapshots import publish_version

    from semantica_agent.modules.builds.models import CurrentRelease
    from semantica_agent.modules.evaluation.models import Recall, Ticket
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.mcp.evidence import search
    from semantica_agent.modules.projects.models import Project

    client, settings = kb
    state = client.app.state
    task = publish_version(client, settings)
    execute(client, submit(client, "full"))
    pid = "proj_kb"
    with Session(state.engine) as db, db.begin():
        user = db.get(Project, pid).created_by
        rid = db.get(CurrentRelease, pid).release_id
        for key, question, changes in [
            ("first", "订单口径", {}),
            ("second", "退款订单口径", {}),
            ("variant", "订单 口径？", {}),
            ("other", "酒店价格", {}),
            ("wrong", "订单口径", dict(project_id="other")),
            ("version", "订单口径", dict(release_id="old")),
            ("backend", "订单口径", dict(backend="other")),
            ("unknown", "订单口径", dict(references=["doc_not_published"])),
        ]:
            fields = (
                dict(
                    ticket_id=key,
                    question=question,
                    clarification="",
                    project_id=pid,
                    release_id=rid,
                    backend="postgresql",
                    references=[task["doc_id"]],
                    created_at=_utc_now(),
                )
                | changes
            )
            db.add(
                Ticket(
                    **fields,
                    message_id=key,
                    voter_id=user,
                    voter="审校员",
                    tables=[],
                    status="approved",
                )
            )
            db.flush()
            db.add(Recall(**fields, variant_key=variant_key(fields["question"])))
    context = SimpleNamespace(
        project_id=pid, user_id=user, release_id=rid, backend="postgresql", evidence={}
    )
    actor = SimpleNamespace(project_type="knowledge_only")

    def tickets(**options):
        results, _ = search(
            state, actor, context, dict(query="订单口径", zones=["TICKETS"], **options)
        )
        return [r["ticket_id"] for r in results["similar_tickets"]]

    assert tickets(top_k=1) == ["first"]
    assert set(tickets()) == {"first", "second", "variant"}
    assert not context.evidence
    context.evaluation = EvaluationExclusions(frozenset({"first"}), frozenset({"订单口径"}))
    with Session(state.engine) as db, db.begin():
        for n in range(101):
            fields = dict(
                ticket_id=f"copy-{n}",
                project_id=pid,
                release_id=rid,
                backend="postgresql",
                created_at=_utc_now(),
                references=[task["doc_id"]],
                question="订单口径？",
                clarification="",
            )
            db.add(
                Ticket(
                    **fields,
                    message_id=f"copy-{n}",
                    voter_id=user,
                    voter="审校员",
                    tables=[],
                    status="approved",
                )
            )
            db.flush()
            db.add(Recall(**fields, variant_key=variant_key(fields["question"])))
    assert tickets(top_k=1) == ["second"]
    context.evaluation = None
    context.is_evaluation = True
    result, _ = search(state, actor, context, dict(query="订单口径"))
    assert not result["similar_tickets"] and result["a_zone_chunks"]


def test_mcp_reads_approval_and_removal_without_reopening_session(chat):
    from test_chat_runs import BODY, events, publish, setup
    from test_chat_sessions import data
    from test_project_mcp import account, call, initialize

    client, _, path = setup(chat)
    frames = events(client.post(path + "/messages", json=BODY))
    vote = path + "/messages/" + frames[0]["message_id"] + "/upvote-ticket"
    key = data(client.post(vote))["ticket_id"]
    url = "/mcp/kb_gamma"
    token, _ = account(client, project="kb_gamma")
    headers = initialize(client, token, url)

    def ask(h, **options):
        result = call(client, h, url=url, query=BODY["content"], **options)
        assert not result["isError"], result
        return result["structuredContent"]

    assert not ask(headers)["similar_tickets"]
    item = "/api/v1/tickets/kb_gamma/" + key
    assert data(client.post(item + "/approve"))["status"] == "approved"
    expected = [dict(ticket_id=key, question=BODY["content"])]
    isolated = ask(headers, zones=["TICKETS"])
    assert isolated["similar_tickets"] == expected
    assert not isolated["a_zone_chunks"] and not isolated["c_zone_hits"]
    assert not ask(headers, zones=["A"])["similar_tickets"]
    normal = ask(headers)
    assert normal["similar_tickets"] == expected and normal["a_zone_chunks"]
    publish(client, chat[1], "第二版")
    assert not ask(initialize(client, token, url))["similar_tickets"]
    assert ask(headers)["similar_tickets"] == expected
    assert data(client.delete(item))["status"] == "removed"
    assert not ask(headers, zones=["TICKETS"])["similar_tickets"]
    assert not ask(headers)["similar_tickets"]


def test_withdrawn_a_source_blocks_ticket_only_search(chat):
    from test_chat_runs import BODY, events, setup
    from test_chat_sessions import data
    from test_project_mcp import account, call, initialize

    client, _, path = setup(chat)
    frames = events(client.post(path + "/messages", json=BODY))
    vote = path + "/messages/" + frames[0]["message_id"] + "/upvote-ticket"
    key = data(client.post(vote))["ticket_id"]
    item = data(client.post("/api/v1/tickets/kb_gamma/" + key + "/approve"))
    url = "/mcp/kb_gamma"
    token, _ = account(client, project="kb_gamma")
    headers = initialize(client, token, url)

    def read():
        reply = call(client, headers, url=url, query=BODY["content"], zones=["TICKETS"])
        return reply["structuredContent"]["similar_tickets"]

    assert read()
    doc = "/api/v1/knowledge/kb_gamma/zone-a/documents/" + item["references"][0]
    assert client.patch(doc + "/flags", json={"is_deprecated": True}).is_success
    assert not read()


def test_exclusions_match_a_redacted_table_or_contact():
    case = EvaluationExclusions(
        frozenset({"original"}), frozenset({"统计 hive.dw.orders 订单", "联系 13800000000 的订单"})
    )
    assert case.excludes("second", "统计 引用表 订单")
    assert case.excludes("third", "联系 [已脱敏] 的订单")
