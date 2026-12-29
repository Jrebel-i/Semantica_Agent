"""S17.5 approval, outbox, publication fences and pinned reads."""

import json

import pytest
from native_adp_helpers import JOBS, MODEL, REVIEW, ZONE, build_release, data, prepare
from sqlalchemy import select
from test_native_adp import member
from test_native_knowledge_topics import (
    BODY,
    GMV,
    PARA,
    REF,
    bind,
    commit,
    decide,
    files,
    propose,
    topic,
    tree,
)
from test_native_knowledge_topics import sources as sources
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _git_count

from semantica_agent.modules.builds import worker
from semantica_agent.modules.builds.events import complete_covered, drain
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.iam.models import IamRole
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job


def read(client, rid):
    return data(client.get(ZONE + "/published", params={"release_id": rid}))


def active(client):
    state = client.app.state
    drain(state.engine, state.settings)
    return data(client.get(JOBS))["active_job_id"]


def run(client):
    state = client.app.state
    drain(state.engine, state.settings)
    job = data(client.get(JOBS))["active_job_id"]
    assert job and run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    current = data(client.get(JOBS))["current"]
    assert current["chunk_total"] == current["reused_chunks"] > 0
    return current["release_id"]


def approve(client, draft):
    approved = data(decide(client, draft))
    assert approved["commit_status"] == "evidence_only" and not approved["commit_job_id"]
    assert approved["build_job_id"] and not approved["delivery"]["effective"]
    assert (
        client.post(
            ZONE + "/commits", json=dict(proposal_id=draft["proposal_id"], revision=1)
        ).status_code
        == 409
    )
    return approved


def workbench(catalog, span):
    return dict(
        title="更换依据",
        source="manual",
        summary="",
        decision_rationale="",
        evidence_release_id=catalog["release_id"],
        evidence_base_sha256=catalog.get("evidence_base_sha256"),
        topic_bindings=[bind([span])],
    )


def test_workbench_refresh_during_build(warehouse, sources, monkeypatch):
    client = warehouse[0]
    a, b, c = [sources(name) for name in ["初版", "修订", "复审"]]
    commit(client, propose(client, [topic()], bind([a])))
    rid = build_release(client)
    original = read(client, rid)
    url = REVIEW + "/proposals"
    first = approve(client, data(client.post(url, json=workbench(original, b))))
    job = active(client)
    assert job
    state = client.app.state
    publish = worker._publish
    second = {}

    def before_switch(*args):
        stale = client.post(url, json=workbench(original, c))
        assert stale.status_code == 409 and stale.json()["code"] == "EVIDENCE_BASE_CHANGED"
        fresh = read(client, rid)
        assert fresh["evidence_base_sha256"] != original["evidence_base_sha256"]
        assert fresh["evidence_manifest"] == original["evidence_manifest"]
        second.update(data(client.post(url, json=workbench(fresh, c))))
        assert (
            second["impact_summary"]["evidence_changes"][0]["previous_proposal_id"]
            == first["proposal_id"]
        )
        approve(client, second)
        publish(*args)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_publish", before_switch)
        assert run_claimed_job(state.engine, job, settings=state.settings) == "failed"
    assert data(client.get(JOBS))["current"]["release_id"] == rid
    new = run(client)
    assert read(client, new)["evidence_manifest"][0]["proposal_id"] == second["proposal_id"]
    assert read(client, rid)["evidence_base_sha256"] is None
    headers = member(warehouse, "reader", "knowledge:assets")
    assert data(client.get(ZONE + "/published", headers=headers))["evidence_base_sha256"] is None


