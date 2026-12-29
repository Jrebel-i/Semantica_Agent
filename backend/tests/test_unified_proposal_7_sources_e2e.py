"""ADR 0006 delivery through real review, Git, build, catalog and retrieval boundaries."""

import json
import os
from uuid import uuid4

import pytest
from identity_helpers import seed_user_headers
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_build_incremental import execute, submit
from test_build_rollback import _rollback_url
from test_commit_group_s07_v2 import draft
from test_distillation_scans import window
from test_interaction_traces_pg import _insert_trace
from test_mcp_knowledge_contributions import CORR, STATUS, SUPP, SUPPLEMENT, denied, policy
from test_mcp_knowledge_contributions import ok as tool
from test_migration_delivery import (
    API,
    BODY,
    COMMIT,
    DIGEST_PI_V1,
    KB,
    ORDER_CLAIM,
    PLAT_LITELLM_SECRET,
    ROOT,
    RUNNERS,
    SYNC,
    TICKET_CLAIM,
    Answer,
    FakeModelProber,
    FakeRunnerVerifier,
    PersonalGateway,
    Pi,
    baseline,
    bind,
    decision,
    events,
    ok,
    runner_catalog,
    scanned,
    synthesize,
)
from test_native_adp import member
from test_pg_store import sandbox_pg as sandbox_pg
from test_pg_store import stores as stores
from test_project_mcp import account, initialize
from test_project_pg import BASE, PAYLOAD
from test_retrieval import search
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _git_count
from warehouse_build_helpers import _next

from semantica_agent.core.envelope import utc_now
from semantica_agent.modules.builds import dispatch, worker
from semantica_agent.modules.builds.events import drain
from semantica_agent.modules.distillation import feedback_receipts
from semantica_agent.modules.distillation import interaction_traces as traces
from semantica_agent.modules.distillation.evolution import clustering
from semantica_agent.modules.distillation.evolution_models import EvolutionRevisionSource
from semantica_agent.modules.distillation.feedback import Feedback, Mention
from semantica_agent.modules.distillation.feedback_receipts import compute_personal_receipt
from semantica_agent.modules.distillation.investigation import HttpInvestigator
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import resolve_authenticated_session
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter, resolve_project_git_repo
from semantica_agent.modules.semantics.usecases import (
    CommitApprovedRevisionInput,
    commit_approved_revision,
)

PID = "proj_dw"
JOBS = "/api/v1/builds/proj_dw/jobs"
CATALOG = "/api/v1/knowledge/proj_dw/zone-c/published"


def repo(client):
    settings = client.app.state.settings
    return ZoneCGitAdapter(
        resolve_project_git_repo(
            PID,
            zone_c_git_root=settings.resolved_zone_c_git_root,
            database_url=settings.database_url,
        )
    )


def current(client):
    return ok(client.get(JOBS))["current"]


def inbox(client, item):
    rows = ok(client.get(ROOT + "/inbox"))["items"]
    return next(r for r in rows if r["proposal_id"] == item["proposal_id"])


def approve(client, item):
    assert item["status"] == "pending_review"
    url = ROOT + "/items/" + item["proposal_id"] + "/decide"
    body = decision(item)
    for field in ("expected_revision", "expected_manifest_sha256", "expected_evidence_sha256"):
        wrong = body[field] + 1 if field == "expected_revision" else "0" * 64
        rejected = client.post(url, json={**body, field: wrong})
        assert rejected.status_code == 409, rejected.text
    approved = ok(client.post(url, json=body))
    assert approved["commit_status"] == "queued"
    return approved


def commit(client, item):
    before = _git_count(repo(client).repo_dir)
    approve(client, item)
    assert _git_count(repo(client).repo_dir) == before
    result = ok(
        client.post(
            COMMIT,
            json=dict(
                proposal_id=item["proposal_id"],
                revision=item["current_revision"],
                expected_manifest_sha256=item["manifest_sha256"],
            ),
        )
    )
    assert _git_count(repo(client).repo_dir) == before + 1
    assert result["commit_sha"] == repo(client).get_head_sha()
    return result["build_job_id"]


def build(client, job):
    state = client.app.state
    drain(state.engine, state.settings)
    execute(client, job)
    assert current(client)["job_id"] == job


