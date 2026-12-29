"""Personal MCP feedback stays private, individually reviewed and read-only."""

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_chat_sessions import chat as chat
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_evolution_foundation import _revision
from test_frozen_sources import publish
from test_investigation import CLAIM
from test_investigation import worker as worker

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build, CurrentRelease, Rollback
from semantica_agent.modules.distillation.evolution import clustering
from semantica_agent.modules.distillation.evolution_policy import requires_manual_review
from semantica_agent.modules.distillation.feedback import Feedback, Mention
from semantica_agent.modules.distillation.feedback_receipts import (
    compute_personal_receipt,
    list_personal_mcp_receipts,
    mention_source_kind,
)
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.projects.models import Project


@pytest.fixture
def earlier_release(kb):
    publish_version(*kb, text="初版")
    return publish(kb[0])["release_id"]


@pytest.fixture
def draft(kb, worker, earlier_release):
    publish_version(*kb, text=CLAIM)
    release = publish(kb[0])["release_id"]
    with Session(kb[0].app.state.engine) as db:
        version = db.scalar(
            select(ZoneADocumentVersion)
            .filter_by(project_id="proj_kb")
            .order_by(ZoneADocumentVersion.version_number.desc())
        )
        load = worker.load

        def published_sources(*args, **kwargs):
            result = load(*args, **kwargs)
            for item in result["items"]:
                if item["zone"] == "A":
                    item["anchor"].update(
                        doc_id=version.doc_id,
                        version_id=version.version_id,
                        start_line=1,
                        end_line=1,
                    )
            return result

        worker.load = published_sources
        run = worker.run

        def triage_and_run(*, source_id, user_id):
            from semantica_agent.modules.distillation.feedback import enqueue

            gap = db.get(Feedback, source_id)
            assert gap.status == "pending_triage" and gap.job_id is None
            gap.details = dict(gap.details, expert_hint=CLAIM)
            enqueue(db, gap, user_id, retry=True)
            return run(source_id=source_id, user_id=user_id, expert_hint=CLAIM)

        worker.run = triage_and_run
        owner = db.get(Project, "proj_kb").created_by
        rev, _, _, row = _revision(db, owner, worker, release)
        mention = db.scalars(select(Mention).filter_by(item_id=row.item_id)).one()
        yield db, owner, rev, row, mention


def test_contributions_even_on_reused_gap_proposals(draft):
    db, _, rev, row, mention = draft

    assert requires_manual_review(db, rev)
    # Recreate a legacy gap predating the manual-review marker. Each surviving marker
    # must still block approval even if the other storage locations predate it.
    signal = db.scalars(select(clustering.Signal).filter_by(source_ref=mention.receipt_id)).one()
    signal.payload_json = json.dumps(
        dict(json.loads(signal.payload_json), requires_manual_review=False)
    )
    mention.fields = dict(mention.fields, requires_manual_review=False)
    row.details = dict(row.details, requires_manual_review=False)

    def resolve():
        db.flush()
        return requires_manual_review(db, rev)

    assert not resolve()
    for marker in (
        {"source_kind": "mcp_supplement"},
        {"source_kind": "mcp_correction"},
        {"requires_manual_review": True},
    ):
        details, fields = row.details, mention.fields
        row.details = details | marker
        assert resolve()
        row.details = details
        mention.fields = fields | marker
        assert resolve()
        mention.fields = fields
    assert not resolve()
    original = mention.source_ref
    for ref in ("mcp_corr:01", "mcp_supp:02"):
        mention.source_ref = ref
        assert resolve()
    mention.source_ref = original
    assert not resolve()
    signal = db.scalars(select(clustering.Signal).filter_by(source_ref=mention.receipt_id)).one()
    for kind in ("mcp_supplement", "mcp_correction"):
        signal.payload_json = json.dumps({"source_kind": kind})
        assert resolve()