@pytest.mark.parametrize("structured", [False, True])
def test_text_and_file_approval_preserve_new_evidence(warehouse, sources, structured):
    client = warehouse[0]
    a, b = sources("旧依据"), sources("新依据")
    if structured:
        prepare(warehouse)
        initial = data(
            client.post(
                REVIEW + "/proposals",
                json=dict(
                    title="初始", files=files(tree()), evidence_items=[dict(target_ref=GMV, **a)]
                ),
            )
        )
        changes = files({MODEL: tree()[MODEL]}, "update")
        changes[0]["structured_doc"]["datasets"][0]["metrics"][0]["display_name"] = "新版金额"
    else:
        initial = propose(client, [topic()], bind([a]))
        changes = [topic(BODY + "\n补充说明。\n", "update")]
    commit(client, initial)
    bindings = [] if structured else [bind([a], "补充说明。", "p2")]
    pending = propose(client, changes, *bindings)
    approved = propose(client, changes, *bindings)
    data(decide(client, approved))
    endpoint = REVIEW + "/items/" + pending["proposal_id"]
    pending = data(
        client.patch(endpoint + "/draft", json=dict(expected_revision=1, summary_note="保留输入"))
    )
    replacement = (
        metric(client, b) if structured else propose(client, [topic(operation="update")], bind([b]))
    )
    approve(client, replacement)
    for response in [
        decide(client, pending),
        client.post(ZONE + "/commits", json=dict(proposal_id=approved["proposal_id"], revision=1)),
    ]:
        assert response.status_code == 409 and response.json()["code"] == "EVIDENCE_BASE_CHANGED"
    assert data(client.get(endpoint))["files"] == pending["files"]
    assert _git_count(client.app.state.settings.resolved_zone_c_git_root / "proj_dw") == 1
    catalog = read(client, build_release(client))
    entry = next(
        r for r in catalog["evidence_manifest"] if r["entity_ref"] == (GMV if structured else REF)
    )
    assert entry["proposal_id"] == replacement["proposal_id"]


def test_duplicate_owned_by_target(warehouse, sources):
    client = warehouse[0]
    a, b, c = [sources(name) for name in ["第一段", "第二段", "第二段新版"]]
    body = BODY + "\n补充说明。\n"
    first = propose(client, [topic(body)], bind([a]), bind([b], "补充说明。", "p2"))
    commit(client, first)
    update = [topic(body, "update")]
    last = bind([c], "补充说明。", "p2")
    second = approve(client, propose(client, update, last))
    assert propose(client, update, bind([a]))["proposal_id"] == first["proposal_id"]
    assert propose(client, update, last)["proposal_id"] == second["proposal_id"]
    for bindings in ([bind([a]), last], [last, bind([a])]):
        res = client.post(
            REVIEW + "/proposals",
            json=dict(title="重复", files=update, topic_bindings=bindings),
        )
        assert res.status_code == 409 and res.json()["code"] == "EVIDENCE_MULTIPLE_OWNERS"


def test_repeat_metric_after_another_target_changed(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    a, b = sources("指标口径"), sources("字段口径")
    initial = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="指标", files=files(tree()), evidence_items=[dict(target_ref=GMV, **a)]
            ),
        )
    )
    commit(client, initial)
    catalog = read(client, build_release(client))
    other = next(
        r["entity_ref"]
        for r in catalog["evidence_manifest"]
        if r["entity_ref"].startswith("field:")
    )
    payload = dict(
        title="更新字段",
        evidence_release_id=catalog["release_id"],
        evidence_base_sha256=catalog["evidence_base_sha256"],
        evidence_items=[dict(target_ref=other, **b)],
    )
    replacement = approve(client, data(client.post(REVIEW + "/proposals", json=payload)))
    assert metric(client, a)["proposal_id"] == initial["proposal_id"]
    endpoint = REVIEW + "/proposals"
    update = dict(title="重复", files=files({MODEL: tree()[MODEL]}, "update"))
    amount, field = dict(target_ref=GMV, **a), dict(target_ref=other, **b)
    duplicate = data(client.post(endpoint, json=dict(update, evidence_items=[field])))
    assert duplicate["proposal_id"] == replacement["proposal_id"]
    for items in ([amount, field], [field, amount]):
        response = client.post(endpoint, json=dict(update, evidence_items=items))
        assert response.status_code == 409 and response.json()["code"] == "EVIDENCE_MULTIPLE_OWNERS"


