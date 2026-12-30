"""Wave 2A projections over real migration plans, receipts and review pages."""

from types import SimpleNamespace

import pytest
from native_adp_helpers import MAPPING, REVIEW, build_release, data, prepare
from sqlalchemy import event, select
from test_cross_doc_migration import TASKS, migrate, upload
from test_cross_doc_migration import sources as sources
from test_cross_doc_migration import warehouse as warehouse
from test_migration_candidate_evidence import recall_manifest
from test_migration_mappings import definition, documents, physical_proposal, plan_for
from test_native_knowledge_topics import commit
from test_sql_variant_integration import CRV_ROWS, _filter_plan

from semantica_agent.modules.distillation import evidence_sources
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run, create
from semantica_agent.modules.distillation.filter_facts import make_filter_fact
from semantica_agent.modules.distillation.mapping_evidence import CandidateIndex
from semantica_agent.modules.distillation.migration_readability import (
    AssetProjection,
    enrich_rule_link,
    run_verification_summary,
    task_asset_summaries,
)
from semantica_agent.modules.distillation.models import DistillationRevision
from semantica_agent.modules.distillation.synthesis_records import BatchRecord, Operation
from semantica_agent.modules.documents.models import ZoneAMigrationTask
from semantica_agent.modules.operations.models import PlatformModelConfig


def test_frozen_receipts_and_mapping_across_review_and_run(warehouse, sources):
    client, _, factory, _ = warehouse
    physical_proposal(warehouse)
    with factory.begin() as db:
        run = db.scalars(select(Run)).one()
        names = [entry["model"] for entry in run.config["models"]]
        db.get(PlatformModelConfig, "default").secondary_verify_model = "changed-after-run"
        url = REVIEW + "/synthesis-runs/" + run.run_id
        review = REVIEW + f"/synthesis-reviews/{run.proposal_id}?expected_revision=1"
    response = client.get(url)
    assert response.headers["cache-control"] == "no-store"
    receipt = data(response).get("verification_receipt")
    assert receipt and receipt["stage2_status"] == "verified_dual"
    assert receipt["stage1_status"] == "verified_dual"
    assert receipt["protocol"] == "verify-v3"
    assert receipt["rules_version"] == "semantic-v15"
    assert [receipt[k + "_model"] for k in ("primary", "verifier_1", "verifier_2")] == names
    for i in (1, 2):
        assert receipt[f"verifier_{i}_passed"] == receipt[f"verifier_{i}_total"] == 1
    assert "平台当前要求全人工审批" in receipt["auto_approval_blockers"]
    for endpoint in (review, url + "/evidence"):
        response = client.get(endpoint)
        assert response.headers["cache-control"] == "no-store"
        link = data(response)["items"][0]["rules"][0]
        assert link["target_display_name"] == "订单终端"
        assert link["mapping_status"] == "bound"
        (detail,) = link["mapping_details"]
        assert detail["concept_display_name"] == "订单终端"
        assert detail["logical_field"].endswith(".client_os")
        denied = client.get(endpoint.replace("proj_dw", "proj_kb"))
        assert denied.status_code == (409 if endpoint == review else 404)
        assert "订单终端" not in denied.text
    summary = data(client.get(TASKS))["items"][0]["asset_summary"]
    assert summary["complete"] and summary["bindings_created"] == 1
    assert summary["mapping_files_created"] == summary["semantic_models_created"] == 1
    with factory.begin() as db:
        run = db.scalars(select(Run)).one()
        task = db.scalars(select(ZoneAMigrationTask)).one()
        task.verification_payload_json = "{broken"
        db.delete(db.scalars(select(BatchRecord).filter_by(stage="audit_2")).one())
        db.add(
            Operation(
                run_id=run.run_id,
                user_id=run.user_id,
                action="supplement",
                key="manual",
                expected_version=1,
                result={},
            )
        )
        run.blocker_kind = "conflict"
        db.flush()
        damaged = run_verification_summary(db, run)
        assert damaged.stage1_status == "unknown"
        assert damaged.stage2_status == "incomplete" and not damaged.verifier_2_passed
        assert damaged.auto_approval_eligible is False
        assert "存在人工补证或排除记录" in damaged.auto_approval_blockers
        assert "存在业务分歧或待补证阻断" in damaged.auto_approval_blockers
        run.config = {}
        historical = run_verification_summary(db, run)
        assert historical.stage2_status == "unknown" and historical.primary_model is None
        assert "历史执行记录缺失，无法核实三模型回执" in historical.auto_approval_blockers
        revision = db.scalars(select(DistillationRevision)).one()
        revision.files_json = "[]"
        db.flush()
        assert not task_asset_summaries(db, run.project_id, [run.task_id])[run.task_id].complete


