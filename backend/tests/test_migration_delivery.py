"""S16-A3: HTTP migration, whole-revision review, real Git, S07 and S08."""

import json
from datetime import UTC, datetime

from native_adp_helpers import MAPPING, MODEL, ONTOLOGY, commit_adp, native_files
from native_governance_helpers import prepare_warehouse
from sqlalchemy import select
from test_agent_runners_and_probes import (
    DIGEST_PI_V1,
    PLAT_LITELLM_SECRET,
    FakeModelProber,
    FakeRunnerVerifier,
    runner_catalog,
)
from test_build_incremental import execute
from test_chat_runs import BODY, Pi, events
from test_chat_sessions import API, KB, data
from test_distillation_scans import window
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import confirm, put_migration_models, stage
from test_feedback import GAP
from test_frozen_sources import publish
from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind
from test_project_mcp import account, call, initialize
from test_retrieval import search
from test_semantic_pipeline import Local
from test_synthesis_tasks import ok
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _git_count
from warehouse_build_helpers import ISSUES, _next

from semantica_agent.modules.builds.events import drain
from semantica_agent.modules.distillation.feedback import Feedback
from semantica_agent.modules.distillation.investigation import HttpInvestigator
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.distillation.synthesis import Answer
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job
from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter, resolve_project_git_repo

ROOT = "/api/v1/distillation/proj_dw"
TASKS = ROOT + "/synthesis-tasks"
COMMIT = "/api/v1/knowledge/proj_dw/zone-c/commits"


TICKET_CLAIM = "有效订单 order_id 按已出票且非测试单汇总。"
ORDER_CLAIM = "有效订单需已出票且非测试单。"


class PlatformModels(Local):
    def complete(self, **kwargs):
        assert kwargs["api_key"] == PLAT_LITELLM_SECRET
        return super().complete(**kwargs)


class DocumentModel(_FakeDualModelClient):
    def generate_structured_candidates(self, **kwargs):
        result = super().generate_structured_candidates(**kwargs)
        result["mentions"][0].update(end_line=2, unresolved_terms=[])
        return result


def baseline(warehouse, source, *, extra_sources=0):
    client = warehouse[0]
    state = client.app.state
    state.zone_a_migration_client = DocumentModel()
    ok(put_migration_models(client, api_key=PLAT_LITELLM_SECRET))
    for filename in ("sales.md", "orders.md", *(f"other{i}.md" for i in range(extra_sources))):
        confirm(
            client,
            state.settings,
            stage(
                client, "\n" + TICKET_CLAIM if filename == "sales.md" else "", "proj_dw", filename
            ),
        )
    if source == "migration":
        from native_adp_helpers import prepare

        prepare(warehouse)
        commit_adp(client, native_files())
    else:
        prepare_warehouse(warehouse)
    if source == "b_zone_alignment":
        field = next(r for r in warehouse[1].tables_rows if r["column_name"] == "ticket_no")
        field["column_comment"] = "航司二字码"
        _next(warehouse)
    return publish(client, "proj_dw")["release_id"]


def decision(item):
    return dict(
        action="approve",
        expected_revision=item["current_revision"],
        expected_manifest_sha256=item["manifest_sha256"],
        expected_evidence_sha256=item["evidence_sha256"],
        comment="已核对三份文件及来源",
    )


def blocked(client, path):
    item = ok(client.get(path))
    assert item["synthesis_blocked"]
    body = decision(item)
    res = client.post(path + "/decide", json=body)
    assert res.status_code == 409 and res.json()["code"] == "SYNTHESIS_UNRESOLVED", res.text[:300]
    batch = ok(
        client.post(
            ROOT + "/batch-decision", json={"items": [dict(body, proposal_id=item["proposal_id"])]}
        )
    )
    assert not batch["items"][0]["ok"] and batch["items"][0]["code"] == "SYNTHESIS_UNRESOLVED"


def changes(client, item):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.semantics.models import ZoneCFile

    with Session(client.app.state.engine) as db:
        docs = dict(
            db.execute(
                select(ZoneCFile.file_path, ZoneCFile.yaml_content).filter_by(project_id="proj_dw")
            ).all()
        )
    for f in item["files"]:
        if f["file_path"] == MAPPING:
            docs[MAPPING] = f["yaml_content"]
    return [
        dict(
            file_path=MODEL,
            operation="update",
            yaml_content=docs[MODEL].replace(
                "汇总符合统计范围的订单支付金额", "汇总已核实的订单支付金额"
            ),
        ),
        dict(
            file_path=MAPPING,
            operation="update",
            yaml_content=docs[MAPPING] + "\ndescription: 已核实订单编号绑定\n",
        ),
    ]


