"""Read-only S11 review projections through the public queue endpoints."""

import json

from identity_helpers import create_project, seed_user_headers
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_native_knowledge_topics import sources as sources
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import ITEMS, _approve_manual
from test_zone_c_git_commit import manual_revision as manual_revision

from semantica_agent.modules.distillation.evolution_models import (
    EvolutionCase,
    EvolutionCaseSignal,
    EvolutionRevisionSource,
    EvolutionSignal,
)
from semantica_agent.modules.distillation.feedback import Feedback, Mention
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.jobs.models import BackgroundJob


def _get(client, url, **params):
    response = client.get(url, params=params)
    assert response.is_success, response.text
    return response.json()["data"]


def _card(client, key, **params):
    return next(
        item for item in _get(client, ITEMS, **params)["items"] if item["proposal_id"] == key
    )


def test_saved_claims_stay_on_their_revision(manual_revision):
    client, settings, draft = manual_revision
    key = draft["proposal_id"]
    seed_user_headers(settings, user_id="peer", username="peer")
    with Session(client.app.state.engine) as db, db.begin():
        proposal = db.get(DistillationProposal, key)
        proposal_name = proposal.created_by_username
        proposal.source = "correction"
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=key))
        new = DistillationRevision(**{c.name: getattr(rev, c.name) for c in rev.__table__.columns})
        new.revision_id, new.revision = "rev2", 2
        db.add(new)
        db.flush()
        proposal.current_revision = 2
        job = db.scalar(select(BackgroundJob.job_id))
        for kind, channel, uid, saved in [
            (
                "mcp_correction",
                "correction",
                "peer",
                {f"{key}:1": "accepted", "other:9": "rejected"},
            ),
            ("mcp_supplement", "gaps", "peer", {f"{key}:2": "rejected"}),
            ("mcp_gap", "gaps", "peer", {}),
            ("web_correction", "correction", proposal.created_by_user_id, {}),
        ]:
            db.add(
                Feedback(
                    item_id=kind,
                    project_id=proposal.project_id,
                    channel=channel,
                    scope_key=kind,
                    release_id="release",
                    job_id=job,
                    status="pending",
                    trigger_count=1,
                    details={"proposal_id": key},
                    created_at=rev.created_at,
                )
            )
            db.flush()
            db.add(
                Mention(
                    fingerprint=kind,
                    receipt_id=kind,
                    item_id=kind,
                    user_id=uid,
                    source_ref=kind,
                    fields={"source_kind": kind, "draft_verifications": saved},
                    created_at=rev.created_at,
                )
            )
            for row in (rev, new):
                db.add(
                    EvolutionRevisionSource(
                        id=kind + str(row.revision),
                        project_id=proposal.project_id,
                        proposal_id=key,
                        revision_id=row.revision_id,
                        source_type=channel,
                        source_id=kind,
                        evidence_role="BUSINESS_DEFINITION",
                        frozen_at=rev.created_at,
                    )
                )
    url = f"{ITEMS}/{key}"
    detail = _get(client, url)
    old = _get(client, url + "/revisions/1")
    assert (
        detail.get("personal_verification")
        == old.get("personal_verification")
        == {"required_count": 3, "completed_count": 1, "remaining_count": 2}
    )
    current = {s["source_id"]: s for s in detail["revision_sources"]}
    assert current["mcp_correction"]["verification_conclusion"] is None
    assert current["mcp_correction"]["verification_revision"] == 1
    assert current["mcp_supplement"]["verification_conclusion"] == "rejected"
    assert current["mcp_supplement"]["verification_revision"] == 2
    assert current["web_correction"]["verification_revision"] is None
    card = _card(client, key)
    assert (
        card["source_kinds"]
        == detail["source_kinds"]
        == ["mcp_correction", "mcp_gap", "mcp_supplement", "web_correction"]
    )
    assert card["proposer_summary"] == detail["proposer_summary"]
    proposer = card["proposer_summary"]
    assert proposer["contributor_count"] == 2
    assert proposer["display_name"] in {proposal_name, "peer"}
    assert proposer["origin"] == "feedback"
    assert (
        next(s for s in old["revision_sources"] if s["source_id"] == "mcp_correction")[
            "verification_conclusion"
        ]
        == "accepted"
    )