def test_single_supplement_needs_a_verdict_even_without_conflicts(draft):
    db, owner, rev, row, mention = draft
    proposal = db.get(DistillationProposal, rev.proposal_id)
    cases = db.scalars(select(clustering.Case).filter_by(active_proposal_id=rev.proposal_id)).all()
    assert cases and not any(case.conflict_flag for case in cases)
    clustering.check_decision(db, proposal, rev, cases, owner, True)
    mention.source_ref = "mcp_supp:aa"
    mention.fields = dict(mention.fields, source_kind="mcp_supplement", expected_definition=CLAIM)
    db.flush()
    with pytest.raises(AppError) as exc:
        clustering.check_decision(db, proposal, rev, cases, owner, True)
    assert exc.value.code == "DISTILL_CONFLICT_UNRESOLVED"
    clustering.apply_decision(db, proposal, rev, cases, owner, False, "不采纳", row.created_at)
    assert mention.personal_disposition == "rejected"


def _mention(db, row, user, key, ref, **fields):
    mention = Mention(
        item_id=row.item_id,
        user_id=user,
        source_ref=ref,
        fingerprint=key * 64,
        receipt_id=key * 32,
        created_at=row.created_at,
        fields=fields,
    )
    db.add(mention)
    return mention


def test_only_my_mcp_receipts_filter_before_pagination(draft):
    from semantica_agent.modules.mcp.models import McpSession
    from semantica_agent.modules.workspace.models import McpServiceAccount

    db, owner, _, row, legacy = draft
    sa_row = McpServiceAccount(
        sa_id="sa_legacy_receipt",
        owner_user_id=owner,
        project_id=row.project_id,
        client_id="cli_legacy_receipt",
        name_suffix="legacy",
        scope="knowledge_read",
        required_permissions_json='["ask:chat"]',
        secret_prefix="sda_sa_••••0000",
        secret_salt="salt",
        secret_hash="hash",
        expires_at=row.created_at + timedelta(days=30),
        created_at=row.created_at,
        updated_at=row.created_at,
    )
    db.add(sa_row)
    db.flush()
    db.add(
        McpSession(
            session_hash="a" * 64,
            project_id=row.project_id,
            user_id=owner,
            sa_id=sa_row.sa_id,
            protocol="2025-11-25",
            initialized=True,
            release_id=row.release_id,
            searched_release=row.release_id,
            backend="sqlite",
            evidence={},
        )
    )
    legacy.receipt_id = None
    legacy.source_ref = "a" * 64
    legacy.fields = {k: v for k, v in legacy.fields.items() if k != "source_kind"}
    row.details = dict(
        row.details, alternatives=["内部意见"], remaining=["待查"], expert_hint="提示"
    )
    # A Web TurnSession gap also uses a 64-hex hash but has no McpSession row and must be excluded.
    web_turn_gap = _mention(db, row, owner, "9", "9" * 64)
    mine = _mention(db, row, owner, "b", "mcp_supp:bb", expected_definition="补充")
    other = _mention(db, row, "peer", "c", "mcp_supp:cc")
    _mention(db, row, owner, "f", "cli_clue:ff", source_kind="mcp_supplement")
    correction = Feedback(
        item_id="COR-" + "d" * 32,
        project_id=row.project_id,
        channel="correction",
        scope_key="d" * 64,
        release_id=row.release_id,
        job_id=row.job_id,
        status="open",
        trigger_count=1,
        details={},
        created_at=row.created_at,
    )
    db.add(correction)
    db.flush()
    corr = _mention(
        db, correction, owner, "d", "mcp_corr:dd", target_entity_ref="concept:air__order"
    )
    web = _mention(db, correction, owner, "e", "e" * 32)
    correction.details = {"source_kind": "mcp_correction"}
    legacy.created_at = row.created_at - timedelta(seconds=1)
    db.flush()

    def query(user_id=owner, project_id=row.project_id, **kwargs):
        return list_personal_mcp_receipts(db, project_id=project_id, user_id=user_id, **kwargs)

    assert query(user_id="absent") == query(project_id="other") == {"items": [], "has_more": False}
    for filters in (
        dict(receipt_id=other.receipt_id),
        dict(receipt_id=web.receipt_id),
        dict(receipt_id=web_turn_gap.receipt_id),
        dict(item_id=row.item_id, project_id="other"),
        dict(item_id=correction.item_id, user_id="peer"),
    ):
        with pytest.raises(AppError) as exc:
            query(**filters)
        assert (exc.value.status_code, exc.value.code) == (404, "FEEDBACK_NOT_FOUND")
    with pytest.raises(AppError) as mismatch:
        compute_personal_receipt(db, corr, row)
    assert (mismatch.value.status_code, mismatch.value.code) == (404, "FEEDBACK_NOT_FOUND")
    page = query(limit=2)
    assert page["has_more"] and [i["receipt_id"] for i in page["items"]] == [
        corr.receipt_id,
        mine.receipt_id,
    ]
    assert query(user_id="peer")["items"][0]["receipt_id"] == other.receipt_id
    items = query(item_id=row.item_id)["items"]
    assert [i["source_kind"] for i in items] == ["mcp_supplement", "mcp_gap"]
    assert query(receipt_id=legacy.fingerprint) == {"items": [items[1]], "has_more": False}
    assert query(receipt_id=mine.receipt_id)["items"] == [items[0]]
    assert page["items"][0]["source_kind"] == "mcp_correction"
    assert page["items"][0]["status"] == "submitted"
    assert items[0]["proposal_created"] and items[0]["status"] == "in_review"
    for item in query()["items"]:
        assert set(item) == set(
            "receipt_id item_id channel source_kind target_entity_ref investigation_status "
            "proposal_created status adoption adopted_release_id created_at updated_at".split()
        )
        for field in ("created_at", "updated_at"):
            assert datetime.fromisoformat(item[field]).utcoffset() == timedelta(0)
    row.details = dict(row.details, source_kind="mcp_supplement")
    assert mention_source_kind(legacy, row) == "mcp_gap"
    legacy.fields = dict(legacy.fields, source_kind="mcp_gap")
    assert mention_source_kind(legacy, row) == "mcp_gap"


