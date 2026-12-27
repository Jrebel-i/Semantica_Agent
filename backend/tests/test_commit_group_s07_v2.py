import json
from datetime import timedelta

import pytest
import test_pg_store as store
from native_adp_helpers import REVIEW, build_release
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_build_incremental import submit
from test_build_sources import prepare_warehouse
from test_chat_sessions import data as response_data
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_native_adp import member
from test_native_knowledge_topics import bind, commit, propose, topic
from test_native_knowledge_topics import sources as sources
from test_review_batch import ROOT, decision, detail
from test_snapshot_approval import DOCUMENTS, anchor, proposal
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import ZONE, _independent_draft, _manual_repo
from test_zone_c_git_commit import manual_revision as manual_revision

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.events import covered
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.distillation.evolution.compiler import PatchFootprint
from semantica_agent.modules.distillation.evolution_models import ZoneCCommitGroup as Group
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.semantics import usecases as zone
from semantica_agent.modules.semantics.commit_groups import conflicts

sandbox_pg = store.sandbox_pg
pg_warehouse = store.pg_warehouse


@pytest.mark.parametrize("bad", [True, 1.0, 0, -1, 3])
def test_event_version_has_no_coercion(bad):
    review = dict(proposal_id="a", revision=1, manifest_sha256="a" * 64, evidence_sha256="b" * 64)
    inputs = dict(c_commit="sha", commit_review=review)
    event = dict(commit_sha="sha", **review)
    assert covered(event, inputs)
    assert not covered(dict(event, event_version=bad), inputs)


def test_group(manual_revision):
    client, settings, first = manual_revision
    items = [decision(detail(client, d)) for d in (first, _independent_draft(client))]
    url = ROOT + "/batch-decision"
    payload = dict(items=items, protocol_version=2, delivery_mode="approve_publish")
    preview = client.post(url + "/preview", json=payload)
    assert preview.status_code == 200, preview.text
    token = preview.json()["data"]["preview_digest"]
    payload.update(idempotency_key="group1", preview_digest=token + "x")
    assert client.post(url, json=payload).status_code == 409
    payload["preview_digest"] = token
    response = client.post(url, json=payload)
    assert response.status_code == 200, response.text
    group = response.json()["data"]
    assert client.post(url, json=payload).json()["data"] == group
    engine = client.app.state.engine
    jid = group["commit_job_id"]
    assert (
        client.post(url, json=dict(payload, delivery_mode="approve_commit")).json()["code"]
        == "IDEMPOTENCY_CONFLICT"
    )
    held = client.post(ZONE + "/commits", json=dict(proposal_id=first["proposal_id"], revision=1))
    assert held.status_code == 409 and held.json()["code"] == "PROPOSAL_HELD_BY_COMMIT_GROUP"
    assert detail(client, first)["delivery"]["waiting_reason"] == "group_sealed"
    with Session(engine) as db:
        assert db.get(Group, group["group_id"]).state == "SEALED"
        assert not list(
            db.scalars(
                select(BackgroundJob).where(
                    BackgroundJob.dedupe_key.in_(
                        [f"zone_c_commit:{item['proposal_id']}:rev1" for item in items]
                    )
                )
            )
        )
    assert {detail(client, i)["commit_job_id"] for i in items} == {jid}
    assert run_claimed_job(engine, jid, settings=settings) == "succeeded"
    rows = [detail(client, i) for i in items]
    assert len({r["committed_sha"] for r in rows}) == 1
    with Session(engine) as db:
        event = db.scalar(
            select(BackgroundJob).where(BackgroundJob.job_id == rows[0]["build_job_id"])
        )
        data = json.loads(event.payload_json)
        assert data["event_version"] == 2 and len(data["commit_reviews"]) == 2


def draft(client, pid, n):
    path = f"ontology/shop{n}.ontology.yaml"
    text = f"""version: 0.3.0.dev0
name: shop{n}
ontology:
- concept: Region{n}
  type: ValueType
  description: 门店区域{n}
  extends: [String]
  annotations:
    semantica: {{schema_version: 1, ref: 'concept:shop{n}__region', display_name: 门店区域{n}}}
"""
    root = f"/api/v1/distillation/{pid}"
    return response_data(
        client.post(
            root + "/proposals",
            json=dict(
                title=f"门店区域{n}",
                source="manual",
                files=[dict(file_path=path, operation="create", yaml_content=text)],
            ),
        )
    )


def batch(client, pid, items, *, key="mixed"):
    url = f"/api/v1/distillation/{pid}/batch-decision"
    body = dict(items=items, protocol_version=2, delivery_mode="approve_publish")
    view = response_data(client.post(url + "/preview", json=body))
    assert not view["blocked_items"], view
    return response_data(
        client.post(
            url, json=dict(body, preview_digest=view["preview_digest"], idempotency_key=key)
        )
    )