def test_partial_evidence_replacement_removes_publication_from_inbox(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    amount, column, revised = sources("指标口径"), sources("字段口径"), sources("更新指标")
    endpoint = REVIEW + "/proposals"
    initial = data(client.post(endpoint, json=dict(title="GMV", files=files(tree()))))
    commit(client, initial)
    catalog = read(client, build_release(client))
    field = next(
        entry["entity_ref"]
        for entry in catalog["evidence_manifest"]
        if entry["entity_ref"].startswith("field:")
    )
    payload = dict(
        title="指标与字段依据",
        evidence_release_id=catalog["release_id"],
        evidence_base_sha256=catalog["evidence_base_sha256"],
        evidence_items=[
            dict(target_ref=GMV, **amount),
            dict(target_ref=field, **column),
        ],
    )
    pair = approve(client, data(client.post(endpoint, json=payload)))["proposal_id"]

    def published():
        rows = data(client.get(REVIEW + "/inbox"))["items"]
        return {r["proposal_id"] for r in rows if r["stage"] == "published"}

    run(client)
    assert pair in published()
    replacement = approve(client, metric(client, revised))
    latest = read(client, run(client))
    owners = {e["entity_ref"]: e["proposal_id"] for e in latest["evidence_manifest"]}
    assert owners[field] == pair and owners[GMV] == replacement["proposal_id"]
    assert pair not in published()


def test_pending_reviews_follow_release(warehouse, sources):
    from test_zone_a_policy import change

    client, _, factory, _ = warehouse
    a, b = sources("原依据"), sources("新依据")
    commit(client, propose(client, [topic()], bind([a])))
    build_release(client)
    review = approve(client, propose(client, [topic(operation="update")], bind([b])))
    url = "/api/v1/builds/proj_dw/zone-a-policy"
    for released in (False, False, True):
        if released:
            _check_uncovered_reviews(client, factory, url, run(client), review["proposal_id"])
        snapshot = data(client.get(url))
        assert snapshot["pending_reviews"] == int(not released)
        response = client.post(url, json=change(snapshot))
        if released:
            assert not snapshot["blockers"] and response.is_success
        else:
            assert response.status_code == 409


def _check_uncovered_reviews(client, factory, url, rid, proposal):
    from test_zone_a_policy import change

    from semantica_agent.modules.builds.policy import digest

    with factory() as db:
        manifest = db.scalar(select(Build.manifest).where(Build.release_id == rid))
    record = json.loads(manifest)["evidence_coverage"][proposal]
    assert type(record["revision"]) is int and record["revision"] == 1

    def replace_manifest(text):
        with factory.begin() as db:
            build = db.scalar(select(Build).where(Build.release_id == rid))
            build.manifest, build.published_digest = text, digest(text)

    for coverage in (
        *({proposal: dict(record, revision=value)} for value in (True, 1.0, "1", 2)),
        {"other": record},
        {proposal: None},
        None,
    ):
        replace_manifest(json.dumps(dict(json.loads(manifest), evidence_coverage=coverage)))
        snapshot = data(client.get(url))
        response = client.post(url, json=change(snapshot))
        assert (snapshot["pending_reviews"], response.status_code) == (1, 409), coverage
        rows = data(client.get(REVIEW + "/inbox"))["items"]
        assert next(r for r in rows if r["proposal_id"] == proposal)["stage"] != "published"
    replace_manifest(manifest)


def test_revoke_after_validation(warehouse, sources, monkeypatch):
    from semantica_agent.modules.distillation import usecases

    client, _, factory, _ = warehouse
    prepare(warehouse)
    a, b = sources("旧文档"), sources("新文档")
    commit(client, propose(client, [*files(tree()), topic()], bind([a])))
    catalog = read(client, build_release(client))
    draft = metric(client, b)
    topic_draft = propose(client, [topic(operation="update")], bind([b]))
    headers = member(warehouse, "editor", "distill:manage")

    def revisions():
        from semantica_agent.modules.distillation.models import DistillationProposal as Proposal
        from semantica_agent.modules.distillation.models import DistillationRevision as Revision

        with factory() as db:
            return (
                set(db.execute(select(Proposal.proposal_id, Proposal.current_revision))),
                set(db.scalars(select(Revision.revision_id))),
            )

    before = revisions()

    def grant(perms):
        with factory.begin() as db:
            db.get(IamRole, "editor").permissions_json = json.dumps(perms)

    # Revoke after request authorization, just before the locked permission recheck.
    # By check_parents SQLite already holds the database-wide writer lock.
    original = usecases.lock_revision_actor

    def revoke(*args):
        grant(["distill:manage"])
        return original(*args)

    monkeypatch.setattr(usecases, "lock_revision_actor", revoke)
    for method, path, body in [
        ("POST", "/proposals", workbench(catalog, b)),
        (
            "POST",
            "/proposals",
            dict(
                title="换证",
                files=files({MODEL: tree()[MODEL]}, "update"),
                evidence_items=[dict(target_ref=GMV, **b)],
            ),
        ),
        (
            "PATCH",
            "/items/" + draft["proposal_id"] + "/draft",
            dict(expected_revision=1, evidence_items=[dict(target_ref=GMV, **a)]),
        ),
        (
            "PATCH",
            "/items/" + topic_draft["proposal_id"] + "/draft",
            dict(expected_revision=1, topic_bindings=[bind([a, b])]),
        ),
    ]:
        grant(["distill:manage", "knowledge:assets"])
        response = client.request(method, REVIEW + path, json=body, headers=headers)
        assert response.status_code == 403, response.text
        assert response.json()["code"] == "IAM_PERMISSION_DENIED"
        with factory() as db:
            assert json.loads(db.get(IamRole, "editor").permissions_json) == ["distill:manage"]
        assert revisions() == before


@pytest.mark.parametrize("patch", [False, True])
def test_parent_changes_between_validation_and_recheck(warehouse, sources, monkeypatch, patch):
    from semantica_agent.modules.distillation import usecases

    client = warehouse[0]
    a, b, c = [sources(name) for name in ["初版", "新审批", "输入"]]
    commit(client, propose(client, [topic()], bind([a])))
    catalog = read(client, build_release(client))
    changes = [topic(operation="update")]
    other = propose(client, changes, bind([b]))
    pending = propose(client, changes, bind([c]))
    original = usecases.lock_revision_actor

    def concurrent(*args):
        monkeypatch.setattr(usecases, "lock_revision_actor", original)
        data(decide(client, other))
        return original(*args)

    monkeypatch.setattr(usecases, "lock_revision_actor", concurrent)
    endpoint = REVIEW + "/items/" + pending["proposal_id"]
    if patch:
        response = client.patch(
            endpoint + "/draft", json=dict(
                expected_revision=1, topic_bindings=[bind([a, c])], evidence_items=[]
            )
        )
    else:
        response = client.post(
            REVIEW + "/proposals",
            json=workbench(catalog, c),
        )
    assert response.status_code == 409 and response.json()["code"] == "EVIDENCE_BASE_CHANGED"
    assert data(client.get(endpoint))["current_revision"] == 1


@pytest.mark.parametrize(
    ("code", "attempts"),
    [
        ("BUILD_VERIFICATION_FAILED", 1),
        ("BUILD_INPUT_INVALID", 1),
        ("BUILD_LEASE_LOST", 3),
        (None, 3),
    ],
)
def test_failed_evidence_attempts_stop_dispatch(warehouse, sources, code, attempts):
    from semantica_agent.modules.builds.events import actionable

    client, _, factory, _ = warehouse
    a, b = sources("原依据"), sources("新依据")
    commit(client, propose(client, [topic()], bind([a])))
    build_release(client)
    draft = propose(client, [topic(operation="update")], bind([b]))
    event_id = approve(client, draft)["build_job_id"]
    jobs = set()
    for _ in range(attempts):
        job_id = active(client)
        assert job_id and job_id not in jobs
        jobs.add(job_id)
        with factory.begin() as db:
            job = db.get(BackgroundJob, job_id)
            job.state, job.error_code = "failed", code
    with factory() as db:
        assert not actionable(db, "proj_dw")
    for _ in range(3):
        assert active(client) is None
    with factory() as db:
        event = db.get(BackgroundJob, event_id)
        assert event.state == "needs_reconcile"
        assert event.error_code == (code or "MAX_ATTEMPTS_EXCEEDED")
        assert json.loads(event.result_json) == {"attempt_job_id": job_id}
        assert set(db.scalars(select(Build.job_id).where(Build.stage != "published"))) == jobs


@pytest.mark.parametrize("crash", [True, False])
def test_race_crash_and_replay(warehouse, sources, monkeypatch, crash):
    client, _, factory, _ = warehouse
    state = client.app.state
    a, b, c = [sources(s) for s in ["原依据", "第二版", "第三版"]]
    commit(client, propose(client, [topic()], bind([a])))
    old = build_release(client)

    def replace(span):
        return propose(client, [topic(operation="update")], bind([span]))

    stale = replace(c)
    first = approve(client, replace(b))
    assert decide(client, stale).status_code == 409
    next_draft = replace(c)
    job = active(client)
    publish = worker._publish

    def race(*args):
        second = approve(client, next_draft)
        assert active(client) == job
        with factory.begin() as db:
            event = db.get(BackgroundJob, second["build_job_id"])
            build = db.get(Build, job)
            event.created_at = db.get(BackgroundJob, job).created_at
            db.flush()
            complete_covered(db, build)
            assert event.state == "pending_dispatch"
            db.rollback()
        publish(*args)

    def execute(job):
        return run_claimed_job(state.engine, job, settings=state.settings)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_publish", race)
        assert execute(job) == "failed"
    assert data(client.get(JOBS))["current"]["release_id"] == old
    second = data(client.get(REVIEW + "/items/" + next_draft["proposal_id"]))
    assert second["delivery"]["waiting_reason"] == "dispatch_pending"
    failed = data(client.get(REVIEW + "/items/" + first["proposal_id"]))["delivery"]
    assert failed["waiting_reason"] == "build_failed"
    rows = data(client.get(REVIEW + "/inbox"))["items"]
    problems = {r["proposal_id"]: r["delivery_problem"] for r in rows}
    assert problems[first["proposal_id"]] == "build_failed"
    assert problems[second["proposal_id"]] is None
    with factory() as db:
        for p in [first, second]:
            assert db.get(BackgroundJob, p["build_job_id"]).state == "pending_dispatch"

    def interrupt(*args):
        if crash:
            raise SystemExit("before commit")
        # The worker classifies a bare RuntimeError as a permanent verification failure.
        raise RuntimeError("before commit")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "complete_covered", interrupt)
        interrupted = active(client)
        if crash:
            with pytest.raises(SystemExit, match="before commit"):
                execute(interrupted)
            # Simulate recovery recording a failed attempt with no worker error code.
            with factory.begin() as db:
                attempt = db.get(BackgroundJob, interrupted)
                assert attempt.state == "running" and attempt.error_code is None
                attempt.state = "failed"
        else:
            assert execute(interrupted) == "failed"
    assert data(client.get(JOBS))["current"]["release_id"] == old
    if not crash:
        assert active(client) is None
        with factory() as db:
            event = db.get(BackgroundJob, second["build_job_id"])
            assert event.state == "needs_reconcile"
            assert event.error_code == "BUILD_VERIFICATION_FAILED"
            assert json.loads(event.result_json) == {"attempt_job_id": interrupted}
        return

    def after(*args):
        publish(*args)
        raise RuntimeError("after commit")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_publish", after)
        job = active(client)
        execute(job)
    current = data(client.get(JOBS))["current"]["release_id"]
    assert (
        current != old
        and read(client, current)["evidence_manifest"][0]["proposal_id"] == second["proposal_id"]
    )
    execute(job)
    with factory.begin() as db:
        event = db.get(BackgroundJob, second["build_job_id"])
        assert event.state == "succeeded"
        event.state = "pending_dispatch"
    assert active(client) is None
    with factory() as db:
        assert db.get(BackgroundJob, second["build_job_id"]).state == "succeeded"
        assert db.get(BackgroundJob, first["build_job_id"]).state == "pending_dispatch"
        assert len(list(db.scalars(select(Build).where(Build.stage == "published")))) == 2


