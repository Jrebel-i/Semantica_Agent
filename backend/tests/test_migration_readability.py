"""Wave 2A projections over real migration plans, receipts and review pages."""

import json
from types import SimpleNamespace

import pytest
from native_adp_helpers import MAPPING, REVIEW, build_release, data, prepare
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_cross_doc_migration import TASKS, migrate, upload
from test_cross_doc_migration import sources as sources
from test_cross_doc_migration import warehouse as warehouse
from test_document_snapshots import confirm
from test_document_snapshots import kb as kb
from test_migration_candidate_evidence import MENTION, recall_manifest
from test_migration_mappings import definition, documents, physical_proposal, plan_for
from test_native_knowledge_topics import commit
from test_sql_variant_integration import (
    CRV_ROWS,
    FIELD_LABELS,
    SINGLE_TABLE,
    _filter_plan,
    materialize,
    merged_run,
    pinned,
    setup_release,
)
from test_stage1_semantic_v2 import env as env
from test_stage1_semantic_v2 import run as stage1_run

from semantica_agent.modules.distillation import evidence_sources, frozen_sources
from semantica_agent.modules.distillation import migration_readability as readability
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run, create
from semantica_agent.modules.distillation.filter_facts import make_filter_fact
from semantica_agent.modules.distillation.migration_readability import (
    AssetProjection,
    enrich_rule_link,
    run_verification_summary,
    task_asset_summaries,
)
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision
from semantica_agent.modules.distillation.synthesis_records import BatchRecord, Operation
from semantica_agent.modules.distillation.usecases import _revision_digest
from semantica_agent.modules.documents.models import ZoneAMigrationTask
from semantica_agent.modules.documents.snapshots import semantic_receipt_digest, verified_payload
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.models import ZoneCFile


def test_cross_piece_receipts(env):
    client, settings, _ = env
    settings.zone_a_max_batch_bytes = 1024
    task, _ = stage1_run(env, "# Scope\n" + "销售" * 400 + "\n\nExcept refunds")
    confirm(client, settings, task)
    with Session(client.app.state.engine) as db:
        record = db.get(ZoneAMigrationTask, task["task_id"])
        snapshot = verified_payload(
            db,
            record.project_id,
            record.doc_id,
            record.version_id,
            record.candidate_manifest_sha256,
        )
        assert list(
            readability._snapshot_statuses(db, record.project_id, [record.version_id]).values()
        ) == ["verified_dual"]
        for reject in (True, False):
            payload = json.loads(record.verification_payload_json)
            receipt = payload["semantic_audit"]
            for votes in receipt["verifier_verdicts"].values():
                if reject:
                    votes["doc_cross_piece"]["verdict"] = "REJECT"
                else:
                    del votes["doc_cross_piece"]
            snapshot["semantic_audit_receipt_sha256"] = semantic_receipt_digest(receipt)
            record.verification_payload_json = json.dumps(payload)
            assert readability._snapshot_status(db, record, snapshot, None) == "incomplete"


