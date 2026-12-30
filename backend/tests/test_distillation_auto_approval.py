import json
import os

import pytest
from native_adp_helpers import REVIEW, data
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import _seed_user
from test_chat_runs import BODY, events
from test_chat_runs import setup as setup_chat
from test_chat_sessions import chat as chat
from test_document_snapshots import kb as kb
from test_native_knowledge_topics import sources as sources
from test_postgres_projects import pg as pg
from test_semantic_pipeline import Local, prepare
from test_snapshot_approval import QUEUE
from test_sql_variant_integration import DOCUMENT, FIELD_LABELS, propose, setup_release
from test_stage2_semantic_v2 import Gateway
from test_synthesis_checkpoints import dispatch
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.config import Settings
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation import investigation
from semantica_agent.modules.distillation.feedback import Feedback
from semantica_agent.modules.distillation.models import (
    DistillationDecision,
    DistillationProposal,
    DistillationRevision,
)
from semantica_agent.modules.distillation.semantic_pipeline import analyze
from semantica_agent.modules.distillation.usecases import (
    CreateProposalRequest,
    EvidenceAnchorInput,
    _has_uncommitted_path_overlap,
    _maybe_auto_approve_in_session,
    _revision_digest,
    manifest_digest,
    manifest_version,
)
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.models import ZoneCCommitRun, ZoneCFile


def test_distillation_manual_approval_defaults_and_environment_override(monkeypatch):
    monkeypatch.delenv("SEMANTICA_DISTILLATION_REQUIRE_MANUAL_APPROVAL", raising=False)
    assert Settings().distillation_require_manual_approval is False
    monkeypatch.setenv("SEMANTICA_DISTILLATION_REQUIRE_MANUAL_APPROVAL", "true")
    assert Settings().distillation_require_manual_approval is True


def test_migrated_settings_factory_defaults_to_manual_and_can_disable(
    migrated_settings_factory,
):
    settings, _ = migrated_settings_factory()
    assert settings.distillation_require_manual_approval is True
    disabled, _ = migrated_settings_factory(
        db_name="disabled.sqlite3", distillation_require_manual_approval=False
    )
    assert disabled.distillation_require_manual_approval is False


@pytest.mark.parametrize(
    "raw, commit_run",
    [
        (None, False),
        ("{}", False),
        ("[{}]", False),
        ('[{"file_path": 7}]', False),
        ('[{"file_path": " "}]', False),
        ('[{"file_path": "../air.ontology.yaml"}]', False),
        ('["ontology/air.ontology.yaml", null]', True),
        ("[broken", True),
    ],
)
def test_unverifiable_peer_paths_are_not_empty(raw, commit_run):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation.usecases import strict_revision_paths

    if not commit_run and raw is not None:
        raw = DistillationRevision(files_json=raw, base_commits_json="{}")
    with pytest.raises(AppError) as error:
        strict_revision_paths(raw, commit_run=commit_run)
    assert error.value.code == "OVERLAP_CHECK_UNAVAILABLE"


def setup(kb, count=1):
    """Publish real S04 receipts before discovering the S16 target."""
    from test_document_snapshots import confirm
    from test_evidence_sources import scope
    from test_stage1_semantic_v2 import ZONE
    from test_stage1_semantic_v2 import Gateway as ExtractionGateway

    from semantica_agent.modules.distillation.evidence_ledger import discover
    from semantica_agent.modules.operations.models import PlatformModelConfig

    client, settings = kb
    engine = client.app.state.engine
    settings.stage1_verification_protocol = settings.stage2_verification_protocol = "semantic_v2"
    with Session(engine) as db, db.begin():
        cfg = db.get(PlatformModelConfig, "default")
        cfg.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            cfg.default_verify_model
        ]
    gateway = ExtractionGateway()
    gateway.changes = dict(normalized_term="有效订单", business_domain="运营订单")
    client.app.state.zone_a_migration_client = gateway
    for i in range(count):
        text = "有效订单需已出票且非测试单。".encode()
        upload = data(
            client.post(
                ZONE + "/documents", files=[("files", (f"rules{i}.md", text, "text/markdown"))]
            )
        )["items"][0]
        task = data(client.post(f"{ZONE}/migration-tasks/{upload['task_id']}/run"))
        assert task["stage"] == "staged_candidate", task
        confirm(client, settings, task)
    assert len({m for op, m, _ in gateway.calls if op.startswith("audit")}) == 2
    return engine, settings, discover(**scope(client), target="有效订单", task_id="task")


def test_migration_auto_approves_ontology_and_commits_to_zone_c(kb):
    client, settings = kb
    settings.distillation_require_manual_approval = False
    engine, _, run = setup(kb, 1)
    job = dispatch(client, run, "auto-ontology")
    result = analyze(engine, settings, run.run_id, client=Gateway(), job=job)
    assert result.proposal_id and result.revision == 1
    item = data(client.get(f"{QUEUE}/items/{result.proposal_id}"))
    assert item["status"] == "approved"
    assert item["commit_status"] == "queued"
    assert item["commit_job_id"]
    assert item["summary"] == "跨篇迁移，已自动通过"
    assert len(item["decisions"]) == 1
    assert item["decisions"][0]["action"] == "approve"
    assert item["decisions"][0]["comment"] == "按配置策略自动通过。"
    with create_session_factory(engine)() as db:
        commit_job = db.get(BackgroundJob, item["commit_job_id"])
        assert commit_job is not None
        assert commit_job.kind == "zone_c_commit"
        assert commit_job.state == "pending_dispatch"
        commit_run = db.scalar(
            select(ZoneCCommitRun).where(ZoneCCommitRun.proposal_id == result.proposal_id)
        )
        assert commit_run is not None
        assert commit_run.status == "queued"
        assert commit_run.committed_by_user_id is None
    assert run_claimed_job(engine, item["commit_job_id"], settings=settings) == "succeeded"
    committed = data(client.get(f"{QUEUE}/items/{result.proposal_id}"))
    assert committed["committed_sha"] and committed["build_job_id"]
    with create_session_factory(engine)() as db:
        zone_c_files = list(db.scalars(select(ZoneCFile)))
        assert len(zone_c_files) == 1
        assert zone_c_files[0].file_path.startswith("ontology/")
        from semantica_agent.modules.semantics.models import ZoneCEntity

        entities = list(db.scalars(select(ZoneCEntity)))
        rule_entities = [e for e in entities if e.entity_kind == "rule"]
        assert len(rule_entities) == 1
        assert rule_entities[0].sub_type is None
        saved_scope = json.loads(rule_entities[0].payload_json)["scope"]
        assert "运营订单" in saved_scope
        concept_entities = [e for e in entities if e.entity_kind == "concept"]
        assert len(concept_entities) == 1
        assert concept_entities[0].sub_type == "ValueType"