def synthesize(warehouse, prior, *, adopt=True, original=False):
    client, _, factory, _ = warehouse
    state = client.app.state
    scope = dict(mode="selected", target="有效订单")
    if prior:
        scope.update(proposal_id=prior["proposal_id"], expected_revision=prior["current_revision"])
    preview = ok(client.post(TASKS + "/preview", json=scope))
    request = dict(scope, preview_digest=preview["preview_digest"], idempotency_key="delivery")
    task = ok(client.post(TASKS, json=request))
    assert ok(client.post(TASKS, json=request)) == task
    if prior:
        duplicate = client.post(TASKS, json=dict(request, idempotency_key="second"))
        assert (
            duplicate.status_code == 409 and duplicate.json()["code"] == "SYNTHESIS_ALREADY_LINKED"
        )
    (run,) = ok(client.get(TASKS + "/" + task["task_id"]))["items"]
    assert run["phase"] == "queued" and run["coverage"]["denominator"] == 2
    if prior:
        path = ROOT + "/items/" + prior["proposal_id"]
        blocked(client, path)
    with factory() as db:
        job = db.scalars(select(BackgroundJob.job_id).filter_by(kind="synthesis")).one()
    result = analyze(
        state.engine,
        state.settings,
        run["synthesis_run_id"],
        client=PlatformModels(),
        job=claim_job(state.engine, job),
    )
    assert result.phase == "merged", result.blocker
    expected = {job}
    if prior:
        assert result.proposal_id == prior["proposal_id"]
    else:
        # The last warehouse run queues one barrier before the POST is replayed.
        assert not result.proposal_id
        with factory() as db:
            barrier = db.scalars(
                select(BackgroundJob).filter_by(kind="synthesis", state="pending_dispatch")
            ).one()
            assert json.loads(barrier.payload_json) == dict(
                run_id=run["synthesis_run_id"], barrier_task_id=task["task_id"]
            )
            expected.add(barrier.job_id)
        execute(client, barrier.job_id)
    assert ok(client.post(TASKS, json=request)) == task
    with factory() as db:
        assert set(db.scalars(select(BackgroundJob.job_id).filter_by(kind="synthesis"))) == expected
    (merged,) = ok(client.get(TASKS + "/" + task["task_id"]))["items"]
    assert merged["synthesis_run_id"] == run["synthesis_run_id"]
    assert merged["proposal_id"] and (not prior or merged["proposal_id"] == result.proposal_id)
    path = ROOT + "/items/" + merged["proposal_id"]
    item = ok(client.get(path))
    if prior:
        assert item["files"] == prior["files"]
        blocked(client, path)
        proposal = ok(client.get(path + "/re-reason"))
        if original:
            return proposal, run, task
        assert {f["file_path"] for f in proposal["draft"]["files"]} == {ONTOLOGY, MODEL, MAPPING}
        if not adopt:
            return proposal, run, task
        payload = dict(preview_id=proposal["preview_id"])
        # #131. Every linked channel must reject adoption against another revision.
        revision = item["current_revision"]
        for other in (revision - 1, revision + 1) if revision > 1 else (revision + 1,):
            body = dict(payload, expected_revision=other)
            assert client.patch(path + "/draft", json=body).status_code == 409
            after = ok(client.get(path))
            for key in ("files", "source", "current_revision", "conflicts"):
                assert after[key] == item[key]
    else:
        (first,) = item["files"]
        assert first["file_path"].endswith(".ontology.yaml")
        updated = []
        for f in native_files()[1:]:
            content = f["yaml_content"].replace(
                "汇总符合统计范围的订单支付金额", "汇总已核实的订单支付金额"
            )
            if f["file_path"].startswith("mappings/"):
                content += "description: 已核实订单编号绑定\n"
            updated.append(dict(f, operation="update", yaml_content=content))
        payload = dict(
            files=[{k: first[k] for k in ("file_path", "operation", "yaml_content")}, *updated]
        )
    return ok(
        client.patch(
            path + "/draft", json=dict(payload, expected_revision=item["current_revision"])
        )
    )


def correction(client):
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
    sid = data(client.post(API, json=dict(KB, project_id="proj_dw", dialect="Doris")))["session_id"]
    path = API + "/" + sid
    msg = events(client.post(path + "/messages", json=dict(BODY, content="有效订单")))[0]
    data(
        client.post(
            path + "/corrections",
            json=dict(
                message_id=msg["message_id"],
                reason="口径范围不明确",
                expected_definition=ORDER_CLAIM,
            ),
        )
    )