def test_task_totals_include_all_pages_and_reuse_after_publication(warehouse, sources):
    client, _, factory, _ = warehouse
    prepare(warehouse)
    upload(
        client,
        "ADP 流程",
        [
            ("ADP 流程", "process", "出票后按订单结算。"),
            ("ADP", "scenario", "ADP 查看 GMV。"),
            ("大盘", "scenario", "大盘查看 GMV。"),
        ],
    )
    upload(client, "指标字典", [("GMV", "formula", "GMV=订单成交金额。")])
    upload(client, "结算政策", [("结算订单", "definition", "结算订单指已支付订单，退款排除。")])
    build_release(client)
    first = migrate(client, "first")[0]
    task_id = first["task_id"]
    page = data(client.get(TASKS + "/" + task_id, params={"page_size": 1}))
    assert len(page["items"]) == 1 and page["total"] == 5
    task = data(client.get(TASKS, params={"page_size": 1}))["items"][0]
    summary = task["asset_summary"]
    assert summary["complete"] and summary["ontology_created"] == 4
    assert summary["topics_created"] == summary["pending_metrics_count"] == 1
    assert summary["ontology_reused"] == summary["topics_reused"] == 0
    pid = first["proposal_id"]
    review = data(client.get(REVIEW + "/synthesis-reviews/" + pid, params={"expected_revision": 1}))
    (topic,) = [
        r["topic_details"]
        for row in review["items"]
        for r in row["rules"]
        if r["destination"] == "topic"
    ]
    assert topic["owner_names"] == ["ADP"] and not topic["standalone"]
    assert topic["write_reason"] and topic["section_anchor"] == "p1"
    commit(client, data(client.get(REVIEW + "/items/" + pid)))
    build_release(client)
    second = migrate(client, "again")[0]
    with factory.begin() as db:
        run = db.get(Run, second["synthesis_run_id"])
        for kind in ("evidence", "dependency", "conflict", "technical"):
            sibling = create(
                db,
                user_id=run.user_id,
                task_id=run.task_id,
                frozen=run.frozen,
                target=kind,
                source="migration",
            )
            sibling.phase = "blocked"
            sibling.blocker_kind = kind
    tasks = {t["task_id"]: t["asset_summary"] for t in data(client.get(TASKS))["items"]}
    assert tasks[task_id] == summary
    reused = tasks[second["task_id"]]
    assert reused["complete"] and reused["ontology_reused"] == 4
    assert reused["topics_reused"] == reused["pending_metrics_count"] == 1
    assert reused["topics_created"] == reused["ontology_created"] == 0
    assert reused["evidence_blocked_count"] == 2 and reused["conflict_blocked_count"] == 1


def test_shared_mapping_is_counted_once_per_task_without_per_run_queries(warehouse, sources):
    client, _, factory, _ = warehouse
    proposal, _, _ = physical_proposal(warehouse)
    commit(client, proposal)
    with factory.begin() as db:
        run = db.scalars(select(Run)).one()
        row = db.scalars(select(Evidence)).one()
        for idx in range(3):
            reused = create(
                db,
                user_id=run.user_id,
                task_id="reuse",
                frozen=run.frozen,
                target=f"终端{idx}",
                source="migration",
            )
            reused.phase = "merged"
            db.add(
                Evidence(
                    run_id=reused.run_id,
                    fingerprint=row.fingerprint,
                    anchor=row.anchor,
                    mentions=row.mentions,
                    rules=[dict(link, destination="reuse") for link in row.rules],
                    status="MERGED",
                    required=True,
                    reason="复用已发布绑定",
                )
            )
        db.flush()
        queries = []

        @event.listens_for(db.connection(), "before_cursor_execute")
        def capture(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)

        summaries = task_asset_summaries(db, "proj_dw", [run.task_id, "reuse"])
        assert len(queries) <= 4
        assert summaries[run.task_id].bindings_created == 1
        reused = summaries["reuse"]
        assert (
            reused.complete
            and reused.bindings_reused
            == reused.mapping_files_reused
            == reused.semantic_models_reused
            == 1
        )
        assert (
            reused.bindings_created
            == reused.mapping_files_created
            == reused.semantic_models_created
            == 0
        )
        assert task_asset_summaries(db, "proj_kb", ["reuse"])["reuse"].bindings_reused == 0
        row.rules = []
        db.flush()
        assert not task_asset_summaries(db, "proj_dw", [run.task_id])[run.task_id].complete


def test_mapping_names_and_restricted_fields():
    docs = documents()
    del docs[MAPPING]
    claim = definition()
    plan = plan_for(claim, docs, source="订单终端对应逻辑字段 orders.os_type。")
    plan.build()
    (ref,) = claim.mapping_refs
    link = dict(rule=claim.statement.model_dump(), mapping_refs=[ref, ref], target_ref=claim.ref)
    projection = AssetProjection(plan.assets, {ref})
    result = enrich_rule_link(link, projection, restricted=set())
    (detail,) = result["mapping_details"]
    assert result["mapping_status"] == "bound" and not detail.reused
    assert detail.concept_display_name == "订单终端" and detail.logical_field == "orders.os_type"
    assert detail.semantic_model == "air_order" and detail.source_table
    projection.added.clear()
    plan.assets[ref].payload["filter_predicate"] = "private_column = 'A'"
    masked = enrich_rule_link(
        link, projection, restricted={detail.source_table, "private_column", "订单终端"}
    )
    assert masked["mapping_status"] == "reused" and not masked["target_display_name"]
    (hidden,) = masked["mapping_details"]
    assert (
        hidden.reused
        and hidden.source_table is hidden.filter_predicate is hidden.concept_display_name is None
    )
    assert not enrich_rule_link(link, projection, restricted=None)["mapping_details"]
    plan.assets[ref].payload["filter_predicate"] = "SELECT * FROM leaked_table"
    assert (
        enrich_rule_link(link, projection, restricted=set())["mapping_details"][0].filter_predicate
        is None
    )