def verify(client, item, old, marker, query, ref=None):
    git = repo(client)
    head = git.inspect_head_commit()
    assert set(head.changed_files) == set(item["file_paths"])
    assert head.trailers["Semantica-Manifest-SHA256"] == item["manifest_sha256"]
    tree = git.read_tree(head.commit_sha)
    for file in item["files"]:
        assert tree[file["file_path"]] == file["yaml_content"]
    assert any(marker in tree[path] for path in item["file_paths"])
    active = current(client)
    release = active["release_id"]
    assert release != old and active["c_commit"] == head.commit_sha
    catalog = ok(client.get(CATALOG))
    assert (catalog["release_id"], catalog["commit_sha"]) == (release, head.commit_sha)
    refs = {
        e["entity_ref"]
        for e in catalog["evidence_manifest"]
        if e["proposal_id"] == item["proposal_id"]
        and e["revision"] == item["current_revision"]
        and e["evidence_sha256"] == item["evidence_sha256"]
    }
    changed = {
        a["entity_ref"]
        for a in catalog["items"]
        if a["file_path"] in item["file_paths"] and marker in str(a) and a["entity_ref"] in refs
    }
    if ref and ref.startswith("field:"):
        # Physical fields are exposed via the catalog evidence manifest only.
        assert ref in refs
        changed = {ref}
    assert changed and (not ref or ref in changed), (refs, changed)
    found = search(
        client,
        "/api/v1/retrieval/proj_dw/debug-search",
        query=query,
        channels=["c_graph", "lexical"],
        zones=["C"],
    )
    assert found["release_id"] == release
    assert changed.intersection(h["ref"] for h in found["hits"]), found["hits"][:2]
    assert inbox(client, item)["stage"] == "published"
    return release


def test_manual_without_model_and_internal_only_alignment(warehouse, monkeypatch):
    client = warehouse[0]
    old = baseline(warehouse, "manual")
    monkeypatch.setattr(
        HttpInvestigator, "complete", lambda *a, **kw: pytest.fail("manual investigation")
    )
    item = draft(client, PID, 9)
    assert item["source"] == "manual"
    file = item["files"][0]
    denied = client.post(
        ROOT + "/proposals",
        json=dict(
            title="非法外部对齐",
            source="b_zone_alignment",
            files=[{k: file[k] for k in ("file_path", "operation", "yaml_content")}],
        ),
    )
    assert denied.status_code == 422 and denied.json()["code"] == "INVALID_PROPOSAL_SOURCE", (
        denied.text
    )
    build(client, commit(client, item))
    verify(client, item, old, "门店区域9", "门店区域9", "concept:shop9__region")


def test_migration(warehouse):
    client = warehouse[0]
    old = baseline(warehouse, "migration")
    item = synthesize(warehouse, None)
    assert item["source"] == "migration"
    build(client, commit(client, item))
    verify(client, item, old, ORDER_CLAIM, "有效订单")


def reviewed(client, item):
    path = ROOT + "/items/" + item["proposal_id"] + "/draft"
    edits = {}
    if item["pending_items"]:
        edits["pending_items"] = [
            dict(p, status="RESOLVED", resolution_note="逐行核对来源及映射")
            for p in item["pending_items"]
        ]
    if item["conflicts"]:
        edits["conflicts"] = [
            dict(c, status="resolved", resolution_rationale="核实两份文件均排除测试单")
            for c in item["conflicts"]
        ]
    claims = [
        s["source_id"] for s in item["revision_sources"] if s["requires_personal_verification"]
    ]
    if edits:
        item = ok(
            client.patch(path, json=dict(expected_revision=item["current_revision"], **edits))
        )
    if claims:
        ops = [dict(op="verify_correction", conclusion="accepted", source_refs=claims)]
        item = ok(
            client.patch(
                path, json=dict(expected_revision=item["current_revision"], resolution_ops=ops)
            )
        )
    return item


def rollback(client, old, release, item):
    ok(client.post(_rollback_url(old, JOBS), json=dict(expected_release_id=release)))
    assert current(client)["release_id"] == old
    assert inbox(client, item)["stage"] != "published"


def receipt(client, channel):
    with Session(client.app.state.engine) as db:
        row = db.scalars(select(Feedback).filter_by(channel=channel)).one()
        mention = db.scalars(select(Mention).filter_by(item_id=row.item_id)).one()
        return compute_personal_receipt(db, mention, row)


