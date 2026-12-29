"""S11 source registration via Web and CLI, against a real local publication."""

from itertools import permutations

from test_agent_runners_and_probes import _seed_user
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_project_mcp import account, call, initialize

ROOT = "/api/v1/distillation/kb_gamma"
MCP = "/mcp/kb_gamma"
GAP = dict(
    user_question="有效订单如何计算", missing_concepts=["有效订单"], searched_scope="订单口径"
)


def test_correction_is_bound_to_owner_and_release(chat):
    client, _, path = setup(chat)
    message = events(client.post(path + "/messages", json=BODY))[0]
    payload = dict(
        message_id=message["message_id"], reason="未考虑退票", expected_definition="排除退票"
    )
    url = path + "/corrections"
    peer = _seed_user(chat[1], user_id="peer", username="peer", role_id="admin")
    assert client.post(url, json=payload, headers=peer).status_code == 404
    receipt = data(client.post(url, json=payload))
    for order in permutations(payload.items()):
        assert data(client.post(url, json=dict(order))) == dict(
            receipt, registration_kind="replayed", auto_draft_triggered=False
        )
    assert receipt["receipt_id"] and receipt["registration_kind"] == "created"
    assert receipt["channel"] == "correction" and receipt["auto_draft_triggered"]
    items = data(client.get(ROOT + "/correction/items"))["items"]
    assert len(items) == 1 and items[0]["trigger_count"] == 1
    assert items[0]["release_id"] == message["release_id"]
    assert not data(client.get(ROOT + "/gaps/items"))["items"]


def test_gap_requires_search_and_replay_is_stable(chat):
    client, _, _ = setup(chat)
    h = initialize(client, account(client, project="kb_gamma")[0], MCP)

    def report(**changes):
        return call(client, h, "report_knowledge_gap", MCP, **dict(GAP, **changes))

    assert report()["isError"]
    assert not call(client, h, url=MCP, query="订单口径")["isError"]
    assert report(candidate_b_tables=["warehouse.orders"])["isError"]
    receipt = report()["structuredContent"]
    assert receipt["status"] == "pending_triage" and not receipt["auto_draft_triggered"]
    for order in permutations(GAP.items()):
        assert call(client, h, "report_knowledge_gap", MCP, **dict(order))[
            "structuredContent"
        ] == dict(receipt, auto_draft_triggered=False)
    items = data(client.get(ROOT + "/gaps/items"))["items"]
    assert len(items) == 1 and items[0]["trigger_count"] == 1
    assert items[0]["item_id"] == receipt["gap_id"]
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.jobs.models import BackgroundJob

    with Session(client.app.state.engine) as db:
        assert db.get(Feedback, receipt["gap_id"]).job_id is None
        assert not db.scalar(select(BackgroundJob).filter_by(kind="feedback.intake"))
    assert items[0]["source_kind"] == "mcp_gap" and items[0]["requires_manual_review"]
    assert data(client.get(ROOT + "/gaps/items?source_kind=mcp_supplement"))["total"] == 0
    assert data(client.get(ROOT + "/gaps/items?source_kind=mcp_gap"))["total"] == 1


def test_legacy_interaction_question_is_hidden_in_list_detail_and_search(chat):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation.feedback import Feedback

    client, _, path = setup(chat)
    message = events(client.post(path + "/messages", json=BODY))[0]
    payload = dict(message_id=message["message_id"], reason="核对", expected_definition="排除退票")
    key = data(client.post(path + "/corrections", json=payload))["item_id"]
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(Feedback, key)
        row.channel = "conversation"
        row.details = dict(
            row.details,
            source_kind="interaction",
            question="未经审计的问题",
            missing_concepts=["过期交互中的概念"],
            trace_id=None,
        )
    url = ROOT + "/conversation/items"
    for item in (data(client.get(url))["items"][0], data(client.get(url + "/" + key))):
        assert item["question"] == "完整交互采集"
        assert item["missing_concepts"] == []
    for keyword in ("未经审计", "过期交互"):
        assert data(client.get(url, params=dict(keyword=keyword)))["total"] == 0