def test_entity_sub_type_avoids_rule_scope_overflow():
    import pytest
    from pydantic import ValidationError

    from semantica_agent.modules.semantics.native import JoinData, Segment
    from semantica_agent.modules.semantics.usecases import _entity_sub_type

    long_scope = "业务域 · 核心指标 · 适用范围超过三十二个字符的完整规则作用域说明"
    assert len(long_scope) > 32
    assert _entity_sub_type("rule", {"scope": long_scope}) is None
    assert _entity_sub_type("pending_metric", {"scope": long_scope}) == "pending_binding"
    assert _entity_sub_type("concept", {"type": "ValueType"}) == "ValueType"
    assert _entity_sub_type("metric", {"scope": "dataset"}) == "dataset"
    assert _entity_sub_type("scenario", {"scope": long_scope}) is None

    with pytest.raises(ValidationError):
        Segment(
            ref="segment:domain__" + "a" * 160,
            display_name="长段",
            dataset="orders",
            filter_predicate="status = 'ok'",
        )
    with pytest.raises(ValidationError):
        JoinData(
            schema_version=1,
            ref="join:domain__" + "a" * 160,
            is_default_join=True,
        )


def _setup_empty_grain_warehouse_release(warehouse, sources, document):
    return setup_release(warehouse, document=document + FIELD_LABELS, grain="")


def _verified_variant(warehouse, context, task, formula=None):
    # The shared SQL fixture starts directly at MERGED. Record independent verification
    # for this positive path, just as semantic_pipeline does before materialization.
    from test_sql_variant_integration import FORMULA, materialize, merged_run

    from semantica_agent.modules.distillation.evidence_ledger import Decision, Evidence

    client, _, factory, _ = warehouse
    with factory.begin() as db:
        run = merged_run(db, context, task, formula or FORMULA)
        for item in db.scalars(select(Evidence).filter_by(run_id=run.run_id)):
            db.add(
                Decision(
                    run_id=run.run_id,
                    fingerprint=item.fingerprint,
                    version=run.version,
                    user_id=run.user_id,
                    status="VERIFIED",
                    reason="独立核验一致",
                    rules=[dict(r, status="VERIFIED") for r in item.rules],
                )
            )
        run.version += 1
        db.flush()
        materialize(db, run, settings=client.app.state.settings, user_id=run.user_id)
        assert run.proposal_id, run.blocker
        pid = run.proposal_id
    return data(client.get(f"{REVIEW}/items/{pid}"))


def _semantic_amount_release(warehouse):
    from test_sql_variant_integration import TABLE
    from test_stage1_semantic_v2 import Gateway as ExtractionGateway

    from semantica_agent.modules.distillation.evidence_ledger import discover
    from semantica_agent.modules.operations.models import PlatformModelConfig

    class AmountExtraction(ExtractionGateway):
        def extract(self, spans, stage):
            response = super().extract(spans, stage)
            for mention in response["mentions"]:
                if "Category" in mention["summary_claim"]:
                    mention.update(normalized_term="有效订单", business_domain="运营订单")
            return response

    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.stage1_verification_protocol = settings.stage2_verification_protocol = "semantic_v2"
    with factory.begin() as db:
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            config.default_verify_model
        ]
    client.app.state.zone_a_migration_client = AmountExtraction()
    document = (
        "有效订单需已出票且非测试单。每笔有效订单按业务范围汇总 SUM(Amount)，"
        f"来自 {TABLE}，主键 EventID。"
        "固定 Category = 'A'，探索 Category = 'B'，示例 Category = 'C'。"
    )
    frozen, user, _ = setup_release(warehouse, document=document, formula="")
    engine = client.app.state.engine
    run = discover(
        engine, settings, user_id=user, task_id="auto-metric", frozen=frozen, target="有效订单"
    )
    return engine, settings, factory, user, run


@pytest.mark.parametrize("legacy", [False, True], ids=["dual", "legacy_requires_review"])
def test_migration_auto_approves_verified_metric(warehouse, sources, legacy):
    from test_native_knowledge_topics import decide
    from test_stage2_semantic_v2 import _amount_release, _AmountGateway

    from semantica_agent.modules.distillation.evidence_ledger import Run
    from semantica_agent.modules.distillation.synthesis_draft import materialize

    if legacy:
        engine, settings, factory, user, run = _amount_release(
            warehouse, "auto-metric", "每笔有效订单按业务范围汇总"
        )
    else:
        engine, settings, factory, user, run = _semantic_amount_release(warehouse)
    settings.distillation_require_manual_approval = False
    gateway = _AmountGateway(("FILTER", "REQUIRED", "Category = 'A'"))
    done = analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "merged", done.blocker
    with factory.begin() as db:
        live = db.get(Run, done.run_id)
        materialize(db, live, settings=settings, user_id=user)
        pid = live.proposal_id
    item = data(warehouse[0].get(f"{REVIEW}/items/{pid}"))
    if legacy:
        assert item["status"] == "pending_review" and item["commit_job_id"] is None
        data(decide(warehouse[0], item))
        item = data(warehouse[0].get(f"{REVIEW}/items/{pid}"))
    assert item["status"] == "approved" and item["commit_status"] == "queued"
    assert run_claimed_job(engine, item["commit_job_id"], settings=settings) == "succeeded"
    with factory() as db:
        assert any(
            f.file_path.startswith("semantic_models/") for f in db.scalars(select(ZoneCFile))
        )


def test_sql_variant_without_model_receipts_requires_review(warehouse, sources):
    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False
    no_grain_doc = DOCUMENT.split("## 物理粒度")[0]
    context = _setup_empty_grain_warehouse_release(warehouse, sources, no_grain_doc)
    item = _verified_variant(warehouse, context, task="auto-variant")
    assert item["status"] == "pending_review"
    assert not item["decisions"] and item["commit_job_id"] is None


def test_manual_mode_blocks_auto_approval_without_a_business_topic(warehouse, sources):
    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    assert settings.distillation_require_manual_approval is True
    # Default and example filters now require an explanation topic, even when pending.
    no_grain_doc = DOCUMENT.split("## WHERE 过滤条件")[0]
    context = _setup_empty_grain_warehouse_release(warehouse, sources, no_grain_doc)
    item = propose(warehouse, context, task="manual-variant")
    assert item["status"] == "pending_review"
    assert item["commit_job_id"] is None
    with factory() as db:
        assert db.scalar(select(ZoneCCommitRun)) is None
    resp = client.post(
        f"{REVIEW}/items/{item['proposal_id']}/decide",
        json=dict(
            action="approve",
            expected_revision=item["current_revision"],
            expected_manifest_sha256=item["manifest_sha256"],
            expected_evidence_sha256=item["evidence_sha256"],
            comment="",
        ),
    )
    assert not item["impact_summary"].get("topic_evidence")
    assert data(resp)["status"] == "approved"