@pytest.mark.parametrize("source", ["coldstart", "correction"])
def test_investigated_source(warehouse, monkeypatch, source):
    client = warehouse[0]
    old = baseline(warehouse, source)
    item = reviewed(client, scanned(warehouse, source, monkeypatch, unedited=True))
    assert item["source"] == source
    build(client, commit(client, item))
    claim = TICKET_CLAIM if source == "coldstart" else ORDER_CLAIM
    release = verify(client, item, old, claim, "有效订单")
    if source == "correction":
        proof = receipt(client, source)
        assert proof["status"] == "adopted_effective" and proof["adopted_release_id"] == release
        rollback(client, old, release, item)
        assert receipt(client, source)["status"] == "rolled_back"


def test_alignment_and_live_drift_after_rollback(warehouse):
    client, gateway, _, _ = warehouse
    old = baseline(warehouse, "manual")
    column = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    column["column_name"] = "refunded_ticket_cnt"
    _next(warehouse)

    def scan(side):
        report = ok(client.post(ROOT + "/alignment/scan", json=dict(reconcile_side=side)))
        assert report["coverage_complete"]
        return [i for i in report["items"] if i["target"] == "field:air_order.orders.refunded"]

    (issue,) = scan("c_head")
    (live,) = scan("c_live")
    item = reviewed(client, ok(client.get(ROOT + "/items/" + issue["proposal_id"])))
    assert item["source"] == "b_zone_alignment"

    def field_digest():
        return next(
            e["definition_sha256"]
            for e in ok(client.get(CATALOG))["evidence_manifest"]
            if e["entity_ref"] == issue["target"]
        )

    previous = field_digest()
    build(client, commit(client, item))
    release = verify(client, item, old, "refunded_ticket_cnt", issue["target"], issue["target"])
    assert field_digest() != previous
    for side, entry in [("c_head", issue), ("c_live", live)]:
        assert not scan(side)
        resolved = ok(
            client.get(ROOT + "/alignment", params=dict(reconcile_side=side, state="resolved"))
        )
        assert entry["alignment_id"] in {i["alignment_id"] for i in resolved["items"]}
    rollback(client, old, release, item)
    (reopened,) = scan("c_live")
    assert reopened["state"] != "resolved" and reopened["target_ref"] == live["target_ref"]


MCP = "/mcp/" + PID
PRIVATE = "私有客户青瓷的有效订单如何计算"
TRACE = "submit_completed_interaction"


def upload(client, headers, question):
    return tool(
        client,
        headers,
        TRACE,
        MCP,
        client_turn_id="turn-1",
        version=1,
        question=question,
        answer="按出票状态查证",
        sql_attempts=[],
        complete=True,
        consent=True,
        completed_at=utc_now().isoformat(),
    )["trace_id"]


def investigate(client, monkeypatch, channel):
    prompts = []

    def answer(self, **kwargs):
        assert kwargs["api_key"] == PLAT_LITELLM_SECRET
        prompt = json.loads(json.loads(kwargs["request"])["messages"][1]["content"])
        prompts.append(prompt)
        citations = [
            n
            for n, s in enumerate(prompt["sources"], 1)
            if s["zone"] == "A" and ORDER_CLAIM in s["text"].splitlines()
        ]
        if not citations:
            return dict(search=[dict(zone="A", query="有效订单")])
        return Answer(
            dict(definition=ORDER_CLAIM, citations=citations),
            dict(prompt_tokens=500, completion_tokens=70),
        )

    monkeypatch.setattr(HttpInvestigator, "complete", answer)
    with Session(client.app.state.engine) as db:
        job = db.scalars(select(Feedback.job_id).filter_by(channel=channel)).one()
    execute(client, job)
    assert prompts
    if channel == "conversation":
        assert prompts[0]["interaction"]["question"] == PRIVATE
    (entry,) = ok(client.get(ROOT + "/" + channel + "/items"))["items"]
    assert entry["proposal_id"], entry
    item = ok(client.get(ROOT + "/items/" + entry["proposal_id"]))
    assert item["source"] == channel
    return reviewed(client, item)


def test_full_interaction_uses_verified_term(warehouse, monkeypatch):
    client = warehouse[0]
    old = baseline(warehouse, "conversation")
    policy(client, pid=PID, allow_interaction_upload=True)
    headers = initialize(client, account(client, project=PID, upload=True)[0], MCP)
    tool(client, headers, "search_knowledge", MCP, query="有效订单", zones=["C"])
    key = upload(client, headers, PRIVATE)
    report = ok(
        client.post(ROOT + "/conversation/extract", json=dict(**window(), mode="interaction"))
    )
    assert report["queued"] == 1, report
    item = investigate(client, monkeypatch, "conversation")
    with Session(client.app.state.engine) as db:
        assert db.scalar(
            select(AuthAuditLog).filter_by(target_id=key, action="interaction_trace_read")
        )
    assert "有效订单" in item["title"] and "青瓷" not in item["title"]
    build(client, commit(client, item))
    verify(client, item, old, ORDER_CLAIM, "有效订单")
    assert "青瓷" not in str(repo(client).read_tree(repo(client).get_head_sha()))
    catalog = ok(client.get(CATALOG))
    assert "青瓷" not in str(catalog)
    assert any(a["display_name"] == "有效订单" and ORDER_CLAIM in str(a) for a in catalog["items"])