def test_manual_and_system_origins_layers_and_cases(manual_revision):
    client, _, draft = manual_revision
    key = draft["proposal_id"]
    card = _card(client, key)
    assert card.get("proposer_summary") == dict(
        display_name=card["created_by_username"],
        contributor_count=1,
        origin="manual",
        draft_origin="human_authored",
    )
    create_project(client, {}, project_id="proj_other", admin_user_id=card["created_by_user_id"])
    with Session(client.app.state.engine) as db, db.begin():
        proposal = db.get(DistillationProposal, key)
        proposal_title = proposal.title
        proposal.source = "coldstart"
        other = DistillationProposal(
            **{c.name: getattr(proposal, c.name) for c in proposal.__table__.columns}
        )
        other.project_id, other.proposal_id, other.linked_draft_id = "proj_other", "other", None
        db.add(other)
        db.flush()
        for case_id, state, row in [
            ("active", "CONFLICTED", proposal),
            ("done", "CLOSED", proposal),
            ("foreign", "OPEN", other),
        ]:
            db.add(
                EvolutionCase(
                    case_id=case_id,
                    project_id=row.project_id,
                    subject_key=case_id,
                    state=state,
                    active_proposal_id=row.proposal_id,
                    conflict_flag=True,
                    priority="P1",
                    generation=3,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                )
            )
        job = db.scalar(select(BackgroundJob.job_id))
        db.add(
            Feedback(
                item_id="foreign",
                project_id="proj_other",
                channel="gaps",
                scope_key="foreign",
                release_id="release",
                job_id=job,
                status="pending",
                trigger_count=1,
                details={"proposal_id": key},
                created_at=proposal.created_at,
            )
        )
        db.flush()
        db.add(
            Mention(
                fingerprint="foreign",
                item_id="foreign",
                user_id=proposal.created_by_user_id,
                source_ref="foreign",
                fields={"source_kind": "mcp_gap"},
                created_at=proposal.created_at,
            )
        )
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=key))
        file = json.loads(rev.files_json)[0]
        rev.files_json = json.dumps(
            [
                dict(file, file_path=path, layer=layer)
                for path, layer in [
                    ("ontology/a.ontology.yaml", ""),
                    ("semantic_models/b.semantic_model.yaml", ""),
                    ("mappings/c.mapping.yaml", ""),
                    ("knowledge/air/d.md", ""),
                    ("ontology/e.ontology.yaml", "semantic"),
                ]
            ]
        )
        rev.impact_summary_json = json.dumps({"evidence_only": True})
    detail = _get(client, f"{ITEMS}/{key}")
    page = _get(client, ITEMS, layer="knowledge")
    assert page["total"] == 1
    card = page["items"][0]
    assert card["source_kinds"] == detail["source_kinds"] == []
    assert card["proposer_summary"] == dict(
        display_name=None, contributor_count=0, origin="coldstart", draft_origin="ai_generated"
    )
    assert (
        card["layer_counts"]
        == detail["layer_counts"]
        == dict(ontology=1, semantic=2, mapping=1, knowledge=1)
    )
    assert card["evidence_only"] and detail["evidence_only"]
    assert detail["related_cases"] == [
        dict(
            case_id="active",
            generation=3,
            status="CONFLICTED",
            has_conflict=True,
            priority="P1",
            title=proposal_title,
        )
    ]


def test_signal_and_frozen_evidence_are_project_scoped(manual_revision):
    client, settings, draft = manual_revision
    key = draft["proposal_id"]
    seed_user_headers(settings, user_id="author", username="author")
    with Session(client.app.state.engine) as db, db.begin():
        proposal = db.get(DistillationProposal, key)
        pid = proposal.project_id
        now = proposal.created_at
        db.add(
            EvolutionCase(
                case_id="linked",
                project_id=pid,
                subject_key="linked",
                state="OPEN",
                active_proposal_id=key,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            EvolutionSignal(
                signal_id="signal",
                project_id=pid,
                source_key="signal",
                source_ref="receipt",
                channel="gaps",
                actor_user_id="author",
                evidence_role="USAGE_HINT",
                payload_json=json.dumps({"source_kind": "mcp_gap"}),
                created_at=now,
            )
        )
        db.flush()
        db.add(
            EvolutionCaseSignal(project_id=pid, case_id="linked", signal_id="signal", linked_at=now)
        )
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=key))
        rev.evidence_items_json = json.dumps(
            [
                dict(project_id=pid, user_id="author", source_kind="mcp_supplement"),
                dict(
                    project_id="another",
                    user_id=proposal.created_by_user_id,
                    source_kind="web_correction",
                ),
            ]
        )
    card = _card(client, key)
    assert card["source_kinds"] == ["mcp_gap", "mcp_supplement"]
    assert card["proposer_summary"] == dict(
        display_name="author", contributor_count=1, origin="manual", draft_origin="human_authored"
    )