@pytest.mark.parametrize("revoked", ["knowledge:assets", "distill:manage", "builds:manage"])
def test_revoke_at_switch(warehouse, sources, monkeypatch, revoked):
    client, _, factory, _ = warehouse
    state = client.app.state
    a, b = sources("规范"), sources("结算")
    commit(client, propose(client, [topic()], bind([a])))
    old = build_release(client)
    draft = data(
        client.post(
            REVIEW + "/proposals",
            json=workbench(read(client, old), b),
        )
    )
    permissions = {"distill:manage", "knowledge:assets", "builds:manage"}
    headers = member(warehouse, "reviewer", "distill:manage")

    def allow(perms):
        with factory.begin() as db:
            db.get(IamRole, "reviewer").permissions_json = json.dumps(sorted(perms))

    allow(permissions)
    approved = data(
        client.post(
            REVIEW + "/items/" + draft["proposal_id"] + "/decide",
            headers=headers,
            json=dict(
                action="approve",
                expected_revision=1,
                expected_manifest_sha256=draft["manifest_sha256"],
                expected_evidence_sha256=draft["evidence_sha256"],
                disclosure="confirmed",
            ),
        )
    )
    allow(permissions - {revoked})
    detail = data(client.get(REVIEW + "/items/" + draft["proposal_id"]))
    assert detail["delivery"]["waiting_reason"] == "build_permission_missing"
    allow(permissions)
    publish = worker._publish

    def revoke(*args):
        allow(permissions - {revoked})
        publish(*args)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_publish", revoke)
        assert run_claimed_job(state.engine, active(client), settings=state.settings) == "failed"
    assert active(client) is None and data(client.get(JOBS))["current"]["release_id"] == old
    with factory() as db:
        assert db.get(BackgroundJob, approved["build_job_id"]).state == "pending_dispatch"
    allow(permissions)
    new = run(client)
    allow({"distill:manage"})
    for rid in (old, new):
        assert (
            client.get(
                ZONE + "/published", headers=headers, params=dict(release_id=rid)
            ).status_code
            == 403
        )
    for span, rid in [(a, old), (b, new)]:
        assert read(client, rid)["items"]
        data(
            client.patch(
                f"/api/v1/knowledge/proj_dw/zone-a/documents/{span['doc_id']}/flags",
                json={"is_deprecated": True},
            )
        )
        assert not read(client, rid)["items"]