def test_budget_retry_preserves_evidence_and_only_creates_review(chat, monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation import investigation
    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.distillation.usecases import (
        CreateProposalRequest,
        EvidenceAnchorInput,
    )
    from semantica_agent.modules.jobs.usecases import run_claimed_job
    from semantica_agent.modules.semantics.models import ZoneCFile

    client, _, path = setup(chat)
    engine = client.app.state.engine
    first = events(client.post(path + "/messages", json=BODY))
    payload = dict(
        message_id=first[0]["message_id"], reason="未考虑退票", expected_definition="排除退票"
    )
    key = data(client.post(path + "/corrections", json=payload))["item_id"]
    url = ROOT + "/correction/items/" + key
    anchor = EvidenceAnchorInput(target_ref="orders.md", excerpt="有效订单")

    def generate(engine, settings, **kwargs):
        assert kwargs["release_id"] == first[0]["release_id"]
        assert not {"attachments", "events", "model_id", "sql", "credentials"}.intersection(kwargs)
        if not kwargs["expert_hint"]:
            return investigation.InvestigationResult(
                "BUDGET_EXHAUSTED", evidence=[anchor], calls=12
            )
        concept = dict(
            concept="Order",
            type="ValueType",
            extends=["String"],
            description="已出票",
            annotations=dict(
                semantica=dict(
                    schema_version=1, ref="concept:review__order", display_name="有效订单"
                )
            ),
        )
        draft = CreateProposalRequest(
            source="correction",
            title="有效订单",
            evidence_items=[anchor],
            evidence_refs=[key],
            files=[
                dict(
                    file_path="ontology/order.ontology.yaml",
                    operation="create",
                    structured_doc=dict(
                        version="0.3.0.dev0", name="order", description="订单", ontology=[concept]
                    ),
                )
            ],
        )
        return investigation.InvestigationResult("RESOLVED", proposal=draft, evidence=[anchor])

    monkeypatch.setattr(investigation, "investigate", generate)

    def execute():
        with Session(engine) as db:
            job_id = db.get(Feedback, key).job_id
        assert run_claimed_job(engine, job_id, settings=chat[1]) == "succeeded"
        return data(client.get(url))

    stopped = execute()
    assert stopped["status"] == "BUDGET_EXHAUSTED" and stopped["evidence_refs"]
    assert stopped["error_code"] == "BUDGET_EXHAUSTED"
    with Session(engine) as db:
        assert db.get(Feedback, key).error_code == "BUDGET_EXHAUSTED"
    assert stopped["evidence_items"][0]["excerpt"] == "有效订单"
    hint = {"expert_hint": "以出票为准"}
    assert data(client.post(url + "/retry", json=hint))["evidence_refs"] == stopped["evidence_refs"]
    assert client.post(url + "/retry", json=hint).status_code == 409
    item = execute()
    assert item["error_code"] is None
    assert item["proposal_id"] and item["status"] == "RESOLVED"
    assert data(client.get(ROOT + "/items/" + item["proposal_id"]))["status"] == "pending_review"
    amended = dict(payload, expected_definition="计入退票")
    merged = data(client.post(path + "/corrections", json=amended))
    assert merged["item_id"] == key
    assert merged["registration_kind"] == "merged" and merged["auto_draft_triggered"]
    changed = data(client.get(url))
    assert changed["status"] == "open" and not changed["proposal_id"]
    decision = client.post(
        ROOT + "/items/" + item["proposal_id"] + "/decide",
        json=dict(action="approve", expected_revision=1),
    )
    assert decision.status_code == 409 and decision.json()["code"] == "FEEDBACK_CHANGED"
    with Session(engine) as db:
        assert not db.scalar(select(ZoneCFile))


def test_cli_gap_to_review_with_real_release_and_fake_platform(chat, monkeypatch):
    import json

    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from test_agent_runners_and_probes import PLAT_LITELLM_SECRET

    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.distillation.investigation import HttpInvestigator
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, _, _ = setup(chat)
    h = initialize(client, account(client, project="kb_gamma")[0], MCP)
    assert not call(client, h, url=MCP, query="订单口径")["isError"]
    key = call(client, h, "report_knowledge_gap", MCP, **GAP)["structuredContent"]["gap_id"]
    engine = client.app.state.engine
    seen = []
    url = ROOT + "/gaps/items/" + key

    with Session(engine) as db:
        assert not db.scalar(select(BackgroundJob).filter_by(kind="feedback.draft"))
    assert data(client.get(url))["proposal_id"] is None
    assert client.post(url + "/retry", json={"expert_hint": "  "}).is_client_error
    hint = "请核对出票要求。\n排除测试订单。"
    queued = data(client.post(url + "/retry", json={"expert_hint": hint}))
    assert queued["status"] == "open" and queued["requires_manual_review"]
    assert client.post(url + "/retry", json={"expert_hint": hint}).status_code == 409

    def complete(self, **kwargs):
        prompt = json.loads(json.loads(kwargs["request"])["messages"][-1]["content"])
        assert prompt["expert_hint"] == hint
        seen.append(kwargs["api_key"] == PLAT_LITELLM_SECRET)
        assert kwargs["api_key"].encode() not in kwargs["request"]
        return dict(definition="有效订单需已出票且非测试单。初版", citations=[1])

    monkeypatch.setattr(HttpInvestigator, "complete", complete)
    with Session(engine) as db:
        job_id = db.get(Feedback, key).job_id
    settings = chat[1].model_copy(update={"distillation_require_manual_approval": False})
    assert run_claimed_job(engine, job_id, settings=settings) == "succeeded"
    outcome = data(client.get(ROOT + "/gaps/items/" + key))
    assert seen == [True] and outcome["proposal_id"], outcome
    assert outcome["budget"]["model"] == "qwen-plus"
    assert outcome["budget"]["input_tokens"] > 0
    assert outcome["budget"]["unknown"] == 1
    assert outcome["budget"]["output_tokens"] == 4096
    proposal = data(client.get(ROOT + "/items/" + outcome["proposal_id"]))
    assert proposal["source"] == "gaps" and proposal["status"] == "pending_review"


def test_new_feedback_during_budget_failure_clears_error(chat, monkeypatch):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation import investigation
    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, _, path = setup(chat)
    message = events(client.post(path + "/messages", json=BODY))[0]
    payload = dict(
        message_id=message["message_id"], reason="原说明", expected_definition="排除退票"
    )
    key = data(client.post(path + "/corrections", json=payload))["item_id"]
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        row = db.get(Feedback, key)
        job = row.job_id
        row.details = {k: v for k, v in row.details.items() if k != "reasons"}

    def investigate(*args, **kwargs):
        assert kwargs["reason"] == "原说明"
        data(client.post(path + "/corrections", json=dict(payload, reason="补充说明")))
        return investigation.InvestigationResult("BUDGET_EXHAUSTED")

    monkeypatch.setattr(investigation, "investigate", investigate)
    assert run_claimed_job(engine, job, settings=chat[1]) == "succeeded"
    with Session(engine) as db:
        row = db.get(Feedback, key)
        assert row.status == "UNRESOLVED" and row.error_code is None
    detail = data(client.get(ROOT + "/correction/items/" + key))
    assert (
        detail["error_code"] is None
        and detail["content_version"] == 2
        and detail["budget_epoch"] == 0
    )


def test_lost_worker_and_conflicting_feedback(chat):
    from datetime import timedelta

    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.jobs.usecases import claim_job, scan_and_recover_jobs

    client, _, path = setup(chat)
    first = events(client.post(path + "/messages", json=BODY))
    payload = dict(
        message_id=first[0]["message_id"], reason="未考虑退票", expected_definition="排除退票"
    )
    url = path + "/corrections"
    for extra in (
        dict(reason="姓名：测试，编号：321"),
        dict(target_entity_ref="imaginary"),
        dict(attachments=[]),
    ):
        assert client.post(url, json=dict(payload, **extra)).status_code == 422
    key = data(client.post(url, json=payload))["item_id"]
    alt = dict(payload, expected_definition="计入退票")
    assert data(client.post(url, json=alt))["item_id"] == key
    item_url = ROOT + "/correction/items/" + key
    item = data(client.get(item_url))
    assert item["alternatives"] == ["计入退票"] and item["trigger_count"] == 2
    assert not data(client.get(ROOT + "/correction/items?keyword=missing"))["items"]
    assert client.get(ROOT + "/gaps/items/" + key).status_code == 404
    engine = client.app.state.engine
    with Session(engine) as db:
        job_id = db.get(Feedback, key).job_id
    claim = claim_job(engine, job_id)
    scan_and_recover_jobs(
        engine, lambda _: False, settings=chat[1], now=claim.lease_until + timedelta(seconds=1)
    )
    stopped = data(client.get(item_url))
    assert stopped["status"] == stopped["error_code"] == "SOURCE_UNAVAILABLE"
    with Session(engine) as db:
        assert db.get(Feedback, key).error_code == "SOURCE_UNAVAILABLE"
    assert data(client.post(item_url + "/retry", json={"expert_hint": ""}))["status"] == "open"


def test_gap_answered_by_existing_case_cannot_be_drafted(chat):
    client, _, _ = setup(chat)
    headers = initialize(client, account(client, project="kb_gamma")[0], MCP)
    assert not call(client, headers, url=MCP, query="订单口径")["isError"]
    receipt = call(client, headers, "report_knowledge_gap", MCP, **GAP)["structuredContent"]
    url = ROOT + "/gaps/items/" + receipt["gap_id"]
    (case,) = data(client.get(ROOT + "/inbox?source=gaps"))["items"]
    payload = dict(
        action="answered_by_existing", expected_generation=case["generation"], reason="见订单口径"
    )
    result = data(client.post(ROOT + "/cases/" + case["case_id"] + "/action", json=payload))
    assert result["status"] == "CLOSED"
    item = data(client.get(url))
    assert item["status"] == "closed" and not item["remaining"] and not item["proposal_id"]
    response = client.post(url + "/retry", json={"expert_hint": "请核对订单口径"})
    assert response.status_code == 409