@pytest.mark.parametrize(
    "kind,text,candidates,expected",
    [
        ("process", "核对查询结果", [], "not_required"),
        ("skip", "目录", [], "not_required"),
        ("reference", "参见查询指南", [], "not_required"),
        ("definition", "业务术语", [], "not_required"),
        ("definition", "可查询订单终端", [], "missing_evidence"),
        ("definition", "可查询订单终端", [{"candidate_id": "one"}], "candidate_pending"),
        ("definition", "可查询订单终端", [{"exclusion_reason": "denied"}], "missing_evidence"),
    ],
)
def test_mapping_need(kind, text, candidates, expected):
    link = dict(rule=dict(statement_type=kind, assertion=text), recalled_candidates=candidates)
    assert enrich_rule_link(link, AssetProjection(), restricted=set())["mapping_status"] == expected


def test_crv_fact_rows_exact_destinations_and_issues():
    plan, claim = _filter_plan("\n".join(CRV_ROWS))
    projection = AssetProjection(plan.assets)
    link = dict(
        rule=claim.statement.model_dump(),
        target_ref=claim.ref,
        delivered_facts=[f.model_dump(mode="json") for f in claim.delivered_facts],
    )
    facts = enrich_rule_link(link, projection, restricted=set())["filter_facts"]
    assert [f.predicate for f in facts] == [
        "category = 'A'",
        "amount > 10",
        "amount > 20",
        "daykey = '<time>'",
    ]
    assert [f.purpose_label for f in facts] == [
        "默认固定筛选",
        "可选业务筛选",
        "可选业务筛选",
        "示例说明",
    ]
    assert [f.structured_target for f in facts] == ["required_filters", None, None, None]
    ref = claim.delivered_facts[0].knowledge_ref
    for i, f in enumerate(facts, 1):
        assert f.topic_paragraph == f"{ref}#p{i}" and not f.issues and f.public_text
        assert f.source_lines == [plan.bindings[i - 1].source_evidence_refs[0].start_line]
    topic_link = dict(
        rule={"statement_type": "process"},
        destination="reuse",
        target_ref=ref,
        paragraph=ref + "#p1",
        reason="解释适用条件",
    )
    assert enrich_rule_link(topic_link, projection, restricted=set())["topic_details"].standalone
    masked = enrich_rule_link(link, projection, restricted={"Amount"})["filter_facts"]
    assert masked[1].predicate is None and "Amount" not in masked[1].public_text
    assert "严格大于 10" in masked[1].public_text and "严格大于 20" in masked[2].public_text
    topic = plan.assets[ref].payload
    topic["markdown"] = topic["markdown"].replace(facts[1].public_text, "业务筛选(不固定)")
    plan.assets[claim.ref].payload["required_filters"] = ["category = 'B'"]
    changed = enrich_rule_link(link, projection, restricted=set())["filter_facts"]
    assert changed[0].structured_target is None and "未编入必选过滤" in changed[0].issues
    assert changed[1].topic_paragraph is None and "仅剩分类" in changed[1].issues
    assert changed[2].topic_paragraph == f"{ref}#p3"
    plan.assets[claim.ref].payload["knowledge_refs"] = []
    link["delivered_facts"].append(
        make_filter_fact(notes=["业务筛选(不固定)"]).model_dump(mode="json")
    )
    issues = enrich_rule_link(link, projection, restricted=set())["filter_facts"]
    assert "未找到引用方" in issues[0].issues and issues[0].topic_paragraph is None
    assert {"仅剩分类", "缺少取值"} <= set(issues[-1].issues)


def test_source_index_uses_frozen_release_identity(monkeypatch):
    ids = []

    def record(manifest, **kwargs):
        assert kwargs == {k: frozen[k] for k in ("project_id", "release_id", "manifest_digest")}
        index = CandidateIndex(manifest, **kwargs)
        ids.append(index.recall_index.recall("client")[0]["candidate_id"])
        return index

    monkeypatch.setattr(evidence_sources, "CandidateIndex", record)
    manifest = dict(recall_manifest(), mentions=[], b_version="same-b")
    view = SimpleNamespace(a_recall_enabled=True, manifest=manifest)
    for baseline in ("first", "next"):
        frozen = dict(
            project_id="p",
            project_type="warehouse",
            release_id="r",
            manifest_digest=baseline,
            base_c_commit=baseline,
        )
        assert not list(
            evidence_sources._iter_sources(
                None,
                None,
                cutoff=None,
                user_id="user",
                frozen=frozen,
                target="client",
                pinned_view=view,
            )
        )
    assert len(set(ids)) == 2
