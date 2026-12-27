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

from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.distillation.evolution_models import (
    EvolutionCase,
    EvolutionCaseSignal,
    EvolutionRevisionSource,
    EvolutionSignal,
)
from semantica_agent.modules.distillation.feedback import Feedback, Mention
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.iam.models import IamRole, IamUser
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import ProjectMember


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
                {f"{key}:1": "accepted", f"{key}:3": "rejected", "other:9": "rejected"},
            ),
            ("mcp_supplement", "gaps", "peer", {f"{key}:2": "rejected"}),
            ("mcp_gap", "gaps", "peer", {}),
            ("web_correction", "correction", proposal.created_by_user_id, {f"{key}:0": "rejected"}),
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
    historical = _get(client, url + "/revisions/2")
    assert historical["revision_sources"] == detail["revision_sources"]
    assert (
        next(s for s in old["revision_sources"] if s["source_id"] == "mcp_supplement")[
            "verification_revision"
        ]
        is None
    )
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
    assert proposer["display_name"] == proposal_name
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
            ("verified", "VERIFIED_RESOLVED", proposal),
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


def test_related_case_title_uses_inbox_safety_rules(manual_revision):
    client, _, draft = manual_revision
    key = draft["proposal_id"]
    with Session(client.app.state.engine) as db, db.begin():
        proposal = db.get(DistillationProposal, key)
        db.add(
            EvolutionCase(
                case_id="open",
                project_id=proposal.project_id,
                subject_key="open",
                state="OPEN",
                active_proposal_id=key,
                created_at=proposal.created_at,
                updated_at=proposal.updated_at,
            )
        )
    for title, expected in [
        ("  业务\n  口径  ", "业务 口径"),
        ("航" * 97, "航" * 95 + "…"),
        ("航" * 97 + " token=example", "待审提案"),
        ("[已脱敏]", "待审提案"),
    ]:
        with Session(client.app.state.engine) as db, db.begin():
            db.get(DistillationProposal, key).title = title
        (case,) = _get(client, f"{ITEMS}/{key}")["related_cases"]
        assert case["title"] == expected


def test_layer_filter_treats_json_keys_and_prefixes_literally(manual_revision):
    client, _, draft = manual_revision
    key = draft["proposal_id"]
    with Session(client.app.state.engine) as db, db.begin():
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=key))
        rev.files_json = json.dumps(
            [{"fileXpath": "knowledge/air/a.md"}, {"file_path": "semanticXmodels/air.yaml"}]
        )
    for layer in ("knowledge", "semantic"):
        assert _get(client, ITEMS, keyword=key, layer=layer)["total"] == 0


def test_signal_and_frozen_evidence_are_project_scoped(manual_revision):
    client, settings, draft = manual_revision
    key = draft["proposal_id"]
    seed_user_headers(settings, user_id="author", username="author")
    with Session(client.app.state.engine) as db, db.begin():
        proposal = db.get(DistillationProposal, key)
        pid = proposal.project_id
        now = proposal.created_at
        db.add(
            ProjectMember(
                project_id=pid, user_id="author", role_id="user", created_at=now, updated_at=now
            )
        )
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
                dict(user_id=proposal.created_by_user_id, source_kind="mcp_gap"),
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


