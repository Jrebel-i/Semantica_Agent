"""S16-A3: HTTP migration, whole-revision review, real Git, S07 and S08."""

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from test_agent_runners_and_probes import (
    DIGEST_PI_V1,
    PLAT_LITELLM_SECRET,
    FakeModelProber,
    FakeRunnerVerifier,
    runner_catalog,
)
from test_build_diff import ISSUES, _next
from test_build_incremental import execute
from test_build_sources import prepare_warehouse
from test_chat_runs import BODY, Pi, events
from test_chat_sessions import API, KB, data
from test_distillation_scans import window
from test_document_migration import _FakeDualModelClient
from test_document_snapshots import confirm, stage
from test_feedback import GAP
from test_frozen_sources import publish
from test_personal_model_pool import RUNNERS, SYNC, PersonalGateway, bind
from test_project_mcp import account, call, initialize
from test_retrieval import search
from test_semantic_pipeline import Local
from test_synthesis_tasks import ok
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _air_docs, _git_count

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


def baseline(warehouse, source):
    client = warehouse[0]
    state = client.app.state
    state.zone_a_migration_client = DocumentModel()
    ok(
        client.put(
            "/api/v1/admin/platform-sk",
            json=dict(
                base_url="https://litellm-gateway.internal.corp/v1",
                api_key=PLAT_LITELLM_SECRET,
                secret_action="replace",
                default_distill_model="qwen-plus",
                default_verify_model="qwen-max",
                expected_version=1,
            ),
        )
    )
    for filename in ("sales.md", "orders.md"):
        confirm(
            client,
            state.settings,
            stage(
                client, "\n" + TICKET_CLAIM if filename == "sales.md" else "", "proj_dw", filename
            ),
        )
    if source == "migration":
        from native_adp_helpers import commit_adp, native_files, prepare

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


def changes():
    docs = _air_docs()
    return [
        dict(
            file_path=path,
            operation="update",
            yaml_content=text.replace("两位大写字母或数字编码", "两位大写IATA航司代码")
            .replace("os_type = 'android'", "os_type = 'android' AND net_amount IS NOT NULL")
            .replace("按票面销售扣减退票金额", "按实收票款扣减退票与税费"),
        )
        for path, text in docs.items()
    ]


def synthesize(warehouse, prior):
    client, _, factory, _ = warehouse
    state = client.app.state
    scope = dict(mode="selected", target="有效订单")
    if prior:
        scope.update(proposal_id=prior["proposal_id"], expected_revision=prior["current_revision"])
    preview = ok(client.post(TASKS + "/preview", json=scope))
    task = ok(
        client.post(
            TASKS,
            json=dict(scope, preview_digest=preview["preview_digest"], idempotency_key="delivery"),
        )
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
    path = ROOT + "/items/" + result.proposal_id
    item = ok(client.get(path))
    if prior:
        assert item["files"] == prior["files"]
        blocked(client, path)
        proposal = ok(client.get(path + "/re-reason"))
        payload = dict(preview_id=proposal["preview_id"])
    else:
        from native_adp_helpers import native_files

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


def scanned(warehouse, source, monkeypatch):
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
        assert not call(client, h, "report_knowledge_gap", url, **GAP)["isError"]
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
                files=changes(),
            ),
        )
    )


@pytest.mark.parametrize(
    "source", ["conversation", "coldstart", "correction", "gaps", "b_zone_alignment", "migration"]
)
def test_delivery(warehouse, source, monkeypatch):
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
    model_dir = "semantic_models" if source == "migration" else "semantic"
    assert {p.split("/")[0] for p in item["file_paths"]} == {"ontology", "mappings", model_dir}
    if prior:
        assert item["proposal_id"] == prior["proposal_id"]
        assert item["files"] == prior["files"]
    assert item["current_revision"] == (prior["current_revision"] + 1 if prior else 2)
    assert len({a["doc_id"] for a in item["evidence_items"] if a.get("doc_id")}) == 2
    path = ROOT + "/items/" + item["proposal_id"]
    repo = resolve_project_git_repo(
        "proj_dw",
        zone_c_git_root=settings.resolved_zone_c_git_root,
        database_url=settings.database_url,
    )
    before = _git_count(repo)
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
        query="metric:air__gmv" if source == "migration" else "metric:air__net_sales_amt",
        channels=["c_graph", "lexical"],
        zones=["C"],
    )
    assert retrieved["release_id"] == current["release_id"]
    expected = "汇总已核实的订单支付金额" if source == "migration" else "按实收票款扣减退票与税费"
    assert any(expected in str(h) for h in retrieved["hits"]), str(retrieved["hits"])[:600]
