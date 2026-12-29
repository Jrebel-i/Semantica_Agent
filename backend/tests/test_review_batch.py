from sqlalchemy import select
from test_chat_sessions import data
from test_zone_c_git_commit import ITEMS, _independent_draft
from test_zone_c_git_commit import manual_revision as manual_revision

from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job

ROOT = ITEMS.removesuffix("/items")


def detail(client, draft):
    return data(client.get(ITEMS + "/" + draft["proposal_id"]))


def decision(item):
    return dict(
        proposal_id=item["proposal_id"],
        action="approve",
        expected_revision=item["current_revision"],
        expected_manifest_sha256=item["manifest_sha256"],
        expected_evidence_sha256=item["evidence_sha256"],
    )


def test_single_decision_binds_approval_to_evidence_and_requires_rejection_reason(manual_revision):
    client, _, draft = manual_revision
    item = detail(client, draft)
    url = f"{ITEMS}/{item['proposal_id']}/decide"
    payload = decision(item)
    del payload["expected_evidence_sha256"]
    for fields in ({}, {"expected_evidence_sha256": "0" * 64}):
        response = client.post(url, json=payload | fields)
        assert response.status_code == 409
        assert response.json()["code"] == "EVIDENCE_HASH_MISMATCH"
    reject = dict(action="reject", expected_revision=item["current_revision"], comment=" ")
    assert client.post(url, json=reject).status_code == 422
    assert detail(client, draft)["decisions"] == []
    reject["comment"] = "证据不足"
    assert data(client.post(url, json=reject))["status"] == "rejected"


def test_missing_rejection_without_digests_is_blocked_in_preview(manual_revision):
    client, _, _ = manual_revision
    item = dict(proposal_id="missing", action="reject", expected_revision=1, comment="证据不足")
    body = dict(delivery_mode="none", items=[item])
    result = data(client.post(ROOT + "/batch-decision/preview", json=body))
    assert result["reject_items"] == []
    (blocked,) = result["blocked_items"]
    assert blocked["proposal_id"] == "missing"
    assert blocked["code"] == "DISTILL_PROPOSAL_NOT_FOUND"
    assert blocked["manifest_sha256"] is blocked["evidence_sha256"] is None


def test_batch_rechecks_each_saved_revision_and_dispatches_once(manual_revision, monkeypatch):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.builds import dispatch

    client, settings, first = manual_revision
    one = detail(client, first)
    two = detail(client, _independent_draft(client))
    path = ITEMS + "/" + one["proposal_id"]
    data(
        client.patch(
            path + "/draft", json=dict(expected_revision=1, decision_rationale="新证据另核对")
        )
    )
    batch = [decision(one), decision(two)]

    def decide():
        return data(client.post(ROOT + "/batch-decision", json=dict(items=batch)))["items"]

    assert client.post(ROOT + "/batch-decision", json=dict(items=batch * 2)).status_code == 422
    stale, ok = decide()
    assert not stale["ok"] and stale["code"] == "REVISION_CONFLICT"
    assert ok["ok"] and ok["proposal_id"] == two["proposal_id"]
    assert not any(item["ok"] for item in decide())
    assert detail(client, first)["decision_rationale"] == "新证据另核对"
    approved = detail(client, two)
    assert approved["status"] == "approved" and approved["delivery"]
    queue = []
    engine = client.app.state.engine
    with Session(engine) as db:
        before_builds = {
            j.job_id
            for j in db.scalars(select(BackgroundJob).where(BackgroundJob.kind == "s07_build"))
        }
    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", lambda _, jid: queue.append(jid))
    dispatch.dispatch(engine, settings)
    dispatch.dispatch(engine, settings)
    job = approved["commit_job_id"]
    assert queue.count(job) == 1
    assert run_claimed_job(engine, job, settings=settings) == "succeeded"
    assert run_claimed_job(engine, job, settings=settings) == "not_claimed"
    committed = detail(client, two)
    assert committed["committed_sha"] and committed["build_job_id"]
    with Session(engine) as db:
        after_builds = {
            j.job_id
            for j in db.scalars(select(BackgroundJob).where(BackgroundJob.kind == "s07_build"))
        }
        assert after_builds - before_builds == {committed["build_job_id"]}


def test_filters_reset_and_rejection_require_explicit_new_review(manual_revision):
    client, _, first = manual_revision
    second = _independent_draft(client)
    result = data(client.get(ITEMS + "?status=pending_review&layer=ontology&page_size=1&page=2"))
    assert (result["page"], result["page_size"], result["total_pages"]) == (2, 1, 2)
    assert not data(client.get(ITEMS + "?status=pending_review&page=2"))["items"]
    assert result["total"] == 2 and len(result["items"]) == 1
    assert data(client.get(ITEMS + "?keyword=" + second["proposal_id"]))["total"] == 1
    assert not data(client.get(ITEMS + "?status=pending_review&layer=mappings"))["items"]
    original = detail(client, first)
    path = ITEMS + "/" + original["proposal_id"]
    file = original["files"][0]
    edited = dict(
        file_path=file["file_path"],
        operation=file["operation"],
        yaml_content=file["yaml_content"].replace("出票方航司", "测试修改"),
    )
    change = data(
        client.patch(
            path + "/draft",
            json=dict(expected_revision=1, files=[edited], decision_rationale="新的裁决"),
        )
    )
    assert change["manifest_sha256"] != original["manifest_sha256"]
    assert client.post(path + "/reset-draft", json=dict(expected_revision=1)).status_code == 409
    restored = data(client.post(path + "/reset-draft", json=dict(expected_revision=2)))
    assert (
        restored["current_revision"] == 3
        and restored["decision_rationale"] == original["decision_rationale"]
    )
    assert restored["manifest_sha256"] == original["manifest_sha256"]
    row = dict(
        proposal_id=restored["proposal_id"],
        expected_revision=3,
        action="reject",
        comment="证据不足",
    )
    assert data(client.post(ROOT + "/batch-decision", json=dict(items=[row])))["items"][0]["ok"]
    assert client.post(path + "/reset-draft", json=dict(expected_revision=3)).status_code == 409
    reopened = data(
        client.post(path + "/reopen", json=dict(expected_revision=3, comment="申请人工复核"))
    )
    assert reopened["current_revision"] == 4 and reopened["status"] == "pending_review"
    assert [d["action"] for d in reopened["decisions"]] == ["reject", "reopen"]


