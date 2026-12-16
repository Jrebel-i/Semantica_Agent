"""Regression cases for the local change-based test runner."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from test_changes import select_tests


def test_warehouse_slices_both_sides():
    plan = select_tests(
        [
            "backend/src/semantica_agent/modules/warehouse/scheduler.py",
            "backend/migrations/versions/0025_zone_b_publication.py",
            "web/src/lib/warehouseApi.ts",
            "web/src/api/schema.generated.ts",
        ]
    )
    assert {
        "tests/test_dtb_schedule.py",
        "tests/test_migrations.py",
        "tests/test_zone_b_lineage.py",
    } <= plan.backend
    assert "tests/test_auth.py" not in plan.backend
    assert "src/components/DtbPullFlow.test.tsx" in plan.web
    assert "src/components/AuthFlow.test.tsx" not in plan.web
    assert plan.contract and plan.parallel


def test_shared_or_unmapped_files_expand_only_their_side():
    assert select_tests(["web/src/App.tsx"]).all_web
    assert select_tests(["web/src/components/NewThing.tsx"]).all_web
    assert select_tests(["backend/src/semantica_agent/db/engine.py"]).all_backend
    assert not select_tests(["web/src/App.tsx"]).all_backend
    assert not select_tests(["backend/src/semantica_agent/app.py", "web/src/App.tsx"]).parallel


def test_docs_and_specific_tests():
    assert not select_tests(["docs/README.md"]).web
    assert select_tests(["backend/tests/test_auth.py"]).backend == {"tests/test_auth.py"}
    assert select_tests(["web/src/lib/routes.test.ts"]).web == {"src/lib/routes.test.ts"}


def test_parallel_failure_is_propagated(tmp_path, monkeypatch):
    from threading import Barrier
    from types import SimpleNamespace

    import test_changes

    rendezvous = Barrier(2, timeout=10)
    seen = []

    def fake_run(command, **kwargs):
        seen.append(command)
        rendezvous.wait()
        return SimpleNamespace(returncode=1 if "vitest" in command else 0)

    monkeypatch.setattr(test_changes.subprocess, "run", fake_run)
    plan = select_tests(["backend/tests/test_auth.py", "web/src/lib/routes.test.ts"])
    args = SimpleNamespace(native=False, build=False, serial=False)
    assert test_changes.run(plan, tmp_path, args) == 1
    assert len(seen) == 2
    assert any("../tests/test_agents_size.py" in cmd for cmd in seen)


def test_only_generated_contract_expands_frontend():
    plan = select_tests(["web/contract/openapi.json"])
    assert plan.contract and plan.all_web and not plan.parallel


def test_builds_include_worker_and_workbench_consumers():
    plan = select_tests(
        [
            "backend/src/semantica_agent/modules/builds/worker.py",
            "web/src/components/BuildPanel.tsx",
        ]
    )
    assert {"tests/test_jobs.py", "tests/test_builds.py"} <= plan.backend
    assert "src/components/BuildFlow.test.tsx" in plan.web
    assert plan.parallel
    assert (
        "tests/test_builds.py"
        in select_tests(["backend/src/semantica_agent/modules/jobs/business.py"]).backend
    )


def test_projects_include_pg_and_legacy_checks():
    plan = select_tests(["backend/src/semantica_agent/modules/projects/pg_scope.py"])
    assert not plan.all_backend
    assert {
        "tests/test_projects.py",
        "tests/test_project_pg.py",
        "tests/test_postgres_projects.py",
        "tests/test_migrations.py",
    } <= plan.backend


def test_query_changes_cover_consumers_without_expanding_both_suites():
    root = "backend/src/semantica_agent/modules/"
    plan = select_tests([root + "query/syntax.py", root + "mcp/router.py"])
    assert not plan.all_backend and not plan.all_web
    assert {
        "tests/test_query_syntax.py",
        "tests/test_project_mcp.py",
        "tests/test_pg_mcp.py",
        "tests/test_join_proofs.py",
    } <= plan.backend
    assert "tests/test_query_syntax.py" in select_tests([root + "mcp/router.py"]).backend
    assert "tests/test_auth.py" not in plan.backend
    assert plan.contract and plan.parallel
    assert "src/components/ChatSessionsFlow.test.tsx" in plan.web
    assert select_tests([root + "mcp/router.py", "web/src/App.tsx"]).all_web


def test_chat_context_and_recovery_hooks_keep_targeted_parallel_checks():
    for name in ("useAttachments.ts", "useChatRuns.ts", "ChatTranscript.tsx"):
        plan = select_tests(["web/src/components/" + name, "web/contract/openapi.json"])
        assert plan.parallel and not plan.all_web
        assert {
            "src/components/ChatSessionsFlow.test.tsx",
            "src/lib/chatRun.test.ts",
            "src/lib/sseParser.test.ts",
        } <= plan.web


def test_feedback_consumers_and_contract():
    plan = select_tests([
        "backend/src/semantica_agent/modules/distillation/feedback_router.py",
        "web/src/components/FeedbackPanel.tsx",
    ])
    assert plan.contract and plan.parallel
    assert {"tests/test_investigation.py", "tests/test_feedback_pg.py",
            "tests/test_frozen_sources.py", "tests/test_feedback.py"} <= plan.backend
    assert "src/components/FeedbackPanel.test.tsx" in plan.web
    assert not plan.all_web and not plan.all_backend


def test_ticket_changes_cover_recall_and_chat():
    plan = select_tests([
        "backend/src/semantica_agent/modules/evaluation/recall.py",
        "web/src/components/TicketVote.tsx",
    ])
    assert not plan.all_web and not plan.all_backend and plan.parallel
    assert {"tests/test_tickets.py", "tests/test_ticket_recall.py", "tests/test_chat_pg.py"} <= plan.backend
    assert "src/components/TicketFlow.test.tsx" in plan.web


def test_runner_bridges_follow_chat_changes():
    plan = select_tests(["backend/src/semantica_agent/modules/chat/sandbox.py"])
    for name in ("runner_turns", "cli_bridge", "codex_cli", "claude_cli"):
        assert f"tests/test_{name}.py" in plan.backend


def test_clarification_flows_cover_cli_and_chat():
    for path in ("mcp/evidence.py", "chat/choices.py", "query/plans.py"):
        plan = select_tests(["backend/src/semantica_agent/modules/" + path])
        assert {"tests/test_cli_clarifications.py", "tests/test_chat_clarifications.py",
                "tests/test_chat_choices.py"} <= plan.backend
    plan = select_tests(["web/src/components/ClarificationCard.tsx"])
    assert "src/components/ChatSessionsFlow.test.tsx" in plan.web


def test_scan_consumers_and_contract():
    plan = select_tests([
        "backend/src/semantica_agent/modules/distillation/scans.py",
        "web/src/components/FeedbackScan.tsx",
    ])
    assert plan.contract and plan.parallel
    assert {"tests/test_distillation_scans.py", "tests/test_conversation_sources.py",
            "tests/test_chat_pg.py", "tests/test_sql_history.py"} <= plan.backend
    assert {"src/components/FeedbackScan.test.tsx", "src/lib/feedbackScan.test.ts"} <= plan.web


def test_eval_cases_cover_review_and_promotion():
    plan = select_tests([
        "backend/src/semantica_agent/modules/evaluation/case_router.py",
        "web/src/components/GoldForm.tsx",
    ])
    assert plan.contract and plan.parallel
    assert {"tests/test_eval_cases.py", "tests/test_eval_gold.py",
            "tests/test_tickets.py", "tests/test_chat_pg.py"} <= plan.backend
    assert {"src/components/CasePanel.test.tsx", "src/lib/caseGold.test.ts"} <= plan.web


def test_query_confirmation_uses_jobs_and_message_card():
    plan = select_tests([
        "backend/src/semantica_agent/modules/query/execution.py",
        "web/src/components/useMessageQuery.ts",
    ])
    assert plan.parallel
    assert {"tests/test_query_execution.py", "tests/test_query_execution_pg.py",
            "tests/test_jobs.py", "tests/test_query_worker.py",
            "tests/test_confirmation_scope.py"} <= plan.backend
    assert {"src/components/QueryCard.test.tsx", "src/lib/queryPlan.test.ts"} <= plan.web


def test_batch_review_covers_regeneration_and_delivery():
    plan = select_tests([
        "backend/src/semantica_agent/modules/distillation/batch.py",
        "web/src/components/ReviewBatch.tsx",
    ])
    assert plan.parallel
    assert {"tests/test_review_batch.py", "tests/test_review_preview.py",
            "tests/test_regeneration.py", "tests/test_alignment.py",
            "tests/test_zone_c_git_commit.py", "tests/test_jobs.py"} <= plan.backend
    assert "src/components/ReviewBatch.test.tsx" in plan.web


def test_personal_result_files_cover_gateway_preview_and_ownership():
    plan = select_tests([
        "backend/src/semantica_agent/modules/warehouse/gateway.py",
        "web/src/components/QueryResultView.tsx",
    ])
    assert {"tests/test_query_results.py", "tests/test_result_input.py",
            "tests/test_query_worker.py"} <= plan.backend
    assert {"src/components/QueryCard.test.tsx","src/lib/queryPreview.test.ts"} <= plan.web


def test_cli_execution_selects_plans_mcp_and_browser():
    plan = select_tests([
        "backend/src/semantica_agent/modules/query/cli_execution.py",
        "web/src/components/CliPlans.tsx",
    ])
    assert plan.contract and plan.parallel
    assert {"tests/test_cli_execution.py","tests/test_query_plans.py",
            "tests/test_project_mcp.py","tests/test_query_worker.py"} <= plan.backend
    assert "src/components/QueryCard.test.tsx" in plan.web


def test_analysis_selects_sandbox_full_results_and_previews():
    plan = select_tests([
        "backend/src/semantica_agent/modules/chat/analysis.py",
        "web/src/components/QueryResultView.tsx",
    ])
    assert plan.contract and plan.parallel
    assert {"tests/test_result_analysis.py","tests/test_analyze_result.py",
            "tests/test_chat_sandbox.py","tests/test_query_results.py"} <= plan.backend
    assert "src/components/QueryCard.test.tsx" in plan.web


def test_audit_filters_cover_their_writers_and_settings():
    plan = select_tests([
        "backend/src/semantica_agent/modules/operations/audit.py",
        "web/src/components/AuditPanel.tsx",
    ])
    assert {"tests/test_operations_audit.py", "tests/test_rbac.py",
            "tests/test_query_execution.py", "tests/test_query_results.py"} <= plan.backend
    assert "src/components/PlatformAdminFlow.test.tsx" in plan.web
    assert plan.contract and not plan.all_web


def test_turn_tool_parity_and_sdk():
    plan = select_tests(["backend/src/semantica_agent/modules/mcp/turn.py"])
    assert {
        "tests/test_mcp_sdk.py",
        "tests/test_mcp_turn.py",
        "tests/test_mcp_validation_parity.py",
    } <= plan.backend
    assert "tests/test_mcp_sdk.py" in select_tests(["backend/tests/mcp_sdk_client.py"]).backend


def test_evaluation_runs_cover_dispatch_confirmation_and_report():
    plan = select_tests([
        "backend/src/semantica_agent/modules/evaluation/run_worker.py",
        "web/src/components/EvaluationReport.tsx",
    ])
    assert {"tests/test_eval_runs.py", "tests/test_eval_queries.py", "tests/test_jobs.py",
            "tests/test_query_worker.py", "tests/test_pg_retention.py"} <= plan.backend
    assert "src/components/EvaluationFlow.test.tsx" in plan.web


def test_shared_budget_checks_cross_module_consumers():
    plan = select_tests(["backend/src/semantica_agent/request_budget.py"])
    assert plan.parallel and plan.contract
    assert {"tests/test_document_batches.py", "tests/test_budget_ledger.py",
            "tests/test_investigation.py", "tests/test_paged_tools.py",
            "tests/test_operations_admin.py"} <= plan.backend
    assert {"src/components/FeedbackPanel.test.tsx",
            "src/components/PlatformAdminFlow.test.tsx"} <= plan.web


def test_synthesis_evidence_includes_approval_and_source_authorization():
    plan = select_tests(["backend/src/semantica_agent/modules/distillation/synthesis_router.py"])
    assert plan.contract
    assert {"tests/test_evidence_ledger.py", "tests/test_evidence_sources.py",
            "tests/test_migration_delivery.py", "tests/test_synthesis_tasks.py", "tests/test_synthesis_router.py", "tests/test_synthesis_pg.py",
            "tests/test_synthesis_checkpoints.py", "tests/test_synthesis_control.py",
            "tests/test_synthesis_worker.py", "tests/test_synthesis_preview.py", "tests/test_synthesis_draft.py",
            "tests/test_semantic_pipeline.py", "tests/test_semantic_extract.py",
            "tests/test_semantic_reduce.py", "tests/test_synthesis_candidate.py",
            "tests/test_multifile_revision_freeze.py",
            "tests/test_review_batch.py"} <= plan.backend


def test_migration_components_select_workflow_regression():
    for module in ("MigrationEvidence.tsx", "useMigration.ts", "KnowledgeMigration.tsx"):
        plan = select_tests([f"web/src/components/{module}"])
        assert "src/components/KnowledgeMigration.test.tsx" in plan.web