def test_atomic_approval_and_owned_event(warehouse, sources, monkeypatch):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation import usecases

    client, _, factory, _ = warehouse
    a, b = sources("初版"), sources("修订")
    first = propose(client, [topic()], bind([a]))
    approved = data(decide(client, first))
    assert approved["commit_job_id"] and not approved["build_job_id"]
    data(client.post(ZONE + "/commits", json=dict(proposal_id=first["proposal_id"], revision=1)))
    old = build_release(client)
    draft = propose(client, [topic(operation="update")], bind([b]))

    def fail_after_event(*args, **kwargs):
        raise AppError(status_code=409, code="AUDIT_INTERRUPTED", message="中断")

    with monkeypatch.context() as patch:
        patch.setattr(usecases, "_record_audit", fail_after_event)
        assert decide(client, draft).json()["code"] == "AUDIT_INTERRUPTED"
    assert data(client.get(REVIEW + "/items/" + draft["proposal_id"]))["status"] == "pending_review"
    with factory() as db:
        assert not db.scalar(
            select(BackgroundJob).where(
                BackgroundJob.kind == "s07_build",
                BackgroundJob.payload_json.contains(draft["proposal_id"]),
            )
        )
    event_id = approve(client, draft)["build_job_id"]
    with factory() as db:
        original = db.get(BackgroundJob, event_id).payload_json
    for key in [
        "proposal_id",
        "project_id",
        "revision",
        "base_commit_sha",
        "evidence_sha256",
        "manifest_sha256",
    ]:
        with factory.begin() as db:
            db.get(BackgroundJob, event_id).payload_json = json.dumps(
                {**json.loads(original), key: "wrong"}
            )
        assert active(client) is None
    with factory.begin() as db:
        db.get(BackgroundJob, event_id).payload_json = original
    new = run(client)
    assert old != new
    assert (
        propose(client, [topic(operation="update")], bind([b]))["proposal_id"]
        == draft["proposal_id"]
    )
    intro = "先核对日期。"
    change = propose(
        client, [topic(BODY.replace(PARA, intro + "\n\n" + PARA), "update")], bind([a], intro)
    )
    approved = data(decide(client, change))
    assert approved["commit_job_id"] and not approved["build_job_id"] and not active(client)
    data(client.post(ZONE + "/commits", json=dict(proposal_id=change["proposal_id"], revision=1)))
    final = build_release(client)
    entries = read(client, final)["evidence_manifest"]
    assert [(r["section_anchor"], r["proposal_id"]) for r in entries] == [
        ("p1", change["proposal_id"]),
        ("p2", draft["proposal_id"]),
    ]