@pytest.mark.parametrize("mode", ["approve_handoff", "approve_commit", "none"])
def test_explicit_delivery_modes(manual_revision, mode):
    client, settings, first = manual_revision
    item = decision(detail(client, first))
    if mode == "none":
        item.update(action="reject", comment="驳回")
    url = ROOT + "/batch-decision"
    body = dict(protocol_version=2, delivery_mode=mode, items=[item])
    view = response_data(client.post(url + "/preview", json=body))
    body.update(preview_digest=view["preview_digest"], idempotency_key="decision")
    receipt = response_data(client.post(url, json=body))
    assert response_data(client.post(url, json=body)) == receipt
    if mode == "approve_commit":
        assert (
            run_claimed_job(client.app.state.engine, receipt["commit_job_id"], settings=settings)
            == "succeeded"
        )
        row = detail(client, first)
        assert row["committed_sha"] and row["delivery"]["waiting_reason"] == "publish_required"
    else:
        row = detail(client, first)
        assert not receipt["group_id"] and not row["commit_job_id"] and not row["build_job_id"]
        assert row["status"] == ("approved" if mode == "approve_handoff" else "rejected")


def test_no_implicit_downgrade(manual_revision):
    client, settings, draft = manual_revision
    viewer = member(
        (client, settings, create_session_factory(client.app.state.engine), None),
        "review_only",
        "distill:manage",
        "proj_air",
    )
    body = dict(
        items=[decision(detail(client, draft))],
        protocol_version=2,
        delivery_mode="approve_publish",
        preview_digest="invalid",
        idempotency_key="key",
    )
    assert client.post(ROOT + "/batch-decision", json=body, headers=viewer).status_code == 403
    assert detail(client, draft)["status"] == "pending_review"


def test_evidence_event_has_no_git_member(warehouse, sources):
    client, _, factory, _ = warehouse
    a, b = sources("初版"), sources("修订")
    commit(client, propose(client, [topic()], bind([a])))
    build_release(client)
    item = propose(client, [topic(operation="update")], bind([b]))
    draft_item = draft(client, "proj_dw", 89)
    body = dict(
        protocol_version=2,
        delivery_mode="approve_publish",
        items=[dict(decision(item), disclosure="confirmed")],
    )
    url = REVIEW + "/batch-decision"
    view = response_data(client.post(url + "/preview", json=body))
    for mode in ("approve_handoff", "approve_commit"):
        mixed = dict(body, delivery_mode=mode, items=[*body["items"], decision(draft_item)])
        blocked = response_data(client.post(url + "/preview", json=mixed))
        assert blocked["blocked_items"][0]["code"] == "EVIDENCE_ONLY_REQUIRES_PUBLISH_MODE"
        error = client.post(
            url, json=dict(mixed, preview_digest=blocked["preview_digest"], idempotency_key=mode)
        )
        assert (
            error.status_code == 409
            and error.json()["code"] == "EVIDENCE_ONLY_REQUIRES_PUBLISH_MODE"
        )
        assert not response_data(client.get(REVIEW + "/items/" + item["proposal_id"]))[
            "build_job_id"
        ]
    assert not view["mergeable_groups"] and len(view["standalone_evidence_only"]) == 1
    result = response_data(
        client.post(
            url, json=dict(body, preview_digest=view["preview_digest"], idempotency_key="evidence")
        )
    )
    assert not result["commit_job_id"] and not result["group_id"]
    updated = response_data(client.get(REVIEW + "/items/" + item["proposal_id"]))
    assert updated["delivery"]["evidence_only"]
    with factory() as db:
        payload = json.loads(db.get(BackgroundJob, updated["build_job_id"]).payload_json)
        assert "base_commit_sha" in payload and "commit_reviews" not in payload


@pytest.mark.parametrize("append", [False, True])
def test_recover_exact_head_only(manual_revision, monkeypatch, append):
    client, settings, first = manual_revision
    result = batch(client, "proj_air", [decision(detail(client, first))])
    engine = client.app.state.engine
    jid = result["commit_job_id"]
    repo = _manual_repo(settings)

    def crash(*args):
        raise SystemExit("stop after update-ref")

    with monkeypatch.context() as patch:
        patch.setattr(zone, "_apply_files", crash)
        with pytest.raises(SystemExit):
            run_claimed_job(engine, jid, settings=settings)
    with Session(engine) as db, db.begin():
        group = db.get(Group, result["group_id"])
        assert group.state == "COMMITTING" and group.prepared_commit_oid == repo.get_head_sha()
        db.get(BackgroundJob, jid).lease_until = zone._utc_now() - timedelta(seconds=5)
    if append:
        repo._run_git(["commit", "--allow-empty", "-m", "external"])
    head = repo.get_head_sha()
    run_claimed_job(engine, jid, settings=settings)
    with Session(engine) as db:
        group = db.get(Group, result["group_id"])
        assert group.state == ("NEEDS_RECONCILE" if append else "COMMITTED")
        assert group.committed_sha == (None if append else head)
    assert repo.get_head_sha() == head


