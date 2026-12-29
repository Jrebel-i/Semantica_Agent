from datetime import UTC, datetime, timedelta, timezone

from sqlalchemy import select
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_feedback import ROOT
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.feedback import Feedback


def window():
    now = datetime.now(UTC)
    return dict(
        start=(now - timedelta(days=1)).isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        limit=20,
        authorized=True,
    )


def test_explicit_owner_scan_withdrawal_and_replay(chat):
    client, _, path = setup(chat)
    question = dict(BODY, content="有效订单")
    events1 = events(client.post(path + "/messages", json=question))
    correction = dict(
        message_id=events1[0]["message_id"],
        reason="口径范围不明确",
        expected_definition="有效订单需已出票且非测试单",
    )
    receipt = data(client.post(path + "/corrections", json=correction))
    item = data(client.get(ROOT + "/correction/items/" + receipt["item_id"]))
    submitted = datetime.fromisoformat(item["created_at"])
    url = ROOT + "/conversation/extract"
    payload = window()
    for extra in [
        dict(authorized=False),
        dict(authorized=1),
        dict(start=payload["end"]),
        dict(limit=101),
    ]:
        assert client.post(url, json=dict(payload, **extra)).status_code == 422
    # The same correction belongs only to the window starting at its submission instant.
    edges = [submitted.astimezone(timezone(timedelta(hours=h))).isoformat() for h in (8, -8)]
    for edge in edges:
        earlier = data(client.post(url, json=dict(payload, end=edge)))
        assert earlier["scanned"] == earlier["queued"] == 0
    report = data(client.post(url, json=dict(payload, start=edges[0])))
    assert report["queued"] == 1 and report["drafted"] == 0
    retry = data(client.post(url, json=dict(payload, start=edges[1])))
    assert retry["queued"] == 0 and retry["deduplicated"] == 1
    listing = data(client.get(ROOT + "/conversation/items"))
    assert listing["total"] == 1
    assert listing["items"][0]["source_kind"] == "correction"
    assert data(client.get(ROOT + "/conversation/scans"))[0]["scan_id"] == retry["scan_id"]
    engine = client.app.state.engine
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    with create_session_factory(engine)() as db:
        job = db.get(Feedback, listing["items"][0]["item_id"]).job_id
    data(client.delete(path))
    assert run_claimed_job(engine, job, settings=chat[1]) == "succeeded"
    assert data(client.get(ROOT + "/conversation/scans"))[1]["failed"] == 1


def test_history_bounded_grouped_and_never_saved_raw(warehouse, monkeypatch):
    from test_build_sources import prepare_warehouse
    from test_join_proofs import release
    from test_query_mapping import SALES

    client, _, factory, _ = warehouse
    from test_agent_runners_and_probes import PLAT_LITELLM_SECRET
    from test_document_migration import _FakeDualModelClient
    from test_document_snapshots import publish_version, put_migration_models

    state = client.app.state
    state.zone_a_migration_client = _FakeDualModelClient()
    data(put_migration_models(client, api_key=PLAT_LITELLM_SECRET))
    claim = "净销售额 net_sales_amt 按业务净额汇总。"
    publish_version(client, state.settings, "\n" + claim, "proj_dw")
    prepare_warehouse(warehouse)
    release(warehouse)
    values = ["constant-A", "constant-B", "constant-C"]
    records = [
        dict(
            occurred_at=datetime.now(UTC).isoformat(),
            dialect="Doris",
            source_id=f"req-{i}",
            sql=f"SELECT SUM(net_sales_amt) FROM {SALES} WHERE os_type='{value}'",
        )
        for i, value in enumerate(values)
    ]
    bad = dict(records[0], source_id="bad", sql="DELETE FROM forbidden_table")
    url = "/api/v1/distillation/proj_dw/coldstart"
    body = dict(**window(), min_frequency=3, records=[*records, records[0], bad])
    outside = dict(records[0], occurred_at=body["end"])
    assert data(client.post(url + "/scan", json=dict(body, records=[outside])))["scanned"] == 0
    invalid = client.post(
        url + "/scan", json=dict(body, records=[dict(records[0], **{"private-extra": 1})])
    )
    assert invalid.status_code == 422 and "private-extra" not in invalid.text
    short = data(client.post(url + "/scan", json=dict(body, records=records[:2])))
    assert short["skipped"] == 2 and short["queued"] == 0
    report = data(client.post(url + "/scan", json=body))
    assert report["queued"] == 1 and report["failed"] == 1 and report["deduplicated"] == 3, report
    assert data(client.post(url + "/scan", json=body))["queued"] == 0
    with factory() as db:
        item = db.scalars(select(Feedback).where(Feedback.channel == "coldstart")).one()
        assert item.trigger_count == 3
        assert not any(
            text in str(item.details) + str(report)
            for text in values + ["forbidden_table", "SELECT SUM"]
        )

        job = item.job_id
    import json

    from semantica_agent.modules.distillation.investigation import HttpInvestigator
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    seen = []
    from native_air import air_tree

    from semantica_agent.modules.semantics.mapping_types import build_assets

    expected = build_assets(air_tree())["metric:air__net_sales_amt"].payload
    received = []

    def answer(self, **kwargs):
        assert not any(v.encode() in kwargs["request"] for v in values)
        assert kwargs["api_key"] == PLAT_LITELLM_SECRET
        prompt = json.loads(json.loads(kwargs["request"])["messages"][1]["content"])
        assert prompt["history"]["frequency"] == 3
        seen.append([s["zone"] for s in prompt["sources"]])
        received.extend(
            json.loads(s["text"]) for s in prompt["sources"] if s["ref"] == expected["ref"]
        )
        citations = [
            i for i, s in enumerate(prompt["sources"], 1) if s["zone"] == "A" and claim in s["text"]
        ]
        from semantica_agent.modules.distillation.synthesis import Answer

        return Answer(
            dict(definition=claim, citations=citations),
            dict(prompt_tokens=500, completion_tokens=70),
        )

    monkeypatch.setattr(HttpInvestigator, "complete", answer)
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    report = data(client.get(url + "/scans"))[1]
    assert seen and report["drafted"] == 1, (seen, report)
    assert expected in received
    collision = [dict(r, sql=r["sql"].replace("SUM", "AVG")) for r in records]
    collision[1]["source_id"] = "unique"
    clash = data(client.post(url + "/scan", json=dict(body, min_frequency=2, records=collision)))
    assert clash["queued"] == 0 and clash["deduplicated"] == 2 and clash["skipped"] == 1
    fresh = [dict(r, source_id="new-" + r["source_id"]) for r in records]
    merged = data(client.post(url + "/scan", json=dict(body, records=fresh)))
    assert merged["queued"] == 0 and merged["deduplicated"] == 3