def test_auto_approval_keeps_blocked_manual_and_overlapping_proposals_pending(warehouse, sources):
    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False
    from test_sql_variant_integration import merged_run

    from semantica_agent.modules.distillation.synthesis_draft import materialize

    invalid_grain_doc = DOCUMENT.replace("- EventID", "按订单汇总")
    context = _setup_empty_grain_warehouse_release(warehouse, sources, invalid_grain_doc)
    with factory.begin() as db:
        run = merged_run(db, context, "blocked-variant")
        materialize(db, run, settings=settings, user_id=run.user_id)
        assert run.phase == "blocked"
        assert run.proposal_id is None
        assert run.blocker_kind in ("evidence", "conflict")
        assert run.blocker_code

    manual_doc = dict(
        version="0.3.0.dev0",
        name="manual_domain",
        ontology=[
            dict(
                concept="ManualConcept",
                type="ValueType",
                extends=["String"],
                description="手工概念",
                annotations=dict(
                    semantica=dict(
                        schema_version=1,
                        ref="concept:manual_domain__manual_concept",
                        display_name="手工概念",
                    )
                ),
            )
        ],
    )
    manual = data(
        client.post(
            f"{REVIEW}/proposals",
            json=dict(
                source="manual",
                title="手工草稿",
                summary="人工提交",
                files=[
                    dict(
                        file_path="ontology/manual_domain.ontology.yaml",
                        operation="create",
                        structured_doc=manual_doc,
                    )
                ],
                evidence_refs=["manual_ref"],
            ),
        )
    )
    assert manual["status"] == "pending_review"

    unassigned = data(
        client.post(
            f"{REVIEW}/proposals",
            json=dict(
                source="manual",
                title="待归属指标",
                unassigned_metric=dict(
                    ref="metric:manual_domain__pending_m",
                    display_name="待归属指标",
                    business_formula="收入 - 成本",
                    pending_reason="尚无归属本体",
                ),
                evidence_refs=["ev_unassigned"],
            ),
        )
    )
    assert unassigned["status"] == "pending_review"

    with factory() as db:
        project = db.get(Project, "proj_dw")
        p1 = db.get(DistillationProposal, manual["proposal_id"])
        p1.source = "migration"
        p1.status = "approved"
        p1.approved_revision = 1
        p1.commit_status = "queued"
        p1.committed_sha = None
        db.flush()
        assert _has_uncommitted_path_overlap(
            db,
            project_id=project.project_id,
            exclude_proposal_id="prop_other",
            candidate_paths={"ontology/manual_domain.ontology.yaml"},
        )
        p1.commit_status = "evidence_only"
        db.flush()
        assert not _has_uncommitted_path_overlap(
            db,
            project_id=project.project_id,
            exclude_proposal_id="prop_other",
            candidate_paths={"ontology/manual_domain.ontology.yaml"},
        )
        db.rollback()


def test_auto_approval_savepoint_rollback_and_strict_eligibility_gates(kb, monkeypatch):
    client, settings = kb
    settings.distillation_require_manual_approval = False
    engine, _, run = setup(kb, 1)
    settings.distillation_require_manual_approval = True
    job = dispatch(client, run, "manual-first")
    result = analyze(engine, settings, run.run_id, client=Gateway(), job=job)
    pid = result.proposal_id
    settings.distillation_require_manual_approval = False

    with create_session_factory(engine).begin() as db:
        proposal = db.get(DistillationProposal, pid)
        rev = db.scalar(
            select(DistillationRevision).where(
                DistillationRevision.proposal_id == pid,
                DistillationRevision.revision == 1,
            )
        )
        rev.pending_items_json = json.dumps(
            [
                dict(
                    item_id="pnd_advisory",
                    target_ref="rule:demo__advisory",
                    description="非必填提示",
                    required=False,
                    status="UNRESOLVED",
                )
            ]
        )
        db.flush()
        project = db.get(Project, proposal.project_id)
        actor = resolve_job_actor(db, user_id=run.user_id, job_id=run.run_id)
        assert not _maybe_auto_approve_in_session(
            db,
            project=project,
            actor=actor,
            proposal_id=pid,
            request_id="req-advisory",
            settings=settings,
            ts=_utc_now(),
        )
        assert proposal.status == "pending_review"
        rev.pending_items_json = "[]"
        db.flush()

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.distillation import usecases

    original_recheck = usecases._recheck_dependencies

    def boom(*args, **kwargs):
        raise AppError(status_code=409, code="BASE_COMMIT_STALE", message="simulated stale")

    monkeypatch.setattr(usecases, "_recheck_dependencies", boom)
    with create_session_factory(engine).begin() as db:
        proposal = db.get(DistillationProposal, pid)
        project = db.get(Project, proposal.project_id)
        actor = resolve_job_actor(db, user_id=run.user_id, job_id=run.run_id)
        assert not _maybe_auto_approve_in_session(
            db,
            project=project,
            actor=actor,
            proposal_id=pid,
            request_id="req-rollback",
            settings=settings,
            ts=_utc_now(),
        )
        assert proposal.status == "pending_review"
        assert proposal.commit_job_id is None
        assert db.scalar(select(DistillationDecision)) is None
        assert db.scalar(select(ZoneCCommitRun)) is None
        assert db.scalar(select(BackgroundJob).where(BackgroundJob.kind == "zone_c_commit")) is None
    monkeypatch.setattr(usecases, "_recheck_dependencies", original_recheck)


def test_feedback_worker_keeps_admin_and_chat_only_corrections_pending(chat, monkeypatch):
    from test_chat_sessions import API, KB
    from test_personal_model_pool import KEY, PERSONAL_LITELLM_SECRET, SYNC

    from semantica_agent.modules.documents.models import ZoneADocumentVersion

    client, _, path = setup_chat(chat)
    settings = chat[1]
    settings.distillation_require_manual_approval = False
    engine = client.app.state.engine
    with Session(engine) as db:
        doc_ver = db.scalar(
            select(ZoneADocumentVersion).where(ZoneADocumentVersion.project_id == "kb_gamma")
        )
        assert doc_ver is not None
        doc_id, version_id = doc_ver.doc_id, doc_ver.version_id

    def run_correction_for(headers, session_path, file_stem, concept_name):
        msgs = events(client.post(session_path + "/messages", json=BODY, headers=headers))
        payload = dict(
            message_id=msgs[0]["message_id"],
            reason=f"口径补全-{file_stem}",
            expected_definition=f"排除退票-{file_stem}",
        )
        key = data(client.post(session_path + "/corrections", json=payload, headers=headers))[
            "item_id"
        ]
        anchor = EvidenceAnchorInput(
            source_type="zone_a",
            doc_id=doc_id,
            version_id=version_id,
            target_ref="orders.md",
            excerpt="初版",
        )

        def generate(engine, settings, **kwargs):
            concept = dict(
                concept=concept_name,
                type="ValueType",
                extends=["String"],
                description="已出票",
                annotations=dict(
                    semantica=dict(
                        schema_version=1,
                        ref=f"concept:{file_stem}__{concept_name.lower()}",
                        display_name=concept_name,
                    )
                ),
            )
            draft = CreateProposalRequest(
                source="correction",
                title=concept_name,
                evidence_items=[anchor],
                evidence_refs=[key],
                files=[
                    dict(
                        file_path=f"ontology/{file_stem}.ontology.yaml",
                        operation="create",
                        structured_doc=dict(
                            version="0.3.0.dev0",
                            name=file_stem,
                            ontology=[concept],
                        ),
                    )
                ],
            )
            return investigation.InvestigationResult("RESOLVED", evidence=[anchor], proposal=draft)

        monkeypatch.setattr(investigation, "investigate", generate)
        with Session(engine) as db:
            job_id = db.get(Feedback, key).job_id
        assert run_claimed_job(engine, job_id, settings=settings) == "succeeded"
        with Session(engine) as db:
            pid = db.get(Feedback, key).details["proposal_id"]
            proposal = db.get(DistillationProposal, pid)
            return proposal.status, proposal.commit_job_id

    admin_status, admin_job = run_correction_for(None, path, "auto_fb_admin", "AutoOrder")
    # D1 requires human review of correction claims, including administrators' claims.
    assert admin_status == "pending_review" and admin_job is None

    chat_only_headers = _seed_user(
        settings, user_id="chat_only_u", username="chat_only_u", role_id="user"
    )
    assert client.put(
        "/api/v1/projects/kb_gamma/members",
        json=dict(expected_version=1, members=[dict(user_id="chat_only_u", role_id="user")]),
    ).is_success
    assert (
        client.put(
            KEY, json={"api_key": PERSONAL_LITELLM_SECRET}, headers=chat_only_headers
        ).status_code
        == 200
    )
    assert client.post(SYNC, headers=chat_only_headers).status_code == 200
    session_id = data(
        client.post(API, json=dict(KB, title="viewer-chat"), headers=chat_only_headers)
    )["session_id"]
    viewer_path = f"{API}/{session_id}"
    viewer_status, viewer_job = run_correction_for(
        chat_only_headers, viewer_path, "auto_fb_viewer", "ViewerOrder"
    )
    assert viewer_status == "pending_review" and viewer_job is None