def test_evidence_wakeup_dispatches_only_the_bound_build(warehouse, sources):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    client, _, factory, _ = warehouse
    state = client.app.state
    a, b = sources("初版"), sources("修订")
    commit(client, propose(client, [topic()], bind([a])))
    build_release(client)
    draft = propose(client, [topic(operation="update")], bind([b]))
    sent = []

    def inject(db, tx):
        if not tx.parent and db.bind is state.engine:
            db.info.update(outbox_settings=state.settings, outbox_dispatcher=sent.append)

    event.listen(Session, "after_transaction_create", inject)
    try:
        source = approve(client, draft)["build_job_id"]
    finally:
        event.remove(Session, "after_transaction_create", inject)
    assert len(sent) == 1 and sent[0] != source
    with factory() as db:
        assert db.get(BackgroundJob, source).state == "pending_dispatch"
        assert db.get(Build, sent[0]).project_id == "proj_dw"
        assert db.get(BackgroundJob, sent[0]).state == "queued"
    path = REVIEW + "/items/" + draft["proposal_id"]
    delivery = data(client.get(path))["delivery"]
    assert (
        delivery["waiting_reason"] == "build_queued"
        and "view_build" in delivery["available_actions"]
    )
    headers = member(warehouse, "limited_viewer", "distill:manage")
    limited = data(client.get(path, headers=headers))["delivery"]
    assert (
        limited["waiting_reason"] == "build_queued"
        and "view_build" not in limited["available_actions"]
    )