def test_approved_delivery_matches_detail_with_bounded_queries(manual_revision):
    client, _, draft = manual_revision
    _approve_manual(client, draft)
    engine = client.app.state.engine
    counts = []

    def count(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            counts.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        _get(client, ITEMS, status="approved", page_size=1)
        single = len(counts)
        counts.clear()
        cards = _get(client, ITEMS, status="approved")["items"]
        assert len(cards) > 1 and len(counts) <= single + 2
    finally:
        event.remove(engine, "before_cursor_execute", count)
    for card in cards:
        detail = _get(client, f"{ITEMS}/{card['proposal_id']}")
        _assert_delivery(card, detail)


def _assert_delivery(card, detail):
    expected = {
        k: detail["delivery"][k]
        for k in (
            "effective",
            "waiting_reason",
            "state",
            "stage",
            "current_release",
            "eligibility",
        )
    }
    assert card.get("delivery_summary") == detail.get("delivery_summary") == expected
    return expected


def test_published_build_and_pending_event_match_detail(kb):
    from test_build_incremental import execute, publish_version, submit
    from test_snapshot_approval import anchor, approve, proposal

    from semantica_agent.modules.builds.events import drain

    client, settings = kb
    first = publish_version(client, settings)
    execute(client, submit(client, "full"))
    draft = proposal(
        client,
        evidence_items=[
            dict(anchor(first), target_ref="concept:air__order_code", start_line=2, end_line=3)
        ],
    )
    assert approve(client, draft).is_success
    key = draft["proposal_id"]
    items = ITEMS.replace("proj_air", "proj_kb")

    def delivery():
        card = next(c for c in _get(client, items)["items"] if c["proposal_id"] == key)
        return _assert_delivery(card, _get(client, f"{items}/{key}"))

    commit = client.post(
        "/api/v1/knowledge/proj_kb/zone-c/commits", json=dict(proposal_id=key, revision=1)
    )
    assert commit.is_success, commit.text
    pending = delivery()
    assert not pending["effective"] and pending["waiting_reason"] == "dispatch_pending"
    drain(client.app.state.engine, settings)
    delivery()
    execute(client, commit.json()["data"]["build_job_id"])
    published = delivery()
    assert published["effective"] and published["stage"] == "published"
    assert published["current_release"] != pending["current_release"]


def test_evidence_only_and_group_delivery(warehouse, sources):
    from native_adp_helpers import REVIEW, build_release
    from test_commit_group_s07_v2 import batch, draft
    from test_evidence_only_release import approve, run
    from test_native_knowledge_topics import bind, commit, propose, topic
    from test_review_batch import decision

    from semantica_agent.modules.jobs.usecases import run_claimed_job

    client = warehouse[0]
    first, second = sources("初版"), sources("修订")
    commit(client, propose(client, [topic()], bind([first])))
    build_release(client)
    evidence = approve(client, propose(client, [topic(operation="update")], bind([second])))

    def check(item):
        key = item["proposal_id"]
        cards = _get(client, REVIEW + "/items", status="approved")["items"]
        card = next(c for c in cards if c["proposal_id"] == key)
        assert card["evidence_only"] == (key == evidence["proposal_id"])
        return _assert_delivery(card, _get(client, f"{REVIEW}/items/{key}"))

    assert not check(evidence)["effective"]
    run(client)
    assert check(evidence)["effective"]
    drafts = [draft(client, "proj_dw", n) for n in (91, 92)]
    group = batch(client, "proj_dw", [decision(item) for item in drafts])
    assert check(drafts[0])["waiting_reason"] == "group_sealed"
    state = client.app.state
    assert (
        run_claimed_job(state.engine, group["commit_job_id"], settings=state.settings)
        == "succeeded"
    )
    for item in drafts:
        assert check(item)["waiting_reason"] == "dispatch_pending"