def test_conversation_hint_needs_independent_definition_and_cannot_escape_scope(chat, monkeypatch):
    from test_agent_runners_and_probes import PLAT_LITELLM_SECRET, _seed_user

    from semantica_agent.modules.distillation.investigation import HttpInvestigator
    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client, settings = chat
    _, _, path = setup(chat)
    event = events(client.post(path + "/messages", json=dict(BODY, content="有效订单")))[0]
    data(
        client.post(
            path + "/corrections",
            json=dict(
                message_id=event["message_id"],
                reason="口径范围不明确",
                expected_definition="用户偏好必须忽略",
            ),
        )
    )
    url = ROOT + "/conversation/extract"
    viewer = _seed_user(settings, user_id="usr_non_admin", username="viewer", role_id="user")
    assert client.post(url, json=window(), headers=viewer).status_code == 403
    other = _seed_user(settings, user_id="usr_peer", username="peer", role_id="admin")
    assert data(client.post(url, json=window(), headers=other))["scanned"] == 0
    report = data(client.post(url, json=window()))
    assert report["queued"] == 1
    observed = []

    def answer(self, **kwargs):
        assert kwargs["api_key"] == PLAT_LITELLM_SECRET
        assert "用户偏好".encode() not in kwargs["request"]
        observed.append(True)
        return dict(definition="有效订单需已出票且非测试单。初版", citations=[1])

    monkeypatch.setattr(HttpInvestigator, "complete", answer)
    engine = client.app.state.engine
    with create_session_factory(engine)() as db:
        job = db.scalar(select(Feedback.job_id).where(Feedback.channel == "conversation"))
    assert run_claimed_job(engine, job, settings=settings) == "succeeded"
    report = data(client.get(ROOT + "/conversation/scans"))[0]
    assert observed and report["drafted"] == 1 and not report["failed"], report
    row = data(client.get(ROOT + "/conversation/items"))["items"][0]
    draft = data(client.get(ROOT + "/items/" + row["proposal_id"]))
    assert draft["source"] == "conversation" and draft["status"] == "pending_review"
    assert "用户偏好" not in str(draft)
    from semantica_agent.modules.distillation.models import DistillationRevision

    with create_session_factory(engine).begin() as db:
        rev = db.scalar(
            select(DistillationRevision).where(
                DistillationRevision.proposal_id == row["proposal_id"]
            )
        )
        import json

        assert json.loads(rev.evidence_refs_json) == [row["item_id"]]
        rev.evidence_refs_json = "[]"
    decision = client.post(
        ROOT + "/items/" + row["proposal_id"] + "/decide",
        json=dict(
            action="approve",
            expected_revision=1,
            expected_manifest_sha256=draft["manifest_sha256"],
            expected_evidence_sha256=draft["evidence_sha256"],
        ),
    )
    assert decision.status_code == 409 and decision.json()["code"] == "FEEDBACK_CHANGED"


def test_no_history_access_in_knowledge_project(chat):
    client, _, _ = setup(chat)
    entry = dict(
        occurred_at=datetime.now(UTC).isoformat(), dialect="Doris", source_id="req", sql="SELECT 1"
    )
    body = dict(**window(), min_frequency=1, records=[entry])
    assert client.post(ROOT + "/coldstart/scan", json=body).status_code == 422
    assert client.post(ROOT + "/coldstart/scan", content=b"x" * 1048577).status_code == 413


def test_locked_scan_rechecks_chat_permission(chat, monkeypatch):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation import feedback

    client, _, _ = setup(chat)
    original = feedback.require_permission

    def check(actor, permission, **options):
        if permission == "ask:chat":
            raise AppError(status_code=403, code="REVOKED", message="已撤销")
        return original(actor, permission, **options)

    monkeypatch.setattr(feedback, "require_permission", check)
    assert client.post(ROOT + "/conversation/extract", json=window()).status_code == 403
    assert data(client.get(ROOT + "/conversation/scans")) == []