def test_delivery_distinguishes_superseded_release_from_rollback(warehouse, sources):
    client = warehouse[0]
    first = propose(client, [topic()], bind([sources("原规范")]))
    commit(client, first)
    old = build_release(client)
    intro = "先核对日期。"
    second = propose(
        client,
        [topic(BODY.replace(PARA, intro + "\n\n" + PARA), "update")],
        bind([sources("新规范")], intro),
    )
    commit(client, second)
    new = build_release(client)

    def delivery(item):
        return data(client.get(REVIEW + "/items/" + item["proposal_id"]))["delivery"]

    historical = delivery(first)
    assert historical["state"] == "succeeded" and historical["stage"] == "published"
    assert historical["waiting_reason"] == "release_superseded"
    assert "refresh" not in historical["available_actions"] and not historical["effective"]
    assert delivery(second)["effective"]
    path = JOBS.removesuffix("/jobs") + f"/snapshots/{old}/rollback"
    data(client.post(path, json=dict(expected_release_id=new)))
    assert delivery(second)["waiting_reason"] == "release_rolled_back"
    assert delivery(first)["effective"]


def test_paragraph(warehouse, sources):
    client, _, factory, _ = warehouse
    a, b = sources("原规范"), sources("新规范")
    initial = propose(client, [topic()], bind([a]))
    commit(client, initial)
    old = build_release(client)
    draft = propose(client, [topic(operation="update")], bind([b]))
    approved = approve(client, draft)
    with factory() as db:
        job = db.get(BackgroundJob, approved["build_job_id"])
        assert job.kind == "s07_build" and job.state == "pending_dispatch"
        assert json.loads(job.payload_json)["base_commit_sha"] == approved["base_c_commit"]
    new = run(client)
    assert old != new
    for rid, proposal in [(old, initial), (new, approved)]:
        catalog = read(client, rid)
        assert a["doc_id"] not in str(catalog) and b["doc_id"] not in str(catalog)
        (entry,) = catalog["evidence_manifest"]
        assert (entry["entity_ref"], entry["section_anchor"], entry["proposal_id"]) == (
            REF,
            "p1",
            proposal["proposal_id"],
        )
    assert _git_count(client.app.state.settings.resolved_zone_c_git_root / "proj_dw") == 1


def metric(client, span):
    return data(
        client.post(
            REVIEW + "/proposals",
            json=dict(
                title="GMV 依据",
                files=files({MODEL: tree()[MODEL]}, "update"),
                evidence_items=[dict(target_ref=GMV, **span)],
            ),
        )
    )


def test_metric(warehouse, sources):
    client = warehouse[0]
    prepare(warehouse)
    a, b = sources("字典"), sources("对账")
    initial = data(
        client.post(
            REVIEW + "/proposals",
            json=dict(title="GMV", files=files(tree()), evidence_items=[dict(target_ref=GMV, **a)]),
        )
    )
    commit(client, initial)
    old = build_release(client)
    change = metric(client, b)
    approved = approve(client, change)
    new = run(client)
    before, after = read(client, old), read(client, new)
    assert before["items"] == after["items"] and before["commit_sha"] == after["commit_sha"]
    assert before["build_contract_version"] == after["build_contract_version"] == "s18.0"
    assert before["evidence_sha256"] != after["evidence_sha256"]
    from hashlib import sha256

    for release in (before, after):
        canonical = json.dumps(release["evidence_manifest"], sort_keys=True, separators=(",", ":"))
        assert sha256(canonical.encode()).hexdigest() == release["evidence_sha256"]
    assert metric(client, b)["proposal_id"] == change["proposal_id"]
    with warehouse[2]() as db:
        for rid, expected, removed in [(old, a, b), (new, b, a)]:
            view = json.loads(db.scalar(select(Build.manifest).where(Build.release_id == rid)))
            nodes = {n["id"]: n for n in view["graph"]}
            assert (
                expected["doc_id"] in nodes[GMV]["sources"]
                and GMV in nodes[expected["doc_id"]]["reverse_refs"]
            )
            assert (
                removed["doc_id"] not in nodes[GMV]["sources"]
                and GMV not in nodes[removed["doc_id"]]["reverse_refs"]
            )
    for item in after["evidence_manifest"]:
        assert (
            item["proposal_id"]
            == (approved if item["entity_ref"] == GMV else initial)["proposal_id"]
        )
    delivery = data(client.get(REVIEW + "/items/" + approved["proposal_id"]))["delivery"]
    assert delivery["effective"] and delivery["published_release"] == new
    assert delivery["waiting_reason"] is None and not delivery["available_actions"]