def test_unrenderable_case_filter_stops_before_approval(warehouse, sources):
    from test_sql_variant_integration import FILTER, materialize, merged_run

    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False
    extra = "| CASE WHEN category = 'A' THEN 'X' ELSE 'Y' END = 'X' | 业务筛选(不固定) |"
    formula = "SUM(CASE WHEN category IN ('A') AND '是' = '是' THEN amount ELSE 0 END)"
    doc = DOCUMENT.replace(FILTER, f"{FILTER}\n{extra}") + FIELD_LABELS
    context = setup_release(warehouse, document=doc, formula=formula)
    with factory.begin() as db:
        run = merged_run(db, context, formula=formula)
        materialize(db, run, settings=settings, user_id=run.user_id)
        assert run.blocker_code == "FILTER_UNCOVERED" and not run.proposal_id


@pytest.mark.parametrize(
    "kind",
    ["missing_table", "missing_formula_column", "exploratory_and_literal_admitted"],
)
def test_variants_without_model_receipts_require_manual_approval_to_commit(
    warehouse, sources, kind
):
    from test_sql_variant_integration import FILTER, FORMULA, TABLE

    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False
    base_doc = DOCUMENT + FIELD_LABELS
    formula = FORMULA
    if kind == "missing_table":
        doc = base_doc.replace(TABLE, "hive.demo.missing_events").replace(
            "demo.events", "demo.missing_events"
        )
    elif kind == "missing_formula_column":
        formula = FORMULA.replace("amount", "missing_amount")
        doc = base_doc.replace("Amount", "MissingAmount")
    else:
        formula = "SUM(CASE WHEN category IN ('A') AND '是' = '是' THEN amount ELSE 0 END)"
        extra = "| Amount > 10 | 业务筛选(不固定) |"
        doc = base_doc.replace(FILTER, f"{FILTER}\n{extra}")

    context = setup_release(warehouse, document=doc, formula=formula)
    item = _verified_variant(warehouse, context, task=f"auto-{kind}", formula=formula)
    from test_native_knowledge_topics import decide

    assert item["status"] == "pending_review" and item["commit_job_id"] is None
    data(decide(client, item))
    item = data(client.get(f"{REVIEW}/items/{item['proposal_id']}"))
    assert item["status"] == "approved" and item["commit_status"] == "queued"
    assert not item["impact_summary"].get("review_only_blocker")
    assert run_claimed_job(client.app.state.engine, item["commit_job_id"], settings=settings) == (
        "succeeded"
    )
    with factory() as db:
        paths = sorted(row.file_path for row in db.scalars(select(ZoneCFile)))
        if kind == "exploratory_and_literal_admitted":
            assert any(p.startswith("semantic_models/") for p in paths)
        else:
            assert any(p.startswith("ontology/") for p in paths)
            assert any(p.startswith("knowledge/") for p in paths)
            assert item["impact_summary"]["topic_evidence"]
            assert not any(p.startswith("semantic_models/") for p in paths)