@pytest.mark.parametrize("append", [False, True])
def test_runtime_failure_reconcile(manual_revision, monkeypatch, append):
    client, settings, first = manual_revision
    engine = client.app.state.engine
    result = batch(client, "proj_air", [decision(detail(client, first))])
    jid = result["commit_job_id"]

    def fail(*args):
        raise RuntimeError("after ref")

    with monkeypatch.context() as patch:
        patch.setattr(zone, "_apply_files", fail)
        assert run_claimed_job(engine, jid, settings=settings) == "needs_reconcile"
    with Session(engine) as db:
        assert db.get(Group, result["group_id"]).state == "NEEDS_RECONCILE"
        assert db.get(BackgroundJob, jid).state == "needs_reconcile"
        assert (
            db.scalar(select(zone.ZoneCCommitRun).filter_by(commit_job_id=jid)).status
            == "needs_reconcile"
        )
    repo = _manual_repo(settings)
    if append:
        repo._run_git(["commit", "--allow-empty", "-m", "external"])
    head = repo.get_head_sha()
    response = client.post(ROOT + "/commit-groups/" + result["group_id"] + "/reconcile")
    assert response.status_code == (409 if append else 200), response.text
    with Session(engine) as db:
        assert db.get(Group, result["group_id"]).state == (
            "NEEDS_RECONCILE" if append else "COMMITTED"
        )
        assert db.get(BackgroundJob, jid).state == ("needs_reconcile" if append else "succeeded")
    assert repo.get_head_sha() == head


def test_expired_last_lease_releases_group(manual_revision):
    from semantica_agent.modules.jobs.usecases import claim_job, scan_and_recover_jobs

    client, settings, first = manual_revision
    result = batch(client, "proj_air", [decision(detail(client, first))])
    engine = client.app.state.engine
    jid = result["commit_job_id"]
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, jid).max_attempts = 1
    assert claim_job(engine, jid, lease_seconds=30)
    scan_and_recover_jobs(
        engine,
        lambda _: True,
        settings=settings,
        now=zone._utc_now() + timedelta(minutes=1),
        job_filter=BackgroundJob.job_id == jid,
    )
    with Session(engine) as db:
        assert db.get(Group, result["group_id"]).state == "ABORTED"
        assert db.get(BackgroundJob, jid).state == "failed"
    assert detail(client, first)["delivery"]["waiting_reason"] == "group_aborted"


@pytest.mark.parametrize("removed", ["distill:manage", "knowledge:assets", "builds:manage"])
def test_revoked_executor_releases_held_members(manual_revision, removed):
    from semantica_agent.modules.iam.models import IamRole
    from semantica_agent.modules.jobs.usecases import scan_and_recover_jobs

    client, settings, first = manual_revision
    factory = create_session_factory(client.app.state.engine)
    headers = member((client, settings, factory, None), "executor", "distill:manage", "proj_air")
    perms = ["distill:manage", "knowledge:assets", "builds:manage"]
    with factory.begin() as db:
        db.get(IamRole, "executor").permissions_json = json.dumps(perms)
    url = ROOT + "/batch-decision"
    body = dict(
        protocol_version=2, delivery_mode="approve_publish", items=[decision(detail(client, first))]
    )
    preview = response_data(client.post(url + "/preview", json=body, headers=headers))
    group = response_data(
        client.post(
            url,
            json=dict(body, preview_digest=preview["preview_digest"], idempotency_key="revoke"),
            headers=headers,
        )
    )
    with factory.begin() as db:
        db.get(IamRole, "executor").permissions_json = json.dumps(
            [p for p in perms if p != removed]
        )
    dispatched = []
    scan_and_recover_jobs(client.app.state.engine, dispatched.append, settings=settings)
    assert group["commit_job_id"] not in dispatched
    with factory() as db:
        g = db.get(Group, group["group_id"])
        assert g.state == "ABORTED" and g.error_code == "EXECUTOR_PERMISSION_REVOKED"
    row = detail(client, first)
    assert row["status"] == "pending_review" and row["delivery"]["group_id"] == group["group_id"]


def test_blocked_preview_cannot_turn_into_approval(manual_revision):
    from semantica_agent.modules.distillation.models import DistillationProposal

    client, _, first = manual_revision
    engine = client.app.state.engine
    key = first["proposal_id"]
    url = ROOT + "/batch-decision"
    body = dict(
        protocol_version=2, delivery_mode="approve_publish", items=[decision(detail(client, first))]
    )
    with Session(engine) as db, db.begin():
        db.get(DistillationProposal, key).status = "rejected"
    preview = response_data(client.post(url + "/preview", json=body))
    assert preview["blocked_items"]
    with Session(engine) as db, db.begin():
        db.get(DistillationProposal, key).status = "pending_review"
    rejected = client.post(
        url, json=dict(body, preview_digest=preview["preview_digest"], idempotency_key="drift")
    )
    assert rejected.status_code == 409 and rejected.json()["code"] == "INVALID_PREVIEW"
    assert not detail(client, first)["decisions"]


