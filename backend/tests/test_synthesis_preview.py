"""Existing S11 review APIs adopt a checked synthesis result as a new revision."""

import pytest
from test_document_snapshots import kb as kb
from test_evidence_ledger import pair
from test_snapshot_approval import QUEUE, approve, proposal
from test_synthesis_candidate import ONT, _air_docs, _merge

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput


def changes(label="候选释义"):
    content = _air_docs()[ONT].replace("订单编号", label)
    return [BatchFileChangeInput(ONT, "create", yaml_content=content)]


def data(response):
    assert response.status_code == 200, response.text[:500]
    return response.json()["data"]


@pytest.fixture
def review(kb):
    client, settings = kb
    engine, initial, _ = pair(kb)
    old = proposal(client)
    path = QUEUE + "/items/" + old["proposal_id"]
    data(
        client.patch(
            path + "/draft",
            json=dict(expected_revision=1, title="人工稿", decision_rationale="保留人工判断"),
        )
    )
    with create_session_factory(engine).begin() as db:
        run = db.get(Run, initial.run_id)
        _merge(db, run, settings)
        run.proposal_id = old["proposal_id"]
        run.revision = 2
    return client, path, run


def prepare(client, run, files=None):
    from semantica_agent.modules.distillation.synthesis_preview import prepare_preview

    state = client.app.state
    with create_session_factory(state.engine).begin() as db:
        return prepare_preview(db, run, settings=state.settings, changes=files or changes())


def test_only_explicit_adoption_adds_one_revision_and_preserves_human_history(review):
    client, path, run = review
    old = data(client.get(path + "/revisions/2"))
    row = prepare(client, run)
    assert prepare(client, run).preview_id == row.preview_id
    assert data(client.get(path))["current_revision"] == 2
    preview = data(client.get(path + "/re-reason"))
    assert preview["preview_id"] == row.preview_id and preview["revision"] == 2
    assert "候选释义" in preview["draft"]["files"][0]["yaml_content"]
    assert preview["draft"]["preview_manifest_sha256"] != old["manifest_sha256"]
    payload = dict(expected_revision=2, preview_id=row.preview_id)
    accepted = data(client.patch(path + "/draft", json=payload))
    assert accepted["current_revision"] == 3 and accepted["status"] == "pending_review"
    assert accepted["title"] == "人工稿" and accepted["decision_rationale"] == "保留人工判断"
    assert accepted["manifest_sha256"] == preview["draft"]["preview_manifest_sha256"]
    assert data(client.get(path + "/revisions/2")) == old
    assert client.patch(path + "/draft", json=payload).status_code == 409
    assert data(client.get(path + "/re-reason")) is None
    assert approve(client, accepted).status_code == 200


def adopt(client, path, row):
    return client.patch(
        path + "/draft", json=dict(expected_revision=row.revision, preview_id=row.preview_id)
    )


def test_linked_preview_cannot_be_skipped_or_change_an_approved_revision_without_reopening(review):
    from semantica_agent.core.errors import AppError

    client, path, run = review
    row = prepare(client, run)
    first = data(client.get(path))
    assert approve(client, first).status_code == 409
    accepted = data(adopt(client, path, row))
    assert approve(client, accepted).status_code == 200
    assert (
        client.patch(path + "/draft", json=dict(expected_revision=3, title="绕过重开")).status_code
        == 409
    )
    with pytest.raises(AppError):
        prepare(client, run)
    reopened = data(
        client.post(path + "/reopen", json=dict(expected_revision=3, comment="调整人工判断"))
    )
    assert reopened["current_revision"] == 4
    edited = data(client.patch(path + "/draft", json=dict(expected_revision=4, title="人工补充")))
    assert approve(client, edited).status_code == 200


def test_older_or_modified_preview_and_changed_run_are_rejected(review):
    from semantica_agent.core.errors import AppError

    client, path, run = review
    row = prepare(client, run)
    with pytest.raises(AppError):
        prepare(client, run, changes("竞争者改写"))
    assert (
        client.patch(
            path + "/draft",
            json=dict(expected_revision=2, preview_id=row.preview_id, title="另附修改"),
        ).status_code
        == 422
    )
    with create_session_factory(client.app.state.engine).begin() as db:
        db.get(Run, run.run_id).version += 1
    assert client.get(path + "/re-reason").status_code == 409
    assert adopt(client, path, row).status_code == 409
    data(client.patch(path + "/draft", json=dict(expected_revision=2, title="以人工稿为准")))
    assert adopt(client, path, row).status_code == 409
    assert data(client.get(path))["title"] == "以人工稿为准"


def test_reanalysis_explicitly_replaces_the_old_binding_and_can_update_stale_anchors(review):
    from test_document_snapshots import publish_version
    from test_evidence_sources import scope

    from semantica_agent.modules.distillation.evidence_ledger import discover

    client, path, run = review
    first = data(adopt(client, path, prepare(client, run)))
    assert len(first["evidence_items"]) == 2
    newer = publish_version(client, client.app.state.settings, "最新定义")
    second = discover(**scope(client), target="有效订单", task_id="rerun")
    with create_session_factory(client.app.state.engine).begin() as db:
        second = db.get(Run, second.run_id)
        _merge(db, second, client.app.state.settings)
        second.proposal_id = run.proposal_id
        second.revision = 3
        second.previous_id = run.run_id
    row = prepare(client, second, changes("再次更新"))
    assert approve(client, first).status_code == 409
    assert data(client.get(path + "/re-reason"))["preview_id"] == row.preview_id
    accepted = data(adopt(client, path, row))
    assert accepted["current_revision"] == 4
    assert newer["version_id"] in {ev["version_id"] for ev in accepted["evidence_items"]}
    assert approve(client, accepted).status_code == 200
    with create_session_factory(client.app.state.engine).begin() as db:
        assert db.get(Run, run.run_id).revision == 3
        assert db.get(Run, second.run_id).revision == 4