def test_proposal_wide_eligibility(warehouse, sources):
    client, _, factory, _ = warehouse
    physical_proposal(warehouse)
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False
    with factory.begin() as db:
        run = db.scalars(select(Run)).one()
        proposal = db.get(DistillationProposal, run.proposal_id)
        revision = db.scalars(select(DistillationRevision)).one()

        def check(reason):
            db.flush()
            summary = run_verification_summary(db, run, settings=settings)
            assert summary.auto_approval_eligible is False
            assert reason in summary.auto_approval_blockers

        assert run_verification_summary(db, run, settings=settings).auto_approval_eligible is True
        from semantica_agent.modules.distillation.synthesis_router import run_detail

        stale_detail = run_detail(db, run, baseline_stale=True, settings=settings)
        assert stale_detail.verification_receipt.auto_approval_eligible is False
        assert "基准快照已过期" in stale_detail.verification_receipt.auto_approval_blockers
        proposal.status = "approved"
        settings.distillation_require_manual_approval = True
        db.flush()
        historical = run_verification_summary(db, run, settings=settings)
        assert historical.auto_approval_eligible is None
        assert "平台当前要求全人工审批" not in historical.auto_approval_blockers
        proposal.status = "pending_review"
        settings.distillation_require_manual_approval = False
        proposal.current_revision = 2
        check("提案已经人工修订")
        proposal.current_revision = 1
        original = json.loads(revision.impact_summary_json)
        for key, reason in [
            ("review_only_blocker", "提案仅供审校，存在只审阻断"),
            ("evidence_only", "仅证据变化，需人工审批"),
            ("unassigned_metric", "存在待归属指标"),
        ]:
            impact = dict(original, **{key: True})
            revision.impact_summary_json = json.dumps(impact)
            revision.evidence_sha256 = _revision_digest(revision, impact)
            check(reason)
        revision.impact_summary_json = json.dumps(original)
        revision.evidence_sha256 = _revision_digest(revision, original)
        peer = DistillationProposal(
            **{c.name: getattr(proposal, c.name) for c in DistillationProposal.__table__.columns}
        )
        peer.proposal_id = "peer"
        db.add(peer)
        db.flush()
        other = DistillationRevision(
            **{c.name: getattr(revision, c.name) for c in DistillationRevision.__table__.columns}
        )
        other.proposal_id = other.revision_id = "peer"
        db.add(other)
        check("与其他活跃提案存在重叠文件")
        peer.status = "rejected"
        sibling = create(
            db,
            user_id=run.user_id,
            task_id=run.task_id,
            frozen=run.frozen,
            target="另一目标",
            source="migration",
        )
        sibling.proposal_id = run.proposal_id
        sibling.revision = 1
        db.flush()
        db.add(
            Operation(
                run_id=sibling.run_id,
                user_id=run.user_id,
                action="supplement",
                key="manual",
                expected_version=1,
                result={},
            )
        )
        check("存在人工补证或排除记录")


@pytest.mark.parametrize("stage", ["extract", "repair"])
def test_actual_escalation_is_separate_from_primary(kb, stage):
    from test_wave_d3_stage2 import FALLBACK, Gateway, enable, journal, setup, spec

    case = setup(kb)
    engine, settings, run = case
    enable(settings)
    calls = journal(case, Gateway())
    assert calls.run_node(spec(calls, stage)).kind == "verified"
    with Session(engine) as db:
        record = db.get(Run, run.run_id)
        record.source = "migration"
        summary = run_verification_summary(db, record)
        assert summary.escalation_model == FALLBACK
        assert summary.primary_model == record.config["models"][0]["model"] != FALLBACK