def test_grain_revocation_delivery_uses_live_view(warehouse):
    from native_adp_helpers import commit_adp, native_files
    from test_grain_declarations import _confirm, _empty, _revoke

    client, _, item = _empty(warehouse)
    key = _confirm(client, item)[0]["declaration_id"]
    run = commit_adp(client, native_files())
    build_release(client)
    _revoke(client, item, key)
    delivery = response_data(client.get(REVIEW + "/items/" + run["proposal_id"]))["delivery"]
    assert (
        delivery["effective"]
        and delivery["eligibility"] == "blocked"
        and delivery["blocking_reasons"]
    )


def test_withdrawal_after_seal_aborts_all(kb):
    client, settings = kb
    doc = publish_version(client, settings)
    one = proposal(client, evidence_items=[anchor(doc)])
    other = draft(client, "proj_kb", 1)
    result = batch(client, "proj_kb", [decision(one), decision(other)])
    assert client.patch(
        DOCUMENTS + "/" + doc["doc_id"] + "/flags", json={"is_deprecated": True}
    ).is_success
    engine = client.app.state.engine
    assert run_claimed_job(engine, result["commit_job_id"], settings=settings) == "failed"
    with Session(engine) as db:
        group = db.get(Group, result["group_id"])
        assert group.state == "ABORTED" and group.error_code == "A_EVIDENCE_STALE"
        assert group.committed_sha is None and group.member_count == 2
    for item in (one, other):
        row = response_data(client.get("/api/v1/distillation/proj_kb/items/" + item["proposal_id"]))
        assert (
            row["delivery"]["group_id"] == result["group_id"]
            and row["delivery"]["waiting_reason"] == "group_aborted"
        )
        assert row["status"] == "pending_review" and not row["committed_sha"]


def test_external_append_requires_reconcile(manual_revision):
    client, settings, first = manual_revision
    result = batch(client, "proj_air", [decision(detail(client, first))])
    repo = _manual_repo(settings)
    repo._run_git(["commit", "--allow-empty", "-m", "other"])
    head = repo.get_head_sha()
    engine = client.app.state.engine
    run_claimed_job(engine, result["commit_job_id"], settings=settings)
    with Session(engine) as db:
        assert db.get(Group, result["group_id"]).state == "NEEDS_RECONCILE"
    assert repo.get_head_sha() == head


def test_overlapping_files_never_record_partial_approvals(manual_revision):
    client, _, first = manual_revision
    one = detail(client, first)
    file = one["files"][0]
    other = response_data(
        client.post(
            ROOT + "/proposals",
            json=dict(
                title="复核",
                source="manual",
                files=[
                    dict(
                        file_path=file["file_path"],
                        operation="update",
                        yaml_content=file["yaml_content"].replace("出票方航司", "其他航司"),
                    )
                ],
            ),
        )
    )
    body = dict(
        items=[decision(one), decision(other)], protocol_version=2, delivery_mode="approve_commit"
    )
    url = ROOT + "/batch-decision"
    preview = response_data(client.post(url + "/preview", json=body))
    assert len(preview["conflict_items"]) == 2 and not preview["mergeable_groups"]
    assert preview["conflict_items"][0]["paths"] == [file["file_path"]]
    rejected = client.post(
        url, json=dict(body, preview_digest=preview["preview_digest"], idempotency_key="overlap")
    )
    assert rejected.status_code == 409 and rejected.json()["code"] == "GROUP_CROSS_DEPENDENCY"
    assert not detail(client, first)["decisions"] and not detail(client, other)["decisions"]


def test_cross_read_write_conflict_has_both_owners():
    a = PatchFootprint(frozenset({"a"}), frozenset({"metric:profit"}), frozenset())
    b = PatchFootprint(frozenset({"b"}), frozenset({"metric:rate"}), frozenset({"metric:profit"}))
    assert list(conflicts({"b": b, "a": a})) == [
        dict(code="GROUP_CROSS_DEPENDENCY", proposals=["a", "b"], refs=["metric:profit"], paths=[])
    ]


