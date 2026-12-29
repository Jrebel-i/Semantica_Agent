import json

import pytest
from native_adp_helpers import REVIEW, data
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import _seed_user
from test_chat_runs import BODY, events
from test_chat_runs import setup as setup_chat
from test_chat_sessions import chat as chat
from test_document_snapshots import kb as kb
from test_native_knowledge_topics import decide
from test_native_knowledge_topics import sources as sources
from test_semantic_pipeline import Local, prepare
from test_snapshot_approval import QUEUE
from test_sql_variant_integration import DOCUMENT, propose, setup_release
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


def test_migration_auto_approves_ontology_and_commits_to_zone_c(kb):
    client, settings = kb
    settings.distillation_require_manual_approval = False
    engine, _, run = prepare(kb, 2)
    job = dispatch(client, run, "auto-ontology")
    result = analyze(engine, settings, run.run_id, client=Local(), job=job)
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
    return setup_release(warehouse, document=document, grain="")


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
        pid = run.proposal_id
    return data(client.get(f"{REVIEW}/items/{pid}"))


def test_migration_auto_approves_sql_variant_and_topic_by_policy_and_commits(warehouse, sources):
    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False
    no_grain_doc = DOCUMENT.split("## 物理粒度")[0]
    context = _setup_empty_grain_warehouse_release(warehouse, sources, no_grain_doc)
    item = _verified_variant(warehouse, context, task="auto-variant")
    assert item["status"] == "approved"
    assert item["commit_status"] == "queued"
    assert item["summary"] == "跨篇迁移，已自动通过"
    assert item["decisions"][0]["comment"] == "按配置策略自动确认项目知识读者可见并自动通过。"
    assert run_claimed_job(client.app.state.engine, item["commit_job_id"], settings=settings) == (
        "succeeded"
    )
    with factory() as db:
        paths = sorted(row.file_path for row in db.scalars(select(ZoneCFile)))
        assert not any(p.startswith("semantic_models/") for p in paths)
        assert any(p.startswith("ontology/") for p in paths)
        assert any(p.startswith("knowledge/") and p.endswith(".md") for p in paths)


def test_manual_mode_blocks_auto_approval_and_requires_topic_disclosure(warehouse, sources):
    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    assert settings.distillation_require_manual_approval is True
    no_grain_doc = DOCUMENT.split("## 物理粒度")[0]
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
    assert resp.status_code == 409 and resp.json()["code"] == "TOPIC_DISCLOSURE_REQUIRED"


def test_auto_approval_keeps_blocked_manual_and_overlapping_proposals_pending(warehouse, sources):
    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False
    invalid_grain_doc = DOCUMENT.replace("- EventID", "按订单汇总")
    context = _setup_empty_grain_warehouse_release(warehouse, sources, invalid_grain_doc)
    blocked = propose(warehouse, context, task="blocked-variant")
    assert blocked["status"] == "pending_review"
    assert blocked["impact_summary"]["review_only_blocker"] is True
    assert decide(client, blocked).json()["code"] == "DISTILL_REVIEW_ONLY_BLOCKED"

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
    engine, _, run = prepare(kb, 2)
    settings.distillation_require_manual_approval = True
    job = dispatch(client, run, "manual-first")
    result = analyze(engine, settings, run.run_id, client=Local(), job=job)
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


@pytest.mark.parametrize(
    "kind",
    ["missing_table", "missing_formula_column", "exploratory_and_literal_admitted"],
)
def test_unbound_fallback_and_precision_variants_auto_approve_and_commit(warehouse, sources, kind):
    from test_sql_variant_integration import FILTER, FORMULA, TABLE

    client, _, factory, _ = warehouse
    settings = client.app.state.settings
    settings.distillation_require_manual_approval = False
    base_doc = DOCUMENT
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
        extra = "| CASE WHEN category = 'A' THEN 'X' ELSE 'Y' END = 'X' | 业务筛选(不固定) |"
        doc = base_doc.replace(FILTER, f"{FILTER}\n{extra}")

    context = setup_release(warehouse, document=doc, formula=formula)
    item = _verified_variant(warehouse, context, task=f"auto-{kind}", formula=formula)
    assert item["status"] == "approved"
    assert item["commit_status"] == "queued"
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
            assert any(p.startswith("knowledge/") and p.endswith(".md") for p in paths)
            assert not any(p.startswith("semantic_models/") for p in paths)


@pytest.mark.parametrize(
    "problem", ["missing_verification", "different_rule", "prior_conflict", "pending_manual"]
)
def test_only_independently_verified_uncontested_migration_can_auto_approve(kb, problem):
    from semantica_agent.modules.distillation.evidence_ledger import Decision

    client, settings = kb
    engine, _, run = prepare(kb, 2)
    job = dispatch(client, run, "verify-auto")
    result = analyze(engine, settings, run.run_id, client=Local(), job=job)
    pid = result.proposal_id
    original = data(client.get(f"{QUEUE}/items/{pid}"))
    if problem == "pending_manual":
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
        if problem != "pending_manual":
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
        assert not _maybe_auto_approve_in_session(
            db,
            project=project,
            actor=actor,
            proposal_id=pid,
            request_id=run.run_id,
            settings=settings,
            ts=_utc_now(),
        )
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
    assert merged["evidence_items"] == original["evidence_items"]
    assert "manual_ref" in merged["evidence_refs"]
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


def test_manual_metric_deprecation_delete_and_invalid_replacement(warehouse):
    import yaml
    from native_adp_helpers import MODEL, build_release, commit_adp, native_files
    from native_adp_helpers import prepare as seed
    from test_review_batch import decision

    client = warehouse[0]
    seed(warehouse)
    files = native_files()
    commit_adp(client, files)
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


@pytest.mark.parametrize("scope, expected_same", [("运营订单", True), ("国际订单", False)])
def test_same_diff_mcp_supplement_must_match_scope_and_receive_a_verdict(kb, scope, expected_same):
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
            expected=rule["assertion"],
            scope_context=scope,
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
        assert (proposal.proposal_id == result.proposal_id) == expected_same, (
            row.details["frozen"].keys(),
            run.frozen.keys(),
        )
    if not expected_same:
        return
    path = f"{QUEUE}/items/{result.proposal_id}"
    merged = data(client.get(path))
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