def test_refresh_preserves_manual_evidence_and_migrates_only_changed_versions(kb):
    from test_document_snapshots import publish_version
    from test_evidence_sources import scope

    from semantica_agent.modules.distillation.evidence_ledger import discover
    from semantica_agent.modules.distillation.synthesis_preview import refresh_evidence

    client, settings = kb
    doc = publish_version(client, settings, "原文")
    old_ref = doc["doc_id"] + "@" + doc["version_id"] + "#L2-L3"
    old = proposal(
        client,
        evidence_refs=["manual:original", old_ref],
        evidence_items=[
            {"source_type": "manual", "excerpt": "补充人工核对"},
            {"source_type": "zone_a", "doc_id": doc["doc_id"], "version_id": doc["version_id"]},
        ],
    )
    path = QUEUE + "/items/" + old["proposal_id"]
    new = publish_version(client, settings, "修订")
    run = discover(**scope(client), target="有效订单", task_id="new")
    with create_session_factory(client.app.state.engine).begin() as db:
        run = db.get(Run, run.run_id)
        _merge(db, run, settings)
        run.proposal_id = old["proposal_id"]
        run.revision = 1
        row = refresh_evidence(db, run, settings=settings)
    preview = data(client.get(path + "/re-reason"))["draft"]
    assert preview["preview_manifest_sha256"] == old["manifest_sha256"]
    assert preview["evidence_refs"] == ["manual:original"]
    assert preview["evidence_items"][0]["excerpt"] == "补充人工核对"
    accepted = data(adopt(client, path, row))
    assert accepted["evidence_refs"] == ["manual:original"]
    assert [item["version_id"] for item in accepted["evidence_items"]] == [None, new["version_id"]]
    assert approve(client, accepted).status_code == 200


def test_concurrent_reviewers_cannot_adopt_the_same_preview_twice(review):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    client, path, run = review
    row = prepare(client, run)
    gate = Barrier(2, timeout=15)

    def attempt():
        gate.wait()
        return adopt(client, path, row).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(attempt) for _ in range(2)]
        assert sorted(f.result(timeout=30) for f in results) == [200, 409]
    assert data(client.get(path))["current_revision"] == 3


def test_competing_preview_winner_is_visible_and_newest_acceptance_releases_approval(review):
    # #83 d2f78dc. Earlier candidates remain stale regardless of adoption order.
    client, path, run = review
    previews = [prepare(client, run)]
    for label in ("次轮候选", "三轮候选", "最后候选"):
        with create_session_factory(client.app.state.engine).begin() as db:
            run = db.get(Run, run.run_id)
            run.version += 1
        latest = prepare(client, run, changes(label))
        assert data(client.get(path + "/re-reason"))["preview_id"] == latest.preview_id
        for old in reversed(previews):
            assert adopt(client, path, old).status_code == 409
        assert approve(client, data(client.get(path))).status_code == 409
        previews.append(latest)
    accepted = data(adopt(client, path, latest))
    assert "最后候选" in accepted["files"][0]["yaml_content"]
    for previous in previews:
        assert adopt(client, path, previous).status_code == 409
    current = data(client.get(path))
    for key in ("files", "current_revision", "manifest_sha256", "decisions"):
        assert current[key] == accepted[key]
    assert approve(client, accepted).status_code == 200


def test_tampered_draft_is_never_returned_or_applied(review):
    from semantica_agent.modules.distillation.synthesis_preview import SynthesisPreview

    client, path, run = review
    row = prepare(client, run)
    with create_session_factory(client.app.state.engine).begin() as db:
        record = db.get(SynthesisPreview, row.sequence)
        record.draft = dict(record.draft, title="篡改内容")
    denied = client.get(path + "/re-reason")
    assert denied.status_code == 409 and "篡改内容" not in denied.text
    assert adopt(client, path, row).status_code == 409
    assert data(client.get(path))["title"] == "人工稿"


def test_withdrawal_blocks_inspection_and_adoption(review):
    from test_document_snapshots import ZONE

    client, path, run = review
    row = prepare(client, run)
    doc = row.draft["evidence_items"][0]["doc_id"]
    data(client.patch(ZONE + "/documents/" + doc + "/flags", json=dict(is_deprecated=True)))
    assert client.get(path + "/re-reason").status_code == 409
    assert adopt(client, path, row).status_code == 409
    assert data(client.get(path))["current_revision"] == 2


def test_editing_the_manual_revision_fences_queued_reanalysis(review):
    from test_synthesis_control import command, post

    from semantica_agent.modules.jobs.models import BackgroundJob

    client, path, run = review
    queued = data(post(client, run, "reanalyze", command(run.version)))
    draft = data(client.patch(path + "/draft", json=dict(expected_revision=2, title="人工再修改")))
    assert draft["current_revision"] == 3
    with create_session_factory(client.app.state.engine)() as db:
        child = db.get(Run, queued["synthesis_run_id"])
        assert child.phase == "cancelled" and child.version > queued["version"]
        job = db.get(BackgroundJob, queued["job_id"])
        assert job.state == "failed" and job.error_code == "SYNTHESIS_CANCELLED"


def test_cannot_start_a_feedback_job_hidden_by_the_synthesis_preview(review):
    client, path, run = review
    row = prepare(client, run)
    response = client.post(path + "/re-reason", json=dict(expected_revision=2))
    assert response.status_code == 409
    assert response.json()["code"] == "SYNTHESIS_PREVIEW_PENDING"
    assert data(client.get(path + "/re-reason"))["preview_id"] == row.preview_id