def test_stale_evidence_only_patch_rejects_after_new_commit(warehouse, sources):
    client = warehouse[0]
    a, b, c = sources("原规范"), sources("新规范"), sources("补充规范")
    initial = propose(client, [topic()], bind([a]))
    commit(client, initial)
    build_release(client)

    ev_draft = propose(client, [topic(operation="update")], bind([b]))
    # Concurrent body commit moves the same file to a newer Git commit.
    intro = "先核对日期。"
    body_edit = propose(
        client,
        [topic(BODY.replace(PARA, intro + "\n\n" + PARA), "update")],
        bind([c], intro),
    )
    commit(client, body_edit)

    # Patching only summary_note on the stale evidence_only draft must reject with 409,
    # never silently degrading it into a normal file-reverting revision.
    resp = client.patch(
        f"{REVIEW}/items/{ev_draft['proposal_id']}/draft",
        json=dict(expected_revision=1, summary_note="补充备注"),
    )
    assert resp.status_code == 409 and resp.json()["code"] == "EVIDENCE_BASE_CHANGED"
    detail = data(client.get(f"{REVIEW}/items/{ev_draft['proposal_id']}"))
    assert detail["current_revision"] == 1
    assert detail["impact_summary"].get("evidence_only") is True


def test_manual_build_recovers_reconciled_evidence_event_and_caps_pre_bind_failure(
    warehouse, sources, monkeypatch
):
    from semantica_agent.modules.builds import usecases as build_usecases
    from semantica_agent.modules.builds.events import drain

    client, _, factory, _ = warehouse
    state = client.app.state
    a, b, c = sources("基线规范"), sources("新规范"), sources("三号规范")
    commit(client, propose(client, [topic()], bind([a])))
    old = build_release(client)

    # Pre-bind permanent error (BUILD_INPUT_INVALID) transitions evidence event to needs_reconcile.
    ev1 = approve(client, propose(client, [topic(operation="update")], bind([b])))
    with monkeypatch.context() as patch:

        def fail_compile(*args, **kwargs):
            from semantica_agent.core.errors import AppError

            raise AppError.conflict("BUILD_INPUT_INVALID", "bad input")

        patch.setattr(build_usecases, "compile_manifest", fail_compile)
        drain(state.engine, state.settings)
        drain(state.engine, state.settings)
    with factory() as db:
        ev1_job = db.get(BackgroundJob, ev1["build_job_id"])
        assert ev1_job.state == "needs_reconcile"
        assert ev1_job.error_code == "BUILD_INPUT_INVALID"

    # Once the underlying issue is fixed, a manual build covering ev1 must acknowledge
    # the needs_reconcile evidence event and mark the proposal effective=True.
    new_rel = build_release(client)
    assert new_rel != old
    with factory() as db:
        ev1_job = db.get(BackgroundJob, ev1["build_job_id"])
        assert ev1_job.state == "succeeded"
        assert ev1_job.error_code is None
    delivery = data(client.get(REVIEW + "/items/" + ev1["proposal_id"]))["delivery"]
    assert delivery["effective"] and delivery["published_release"] == new_rel

    # Exhausted BUILD_EMBEDDING_UNAVAILABLE on a single build job must NOT respawn another job.
    ev2 = approve(client, propose(client, [topic(operation="update")], bind([c])))
    job_id = active(client)
    assert job_id
    with factory.begin() as db:
        attempt = db.get(BackgroundJob, job_id)
        attempt.state = "failed"
        attempt.error_code = "BUILD_EMBEDDING_UNAVAILABLE"
    assert active(client) is None
    with factory() as db:
        ev2_job = db.get(BackgroundJob, ev2["build_job_id"])
        assert ev2_job.state == "needs_reconcile"
        assert ev2_job.error_code == "BUILD_EMBEDDING_UNAVAILABLE"