def test_pg_builder_mixed_group(pg_warehouse):
    client, _, factory, _ = pg_warehouse
    prepare_warehouse(pg_warehouse)
    pid = "proj_dw"
    from test_build_incremental import execute

    from semantica_agent.modules.builds.events import drain

    jobs = f"/api/v1/builds/{pid}/jobs"
    execute(client, submit(client, "full", jobs))
    items = [decision(draft(client, pid, i)) for i in range(25)]
    items[-1].update(action="reject", comment="待核对")
    result = batch(client, pid, items)
    state = client.app.state
    for jid in (result["commit_job_id"], None):
        if not jid:
            drain(state.engine, state.settings)
            jid = response_data(client.get(jobs))["active_job_id"]
            assert jid
            with factory() as db:
                frozen = db.get(Build, jid).manifest
                fingerprint = db.get(BackgroundJob, jid).input_version
                assert len(json.loads(frozen)["commit_reviews"]) == 24
        status = run_claimed_job(state.engine, jid, settings=state.settings)
        with factory() as db:
            assert status == "succeeded", db.get(BackgroundJob, jid).error_code
    with factory() as db:
        build = db.get(Build, jid)
        manifest = json.loads(build.manifest)
        assert build.manifest == frozen and build.published_digest == fingerprint
        assert build.stage == "published" and len(manifest["commit_reviews"]) == 24
        event = db.scalar(
            select(BackgroundJob).filter_by(dedupe_key=f"s07_build:{pid}:{build.c_commit}")
        )
        assert event.state == "succeeded" and event.job_id == jid
        assert (
            len(list(db.scalars(select(Build).filter_by(project_id=pid, c_commit=build.c_commit))))
            == 1
        )
        payload = json.loads(event.payload_json)
        assert covered(payload, manifest)
        assert not covered(payload, dict(manifest, commit_reviews=manifest["commit_reviews"][:-1]))
        assert not covered(payload, dict(manifest, reviews={}))
        rows = payload["commit_reviews"]
        for invalid in (True, 1.0, 0, -1):
            altered = [dict(rows[0], revision=invalid), *rows[1:]]
            assert not covered(dict(payload, commit_reviews=altered), manifest)
        assert not covered(dict(payload, commit_reviews=rows[::-1]), manifest)
        path = rows[0]["file_paths"][0]
        manifest["reviews"][path]["proposal_id"] = rows[1]["proposal_id"]
        assert not covered(payload, manifest)
    assert submit(client, "full", jobs) == jid


def test_reconcile_aborts_unswitched_prepared_and_orphaned_group(manual_revision):
    from semantica_agent.modules.jobs.usecases import claim_job, scan_and_recover_jobs

    # R2-B1: crash after COMMITTING + prepared_commit_oid BEFORE Git CAS -> reconcile aborts safely.
    client, settings, first = manual_revision
    result = batch(client, "proj_air", [decision(detail(client, first))])
    engine = client.app.state.engine
    jid, gid = result["commit_job_id"], result["group_id"]
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, jid).max_attempts = 1
        g = db.get(Group, gid)
        g.state = "COMMITTING"
        g.prepared_commit_oid = "a" * 40
    assert claim_job(engine, jid, lease_seconds=30)
    scan_and_recover_jobs(
        engine,
        lambda _: True,
        settings=settings,
        now=zone._utc_now() + timedelta(minutes=1),
        job_filter=BackgroundJob.job_id == jid,
    )
    with Session(engine) as db:
        assert db.get(Group, gid).state == "NEEDS_RECONCILE"
    resp = client.post(ROOT + "/commit-groups/" + gid + "/reconcile")
    assert resp.status_code == 200, resp.text
    assert response_data(resp)["state"] == "aborted"
    with Session(engine) as db:
        assert db.get(Group, gid).state == "ABORTED"
        assert db.get(BackgroundJob, jid).state == "failed"
    assert detail(client, first)["status"] == "pending_review"

    # R2-B3: simulated post-commit callback crash (Job terminal while Group still COMMITTING).
    result2 = batch(client, "proj_air", [decision(detail(client, first))], key="orphan-2")
    jid2, gid2 = result2["commit_job_id"], result2["group_id"]
    with Session(engine) as db, db.begin():
        db.get(Group, gid2).state = "COMMITTING"
        job2 = db.get(BackgroundJob, jid2)
        job2.state = "needs_reconcile"
        job2.error_code = "COMMIT_OUTCOME_UNKNOWN"
    resp2 = client.post(ROOT + "/commit-groups/" + gid2 + "/reconcile")
    assert resp2.status_code == 200, resp2.text
    assert response_data(resp2)["state"] == "aborted"
    with Session(engine) as db:
        assert db.get(Group, gid2).state == "ABORTED"
    assert detail(client, first)["status"] == "pending_review"


def test_expired_fence_cannot_modify_group(manual_revision):
    from semantica_agent.modules.jobs.usecases import claim_job
    from semantica_agent.modules.semantics.commit_groups import finish_failed_group

    # R2-B2: expired lease or heartbeat_failed fence must never abort or mutate a group.
    client, settings, first = manual_revision
    result = batch(client, "proj_air", [decision(detail(client, first))])
    engine = client.app.state.engine
    jid, gid = result["commit_job_id"], result["group_id"]
    claimed = claim_job(engine, jid, lease_seconds=30)
    assert claimed
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, jid).lease_until = zone._utc_now() - timedelta(seconds=5)
    expired_fence = zone.CommitFence(
        jid, claimed.attempt, claimed.lease_token, "proj_air", claimed.input_version, group_id=gid
    )
    assert (
        finish_failed_group(
            engine,
            "proj_air",
            jid,
            gid,
            "COMMIT_OUTCOME_UNKNOWN",
            settings=settings,
            fence=expired_fence,
        )
        is None
    )
    with Session(engine) as db:
        assert db.get(Group, gid).state == "SEALED"
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, jid).lease_until = zone._utc_now() + timedelta(minutes=5)
    from threading import Event

    hb_event = Event()
    hb_event.set()
    hb_fence = zone.CommitFence(
        jid,
        claimed.attempt,
        claimed.lease_token,
        "proj_air",
        claimed.input_version,
        group_id=gid,
        heartbeat_failed=hb_event,
    )
    assert (
        finish_failed_group(
            engine,
            "proj_air",
            jid,
            gid,
            "COMMIT_OUTCOME_UNKNOWN",
            settings=settings,
            fence=hb_fence,
        )
        is None
    )
    with Session(engine) as db:
        assert db.get(Group, gid).state == "SEALED"