def test_batch_partial_failure_and_no_deleting_verification(manual_revision):
    client, _, first = manual_revision
    path = ITEMS + "/" + first["proposal_id"]
    pending = [dict(item_id="required", description="核对证据")]
    conflict = [
        dict(
            conflict_id="conflict",
            side_a=dict(source_ref="one", claim="含税"),
            side_b=dict(source_ref="two", claim="不含税"),
        )
    ]
    draft = data(
        client.patch(
            path + "/draft",
            json=dict(expected_revision=1, pending_items=pending, conflicts=conflict),
        )
    )
    for changes in (
        dict(pending_items=[]),
        dict(conflicts=[]),
        dict(pending_items=[dict(pending[0], required=False)]),
    ):
        assert (
            client.patch(path + "/draft", json=dict(expected_revision=2, **changes)).status_code
            == 409
        )
    other = detail(client, _independent_draft(client))
    result = data(
        client.post(ROOT + "/batch-decision", json=dict(items=[decision(draft), decision(other)]))
    )["items"]
    assert result[0]["code"] == "DISTILL_CONFLICT_UNRESOLVED" and result[1]["ok"]
    assert detail(client, draft)["status"] == "pending_review"
    assert detail(client, other)["status"] == "approved"


def test_batch_fences_same_file_and_digest_changes(manual_revision):
    client, _, first = manual_revision
    item = detail(client, first)
    file = item["files"][0]
    second = data(
        client.post(
            ROOT + "/proposals",
            json=dict(
                title="另一个版本",
                source="manual",
                files=[
                    dict(
                        file_path=file["file_path"],
                        operation="update",
                        yaml_content=file["yaml_content"].replace("出票方航司", "航司新称"),
                    )
                ],
            ),
        )
    )
    wrong = dict(decision(second), expected_evidence_sha256="0" * 64)
    assert not data(client.post(ROOT + "/batch-decision", json=dict(items=[wrong])))["items"][0][
        "ok"
    ]
    rows = data(
        client.post(ROOT + "/batch-decision", json=dict(items=[decision(item), decision(second)]))
    )["items"]
    assert rows[0]["ok"] and rows[1]["code"] == "BATCH_FILE_CONFLICT"


def test_edit_after_batch_approval_fences_old_worker(manual_revision):
    from sqlalchemy.orm import Session

    client, settings, first = manual_revision
    engine = client.app.state.engine
    with Session(engine) as db:
        before_builds = {
            j.job_id
            for j in db.scalars(select(BackgroundJob).where(BackgroundJob.kind == "s07_build"))
        }
    item = detail(client, first)
    result = data(client.post(ROOT + "/batch-decision", json=dict(items=[decision(item)])))
    assert result["items"][0]["ok"]
    job_id = detail(client, first)["commit_job_id"]
    revised = data(
        client.patch(
            ITEMS + "/" + item["proposal_id"] + "/draft",
            json=dict(expected_revision=1, decision_rationale="修订依据发生变化"),
        )
    )
    assert revised["current_revision"] == 2 and revised["status"] == "pending_review"
    assert run_claimed_job(engine, job_id, settings=settings) == "not_claimed"
    with Session(engine) as db:
        assert db.get(BackgroundJob, job_id).error_code == "PROPOSAL_REOPENED"
        after_builds = {
            j.job_id
            for j in db.scalars(select(BackgroundJob).where(BackgroundJob.kind == "s07_build"))
        }
        assert after_builds == before_builds
    assert not detail(client, first)["committed_sha"]


def test_edit_cannot_resign_corrupted_evidence(manual_revision):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.distillation.models import DistillationRevision

    client, _, first = manual_revision
    path = ITEMS + "/" + first["proposal_id"]
    data(
        client.patch(
            path + "/draft",
            json=dict(
                expected_revision=1, pending_items=[dict(item_id="one", description="人工确认")]
            ),
        )
    )
    with Session(client.app.state.engine) as db:
        rev = db.scalar(
            select(DistillationRevision).where(
                DistillationRevision.proposal_id == first["proposal_id"],
                DistillationRevision.revision == 2,
            )
        )
        rev.pending_items_json = "[]"
        db.commit()
    for response in (
        client.patch(path + "/draft", json=dict(expected_revision=2, summary_note="仅说明")),
        client.post(path + "/reset-draft", json=dict(expected_revision=2)),
    ):
        assert response.status_code == 409 and response.json()["code"] == "EVIDENCE_HASH_MISMATCH"