@pytest.mark.parametrize(
    "problem",
    [
        "s04_failed",
        "s04_no_plan",
        "s04_manifest",
        "s04_no_call",
        "s04_call_model",
        "s04_cross",
        "lost_group",
        "lost_one_group",
        "inactive_group",
        "request_empty",
        "request_tampered",
        "request_unsent",
        "request_failed",
        "request_minimal",
        "s04_quorum",
        "s04_duplicate",
        "s04_missing_vote",
        "s04_digest",
        "s04_stale",
        "s04_wrong_span",
        "s04_old_protocol",
        "s04_no_receipt",
        "s04_unreadable",
        "s04_quarantined_sources",
        "s04_pending_verification_items",
        "s04_business_questions",
        "s04_verification_diffs",
        "s04_rejected",
        "changed_retry_model",
        "missing_rules",
        "missing_models",
        "repair_missing_vote",
        "reduction_disagreement",
        "equivalent_fingerprint",
        "missing_verification",
        "missing_second_vote",
        "missing_reduce_vote",
        "wrong_candidate",
        "missing_first_inventory",
        "duplicate_model",
        "invalid_vote",
        "blocking_vote",
        "different_rule",
        "prior_conflict",
        "pending_manual",
        "corrupt_peer",
        "empty_peer",
        "swapped_peer",
        "review_only_peer",
    ],
)
def test_only_independently_verified_uncontested_migration_can_auto_approve(
    kb, problem, monkeypatch
):
    from semantica_agent.modules.distillation import migration_verification as verification_policy
    from semantica_agent.modules.distillation.evidence_ledger import Decision, Run
    from semantica_agent.modules.distillation.evolution_policy import verified_migration
    from semantica_agent.modules.distillation.synthesis_records import BatchRecord, digest
    from semantica_agent.modules.documents.models import ZoneAMigrationTask
    from semantica_agent.modules.documents.snapshots import (
        semantic_receipt_digest,
        verified_payload,
    )

    class RepairGateway(Gateway):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "core_definitions" in result:
                self.mutation = None
            return result

    client, settings = kb
    multiple = (
        problem
        in (
            "review_only_peer",
            "missing_reduce_vote",
            "reduction_disagreement",
            "equivalent_fingerprint",
        )
        or problem.startswith("s04_")
        or problem.endswith("_group")
    )
    engine, _, run = setup(kb, 4 if problem == "lost_one_group" else 2 if multiple else 1)
    job = dispatch(client, run, "verify-auto")
    gateway = Gateway("EQUIVALENT" if problem == "equivalent_fingerprint" else "COMPLEMENTARY")
    if problem == "lost_one_group":

        class TwoGroups(Gateway):
            def respond(self, **kwargs):
                response = super().respond(**kwargs)
                for i, claim in enumerate(response.get("core_definitions", [])):
                    claim["rule"]["applicable_scope"] = ("线上", "线下")[i // 2]
                    claim["rule"]["assertion"] = (
                        "出票且非测试的订单有效",
                        "有效订单指排除测试单后的出票订单",
                    )[i % 2]
                return response

        gateway = TwoGroups("COMPLEMENTARY")
    if problem == "repair_missing_vote":
        gateway = RepairGateway(mutation="exception")
    result = analyze(engine, settings, run.run_id, client=gateway, job=job)
    pid = result.proposal_id
    original = data(client.get(f"{QUEUE}/items/{pid}"))
    if problem == "pending_manual" or problem.endswith("_peer"):
        files = [
            dict(
                file_path=f["file_path"],
                operation=f["operation"],
                yaml_content=f["yaml_content"].replace("运营订单", "其他订单"),
            )
            for f in original["files"]
        ]
        duplicate = data(
            client.post(
                f"{QUEUE}/proposals", json=dict(source="manual", title="人工核对", files=files)
            )
        )
        assert duplicate["proposal_id"] != pid
    with create_session_factory(engine).begin() as db:
        if problem != "equivalent_fingerprint":
            revision = db.scalars(select(DistillationRevision).filter_by(proposal_id=pid)).one()
            assert verified_migration(db, revision, set())
        if problem.endswith("_peer"):
            peer = db.scalar(
                select(DistillationRevision).filter_by(proposal_id=duplicate["proposal_id"])
            )
            if problem == "swapped_peer":
                (entry,) = json.loads(peer.files_json)
                swapped = "ontology/air.ontology.yaml"
                peer.files_json = json.dumps([dict(entry, file_path=swapped)])
                peer.base_commits_json = json.dumps({swapped: entry["base_commit"]})
            elif problem == "review_only_peer":
                peer.files_json, peer.base_commits_json = "[]", "{}"
                peer.manifest_version = manifest_version([])
                peer.manifest_sha256 = manifest_digest([])
                impact = dict(changed_keys=[], review_only_blocker=True)
                peer.impact_summary_json = json.dumps(impact)
                peer.evidence_sha256 = _revision_digest(peer, impact)
            else:
                peer.files_json = "[]" if problem == "empty_peer" else "[broken"
        elif problem.startswith("s04_"):
            first, task = db.scalars(
                select(ZoneAMigrationTask).order_by(ZoneAMigrationTask.created_at)
            )
            assert first.task_id != task.task_id
            payload = json.loads(task.verification_payload_json)
            audit = payload["semantic_audit"]
            original_digest = semantic_receipt_digest(audit)
            if problem == "s04_failed":
                task.status = "failed"
            elif problem == "s04_no_plan":
                task.batch_plan_sha256 = None
            elif problem == "s04_manifest":
                task.candidate_manifest_sha256 = "0" * 64
            elif problem == "s04_cross":
                audit["verifier_verdicts"]["verifier_1"]["doc_cross_piece"] = dict(verdict="PASS")
            elif problem in ("s04_no_call", "s04_call_model"):
                from semantica_agent.modules.documents.models import ZoneAMigrationCall

                call = db.scalars(
                    select(ZoneAMigrationCall)
                    .filter_by(task_id=task.task_id, role="verifier_2")
                    .where(ZoneAMigrationCall.stage.startswith("audit"))
                ).one()
                if problem == "s04_no_call":
                    db.delete(call)
                else:
                    call.model_name = "other"
                db.flush()
            elif problem == "s04_quorum":
                audit["quorum_required"] = 1
            elif problem == "s04_duplicate":
                audit["verifier_models"][1] = audit["verifier_models"][0]
                task.verify_model = ",".join(audit["verifier_models"])
            elif problem == "s04_missing_vote":
                audit["verifier_verdicts"]["verifier_2"].clear()
            elif problem == "s04_rejected":
                next(iter(audit["verifier_verdicts"]["verifier_1"].values()))["verdict"] = (
                    "FAIL_BLOCKING"
                )
            elif problem == "s04_wrong_span":
                audit["source_coverage"][0]["start_line"] += 1
            elif problem == "s04_stale":
                task.stale_ignored = True
            elif problem == "s04_old_protocol":
                audit["protocol"] = "stage1-semantic-v2"
            elif problem == "s04_digest":
                audit["policy_digest"] = "tampered"
            elif problem == "s04_unreadable":
                from semantica_agent.modules.documents import snapshots

                def unavailable(*args):
                    raise OSError("snapshot unavailable")

                monkeypatch.setattr(snapshots, "read_snapshot", unavailable)
            elif problem != "s04_no_receipt":
                payload[problem.removeprefix("s04_")] = [
                    dict(source_id=audit["source_coverage"][0]["source_id"])
                ]
            task.verification_payload_json = json.dumps(payload)

            def snapshot(*args):
                value = verified_payload(*args)
                if value["task_id"] == task.task_id:
                    if problem == "s04_no_receipt":
                        del value["semantic_audit_receipt_sha256"]
                    else:
                        # Isolate semantic checks from the digest check.
                        value["semantic_audit_receipt_sha256"] = semantic_receipt_digest(audit)
                        value["verify_model"] = task.verify_model
                return value

            if problem == "s04_no_receipt" or (
                problem != "s04_digest" and semantic_receipt_digest(audit) != original_digest
            ):
                monkeypatch.setattr(verification_policy, "verified_payload", snapshot)
            assert not verified_migration(db, revision, set())
        elif problem.endswith("_group"):
            records = list(
                db.scalars(
                    select(BatchRecord).where(
                        BatchRecord.stage.in_(["reduce", "red_audit_1", "red_audit_2"])
                    )
                )
            )
            assert len(records) == (6 if problem == "lost_one_group" else 3)
            for record in records:
                if record.group_digest == records[0].group_digest:
                    if problem == "inactive_group":
                        record.state = "rejected"
                    else:
                        db.delete(record)
            db.flush()
            assert not verified_migration(db, revision, set())
        elif problem.startswith("request_"):
            record = db.scalars(select(BatchRecord).filter_by(stage="audit_2")).one()
            if problem == "request_empty":
                record.request_ids = []
            elif problem == "request_minimal":
                record.request_ids = []
                record.attempts = [dict(model=record.attempts[-1]["model"])]
            else:
                patch = {
                    "request_tampered": dict(request_id="other"),
                    "request_unsent": dict(fenced_dispatch=False),
                    "request_failed": dict(outcome="terminal_invalid"),
                }[problem]
                record.attempts = [dict(record.attempts[-1], **patch)]
            db.flush()
            assert not verified_migration(db, revision, set())
        elif problem in ("missing_models", "missing_rules"):
            live = db.get(Run, run.run_id)
            live.config = {
                k: v for k, v in live.config.items() if k != problem.removeprefix("missing_")
            }
        elif problem == "equivalent_fingerprint":
            assert (
                db.scalar(select(BatchRecord).filter_by(stage="reduce")).result["relations"][0][
                    "relation"
                ]
                == "EQUIVALENT"
            )
        elif problem == "duplicate_model":
            live = db.get(Run, run.run_id)
            models = live.config["models"]
            live.config = dict(live.config, models=[models[0], models[1], models[1]])
        elif problem in {
            "missing_second_vote",
            "missing_first_inventory",
            "invalid_vote",
            "blocking_vote",
            "missing_reduce_vote",
            "wrong_candidate",
            "changed_retry_model",
            "repair_missing_vote",
            "reduction_disagreement",
        }:
            stage = {
                "missing_first_inventory": "inv_1",
                "missing_reduce_vote": "red_audit_2",
                "reduction_disagreement": "red_audit_1",
            }.get(problem, "audit_2")
            record = db.scalar(
                select(BatchRecord).filter_by(
                    run_id=run.run_id,
                    stage=stage,
                    state="verified",
                    repair_round=int(problem == "repair_missing_vote"),
                )
            )
            assert record is not None
            if problem == "changed_retry_model":
                record.attempts = [dict(record.attempts[0], model="other"), *record.attempts]
            elif problem == "reduction_disagreement":
                changed = json.loads(json.dumps(record.result))
                changed["relations"][0]["relation"] = "EQUIVALENT"
                record.result, record.checksum = changed, digest(changed)
            elif problem == "wrong_candidate":
                record.candidate_digest = "0" * 64
            elif problem == "invalid_vote":
                record.result = {}
            elif problem == "blocking_vote":
                from semantica_agent.semantic_audit.contracts import SemanticAuditResponse

                result = json.loads(json.dumps(record.result))
                result["verdicts"][0].update(
                    verdict="FAIL_BLOCKING",
                    defects=[dict(code="FORMULA_OR_UNIT_DRIFT", severity="SUBSTANTIVE")],
                )
                SemanticAuditResponse.model_validate(result)
                record.result = result
                record.checksum = digest(result)
            else:
                db.delete(record)
        elif problem != "pending_manual":
            verification = db.scalar(
                select(Decision).filter_by(run_id=run.run_id, status="VERIFIED")
            )
            assert verification is not None
            if problem == "missing_verification":
                db.delete(verification)
            elif problem == "different_rule":
                verification.rules = [
                    dict(link, fingerprint="0" * 64) for link in verification.rules
                ]
            else:
                verification.status = "CONFLICTED"
        proposal = db.get(DistillationProposal, pid)
        project = db.get(Project, proposal.project_id)
        actor = resolve_job_actor(db, user_id=run.user_id, job_id=run.run_id)
        settings.distillation_require_manual_approval = False
        approved = _maybe_auto_approve_in_session(
            db,
            project=project,
            actor=actor,
            proposal_id=pid,
            request_id=run.run_id,
            settings=settings,
            ts=_utc_now(),
        )
        if problem == "review_only_peer":
            assert approved and proposal.status == "approved"
        else:
            assert not approved
            assert proposal.status == "pending_review" and proposal.commit_job_id is None


def test_exact_manual_migration_aggregates_evidence_on_new_human_revision(kb):
    from test_review_batch import decision

    client, settings = kb
    engine, _, run = prepare(kb, 2)
    job = dispatch(client, run, "duplicate-migration")
    result = analyze(engine, settings, run.run_id, client=Local(), job=job)
    original = data(client.get(f"{QUEUE}/items/{result.proposal_id}"))
    (file,) = original["files"]

    def submit(yaml):
        return data(
            client.post(
                f"{QUEUE}/proposals",
                json=dict(
                    title="人工核对",
                    source="manual",
                    summary="与文档一致",
                    files=[
                        dict(
                            file_path=file["file_path"],
                            operation=file["operation"],
                            yaml_content=yaml,
                        )
                    ],
                    evidence_refs=["manual_ref"],
                ),
            )
        )

    merged = submit(file["yaml_content"])
    assert merged["proposal_id"] == original["proposal_id"]
    assert merged["current_revision"] == 2 and merged["status"] == "pending_review"
    assert merged["evidence_sha256"] != original["evidence_sha256"]
    assert merged["manifest_sha256"] == original["manifest_sha256"]
    assert merged["evidence_items"][:-1] == original["evidence_items"]
    manual = merged["evidence_items"][-1]
    assert manual["source_type"] == "manual" and manual["excerpt"] == "与文档一致"
    assert "manual_ref" in merged["evidence_refs"]
    assert {s["source_channel"] for s in merged["revision_sources"]} >= {"manual", "migration"}
    assert [s["source"] for s in merged["impact_summary"]["merged_sources"]] == [
        "migration",
        "manual",
    ]
    for source in ("manual", "migration"):
        items = data(client.get(f"{QUEUE}/items?source={source}"))["items"]
        assert [item["proposal_id"] for item in items] == [merged["proposal_id"]]
    url = f"{QUEUE}/items/{result.proposal_id}/decide"
    assert client.post(url, json=decision(original)).status_code == 409
    approved = data(client.post(url, json=decision(merged)))
    assert run_claimed_job(engine, approved["commit_job_id"], settings=settings) == "succeeded"


@pytest.mark.skipif(
    not os.environ.get("SEMANTICA_TEST_PG_BIN"),
    reason="PostgreSQL runtime test requires SEMANTICA_TEST_PG_BIN",
)
def test_postgres_runtime_filters_merged_revision_sources(pg):
    from native_air import ONTOLOGY, air_docs
    from sqlalchemy import text
    from test_project_pg import BASE, PAYLOAD

    from semantica_agent.modules.distillation.evolution import clustering
    from semantica_agent.modules.distillation.evolution_models import EvolutionRevisionSource

    client = pg[0]
    pid = "merged_queue"
    data(client.post(BASE, json=dict(PAYLOAD, id=pid)))
    queue = f"/api/v1/distillation/{pid}"
    file = dict(file_path=ONTOLOGY, operation="create", yaml_content=air_docs()[ONTOLOGY])
    item = data(client.post(queue + "/proposals", json=dict(title="机票", files=[file])))
    with Session(client.app.state.engine) as db, db.begin():
        assert db.scalar(text("select current_user")) == "semantica_runtime"
        assert db.scalar(
            text("select row_security_active('semantica_evolution.evolution_revision_sources')")
        )
        proposal = db.get(DistillationProposal, item["proposal_id"])
        proposal.source = "migration"
        clustering.authorize(db, pid, proposal.created_by_user_id)
        rev = db.scalar(select(DistillationRevision).filter_by(proposal_id=proposal.proposal_id))
        for source in ("manual", "gaps"):
            db.add(
                EvolutionRevisionSource(
                    id=source,
                    project_id=pid,
                    proposal_id=proposal.proposal_id,
                    revision_id=rev.revision_id,
                    source_type=source,
                    source_id=source,
                    source_version="1",
                    evidence_role="BUSINESS_DEFINITION",
                    frozen_at=_utc_now(),
                )
            )
    for source in ("manual", "gaps"):
        page = data(client.get(f"{queue}/items?source={source}"))
        assert page["total"] == 1
        (row,) = page["items"]
        assert row["source"] == "migration" and row["proposal_id"] == item["proposal_id"]


@pytest.mark.parametrize(
    "dimensions, expected",
    [
        ({"scope": "不同"}, "separate"),
        ({"effective_from": "2025-01-01"}, "separate"),
        ({"effective_to": "2026-01-01"}, "separate"),
        ({"scope": "运营订单"}, "merged"),
        ({"scope": "运营订单"}, "legacy"),
    ],
)
def test_manual_evidence_dimensions_and_merged_reset(kb, dimensions, expected):
    client, settings = kb
    engine, _, run = prepare(kb, 2)
    job = dispatch(client, run, "manual-dimensions")
    result = analyze(engine, settings, run.run_id, client=Local(), job=job)
    path = f"{QUEUE}/items/{result.proposal_id}"
    original = data(client.get(path))
    (file,) = original["files"]
    body = dict(
        title="人工核对",
        files=[{k: file[k] for k in ("file_path", "operation", "yaml_content")}],
        evidence_items=[dict(source_type="manual", excerpt="口径说明", **dimensions)],
    )
    item = data(client.post(f"{QUEUE}/proposals", json=body))
    if expected == "separate":
        assert item["proposal_id"] != result.proposal_id
        return
    assert item["proposal_id"] == result.proposal_id
    anchor = item["evidence_items"][-1]
    if expected == "legacy":
        with create_session_factory(engine).begin() as db:
            rev = db.scalar(
                select(DistillationRevision).filter_by(proposal_id=result.proposal_id, revision=2)
            )
            impact = json.loads(rev.impact_summary_json)
            del impact["merged_sources"][1]["source_id"]
            rev.impact_summary_json = json.dumps(impact)
            rev.evidence_sha256 = _revision_digest(rev, impact)
    reset = data(client.post(path + "/reset-draft", json=dict(expected_revision=2)))
    assert reset["current_revision"] == 3
    anchors = [] if expected == "legacy" else [anchor]
    assert reset["evidence_items"] == [*original["evidence_items"], *anchors]


def test_warehouse_migration_arrives_second_and_freezes_both_targets(warehouse, sources):
    from test_sql_variant_integration import _new_run, add_document

    from semantica_agent.modules.distillation.evolution_models import EvolutionRevisionSource
    from semantica_agent.modules.distillation.synthesis_draft import materialize

    client, _, factory, _ = warehouse
    definitions = {"订单": "订单是已提交的购买请求", "机票": "机票是乘机凭证"}
    frozen, user, version = setup_release(warehouse, "\n".join(definitions.values()), formula="")

    def migrate(db):
        runs = []
        for target, definition in definitions.items():
            run = _new_run(db, user, "shared", frozen, target=target)
            run.phase = "merged"
            add_document(db, run, version, extra=[("definition", definition, "rule")])
            runs.append(run)
        item = materialize(db, runs[0], settings=client.app.state.settings, user_id=user)
        return item, runs

    # Generate the exact single-file draft, then roll back so the manual draft arrives first.
    with factory() as db:
        draft, _ = migrate(db)
        (file,) = draft.model_dump()["files"]
        assert file["file_path"].startswith("ontology/")
        db.rollback()
    body = dict(
        title="人工核对", files=[{k: file[k] for k in ("file_path", "operation", "yaml_content")}]
    )
    manual = data(client.post(f"{REVIEW}/proposals", json=body))
    with factory.begin() as db:
        merged, runs = migrate(db)
        assert merged.proposal_id == manual["proposal_id"] and merged.current_revision == 2
        frozen_runs = db.scalars(
            select(EvolutionRevisionSource).filter_by(
                proposal_id=merged.proposal_id, source_type="migration"
            )
        )
        assert {r.source_id: r.source_version for r in frozen_runs} == {
            run.run_id: str(run.version) for run in runs
        }


def test_manual_metric_deprecation_delete_and_invalid_replacement(warehouse, monkeypatch):
    from unittest.mock import Mock

    import yaml
    from native_adp_helpers import MODEL, ZONE, build_release, native_files
    from native_adp_helpers import prepare as seed
    from test_review_batch import decision
    from test_zone_c_git_commit import reviewed as commit_files

    from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient

    client = warehouse[0]
    seed(warehouse)
    files = native_files()
    model_call = Mock(side_effect=AssertionError("Manual proposals must not call the LLM"))
    for method in ("call_semantic_stage", "call_protocol_stage"):
        monkeypatch.setattr(HttpPlatformDualModelClient, method, model_call)
    commit = commit_files(client, "proj_dw", {f["file_path"]: f["yaml_content"] for f in files})
    model_call.assert_not_called()
    release = build_release(client)
    catalog = data(client.get(f"{ZONE}/published"))
    assert catalog["release_id"] == release and catalog["commit_sha"] == commit["commit_sha"]
    assert any(item["file_path"] == MODEL for item in catalog["items"])
    model = yaml.safe_load(next(f["yaml_content"] for f in files if f["file_path"] == MODEL))
    dataset = model["datasets"][0]
    metric = dataset["metrics"][0]["nonportable_extensions"][0]["data"]
    ref = metric["ref"]
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False

    def submit():
        return client.post(
            f"{REVIEW}/proposals",
            json=dict(
                source="manual",
                title="旧口径下线",
                files=[dict(file_path=MODEL, operation="update", structured_doc=model)],
            ),
        )

    metric["deprecated"] = {"reason": "旧口径停用", "replacement_ref": ref}
    assert submit().status_code == 422
    metric["deprecated"].pop("replacement_ref")
    for action in ("deprecate", "delete"):
        if action == "delete":
            dataset.pop("metrics")
        proposal = data(submit())
        assert proposal["status"] == "pending_review"
        (plan,) = proposal["impact_summary"]["retirements"]
        assert plan["ref"] == ref and plan["action"] == action
        pid = proposal["proposal_id"]
        reviewed = data(client.post(f"{REVIEW}/items/{pid}/decide", json=decision(proposal)))
        assert (
            run_claimed_job(client.app.state.engine, reviewed["commit_job_id"], settings=settings)
            == "succeeded"
        )
        release = build_release(client)
        with warehouse[2]() as db:
            from semantica_agent.modules.builds.models import Build

            current = db.scalar(select(Build).filter_by(release_id=release))
            view = json.loads(current.manifest)
            assert ref not in view["metric_index"]["by_ref"]
            if action == "deprecate":
                assert view["quarantine"][ref] == ["已废弃：旧口径停用"]


def test_merge_dimensions_require_the_same_scope_domain_and_validity():
    from semantica_agent.modules.distillation.proposal_merge import _same_dimensions

    rule = dict(
        applicable_scope="运营订单",
        business_domain="机票",
        effective_from="2025-01-01",
        effective_to="2025-12-31",
    )
    fields = dict(
        scope=" 运营订单 ",
        domain_key="机票",
        effective_from="2025-01-01",
        effective_to="2025-12-31",
    )
    assert _same_dimensions(fields, rule)
    assert _same_dimensions(dict.fromkeys(fields, " "), {})
    for key in fields:
        assert not _same_dimensions(fields | {key: None}, rule)
        assert not _same_dimensions(fields | {key: "不同"}, rule)
    for key in rule:
        assert not _same_dimensions(fields, rule | {key: None})


@pytest.mark.parametrize(
    "difference", [None, "scope", "missing_scope", "domain", "from", "to", "claim"]
)
def test_same_diff_mcp_supplement_must_match_scope_and_receive_a_verdict(kb, difference):
    from test_review_batch import decision

    from semantica_agent.modules.distillation.evidence_ledger import Evidence
    from semantica_agent.modules.distillation.feedback import register
    from semantica_agent.modules.distillation.usecases import _register_draft

    client, settings = kb
    engine, _, run = prepare(kb, 2)
    job = dispatch(client, run, "matching-mcp")
    result = analyze(engine, settings, run.run_id, client=Local(), job=job)
    original = data(client.get(f"{QUEUE}/items/{result.proposal_id}"))
    (file,) = original["files"]
    with create_session_factory(engine).begin() as db:
        project = db.get(Project, run.project_id)
        rule = db.scalar(select(Evidence).filter_by(run_id=run.run_id)).rules[0]["rule"]
        row, receipt = register(
            db,
            project=project,
            uid=run.user_id,
            channel="gaps",
            ref="mcp_supp:42",
            release=run.frozen["release_id"],
            backend=run.frozen["backend"],
            question="有效订单定义",
            missing=["有效订单"],
            source_kind="mcp_supplement",
            contribution_kind="concept",
            expected="订单不计入有效订单" if difference == "claim" else rule["assertion"],
            scope_context={"missing_scope": None, "scope": "国际订单"}.get(difference, "运营订单"),
            domain_key=None if difference == "domain" else rule["business_domain"],
            effective_from="2025-01-01" if difference == "from" else rule.get("effective_from"),
            effective_to="2025-12-31" if difference == "to" else rule.get("effective_to"),
        )
        actor = resolve_job_actor(db, user_id=run.user_id, job_id=row.job_id)
        request = CreateProposalRequest(
            title="主动补充",
            source="gaps",
            files=[
                dict(
                    file_path=file["file_path"],
                    operation=file["operation"],
                    yaml_content=file["yaml_content"],
                )
            ],
            evidence_items=original["evidence_items"],
            evidence_refs=[row.item_id],
        )
        proposal = _register_draft(db, project, actor, request, row.job_id, _utc_now())
        row.details = dict(row.details, proposal_id=proposal.proposal_id)
        row.status = "RESOLVED"
        assert (proposal.proposal_id == result.proposal_id) == (difference is None)
        receipt_id = receipt.receipt_id
    path = f"{QUEUE}/items/{result.proposal_id}"
    merged = data(client.get(path))
    if difference:
        assert merged["current_revision"] == 1
        assert merged["evidence_sha256"] == original["evidence_sha256"]
        assert proposal.current_revision == 1 and proposal.status == "pending_review"
        assert proposal.personal_verification.remaining_count == 1
        return
    sources = {(s["source_channel"], s["source_id"]): s for s in merged["revision_sources"]}
    assert ("migration", run.run_id) in sources
    assert sources["gaps", receipt_id]["requires_personal_verification"]
    assert merged["status"] == "pending_review" and merged["current_revision"] == 2
    assert merged["personal_verification"]["remaining_count"] == 1
    assert (
        client.post(path + "/decide", json=decision(merged)).json()["code"]
        == "DISTILL_CONFLICT_UNRESOLVED"
    )
    verified = data(
        client.patch(
            path + "/draft",
            json=dict(
                expected_revision=2,
                resolution_ops=[
                    dict(
                        op="verify_correction",
                        conclusion="accepted",
                        source_refs=[receipt.receipt_id],
                    )
                ],
            ),
        )
    )
    approved = data(client.post(path + "/decide", json=decision(verified)))
    assert run_claimed_job(engine, approved["commit_job_id"], settings=settings) == "succeeded"


def test_manual_delete_existing_file_rechecks_dependencies_and_commits(kb):
    from test_commit_group_s07_v2 import draft
    from test_review_batch import decision

    client, settings = kb
    settings.distillation_require_manual_approval = False
    engine = client.app.state.engine
    initial = draft(client, "proj_kb", 2)
    path = initial["files"][0]["file_path"]

    def submit(item):
        approved = data(
            client.post(f"{QUEUE}/items/{item['proposal_id']}/decide", json=decision(item))
        )
        assert run_claimed_job(engine, approved["commit_job_id"], settings=settings) == "succeeded"

    submit(initial)
    deletion = dict(file_path=path, operation="delete")
    for body in (
        dict(source="gaps", title="不得自动删除", files=[deletion]),
        dict(title="禁止携带新内容", files=[dict(deletion, yaml_content="name: replacement")]),
    ):
        assert client.post(f"{QUEUE}/proposals", json=body).status_code == 422
    item = data(client.post(f"{QUEUE}/proposals", json=dict(title="移除旧本体", files=[deletion])))
    assert item["status"] == "pending_review"
    assert item["manifest_version"] == "v2"
    assert item["files"][0]["yaml_content"] == ""
    submit(item)
    with Session(engine) as db:
        assert not db.scalar(select(ZoneCFile).filter_by(project_id="proj_kb", file_path=path))


@pytest.mark.parametrize(
    "entry", [None, {}, {"model": None}, {"model": 1}, {"model": "  "}, {"model": " qwen-max "}]
)
def test_incomplete_model_settings_cannot_auto_approve(kb, entry):
    from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run
    from semantica_agent.modules.distillation.migration_verification import has_dual_verification

    engine, settings, run = setup(kb)
    analyze(engine, settings, run.run_id, client=Gateway(), job=dispatch(kb[0], run, "models"))
    with Session(engine) as db:
        live = db.get(Run, run.run_id)
        evidence = db.scalars(select(Evidence).filter_by(run_id=run.run_id, status="MERGED")).one()
        verified = {
            (run.run_id, evidence.fingerprint): {
                (link["fingerprint"], tuple(sorted(link["mention_ids"]))) for link in evidence.rules
            }
        }
        assert has_dual_verification(db, [live], verified)
        models = list(live.config["models"])
        if entry is None:
            models.pop()
        elif not entry:
            models[-1] = {k: v for k, v in models[-1].items() if k != "model"}
        else:
            models[-1] = dict(models[-1], **entry)
        live.config = dict(live.config, models=models)
        assert not has_dual_verification(db, [live], verified)