def test_single_revoked_member_does_not_taint_healthy_sibling(manual_revision):
    from semantica_agent.modules.distillation.evolution_models import (
        CliEvolutionClue,
        EvolutionRevisionSource,
    )
    from semantica_agent.modules.distillation.models import DistillationProposal

    # R2-B4: healthy sibling B aborted by A's SOURCE_REVOKED can re-approve & commit.
    client, settings, first = manual_revision
    healthy = draft(client, "proj_air", 7)
    engine = client.app.state.engine
    first_detail = detail(client, first)
    with Session(engine) as db, db.begin():
        p1 = db.get(DistillationProposal, first["proposal_id"])
        rev_id = first_detail["revisions"][-1]["revision_id"]
        db.add(
            CliEvolutionClue(
                clue_id="clue_r2_b4",
                project_id="proj_air",
                user_id=p1.created_by_user_id,
                release_id="rel_0",
                question_redacted="测试",
                selected_option_key="1",
                context_json="{}",
                state="ACTIVE",
                consent_version=1,
                created_at=zone._utc_now(),
            )
        )
        db.add(
            EvolutionRevisionSource(
                id="src_r2_b4",
                project_id="proj_air",
                proposal_id=p1.proposal_id,
                revision_id=rev_id,
                source_type="cli_evolution_clue",
                source_id="clue_r2_b4",
                source_version="1",
                consent_version=1,
                required=True,
                evidence_role="USAGE_HINT",
                frozen_at=zone._utc_now(),
            )
        )
    res = batch(
        client, "proj_air", [decision(detail(client, first)), decision(detail(client, healthy))]
    )
    with Session(engine) as db, db.begin():
        db.get(CliEvolutionClue, "clue_r2_b4").state = "REVOKED"
    assert run_claimed_job(engine, res["commit_job_id"], settings=settings) == "failed"
    with Session(engine) as db:
        assert db.get(Group, res["group_id"]).state == "ABORTED"
        assert (
            db.get(DistillationProposal, first["proposal_id"]).commit_error_code == "SOURCE_REVOKED"
        )
        assert (
            db.get(DistillationProposal, healthy["proposal_id"]).commit_error_code
            == "GROUP_ABORTED"
        )
    res2 = batch(client, "proj_air", [decision(detail(client, healthy))], key="retry-healthy")
    assert run_claimed_job(engine, res2["commit_job_id"], settings=settings) == "succeeded"
    with Session(engine) as db:
        assert db.get(Group, res2["group_id"]).state == "COMMITTED"


def test_post_git_revocation_reconciles_db_and_blocks_publish(manual_revision, monkeypatch):
    from semantica_agent.modules.distillation.evolution_models import (
        CliEvolutionClue,
        EvolutionRevisionSource,
    )
    from semantica_agent.modules.distillation.models import DistillationProposal

    # R2-B5: Git switched, DB failed, clue revoked before reconcile -> reconciles & blocks publish.
    client, settings, first = manual_revision
    engine = client.app.state.engine
    first_detail = detail(client, first)
    with Session(engine) as db, db.begin():
        p1 = db.get(DistillationProposal, first["proposal_id"])
        rev_id = first_detail["revisions"][-1]["revision_id"]
        db.add(
            CliEvolutionClue(
                clue_id="clue_r2_b5",
                project_id="proj_air",
                user_id=p1.created_by_user_id,
                release_id="rel_0",
                question_redacted="测试",
                selected_option_key="1",
                context_json="{}",
                state="ACTIVE",
                consent_version=1,
                created_at=zone._utc_now(),
            )
        )
        db.add(
            EvolutionRevisionSource(
                id="src_r2_b5",
                project_id="proj_air",
                proposal_id=p1.proposal_id,
                revision_id=rev_id,
                source_type="cli_evolution_clue",
                source_id="clue_r2_b5",
                source_version="1",
                consent_version=1,
                required=True,
                evidence_role="USAGE_HINT",
                frozen_at=zone._utc_now(),
            )
        )
    res = batch(client, "proj_air", [decision(detail(client, first))])
    with monkeypatch.context() as patch:
        patch.setattr(
            zone, "_apply_files", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db fail"))
        )
        assert run_claimed_job(engine, res["commit_job_id"], settings=settings) == "needs_reconcile"
    with Session(engine) as db, db.begin():
        db.get(CliEvolutionClue, "clue_r2_b5").state = "REVOKED"
        db.get(DistillationProposal, first["proposal_id"]).commit_error_code = "SOURCE_REVOKED"
    rec = client.post(ROOT + "/commit-groups/" + res["group_id"] + "/reconcile")
    assert rec.status_code == 200, rec.text
    data = response_data(rec)
    assert data["source_revoked"] is True and data["commit_sha"]
    with Session(engine) as db:
        assert db.get(Group, res["group_id"]).state == "COMMITTED"
        assert db.get(CliEvolutionClue, "clue_r2_b5").state == "REVOKED"
        ev = db.get(BackgroundJob, data["build_job_id"])
        assert ev.state == "failed" and ev.error_code == "SOURCE_REVOKED"