def test_pending_and_invalid_dispatch(warehouse, sources):
    _, _, factory, _ = warehouse
    physical_proposal(warehouse)
    with factory.begin() as db:
        run = db.scalars(select(Run)).one()
        pending = create(
            db,
            user_id=run.user_id,
            task_id="waiting",
            frozen=run.frozen,
            target="等待",
            source="migration",
        )
        pending.phase = "queued"
        pending.config = {"pinned_models": run.config["models"]}
        db.flush()
        summary = run_verification_summary(db, pending)
        assert summary.stage2_status == "pending"
        assert [summary.primary_model, summary.verifier_1_model, summary.verifier_2_model] == [
            m["model"] for m in run.config["models"]
        ]
        assert not any("历史执行记录缺失" in reason for reason in summary.auto_approval_blockers)
        row = db.scalars(select(BatchRecord).filter_by(stage="audit_1")).one()
        for ids in ([], ["forged"]):
            row.request_ids = ids
            db.flush()
            summary = run_verification_summary(db, run)
            assert summary.stage2_status == "incomplete" and summary.verifier_1_passed == 0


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
        head = db.get(Project, run.project_id).git_head
        for idx in range(3):
            reused = create(
                db,
                user_id=run.user_id,
                task_id="reuse",
                frozen=dict(run.frozen, base_c_commit=head),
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
        project = db.get(Project, run.project_id)
        mapping = db.scalars(
            select(ZoneCFile)
            .filter_by(project_id=run.project_id)
            .where(ZoneCFile.file_path.startswith("mappings/"))
        ).one()
        original = mapping.yaml_content
        mapping.yaml_content = "bad: ["
        db.flush()
        damaged = task_asset_summaries(db, run.project_id, [run.task_id, "reuse"])
        assert not damaged["reuse"].complete and damaged[run.task_id].complete
        project.git_head = "f" * 40
        binding = row.rules[0]["mapping_refs"][0]
        assert binding in original
        mapping.yaml_content = original.replace(binding, binding + "_revised")
        db.flush()
        historical = task_asset_summaries(
            db, run.project_id, ["reuse"], settings=client.app.state.settings
        )["reuse"]
        assert historical == reused
        for sibling in db.scalars(select(Run).filter_by(task_id="reuse")):
            sibling.frozen = dict(sibling.frozen, base_c_commit="a" * 40)
        db.flush()
        missing = task_asset_summaries(
            db, run.project_id, ["reuse"], settings=client.app.state.settings
        )["reuse"]
        assert not missing.complete and missing.bindings_reused == 0
        row.rules = []
        db.flush()
        assert not task_asset_summaries(db, "proj_dw", [run.task_id])[run.task_id].complete


@pytest.mark.parametrize("created", [True, False])
def test_one_model_file_with_multiple_metrics_and_datasets(created):
    plan, claim = _filter_plan("\n".join(CRV_ROWS))
    metric = plan.assets[claim.ref]
    dataset = plan.assets["dataset:" + metric.dataset]
    second = dataset.model_copy(update={"ref": dataset.ref + "_other"})
    added = metric.model_copy(
        update={"ref": metric.ref + "_other", "dataset": second.ref.removeprefix("dataset:")}
    )
    assets = {**plan.assets, second.ref: second, added.ref: added}
    projection = AssetProjection(assets, set(assets) if created else {added.ref}, set(assets))
    projection.created_paths = {metric.file_path} if created else set()
    totals = readability._TaskAssets()
    totals.count("revision", projection)
    summary = totals.result()
    assert summary.complete
    assert (summary.semantic_models_created, summary.semantic_models_reused) == (
        (1, 0) if created else (0, 1)
    )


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
    projection = AssetProjection(plan.assets, topic_bindings=plan.bindings)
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
        assert [s.model_dump() for s in f.source_spans] == [
            s.model_dump() for s in plan.bindings[i - 1].source_evidence_refs
        ]
    topic_link = dict(
        rule={"statement_type": "process"},
        destination="reuse",
        target_ref=ref,
        paragraph=ref + "#p1",
        reason="解释适用条件",
    )
    assert not enrich_rule_link(topic_link, projection, restricted=set())[
        "topic_details"
    ].standalone
    assert enrich_rule_link(topic_link, AssetProjection({ref: plan.assets[ref]}), restricted=set())[
        "topic_details"
    ].standalone
    masked = enrich_rule_link(link, projection, restricted={"Amount"})["filter_facts"]
    assert masked[1].predicate is None and "Amount" not in masked[1].public_text
    assert "严格大于 10" in masked[1].public_text and "严格大于 20" in masked[2].public_text
    topic = plan.assets[ref].payload
    topic["markdown"] = topic["markdown"].replace(facts[1].public_text, "业务筛选(不固定)")
    plan.assets[claim.ref].payload["required_filters"] = ["category = 'A'", "amount > 99"]
    extra = enrich_rule_link(link, projection, restricted=set())["filter_facts"]
    assert any(
        f.fact_id == "required_filters"
        and "存在未核实的必选过滤" in f.issues
        and f.predicate == "amount > 99"
        for f in extra
    )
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
    missing_row = next(f for f in issues if "缺少取值" in f.issues)
    assert {"仅剩分类", "缺少取值"} <= set(missing_row.issues)
    assert any(
        f.fact_id == "required_filters" and "存在未核实的必选过滤" in f.issues for f in issues
    )


@pytest.mark.parametrize("pending", [False, True])
def test_explanation_owners_and_filter_binding(pending):
    plan, claim = _filter_plan(
        "\n".join(CRV_ROWS),
        catalog=pinned("hive.demo.other") if pending else None,
        extra=FIELD_LABELS if pending else "",
    )
    owner = plan.assets[claim.ref]
    assert owner.kind == ("pending_metric" if pending else "metric")
    link = dict(
        rule=claim.statement.model_dump(),
        destination=claim.destination,
        target_ref=claim.ref,
        delivered_facts=[f.model_dump(mode="json") for f in claim.delivered_facts]
        + [{"broken": True}],
    )
    projection = AssetProjection(plan.assets, topic_bindings=plan.bindings)
    result = enrich_rule_link(link, projection, restricted=set())
    topic = result["topic_details"]
    assert topic and not topic.standalone and topic.owner_names == [owner.name]
    hidden = enrich_rule_link(link, projection, restricted={owner.name})["topic_details"]
    assert not hidden.standalone and not hidden.owner_names
    assert not result["filter_facts"][0].issues
    assert result["filter_facts"][-1].issues == ["筛选事实记录损坏"]
    plan.bindings[0].source_evidence_refs[0].version_id = "other"
    row = enrich_rule_link(link, projection, restricted=set())["filter_facts"][0]
    assert row.issues and not row.topic_paragraph


def test_undrafted_mandatory_warning_and_restricted_spans():
    from semantica_agent.modules.distillation.filter_facts import merge_filter_facts

    plan, claim = _filter_plan("\n".join(CRV_ROWS), docs=("a", "b"))
    merged = merge_filter_facts(f for c in plan.claims for f in c.delivered_facts)
    projection = AssetProjection(plan.assets, topic_bindings=plan.bindings)
    link = dict(
        rule=claim.statement.model_dump(),
        target_ref=claim.ref,
        delivered_facts=[f.model_dump(mode="json") for f in merged],
    )
    rows = enrich_rule_link(
        link, projection, restricted=set(), blocker_code="FILTER_MANDATORY_UNPROVEN"
    )["filter_facts"]
    assert rows[0].issues == ["待确认强制性"]
    assert {s.doc_id for s in rows[1].source_spans} == {"a", "b"}
    masked = enrich_rule_link(link, projection, restricted={"b"})["filter_facts"]
    assert [s.doc_id for s in masked[0].source_spans] == ["a"]


def test_undrafted_filter_warning(warehouse, sources):
    client, _, factory, _ = warehouse
    context = setup_release(
        warehouse,
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| — | 必须筛选 |\n| — | 必选条件 |",
    )
    with factory.begin() as db:
        run = merged_run(db, context)
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        assert run.blocker_code == "FILTER_CONDITION_MISSING"
        for entry in db.scalars(select(Evidence).filter_by(run_id=run.run_id)):
            entry.anchor = dict(entry.anchor, start_offset=None, end_offset=None)
        url = REVIEW + f"/synthesis-runs/{run.run_id}/evidence"
    links = [link for entry in data(client.get(url))["items"] for link in entry["rules"]]
    warnings = [f for link in links for f in link["filter_facts"] if "缺少取值" in f["issues"]]
    assert len(warnings) == 2


def test_mapping_page_size_and_disabled_recall(monkeypatch):
    frozen = dict(
        base_c_commit="empty_tree",
        project_type="warehouse",
        release_id="r",
        backend="postgres",
        manifest_digest="first",
    )
    run = SimpleNamespace(frozen=frozen, project_id="p", proposal_id=None, revision=None)
    db = SimpleNamespace(get=lambda *_: None, get_bind=lambda: None)
    view = SimpleNamespace(a_recall_enabled=True, manifest=recall_manifest())
    monkeypatch.setattr(frozen_sources, "_read", lambda *a, **kw: (frozen, view))
    entries = [
        SimpleNamespace(
            mentions=[],
            rules=[
                dict(
                    fingerprint=str(i),
                    rule=dict(statement_type="definition", target="client", assertion=text),
                )
            ],
        )
        for i, text in enumerate(("业务术语", "可查询订单终端"))
    ]
    for size in (1, 20):
        statuses = []
        for offset in range(0, len(entries), size):
            page = entries[offset : offset + size]
            projection = readability.review_assets(db, run, page, user_id="u", settings=None)
            statuses.extend(
                enrich_rule_link(row.rules[0], projection, restricted=set())["mapping_status"]
                for row in page
            )
        assert statuses == ["not_required", "candidate_pending"]
    view.a_recall_enabled = False
    projection = readability.review_assets(db, run, entries, user_id="u", settings=None)
    assert (
        enrich_rule_link(entries[1].rules[0], projection, restricted=set())["mapping_status"]
        == "missing_evidence"
    )
    monkeypatch.setattr(
        frozen_sources, "_read", lambda *a, **kw: (dict(frozen, manifest_digest="other"), view)
    )
    with pytest.raises(readability.AppError) as exc:
        readability.review_assets(db, run, entries, user_id="u", settings=None)
    assert exc.value.status_code == 409


def test_source_index_uses_frozen_release_identity(monkeypatch):
    mention = dict(
        MENTION,
        project_id="p",
        doc_id="d",
        version_id="v",
        parser_version="v1",
        normalized_term="client",
    )
    meta = dict(
        version_id="v", parser_version="v1", content_sha256="content", snapshot_sha256="snapshot"
    )
    manifest = dict(
        recall_manifest(), mentions=[mention], documents={"d": meta}, b_version="same-b"
    )
    payload = dict(
        meta,
        doc_id="d",
        mentions=[mention],
        lines=[dict(section_id="s", line_no=1, text="可查询订单终端")],
    )
    monkeypatch.setattr(evidence_sources, "verified_payload", lambda *_: payload)
    monkeypatch.setattr(evidence_sources, "_authorized_project", lambda *_: None)
    monkeypatch.setattr(evidence_sources, "_last_event", lambda *_: None)
    view = SimpleNamespace(a_recall_enabled=True, manifest=manifest)

    def candidates(baseline):
        frozen = dict(
            project_id="p",
            project_type="warehouse",
            release_id="r",
            manifest_digest=baseline,
            base_c_commit=baseline,
        )
        ((result, _, _),) = evidence_sources._iter_sources(
            None,
            None,
            cutoff=None,
            user_id="user",
            frozen=frozen,
            target="client",
            pinned_view=view,
        )
        return [item["candidate_id"] for item in result.get("recalled_candidates", [])]

    first = candidates("first")
    second = candidates("next")
    assert first and second and first == candidates("first") and set(first).isdisjoint(second)
    manifest["graph"][0]["project_id"] = "denied"
    assert not candidates("next")


def test_receipt_accepts_hash_routed_model_identifiers(warehouse, sources):
    from semantica_agent.modules.distillation.migration_readability import _identifier

    assert _identifier("model-a#route1", allow_hash=True) == "model-a#route1"
    assert _identifier("model-a#route1") is None
    assert _identifier("//example.invalid/model#route", allow_hash=True) is None
    assert _identifier("https://example.invalid/model#route", allow_hash=True) is None
    assert _identifier("model#sk-aaaaaaaaaaaaaaaa", allow_hash=True) is None

    _, _, factory, _ = warehouse
    physical_proposal(warehouse)
    routed = ["model-a#route1", "model-b#route2", "model-c#route3"]
    with factory.begin() as db:
        run = db.scalars(select(Run)).one()
        old_to_new = {
            entry["model"]: new for entry, new in zip(run.config["models"], routed, strict=True)
        }
        updated_models = [
            {**entry, "model": old_to_new[entry["model"]]} for entry in run.config["models"]
        ]
        run.config = {**run.config, "models": updated_models, "pinned_models": updated_models}
        for row in db.scalars(select(BatchRecord).filter_by(run_id=run.run_id)):
            row.attempts = [
                {**a, "model": old_to_new.get(a.get("model"), a.get("model"))}
                if isinstance(a, dict) and "model" in a
                else a
                for a in (row.attempts or [])
            ]
        db.flush()
        summary = run_verification_summary(db, run)
        assert [summary.primary_model, summary.verifier_1_model, summary.verifier_2_model] == routed
        assert summary.stage2_status == "verified_dual"
        assert summary.verifier_1_passed == summary.verifier_1_total == 1
        assert summary.verifier_2_passed == summary.verifier_2_total == 1