def web_gap(client, monkeypatch):
    state = client.app.state
    state.settings = state.settings.model_copy(update={"chat_sandbox": runner_catalog()})
    state.agent_runner_verifier = FakeRunnerVerifier()
    state.model_capability_prober = FakeModelProber()
    state.personal_model_gateway = PersonalGateway()
    state.chat_sandbox = Pi()
    ok(client.get(RUNNERS))
    ok(client.post(RUNNERS + "/pi/verify", json={"candidate_image_digest": DIGEST_PI_V1}))
    bind(client)
    ok(client.post(SYNC))
    from test_chat_sessions import data

    sid = data(client.post(API, json=dict(KB, project_id=PID, dialect="Doris")))["session_id"]
    lookup = evidence.search

    def empty(*args, **kw):
        result, notice = lookup(*args, **kw)
        result.update(a_zone_chunks=[], b_zone_tables=[], c_zone_hits=[], ambiguity_candidates=[])
        return result, notice

    with monkeypatch.context() as patch:
        patch.setattr(evidence, "search", empty)
        frames = events(
            client.post(API + "/" + sid + "/messages", json=dict(BODY, content="有效订单"))
        )
    return frames[-2]["gap_id"]


def test_web_gap_requires_triage(warehouse, monkeypatch):
    client = warehouse[0]
    old = baseline(warehouse, "gaps")
    key = web_gap(client, monkeypatch)
    with Session(client.app.state.engine) as db:
        gap = db.get(Feedback, key)
        assert gap.status == "pending_triage" and gap.job_id is None
        assert gap.details["source_kind"] == "web_gap"
        assert not db.scalar(select(BackgroundJob).filter_by(kind="feedback.intake"))
    retry = ROOT + "/gaps/items/" + key + "/retry"
    assert client.post(retry, json={"expert_hint": ""}).json()["code"] == "GAP_HINT_REQUIRED"
    ok(client.post(retry, json={"expert_hint": ORDER_CLAIM}))
    item = investigate(client, monkeypatch, "gaps")
    build(client, commit(client, item))
    verify(client, item, old, ORDER_CLAIM, "有效订单")
    assert receipt(client, "gaps")["status"] == "topic_updated"


def test_two_mcp_contributors_and_supplement(warehouse, monkeypatch):
    client = warehouse[0]
    old = baseline(warehouse, "gaps")
    policy(client, pid=PID, allow_interaction_upload=True)
    peer = seed_user_headers(
        client.app.state.settings, user_id="peer", username="peer", role_id="user"
    )
    membership = client.put(
        f"/api/v1/projects/{PID}/members",
        json=dict(expected_version=1, members=[dict(user_id="peer", role_id="user")]),
    )
    assert membership.is_success, membership.text

    def session(name, headers):
        auth, _ = account(client, name, PID, headers=headers, contributions=True, upload=True)
        h = initialize(client, auth, MCP)
        hits = tool(client, h, "search_knowledge", MCP, query="metric:air__gmv", zones=["C"])[
            "c_zone_hits"
        ]
        assert "metric:air__gmv" in {i["entity_ref"] for i in hits}
        return h

    alice = session("alice", None)
    bob = session("bob", peer)
    first = tool(
        client,
        alice,
        SUPP,
        MCP,
        **dict(SUPPLEMENT, concept_name="有效订单", expected_definition=ORDER_CLAIM),
    )
    second = tool(
        client,
        bob,
        CORR,
        MCP,
        target_entity_ref="metric:air__gmv",
        reason="范围需明确",
        expected_definition="只含本期已支付订单",
    )
    for h, mine, other in [(alice, first, second), (bob, second, first)]:
        denied(client, h, STATUS, "FEEDBACK_NOT_FOUND", MCP, receipt_id=other["receipt_id"])
        (own,) = tool(client, h, STATUS, MCP)["items"]
        assert own["receipt_id"] == mine["receipt_id"]
    a = upload(client, alice, PRIVATE)
    b = upload(client, bob, "仅乙方的业务问题")
    assert a != b
    assert client.get(ROOT + "/traces/" + a, headers=peer).status_code == 403
    with Session(client.app.state.engine) as db:
        rows = {t.trace_id: t for t in db.scalars(select(traces.InteractionTrace))}
        assert rows[a].user_id != rows[b].user_id == "peer"
        assert rows[a].question == PRIVATE and rows[b].question == "仅乙方的业务问题"
        assert db.get(Feedback, first["item_id"]).details["source_kind"] == "mcp_supplement"
    item = investigate(client, monkeypatch, "gaps")
    assert first["receipt_id"] in {s["source_id"] for s in item["revision_sources"]}
    build(client, commit(client, item))
    release = verify(client, item, old, ORDER_CLAIM, "有效订单")
    (proof,) = tool(client, alice, STATUS, MCP, receipt_id=first["receipt_id"])["items"]
    assert proof["status"] == "adopted_effective" and proof["adopted_release_id"] == release
    assert tool(client, bob, STATUS, MCP)["items"][0]["status"] != "adopted_effective"