def test_contributor_names_follow_current_project_grants(manual_revision):
    client, settings, draft = manual_revision
    key = draft["proposal_id"]
    seed_user_headers(settings, user_id="outside", username="outside")
    creator = _card(client, key)["created_by_user_id"]
    create_project(client, {}, project_id="proj_other", admin_user_id=creator)
    engine = client.app.state.engine

    def check(expected):
        card = _card(client, key)
        detail = _get(client, f"{ITEMS}/{key}")
        assert card["proposer_summary"] == detail["proposer_summary"]
        assert card["proposer_summary"]["contributor_count"] == 1
        assert card["proposer_summary"]["display_name"] == expected

    with Session(engine) as db, db.begin():
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=key))
        now = rev.created_at
        rev.evidence_items_json = json.dumps(
            [dict(project_id=rev.project_id, user_id="outside"), dict(user_id=creator)]
        )
        db.add(
            ProjectMember(
                project_id="proj_other",
                user_id="outside",
                role_id="user",
                created_at=now,
                updated_at=now,
            )
        )
    check(None)
    with Session(engine) as db, db.begin():
        db.add(
            ProjectMember(
                project_id="proj_air",
                user_id="outside",
                role_id="maintainer",
                created_at=now,
                updated_at=now,
            )
        )
    check("outside")
    with Session(engine) as db, db.begin():
        db.get(IamRole, "maintainer").enabled = False
    check(None)
    with Session(engine) as db, db.begin():
        db.get(IamRole, "maintainer").enabled = True
        db.get(IamRole, "user").enabled = False
    check(None)
    with Session(engine) as db, db.begin():
        db.get(IamRole, "user").enabled = True
        db.get(IamUser, "outside").status = "disabled"
    check(None)
    with Session(engine) as db, db.begin():
        db.get(IamUser, "outside").status = "active"
        db.delete(db.get(ProjectMember, ("proj_air", "outside")))
    check(None)
    with Session(engine) as db, db.begin():
        db.get(IamUser, "outside").role_id = "admin"
    check("outside")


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
    first_prop = propose(client, [topic()], bind([first]))
    commit(client, first_prop)
    build_release(client)
    evidence = approve(client, propose(client, [topic(operation="update")], bind([second])))

    def check(item):
        key = item["proposal_id"]
        cards = _get(client, REVIEW + "/items", status="approved")["items"]
        card = next(c for c in cards if c["proposal_id"] == key)
        assert card["evidence_only"] == (key == evidence["proposal_id"])
        return _assert_delivery(card, _get(client, f"{REVIEW}/items/{key}"))

    assert not check(evidence)["effective"]
    engine = client.app.state.engine
    event_id = evidence["build_job_id"]
    with Session(engine) as db:
        job = db.get(BackgroundJob, event_id)
        assert job.state == "pending_dispatch"
        original = job.payload_json
        payload = json.loads(original)
        assert evidence["delivery"]["current_commit"] == payload["base_commit_sha"]
    for broken in (
        "{",
        "[]",
        "null",
        "{}",
        json.dumps({k: v for k, v in payload.items() if k != "base_commit_sha"}),
        json.dumps(dict(payload, revision=True)),
        json.dumps(dict(payload, evidence_sha256="stale")),
        json.dumps(dict(payload, commit_sha=payload["base_commit_sha"])),
        json.dumps(dict(payload, project_id="other")),
    ):
        with Session(engine) as db, db.begin():
            db.get(BackgroundJob, event_id).payload_json = broken
        projection = check(evidence)
        assert projection["effective"] is False
        assert projection["waiting_reason"] == "recovery_incomplete"
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, event_id).payload_json = original
    run(client)
    assert check(evidence)["effective"]
    with Session(engine) as db:
        original_result = db.get(BackgroundJob, event_id).result_json
    for broken_result in (
        "{",
        "[]",
        "null",
        json.dumps({"merged_into": "job_missing_999"}),
        json.dumps({"merged_into": event_id}),
        json.dumps({"merged_into": [1]}),
        json.dumps({"merged_into": None}),
        json.dumps({"attempt_job_id": event_id}),
        json.dumps({"attempt_job_id": [1]}),
        json.dumps({"attempt_job_id": None}),
    ):
        with Session(engine) as db, db.begin():
            db.get(BackgroundJob, event_id).result_json = broken_result
        projection = check(evidence)
        assert projection["effective"] is False
        assert projection["waiting_reason"] == "recovery_incomplete"
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, event_id).result_json = original_result
    assert check(evidence)["effective"]
    # Normal file proposals must fail closed on dangling, non-string, or unrelated merged_into
    first_detail = _get(client, f"{REVIEW}/items/{first_prop['proposal_id']}")
    file_event_id = first_detail["build_job_id"]
    # Create an unrelated earlier-commit build check: commit a second topic without building,
    # then point its merged_into to the earlier build that does NOT contain the second commit.
    second_file_prop = propose(
        client,
        [topic(text="# ADP 流程\n\n补充说明。\n", operation="update")],
        bind([second], paragraph="补充说明。"),
    )
    commit(client, second_file_prop)
    second_file_detail = _get(client, f"{REVIEW}/items/{second_file_prop['proposal_id']}")
    second_file_event_id = second_file_detail["build_job_id"]
    with Session(engine) as db:
        orig_second_result = db.get(BackgroundJob, second_file_event_id).result_json
        earlier_build_id = db.scalar(
            select(Build.job_id).where(
                Build.project_id == "proj_dw",
                Build.stage == "published",
            )
        )
    assert earlier_build_id
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, second_file_event_id).result_json = json.dumps(
            {"merged_into": earlier_build_id}
        )
    unrelated_projection = check(second_file_detail)
    assert unrelated_projection["effective"] is False
    assert unrelated_projection["waiting_reason"] == "recovery_incomplete"
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, second_file_event_id).result_json = orig_second_result
    with Session(engine) as db:
        orig_file_result = db.get(BackgroundJob, file_event_id).result_json
    for broken_file_result in (
        json.dumps({"merged_into": "job_missing_999"}),
        json.dumps({"merged_into": [1]}),
        json.dumps({"merged_into": None}),
        json.dumps({"attempt_job_id": None}),
    ):
        with Session(engine) as db, db.begin():
            db.get(BackgroundJob, file_event_id).result_json = broken_file_result
        projection = check(first_detail)
        assert projection["effective"] is False
        assert projection["waiting_reason"] == "recovery_incomplete"
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, file_event_id).result_json = orig_file_result
    with Session(engine) as db:
        orig_file_payload = db.get(BackgroundJob, file_event_id).payload_json
    for bad_gid in (None, "", []):
        patched = {**json.loads(orig_file_payload), "group_id": bad_gid}
        with Session(engine) as db, db.begin():
            db.get(BackgroundJob, file_event_id).payload_json = json.dumps(patched)
        bad_gid_proj = check(first_detail)
        assert bad_gid_proj["effective"] is False
        assert bad_gid_proj["waiting_reason"] == "recovery_incomplete"
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, file_event_id).payload_json = orig_file_payload
    assert check(first_detail)["effective"]
    # Corrupt current release manifest must fail closed across both list and detail without 500
    from semantica_agent.modules.builds.policy import digest as manifest_digest

    with Session(engine) as db:
        cur_build = db.scalar(
            select(Build)
            .join(CurrentRelease, CurrentRelease.release_id == Build.release_id)
            .where(CurrentRelease.project_id == "proj_dw", Build.project_id == "proj_dw")
        )
        assert cur_build is not None
        orig_manifest = cur_build.manifest
        orig_digest = cur_build.published_digest
        cur_build_id = cur_build.job_id
        cur_commit = cur_build.c_commit
    for broken_manifest, recompute_digest in (
        ("{", False),
        ("[]", False),
        ("null", False),
        ("{}", True),
        (json.dumps({"c_commit": cur_commit, "graph": []}), True),
        (
            json.dumps(
                {"project_id": "proj_dw", "c_commit": cur_commit, "b_version": None, "graph": None}
            ),
            True,
        ),
        (
            json.dumps(
                {
                    "project_id": "proj_dw",
                    "c_commit": cur_commit,
                    "b_version": None,
                    "graph": [],
                    "asset_reviews": None,
                }
            ),
            True,
        ),
        (
            json.dumps(
                {
                    "project_id": "proj_dw",
                    "c_commit": cur_commit,
                    "b_version": None,
                    "graph": [],
                    "evidence_coverage": None,
                }
            ),
            True,
        ),
        (
            json.dumps(
                {"project_id": "proj_dw", "c_commit": "wrong_sha", "b_version": None, "graph": []}
            ),
            True,
        ),
    ):
        with Session(engine) as db, db.begin():
            row = db.get(Build, cur_build_id)
            row.manifest = broken_manifest
            row.published_digest = (
                manifest_digest(broken_manifest) if recompute_digest else orig_digest
            )
        for target_item in (evidence, first_detail):
            projection = check(target_item)
            assert projection["effective"] is False
            assert projection["waiting_reason"] == "recovery_incomplete"
    with Session(engine) as db, db.begin():
        row = db.get(Build, cur_build_id)
        row.manifest = orig_manifest
        row.published_digest = orig_digest
    assert check(first_detail)["effective"]
    assert check(evidence)["effective"]
    drafts = [draft(client, "proj_dw", n) for n in (91, 92)]
    group = batch(client, "proj_dw", [decision(item) for item in drafts])
    assert check(drafts[0])["waiting_reason"] == "group_sealed"
    # Corrupt zone_c_commit payload (e.g. non-string group_id) must fail closed without 500
    with Session(engine) as db:
        commit_job = db.get(BackgroundJob, group["commit_job_id"])
        orig_commit_payload = commit_job.payload_json
    for broken_commit_payload in (
        "{",
        "[]",
        json.dumps({"group_id": []}),
        json.dumps({"group_id": None}),
        json.dumps({"group_id": ""}),
    ):
        with Session(engine) as db, db.begin():
            db.get(BackgroundJob, group["commit_job_id"]).payload_json = broken_commit_payload
        corrupt_commit_proj = check(drafts[0])
        assert corrupt_commit_proj["effective"] is False
        assert corrupt_commit_proj["waiting_reason"] == "recovery_incomplete"
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, group["commit_job_id"]).payload_json = orig_commit_payload
    assert check(drafts[0])["waiting_reason"] == "group_sealed"
    state = client.app.state
    assert (
        run_claimed_job(state.engine, group["commit_job_id"], settings=state.settings)
        == "succeeded"
    )
    for item in drafts:
        assert check(item)["waiting_reason"] == "dispatch_pending"