def test_non_sql_published_asset_is_not_eligible(kb):
    from test_build_incremental import execute

    from semantica_agent.modules.builds.delivery import revision_delivery

    # R2-B6: published concept/knowledge (sql_eligible=False) must NOT report eligible.
    client, settings = kb
    item = draft(client, "proj_kb", 1)
    res = batch(client, "proj_kb", [decision(item)])
    engine = client.app.state.engine
    assert run_claimed_job(engine, res["commit_job_id"], settings=settings) == "succeeded"
    jobs = "/api/v1/builds/proj_kb/jobs"
    execute(client, submit(client, "full", jobs))
    with Session(engine) as db:
        g = db.get(Group, res["group_id"])
        row = response_data(client.get("/api/v1/distillation/proj_kb/items/" + item["proposal_id"]))
        ev_id = row["delivery"]["job_id"]
        concept_ref = row["impact_summary"]["changed_keys"][0]["ref"]
        delivery = revision_delivery(
            db,
            "proj_kb",
            ev_id,
            g.committed_sha,
            b_version=None,
            affected=[concept_ref],
            settings=settings,
        )
        assert delivery.effective is True
        assert delivery.eligibility == "not_applicable"


def test_post_git_indirect_signal_revocation_blocks_publish_and_delivery(
    manual_revision, monkeypatch
):
    from semantica_agent.modules.builds.delivery import revision_delivery
    from semantica_agent.modules.distillation.evolution_models import (
        CliEvolutionClue,
        EvolutionRevisionSource,
        EvolutionSignal,
    )
    from semantica_agent.modules.distillation.models import DistillationProposal

    # R3-B1 + delivery: CLI clue linked ONLY via signal_id (not source_type=cli)
    # must still be detected during post-Git reconcile, block publish, and never
    # project publish_required/start_full_build in revision_delivery.
    client, settings, first = manual_revision
    engine = client.app.state.engine
    first_detail = detail(client, first)
    now = zone._utc_now()
    with Session(engine) as db, db.begin():
        p1 = db.get(DistillationProposal, first["proposal_id"])
        rev_id = first_detail["revisions"][-1]["revision_id"]
        db.add(
            CliEvolutionClue(
                clue_id="clue_r3_b1",
                project_id="proj_air",
                user_id=p1.created_by_user_id,
                release_id="rel_0",
                question_redacted="间接关联线索",
                selected_option_key="1",
                context_json="{}",
                state="ACTIVE",
                consent_version=1,
                created_at=now,
            )
        )
        db.add(
            EvolutionSignal(
                signal_id="sig_r3_b1",
                project_id="proj_air",
                source_key="cli:clue_r3_b1",
                channel="cli_clue",
                source_ref="clue_r3_b1",
                actor_user_id=p1.created_by_user_id,
                evidence_role="USAGE_HINT",
                payload_json="{}",
                created_at=now,
            )
        )
        db.flush()
        db.add(
            EvolutionRevisionSource(
                id="src_r3_b1",
                project_id="proj_air",
                proposal_id=p1.proposal_id,
                revision_id=rev_id,
                signal_id="sig_r3_b1",
                source_type="evolution_signal",
                source_id="sig_r3_b1",
                source_version="1",
                consent_version=1,
                required=True,
                evidence_role="USAGE_HINT",
                frozen_at=now,
            )
        )
    res = batch(client, "proj_air", [decision(detail(client, first))])
    with monkeypatch.context() as patch:
        patch.setattr(
            zone, "_apply_files", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db fail"))
        )
        assert run_claimed_job(engine, res["commit_job_id"], settings=settings) == "needs_reconcile"
    with Session(engine) as db, db.begin():
        clue = db.get(CliEvolutionClue, "clue_r3_b1")
        clue.state = "REVOKED"
        clue.consent_version = 2
        db.get(EvolutionSignal, "sig_r3_b1").payload_json = '{"revoked": true}'
        db.get(DistillationProposal, first["proposal_id"]).commit_error_code = "SOURCE_REVOKED"
    rec = client.post(ROOT + "/commit-groups/" + res["group_id"] + "/reconcile")
    assert rec.status_code == 200, rec.text
    body = response_data(rec)
    assert body["source_revoked"] is True and body["commit_sha"]
    with Session(engine) as db:
        assert db.get(Group, res["group_id"]).state == "COMMITTED"
        assert (
            db.get(DistillationProposal, first["proposal_id"]).commit_error_code == "SOURCE_REVOKED"
        )
        ev = db.get(BackgroundJob, body["build_job_id"])
        assert ev.state == "failed" and ev.error_code == "SOURCE_REVOKED"
        delivery = revision_delivery(
            db,
            "proj_air",
            body["build_job_id"],
            body["commit_sha"],
            b_version=None,
            affected=[],
            settings=settings,
        )
        assert delivery.effective is False
        assert delivery.waiting_reason == "source_revoked"
        assert delivery.failure == "SOURCE_REVOKED"
        assert "start_full_build" not in delivery.available_actions