def test_supplement_review_delivery_and_explicit_snapshot(earlier_release, draft, kb):
    db, owner, rev, row, gap = draft
    gap.source_ref = "a" * 64
    path = f"/api/v1/distillation/{row.project_id}/items/{rev.proposal_id}"
    for key, claim in (("b", "不含退票"), ("c", "包括退票")):
        _mention(
            db,
            row,
            owner,
            key,
            "mcp_supp:" + key,
            expected_definition=claim,
            source_kind="mcp_supplement",
            missing_concepts=gap.fields["missing_concepts"],
        )
    db.commit()

    def verify(*keys):
        return kb[0].patch(
            path + "/draft",
            json=dict(
                expected_revision=1,
                resolution_ops=[
                    dict(
                        op="verify_correction",
                        conclusion="partially_accepted",
                        source_refs=list(keys),
                    )
                ],
            ),
        )

    assert verify(gap.receipt_id).json()["code"] == "REVIEW_REQUIREMENT_CHANGED"
    assert verify("b" * 32, "c" * 32).json()["code"] == "CONFLICTING_ADOPTION"
    # Verifying only one of two opposing MCP supplements must not silently reject the other.
    partial_only = verify("b" * 32)
    assert partial_only.is_success, partial_only.text
    saved_partial = partial_only.json()["data"]
    assert {
        s["source_id"]
        for s in saved_partial["revision_sources"]
        if s["requires_personal_verification"]
    } == {"b" * 32, "c" * 32}
    blocked = kb[0].post(
        path + "/decide",
        json=dict(
            action="approve",
            expected_revision=2,
            expected_manifest_sha256=saved_partial["manifest_sha256"],
            expected_evidence_sha256=saved_partial["evidence_sha256"],
            disclosure="confirmed",
        ),
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "DISTILL_CONFLICT_UNRESOLVED"
    # Explicitly verify both opposing claims (partial accept + reject) before approving.
    both = kb[0].patch(
        path + "/draft",
        json=dict(
            expected_revision=2,
            resolution_ops=[
                dict(
                    op="verify_correction",
                    conclusion="partially_accepted",
                    source_refs=["b" * 32],
                ),
                dict(
                    op="verify_correction",
                    conclusion="rejected",
                    source_refs=["c" * 32],
                ),
            ],
        ),
    )
    assert both.is_success, both.text
    saved = both.json()["data"]
    approved = kb[0].post(
        path + "/decide",
        json=dict(
            action="approve",
            expected_revision=3,
            expected_manifest_sha256=saved["manifest_sha256"],
            expected_evidence_sha256=saved["evidence_sha256"],
            disclosure="confirmed",
        ),
    )
    assert approved.is_success, approved.text
    db.expire_all()
    proposal = db.get(DistillationProposal, rev.proposal_id)
    assert proposal.approved_revision == 3
    accepted = db.get(Mention, "b" * 64)
    rejected = db.get(Mention, "c" * 64)
    assert accepted.personal_disposition == "partially_accepted"
    assert rejected.personal_disposition == "rejected"
    assert accepted.fields["approved_revision"] == 3
    assert compute_personal_receipt(db, rejected, row)["status"] == "not_adopted"
    pending = compute_personal_receipt(db, accepted, row)
    assert pending["proposal_created"] and pending["status"] == "in_review"
    assert pending["adoption"] == "partially_accepted" and not pending["adopted_release_id"]
    # A later supplement shares the topic but was never approved with this revision.
    later = _mention(db, row, owner, "d", "mcp_supp:dd", expected_definition="另一条建议")
    # Legacy mistaken claim markers must never make a gap look individually adopted.
    gap.fields = dict(gap.fields, source_kind="mcp_gap", approved_revision=3)
    gap.personal_disposition = "accepted"
    gap.adopted_release_id = row.release_id
    # Bind the approved revision to the fixture's successful build.
    build = db.scalars(select(Build).filter_by(release_id=row.release_id)).one()
    proposal.build_job_id = build.job_id
    proposal.committed_sha = build.c_commit or "published"
    build.c_commit = proposal.committed_sha
    db.flush()
    writes = []

    @event.listens_for(db.connection(), "before_cursor_execute")
    def watch(conn, cursor, statement, parameters, context, many):
        if not statement.lstrip().upper().startswith("SELECT"):
            writes.append(statement)

    receipt = compute_personal_receipt(db, accepted, row)
    assert (
        receipt["status"] == "adopted_effective" and receipt["adopted_release_id"] == row.release_id
    )
    topic = compute_personal_receipt(db, later, row)
    assert topic["status"] == "topic_updated" and topic["adopted_release_id"] is None
    assert topic["adoption"] == "undecided"
    gap_receipt = compute_personal_receipt(db, gap, row)
    assert gap_receipt["status"] == "topic_updated"
    assert gap_receipt["adoption"] == "undecided" and not gap_receipt["adopted_release_id"]
    assert list_personal_mcp_receipts(
        db, project_id=row.project_id, user_id=owner, receipt_id=accepted.receipt_id
    )["items"] == [receipt]
    assert not db.dirty and not db.new and not db.deleted and not writes
    assert accepted.adopted_release_id is None
    row.details = dict(row.details, remaining=["待查"])
    list_personal_mcp_receipts(db, project_id=row.project_id, user_id=owner)
    assert not writes and row in db.dirty
    event.remove(db.connection(), "before_cursor_execute", watch)
    # A later A/B rebuild on the exact same c_commit must not overwrite original R1 adoption.
    from semantica_agent.modules.builds.policy import digest
    from semantica_agent.modules.jobs.models import BackgroundJob

    later_manifest = build.manifest + "\n"
    later_job = BackgroundJob(
        job_id="job_r2_same_commit",
        project_id=row.project_id,
        kind="s07_build",
        dedupe_key="r2_same_commit",
        state="succeeded",
        user_id=owner,
        input_version=digest(later_manifest),
        payload_json="{}",
        created_at=row.created_at + timedelta(seconds=10),
        updated_at=row.created_at + timedelta(seconds=10),
    )
    from semantica_agent.modules.builds.policy import digest

    later_manifest = json.dumps(dict(json.loads(build.manifest), a_version="a_snap_rebuilt"))
    db.add(later_job)
    db.flush()
    db.add(
        Build(
            job_id=later_job.job_id,
            project_id=row.project_id,
            mode="incremental",
            trigger_reason=build.trigger_reason,
            document_mode=build.document_mode,
            online_recall=build.online_recall,
            stage="published",
            graph_total=build.graph_total,
            chunk_total=build.chunk_total,
            graph_count=build.graph_count,
            chunk_count=build.chunk_count,
            release_id="rel_r2_same_commit",
            storage_backend=build.storage_backend,
            c_commit=build.c_commit,
            manifest=later_manifest,
            published_digest=digest(later_manifest),
        )
    )
    db.get(CurrentRelease, row.project_id).release_id = "rel_r2_same_commit"
    db.flush()
    rebuilt_receipt = compute_personal_receipt(db, accepted, row)
    assert rebuilt_receipt["adopted_release_id"] == row.release_id
    db.get(CurrentRelease, row.project_id).release_id = row.release_id
    db.flush()
    from semantica_agent.modules.distillation.feedback_receipts import snapshot_published_adoptions

    snapshot_published_adoptions(db, project_id=row.project_id, release_id=row.release_id)
    db.flush()
    db.refresh(accepted)
    assert accepted.adopted_release_id == row.release_id and not rejected.adopted_release_id
    proposal.approved_revision = None
    proposal.committed_sha = None
    db.get(CurrentRelease, row.project_id).release_id = earlier_release
    db.flush()
    assert compute_personal_receipt(db, accepted, row)["status"] == "superseded"
    db.add(
        Rollback(
            rollback_id="r",
            project_id=row.project_id,
            previous=row.release_id,
            target=earlier_release,
            user_id=owner,
            created_at=row.created_at,
        )
    )
    db.flush()
    assert compute_personal_receipt(db, accepted, row)["status"] == "rolled_back"


@pytest.mark.parametrize("publish_first", [True, False])
def test_inherited_claim_keeps_first_adoption_release(kb, publish_first):
    from test_build_incremental import execute
    from test_build_rollback import _first_release, current
    from test_chat_sessions import data
    from test_commit_group_s07_v2 import draft as file_draft
    from test_review_batch import decision
    from test_snapshot_approval import QUEUE

    from semantica_agent.core.envelope import utc_now
    from semantica_agent.modules.builds.events import drain

    client, settings = kb
    engine = client.app.state.engine
    _, base = _first_release(client, settings)

    def commit(number):
        item = file_draft(client, "proj_kb", number)
        url = QUEUE + "/items/" + item["proposal_id"]
        approved = data(client.post(url + "/decide", json=decision(item)))
        execute(client, approved["commit_job_id"])
        return data(client.get(url))

    def publish_commit(item):
        drain(engine, settings)
        execute(client, item["build_job_id"])
        return current(client)

    first = commit(1)
    with Session(engine) as db, db.begin():
        row = Feedback(
            item_id="claim",
            project_id="proj_kb",
            channel="correction",
            scope_key="claim",
            release_id=base,
            status="closed",
            trigger_count=1,
            details={},
            created_at=utc_now(),
        )
        db.add(row)
        db.flush()
        mention = _mention(
            db,
            row,
            db.get(Project, "proj_kb").created_by,
            "e",
            "claim",
            approved_proposal_id=first["proposal_id"],
            approved_revision=1,
        )
        mention.personal_disposition = "accepted"
    original = publish_commit(first) if publish_first else None
    latest = publish_commit(commit(2))
    with Session(engine) as db:
        accepted = db.get(Mention, "e" * 64)
        assert accepted.adopted_release_id == (original or latest)
        receipt = compute_personal_receipt(db, accepted, db.get(Feedback, "claim"))
        assert receipt["status"] == "adopted_effective"
        assert receipt["adopted_release_id"] == (original or latest)


def test_mcp_gap_triage_and_closure_are_visible_on_the_original_receipt(chat):
    from test_chat_runs import setup
    from test_chat_sessions import data
    from test_feedback import GAP, MCP, ROOT
    from test_project_mcp import account, call, initialize

    client, _, _ = setup(chat)
    headers = initialize(client, account(client, project="kb_gamma")[0], MCP)
    assert not call(client, headers, url=MCP, query="订单口径")["isError"]
    key = call(client, headers, "report_knowledge_gap", MCP, **GAP)["structuredContent"]["gap_id"]

    def receipt():
        result = call(client, headers, "get_feedback_status", MCP, item_id=key)
        (item,) = result["structuredContent"]["items"]
        assert item["source_kind"] == "mcp_gap" and not item["proposal_created"]
        assert not item["adopted_release_id"] and item["adoption"] == "undecided"
        return item

    before = receipt()
    assert before["investigation_status"] == "pending_triage" and before["status"] == "submitted"
    (case,) = data(client.get(ROOT + "/inbox?source=gaps"))["items"]
    payload = dict(
        action="answered_by_existing", expected_generation=case["generation"], reason="沿用现有口径"
    )
    data(client.post(ROOT + "/cases/" + case["case_id"] + "/action", json=payload))
    after = receipt()
    assert after["receipt_id"] == before["receipt_id"]
    assert after["investigation_status"] == "closed" and after["status"] == "not_adopted"