@pytest.mark.skipif(
    not os.environ.get("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL 18"
)
def test_pg18_runtime_trace_scopes_and_merged_manual_filter(stores, sandbox_pg):
    pid, uid, runtime, builder = stores
    client, _, _, _, peer = sandbox_pg
    other = "other_" + uuid4().hex[:8]
    assert client.post(BASE, json={**PAYLOAD, "id": other}).is_success
    with runtime.connect() as connection:
        assert connection.dialect.server_version_info[0] == 18
    mine = _insert_trace(runtime, pid, uid, "v1")
    theirs = _insert_trace(runtime, pid, peer, "v1")
    foreign = _insert_trace(runtime, other, uid, "v1")
    _insert_trace(runtime, pid, uid, "v1", expired=True)
    ids = select(traces.InteractionTrace.trace_id)
    for project, user, key in [(pid, uid, mine), (pid, peer, theirs), (other, uid, foreign)]:
        with Session(runtime) as db, db.begin():
            assert not db.scalars(ids).all()
            traces.bind_trace_scope(db, project, user)
            assert db.scalars(ids).all() == [key]
    with Session(runtime) as db, db.begin():
        traces.bind_trace_scope(db, pid, mode="purge")
        assert not db.scalars(select(traces.InteractionTrace.question)).all()
        assert traces.purge_expired_traces(db, pid) == 1
        assert traces.purge_expired_traces(db, pid) == 0
    with Session(builder) as db, pytest.raises(DBAPIError) as error:
        db.execute(ids)
    assert error.value.orig.sqlstate == "42501"
    merged = draft(client, pid, 21)["proposal_id"]
    separate = draft(client, pid, 22)["proposal_id"]
    with Session(runtime) as db, db.begin():
        for key in [merged, separate]:
            db.get(DistillationProposal, key).source = "migration"
        revision = db.scalars(select(DistillationRevision).filter_by(proposal_id=merged)).one()
        clustering.authorize(db, pid, uid, write=True)
        db.add(
            EvolutionRevisionSource(
                id=uuid4().hex,
                project_id=pid,
                proposal_id=merged,
                revision_id=revision.revision_id,
                source_type="manual",
                source_id=uuid4().hex,
                evidence_role="BUSINESS_DEFINITION",
                frozen_at=utc_now(),
            )
        )
        revision.impact_summary_json = json.dumps(
            {
                **json.loads(revision.impact_summary_json),
                "merged_sources": [
                    dict(source=source, title="门店区域21", summary="", user_id=uid, revision=index)
                    for index, source in enumerate(("migration", "manual"), 1)
                ],
            }
        )
    filtered = ok(client.get(f"/api/v1/distillation/{pid}/items?source=manual"))
    assert [r["proposal_id"] for r in filtered["items"]] == [merged]
    page = ok(client.get(f"/api/v1/distillation/{pid}/inbox?source=manual"))
    (row,) = page["items"]
    assert row["proposal_id"] == merged and row["source_channels"] == ["manual", "migration"]


def test_dispatch_after_commit_before_s07(warehouse, monkeypatch):
    client = warehouse[0]
    state = client.app.state
    old = baseline(warehouse, "manual")
    item = draft(client, PID, 9)
    job = commit(client, item)
    # Simulate process exit immediately after the durable commit response.
    with Session(state.engine) as db:
        assert db.get(BackgroundJob, job).state == "pending_dispatch"
    assert current(client)["release_id"] == old
    queued = []
    monkeypatch.setattr(
        dispatch, "dispatch_job_via_celery", lambda settings, key: queued.append(key)
    )
    dispatch.dispatch(state.engine, state.settings)
    assert queued.count(job) == 1
    execute(client, job)
    verify(client, item, old, "门店区域9", "门店区域9", "concept:shop9__region")


def test_reconcile_after_git_before_database_finalize(warehouse):
    client = warehouse[0]
    state = client.app.state
    settings = state.settings
    old = baseline(warehouse, "manual")
    item = draft(client, PID, 9)
    approve(client, item)
    git = repo(client)
    count = _git_count(git.repo_dir)
    target = dict(proposal_id=item["proposal_id"], revision=item["current_revision"])
    actor = resolve_authenticated_session(
        state.engine, settings, client.headers["Authorization"].split()[1]
    )

    def crash(sha):
        assert sha == git.get_head_sha()
        raise RuntimeError("after Git, before finalize")

    with pytest.raises(RuntimeError, match="before finalize"):
        commit_approved_revision(
            state.engine,
            PID,
            CommitApprovedRevisionInput(**target),
            actor=actor,
            request_id="interrupted",
            zone_c_git_root=settings.resolved_zone_c_git_root,
            after_git_commit_hook=crash,
        )
    assert current(client)["release_id"] == old
    assert ok(client.get(ROOT + "/items/" + item["proposal_id"]))["commit_status"] == "queued"
    sha = git.get_head_sha()
    result = ok(client.post(COMMIT + "/reconcile", json=target))
    assert result["recovered_from_git"] and result["commit_sha"] == sha
    build(client, result["build_job_id"])
    assert _git_count(git.repo_dir) == count + 1
    verify(client, item, old, "门店区域9", "门店区域9", "concept:shop9__region")


def test_recover_missed_adoption_snapshot_twice(warehouse, monkeypatch):
    client = warehouse[0]
    engine = client.app.state.engine
    old = baseline(warehouse, "correction")
    item = reviewed(client, scanned(warehouse, "correction", monkeypatch, unedited=True))
    job = commit(client, item)

    def saved():
        with Session(engine) as db:
            return db.scalars(select(Mention.adopted_release_id)).one()

    # SQLite normally snapshots inside publication. Omit this write to reproduce
    # the PostgreSQL builder/runtime handoff after the pointer has committed.
    with monkeypatch.context() as patch:
        patch.setattr(feedback_receipts, "snapshot_published_adoptions", lambda *a, **kw: None)
        build(client, job)
    release = verify(client, item, old, ORDER_CLAIM, "有效订单")
    assert saved() is None
    for _ in range(2):
        dispatch._recover_adoptions(engine)
        assert saved() == release
        proof = receipt(client, "correction")
        assert proof["status"] == "adopted_effective" and proof["adopted_release_id"] == release


def test_failed_build_recovery_permissions_and_retry(warehouse, monkeypatch):
    client = warehouse[0]
    state = client.app.state
    old = baseline(warehouse, "manual")
    reviewer = member(warehouse, "reviewer", "distill:manage")
    item = draft(client, PID, 9)
    job = commit(client, item)
    drain(state.engine, state.settings)

    def fail(*args, **kwargs):
        raise RuntimeError("injected publication failure")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_publish", fail)
        assert run_claimed_job(state.engine, job, settings=state.settings) == "failed"
    with Session(state.engine) as db:
        assert db.get(BackgroundJob, job).state == "failed"
    assert current(client)["release_id"] == old
    actionable = ROOT + "/inbox?view=actionable&stage=delivery"
    (problem,) = ok(client.get(actionable))["items"]
    assert problem["proposal_id"] == item["proposal_id"]
    assert (
        problem["delivery_problem"] == "build_failed" and problem["next_action"] == "recover_build"
    )
    assert not ok(client.get(actionable, headers=reviewer))["items"]
    reviewer_rows = ok(client.get(ROOT + "/inbox", headers=reviewer))["items"]
    retry = submit(client, url=JOBS)
    assert retry and retry != job
    execute(client, retry)
    verify(client, item, old, "门店区域9", "门店区域9", "concept:shop9__region")
    assert inbox(client, item)["delivery_problem"] is None
    # The default all-items response must also withhold the failure detail.
    assert not any(
        row["proposal_id"] == item["proposal_id"] and row["delivery_problem"] == "build_failed"
        for row in reviewer_rows
    ), [(row["delivery_problem"], row["next_action"]) for row in reviewer_rows]