def test_initial_commit_head_read_failure_enters_needs_reconcile(kb, monkeypatch):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.semantics import commit_groups

    # R3-B2: On initial commit (project.git_head is None), if HEAD read returns None
    # without verified_empty_repository, _verify failure must enter NEEDS_RECONCILE
    # rather than falsely ABORTING and releasing approvals.
    client, settings = kb
    item = draft(client, "proj_kb", 1)
    res = batch(client, "proj_kb", [decision(item)])
    engine = client.app.state.engine

    class _BadRepo:
        def __init__(self, real):
            self._real = real
            self.repo_dir = real.repo_dir

        def project_lock(self):
            return self._real.project_lock()

        def get_head_sha(self):
            return None

    real_resolver = zone._resolve_git_adapter
    with monkeypatch.context() as patch:
        patch.setattr(
            zone, "_resolve_git_adapter", lambda *a, **kw: _BadRepo(real_resolver(*a, **kw))
        )
        patch.setattr(zone, "verified_empty_repository", lambda repo: False)
        patch.setattr(
            commit_groups,
            "_verify",
            lambda *a, **kw: (_ for _ in ()).throw(AppError.conflict("SOURCE_STALE", "retry fail")),
        )
        assert run_claimed_job(engine, res["commit_job_id"], settings=settings) == "needs_reconcile"
    with Session(engine) as db:
        assert db.get(Group, res["group_id"]).state == "NEEDS_RECONCILE"
        assert db.get(DistillationProposal, item["proposal_id"]).status == "approved"


def test_dual_linked_cli_source_detects_revoked_signal_clue(manual_revision):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.evolution_models import (
        CliEvolutionClue,
        EvolutionRevisionSource,
        EvolutionSignal,
    )
    from semantica_agent.modules.distillation.models import (
        DistillationProposal,
        DistillationRevision,
    )
    from semantica_agent.modules.semantics.commit_groups import check_sources

    # R4-B1: source_type="cli_clue" with ACTIVE direct clue A AND signal_id -> REVOKED clue B
    # must NOT short-circuit after clue A; check_sources must reject with SOURCE_REVOKED.
    client, _, first = manual_revision
    engine = client.app.state.engine
    rev_id = detail(client, first)["revisions"][-1]["revision_id"]
    now = zone._utc_now()
    with Session(engine) as db, db.begin():
        p1 = db.get(DistillationProposal, first["proposal_id"])
        db.add(
            CliEvolutionClue(
                clue_id="clue_r4_active",
                project_id="proj_air",
                user_id=p1.created_by_user_id,
                release_id="rel_0",
                question_redacted="活跃线索A",
                selected_option_key="1",
                context_json="{}",
                state="ACTIVE",
                consent_version=1,
                created_at=now,
            )
        )
        db.add(
            CliEvolutionClue(
                clue_id="clue_r4_revoked",
                project_id="proj_air",
                user_id=p1.created_by_user_id,
                release_id="rel_0",
                question_redacted="已撤回线索B",
                selected_option_key="2",
                context_json="{}",
                state="REVOKED",
                consent_version=2,
                created_at=now,
            )
        )
        db.add(
            EvolutionSignal(
                signal_id="sig_r4_revoked",
                project_id="proj_air",
                source_key="cli:clue_r4_revoked",
                channel="cli_clue",
                source_ref="clue_r4_revoked",
                actor_user_id=p1.created_by_user_id,
                evidence_role="USAGE_HINT",
                payload_json="{}",
                created_at=now,
            )
        )
        db.flush()
        db.add(
            EvolutionRevisionSource(
                id="src_r4_dual",
                project_id="proj_air",
                proposal_id=p1.proposal_id,
                revision_id=rev_id,
                signal_id="sig_r4_revoked",
                source_type="cli_clue",
                source_id="clue_r4_active",
                source_version="1",
                consent_version=1,
                required=True,
                evidence_role="USAGE_HINT",
                frozen_at=now,
            )
        )
    with Session(engine) as db:
        rev = db.get(DistillationRevision, rev_id)
        with pytest.raises(AppError) as err:
            check_sources(db, rev)
        assert err.value.code == "SOURCE_REVOKED"