def scanned(warehouse, source, monkeypatch, *, unedited=False):
    client, _, factory, _ = warehouse
    claim = ORDER_CLAIM
    if source in ("conversation", "correction"):
        correction(client)
        if source == "conversation":
            assert ok(client.post(ROOT + "/conversation/extract", json=window()))["queued"] == 1
    elif source == "gaps":
        url = "/mcp/proj_dw"
        h = initialize(client, account(client, project="proj_dw")[0], url)
        assert not call(client, h, url=url, query="订单口径")["isError"]
        gap = call(client, h, "report_knowledge_gap", url, **GAP)["structuredContent"]
        assert gap["status"] == "pending_triage"
        ok(
            client.post(
                ROOT + "/gaps/items/" + gap["gap_id"] + "/retry", json={"expert_hint": claim}
            )
        )
    else:
        records = [
            dict(
                occurred_at=datetime.now(UTC).isoformat(),
                dialect="Doris",
                source_id=f"req-{i}",
                sql=f"SELECT COUNT(DISTINCT order_id) FROM {ISSUES} WHERE ticket_no='{i}'",
            )
            for i in range(3)
        ]
        report = ok(
            client.post(
                ROOT + "/coldstart/scan", json=dict(**window(), min_frequency=3, records=records)
            )
        )
        claim = TICKET_CLAIM
        assert report["queued"] == 1, report

    def answer(self, **kwargs):
        assert kwargs["api_key"] == PLAT_LITELLM_SECRET
        prompt = json.loads(json.loads(kwargs["request"])["messages"][1]["content"])
        citations = [
            i for i, s in enumerate(prompt["sources"], 1) if s["zone"] == "A" and claim in s["text"]
        ]
        return Answer(
            dict(definition=claim, citations=citations),
            dict(prompt_tokens=500, completion_tokens=70),
        )

    monkeypatch.setattr(HttpInvestigator, "complete", answer)
    with factory() as db:
        job = db.scalars(select(Feedback.job_id).filter_by(channel=source)).one()
    execute(client, job)
    (entry,) = ok(client.get(ROOT + "/" + source + "/items"))["items"]
    assert entry["proposal_id"], entry
    if unedited:
        return ok(client.get(ROOT + "/items/" + entry["proposal_id"]))
    return review_files(client, entry)


def review_files(client, entry):
    path = ROOT + "/items/" + entry["proposal_id"]
    item = ok(client.get(path))
    return ok(
        client.patch(
            path + "/draft",
            json=dict(
                expected_revision=item["current_revision"],
                pending_items=[
                    dict(p, status="RESOLVED", resolution_note="已核对冻结表列与订单口径")
                    for p in item["pending_items"]
                ],
                files=changes(client, item),
            ),
        )
    )


def deliver_channel(warehouse, source, monkeypatch):
    client = warehouse[0]
    state = client.app.state
    settings = state.settings
    release = baseline(warehouse, source)
    prior = None
    if source in ("conversation", "coldstart", "correction", "gaps"):
        prior = scanned(warehouse, source, monkeypatch)
    elif source == "b_zone_alignment":
        rows = ok(client.post(ROOT + "/alignment/scan", json={}))["items"]
        entry = next(i for i in rows if i["target"] == "concept:air__carrier_code")
        prior = review_files(client, entry)
    item = synthesize(warehouse, prior)
    assert item["source"] == source and item["file_count"] == 3
    assert not item["synthesis_blocked"]
    assert set(item["file_paths"]) == {ONTOLOGY, MODEL, MAPPING}
    assert ok(client.get("/api/v1/builds/proj_dw/jobs"))["current"]["release_id"] == release
    review_url = ROOT + "/synthesis-reviews/" + item["proposal_id"]
    response = client.get(review_url, params=dict(expected_revision=item["current_revision"]))
    page = ok(response)
    assert response.headers["cache-control"] == "no-store"
    (execution,) = page["runs"]
    assert execution["source"] == source and execution["usage"]["batches"] > 0
    assert (
        execution["coverage"]["routed_statements"]
        == execution["coverage"]["required_statements"]
        > 0
    )
    assert execution["revision"] == item["current_revision"]
    assert len(page["items"]) == 2 and all(
        link["destination"] == "rule" for e in page["items"] for link in e["rules"]
    )
    assert (
        client.get(
            review_url, params=dict(expected_revision=item["current_revision"] - 1)
        ).status_code
        == 409
    )
    if prior:
        assert item["proposal_id"] == prior["proposal_id"]
        assert all(f in item["files"] for f in prior["files"])
    assert item["current_revision"] == (prior["current_revision"] + 1 if prior else 2)
    assert len({a["doc_id"] for a in item["evidence_items"] if a.get("doc_id")}) == 2
    path = ROOT + "/items/" + item["proposal_id"]
    repo = resolve_project_git_repo(
        "proj_dw",
        zone_c_git_root=settings.resolved_zone_c_git_root,
        database_url=settings.database_url,
    )
    before = _git_count(repo)
    if source in {"conversation", "gaps", "correction"}:
        assert item["conflicts"] == prior["conflicts"] and item["conflicts"]
        denied = client.post(path + "/decide", json=decision(item))
        assert denied.status_code == 409 and denied.json()["code"] == "DISTILL_CONFLICT_UNRESOLVED"
        assert all(c["side_a"]["doc_id"] and c["side_b"]["doc_id"] for c in item["conflicts"])
        item = ok(
            client.patch(
                path + "/draft",
                json=dict(
                    expected_revision=item["current_revision"],
                    conflicts=[
                        dict(
                            c,
                            status="resolved",
                            resolution_rationale="已逐行核对，两篇均要求已出票并排除测试单",
                        )
                        for c in item["conflicts"]
                    ],
                ),
            )
        )
    claims = [
        entry["source_id"]
        for entry in item["revision_sources"]
        if entry["requires_personal_verification"]
    ]
    if claims:
        item = ok(
            client.patch(
                path + "/draft",
                json=dict(
                    expected_revision=item["current_revision"],
                    resolution_ops=[
                        dict(op="verify_correction", conclusion="accepted", source_refs=claims)
                    ],
                ),
            )
        )
    stale = client.patch(
        path + "/draft",
        json=dict(expected_revision=item["current_revision"] - 1, summary="并发编辑"),
    )
    assert stale.status_code == 409 and ok(client.get(path))["files"] == item["files"]
    approved = ok(client.post(path + "/decide", json=decision(item)))
    assert approved["commit_status"] == "queued" and _git_count(repo) == before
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
    assert _git_count(repo) == before + 1
    head = ZoneCGitAdapter(repo).inspect_head_commit()
    assert head.commit_sha == result["commit_sha"] and set(head.changed_files) == set(
        item["file_paths"]
    )
    assert head.trailers["Semantica-Manifest-SHA256"] == item["manifest_sha256"]
    drain(state.engine, settings)
    execute(client, result["build_job_id"])
    current = ok(client.get("/api/v1/builds/proj_dw/jobs"))["current"]
    assert current["release_id"] != release and current["c_commit"] == head.commit_sha
    retrieved = search(
        client,
        "/api/v1/retrieval/proj_dw/debug-search",
        query="metric:air__gmv",
        channels=["c_graph", "lexical"],
        zones=["C"],
    )
    assert retrieved["release_id"] == current["release_id"]
    published = ok(
        client.get(
            "/api/v1/knowledge/proj_dw/zone-c/published",
            params=dict(release_id=current["release_id"]),
        )
    )
    assert any(
        e["proposal_id"] == item["proposal_id"]
        and e["revision"] == item["current_revision"]
        and e["entity_ref"] == "metric:air__gmv"
        for e in published["evidence_manifest"]
    )
    same_question = search(
        client,
        "/api/v1/retrieval/proj_dw/debug-search",
        query="有效订单",
        channels=["c_graph", "lexical"],
        zones=["C"],
    )
    assert same_question["release_id"] == current["release_id"]
    rule_refs = {link["target_ref"] for e in page["items"] for link in e["rules"]}
    assert rule_refs and rule_refs <= {hit["ref"] for hit in same_question["hits"]}, same_question[
        "hits"
    ][:2]
    for ref in rule_refs:
        hit = next(h for h in same_question["hits"] if h["ref"] == ref)
        assert (
            hit["kind"] == "rule" and hit["title"] == "有效订单" and ORDER_CLAIM in hit["snippet"]
        ), hit
        (proof,) = [e for e in published["evidence_manifest"] if e["entity_ref"] == ref]
        assert (proof["proposal_id"], proof["revision"]) == (
            item["proposal_id"],
            item["current_revision"],
        )
        assert (
            proof["source_evidence_sha256"] and proof["evidence_sha256"] == item["evidence_sha256"]
        )
        fields = ("doc_id", "version_id", "start_line", "end_line")
        expected_spans = {
            tuple(e["anchor"][k] for k in fields)
            for e in page["items"]
            if any(link["target_ref"] == ref for link in e["rules"])
        }
        assert expected_spans == {
            tuple(e[k] for k in fields) for e in item["evidence_items"] if e["target_ref"] == ref
        }
    expected = "汇总已核实的订单支付金额"
    assert any(expected in str(h) for h in retrieved["hits"]), str(retrieved["hits"])[:600]
