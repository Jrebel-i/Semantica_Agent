"""Select local regression checks from working-tree changes. See scripts/README.md."""

import argparse
import os
import subprocess
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from unicodedata import normalize

ROOT = Path(__file__).resolve().parents[1]
BACK = ROOT / "backend"
WEB = ROOT / "web"
MODULES = "backend/src/semantica_agent/modules/"

# Exact test names or prefixes ending in *. Include HTTP, job and other indirect consumers.
BACKEND = {
    "projects": "operations_audit* projects project_pg postgres_projects pg_* migrations auth rbac build* retrieval*",
    "query": "mcp_validation_parity operations_audit result_analysis analyze_result cli_execution* result_input confirmation_scope jobs sql_history eval_* cli_clarifications chat_clarifications chat_choices sample_* query_* project_mcp pg_mcp join_proofs chat_sessions",
    "mcp": (
        "mcp_* cli_execution* cli_clarifications chat_clarifications chat_choices ticket* feedback* query_* project_mcp mcp_metadata pg_mcp pg_retention service_accounts "
        "retrieval* build_sources spa_deeplinks"
    ),
    "retrieval": "project_mcp pg_* retrieval* build* snapshot_*",
    "builds": (
        "eval_runs paged_tools frozen_sources evidence_sources synthesis_router "
        "mcp_metadata join_proofs pg_* postgres_projects retrieval* ossie_export "
        "query_results alignment regeneration review_* build* jobs migrations zone_b_publication zone_c_git_commit snapshot_*"
    ),
    "warehouse": (
        "result_input query_results query_worker sample_* query_sample mcp_metadata pg_mcp dtb_* zone_b_* "
        "lineage_regressions mapping_* multifile_revision_freeze build*"
    ),
    "documents": (
        "evidence_sources synthesis_router document* snapshot_* multifile_revision_freeze "
        "zone_c_git_commit build*"
    ),
    "semantics": (
        "review_* alignment join_proofs ossie_export semantics mapping_* zone_c_git_commit "
        "multifile_revision_freeze snapshot_approval build*"
    ),
    "distillation": (
        "semantic_* migration_delivery multifile_revision_freeze synthesis_* evidence_* budget_ledger paged_tools alignment regeneration review_* jobs scenario_review feedback* conversation_sources sql_history chat_pg frozen_sources investigation join_proofs distillation_* "
        "zone_c_git_commit mapping_ledger build* model_policy"
    ),
    "chat": "eval_runs eval_rejection mcp_turn mcp_validation_parity result_analysis analyze_result query_results query_execution* confirmation_scope cli_clarifications runner_turns claude_cli codex_cli cli_bridge chat* ticket* feedback* personal_* model_gateway migrations",
    "evaluation": "eval_* jobs query_execution query_worker pg_retention ticket* chat_runs chat_pg project_mcp pg_mcp query_plans migrations",
    "workspace": "chat* workspace* personal_* model_gateway service_accounts credentials",
    "operations": "traces rbac query_execution query_results runner_turns operations_* agent_runners_* personal_model_pool synthesis_budget document_migration build* model_policy pg_admin",
    "jobs": "jobs eval_runs eval_queries review_* regeneration query_worker query_execution* feedback* document_migration zone_c_git_commit system_events build*",
    "system": "system_* probes_and_version spa_deeplinks migrations release_pipeline operations_seed_pg",
}
# Cross-module consumers whose names do not follow the module-specific prefixes.
PROPERTY_MODULES = {
    "invariant_proofs": {
        "jobs",
        "builds",
        "projects",
        "chat",
        "query",
        "mcp",
        "distillation",
        "evaluation",
        "operations",
        "semantics",
        "documents",
        "warehouse",
    },
    "locked_fence": {
        "builds",
        "jobs",
        "projects",
        "distillation",
        "query",
        "documents",
        "warehouse",
        "semantics",
    },
    "pagination": {"system", "jobs", "builds", "documents", "distillation"},
    "job_properties": {"jobs"},
    "distillation_workflow_properties": {"builds", "jobs", "semantics"},
    "document_publication_properties": {"distillation"},
    "audit_properties": {"distillation", "documents"},
    "synthesis_recovery_properties": {"documents"},
    "semantic_migration_properties": {"documents"},
    "query_properties": {"warehouse", "distillation", "evaluation"},
    "operations_properties": {"projects", "chat", "builds"},
    "operations_audit_pg": {"system", "builds", "evaluation", "workspace", "chat"},
    "workspace_properties": {"chat"},
    "eval_properties": {"jobs", "builds", "chat", "operations"},
    "eval_reports": {"jobs", "builds", "chat"},
    "iam_properties": {"projects"},
    "history_properties": {"builds", "semantics", "distillation", "documents", "warehouse"},
    "publication_properties": {"builds", "documents", "semantics", "projects"},
}
# Additional consumers of specific source files. Keep shared fixture dependencies local.
DIRECT = {
    "builds/delivery.py": "scenario_review",
    "builds/diff.py": "native_scenarios_pending",
    "builds/dispatch.py": "query_execution s17_integration single_asset_topic_read synthesis_worker",
    "builds/document_policy.py": "zone_a_policy",
    "builds/events.py": "evidence_only_release migration_delivery remap_pg scenario_combined scenario_delivery sql_variant_integration synthesis_recovery",
    "builds/impacts.py": "cli_execution query_worker withdrawal_disable_propagation",
    "builds/index_http.py": "embedding_probe",
    "builds/indexes.py": "chat_pg cli_execution_pg feedback_pg mcp_validation_parity query_execution_pg remap_pg",
    "builds/models.py": (
        "budget_ledger chat_pg cli_execution cli_physical_confirmation conversation_sources "
        "evidence_only_release feedback_pg native_adp native_knowledge_topics "
        "query_business_target query_execution query_worker scenario_review "
        "sql_variant_admission ticket_recall withdrawal_disable_propagation zone_a_policy"
    ),
    "builds/pg_retention.py": "chat_pg",
    "builds/pg_store.py": "chat_pg feedback_pg",
    "builds/policy.py": (
        "cli_execution evidence_only_release native_adp native_scenarios_pending query_worker "
        "withdrawal_disable_propagation zone_a_policy"
    ),
    "builds/schemas.py": "single_storage zone_a_policy",
    "builds/sources.py": "native_scenarios_pending semantic_extensions",
    "builds/usecases.py": "zone_a_policy",
    "builds/views.py": "chat_shares scenario_combined withdrawal_disable_propagation",
    "builds/visibility.py": "cli_execution query_worker withdrawal_disable_propagation",
    "builds/worker.py": "evidence_only_release scenario_delivery zone_a_policy",
    "chat/journal.py": "withdrawal_disable_propagation",
    "chat/models.py": "conversation_sources eval_queries pg_retention query_plans single_asset_topic_read withdrawal_disable_propagation",
    "chat/router.py": "traces",
    "chat/sandbox.py": (
        "eval_cases release_pipeline s17_integration session_manager single_asset_topic_read"
    ),
    "distillation/alignment.py": "migrations reuse_cross_doc_review",
    "distillation/alignment_candidates.py": "native_adp",
    "distillation/approved_evidence.py": "postgres_projects sql_variant_integration",
    "distillation/batch.py": "wave_f_stage2_quarantine_barrier",
    "distillation/budget_ledger.py": "migrations phase2_checkpoints stage2_adaptive_execution stage2_semantic_v2 wave_d3_stage2",
    "distillation/evidence_identity.py": (
        "cross_doc_migration native_plan phase5_holdout_and_mutations sql_variant_integration "
        "stage2_semantic_v2 stage2_wave_b wave_c_stage2 wave_d4_discovery "
        "wave_f_reduce_and_preview wave_f_stage2_quarantine_barrier"
    ),
    "distillation/evidence_ledger.py": (
        "governance_rework migrations cross_doc_migration phase2_checkpoints phase5_holdout_and_mutations "
        "sql_variant_integration stage2_* wave_d3_stage2 wave_d4_discovery "
        "wave_f_reduce_and_preview wave_f_stage2_quarantine_barrier"
    ),
    "distillation/evidence_sources.py": "wave_f_reduce_and_preview",
    "distillation/feedback.py": "migrations chat_clarifications governance_rework reuse_cross_doc_review stage2_semantic_v2",
    "distillation/formula_syntax.py": "scoped_logical_agg sql_variant_*",
    "distillation/frozen_sources.py": "pg_retention sql_variant_integration",
    "distillation/investigation.py": "phase2_checkpoints stage2_adaptive_execution stage2_semantic_v2 wave_d3_transport",
    "distillation/models.py": (
        "cli_execution cross_doc_migration native_knowledge_topics ossie_export query_worker "
        "s17_integration single_asset_topic_read sql_variant_integration stage2_semantic_v2 "
        "stage2_wave_b wave_d4_discovery wave_f_stage2_quarantine_barrier "
        "withdrawal_disable_propagation"
    ),
    "distillation/native_plan.py": "cross_doc_migration native_plan sql_variant_integration stage2_semantic_v2 stage2_wave_b",
    "distillation/paged_tools.py": "pg_retention",
    "distillation/regeneration.py": "migrations",
    "distillation/scans.py": "migrations",
    "distillation/semantic_batches.py": "governance_rework phase2_checkpoints stage2_* wave_d3_stage2 wave_f_reduce_and_preview wave_f_stage2_quarantine_barrier",
    "distillation/semantic_extract.py": "cross_doc_migration governance_rework sql_variant_integration stage2_wave_b wave_c_shared",
    "distillation/semantic_pipeline.py": (
        "cross_doc_migration governance_rework phase2_checkpoints phase5_holdout_and_mutations "
        "reuse_cross_doc_review sql_variant_integration stage2_adaptive_execution "
        "stage2_semantic_v2 wave_f_reduce_and_preview wave_f_stage2_quarantine_barrier"
    ),
    "distillation/semantic_reduce.py": "phase5_holdout_and_mutations stage2_semantic_v2 wave_f_reduce_and_preview",
    "distillation/semantic_verify.py": "phase5_holdout_and_mutations stage2_* wave_c_stage2",
    "distillation/semantic_wire.py": "stage2_wave_b wave_c_stage2",
    "distillation/sql_variant_admission.py": "native_plan sql_variant_* stage2_wave_b",
    "distillation/sql_variant_plan.py": "native_plan sql_variant_* stage2_semantic_v2",
    "distillation/statement_identity.py": "cross_doc_migration sql_variant_integration",
    "distillation/synthesis.py": "phase2_checkpoints stage2_adaptive_execution stage2_semantic_v2 wave_d3_stage2 wave_d3_transport",
    "distillation/synthesis_control.py": "phase2_checkpoints stage2_semantic_v2 wave_f_stage2_quarantine_barrier",
    "distillation/synthesis_draft.py": (
        "sql_variant_integration stage2_semantic_v2 stage2_wave_b wave_d4_discovery "
        "wave_f_reduce_and_preview wave_f_stage2_quarantine_barrier"
    ),
    "distillation/synthesis_locks.py": "sql_variant_integration stage2_semantic_v2",
    "distillation/synthesis_preview.py": "migrations sql_variant_integration wave_d4_discovery",
    "distillation/synthesis_quarantine.py": "wave_f_stage2_quarantine_barrier",
    "distillation/synthesis_records.py": "governance_rework migrations phase2_checkpoints stage2_* wave_c_stage2 wave_d3_stage2 wave_f_reduce_and_preview wave_f_stage2_quarantine_barrier",
    "distillation/synthesis_router.py": "stage2_semantic_v2 stage2_wave_b wave_d4_discovery",
    "distillation/synthesis_tasks.py": "migrations wave_d4_discovery wave_f_reduce_and_preview wave_f_stage2_quarantine_barrier",
    "distillation/synthesis_worker.py": "phase2_checkpoints stage2_adaptive_execution stage2_semantic_v2 wave_d3_stage2 wave_f_stage2_quarantine_barrier",
    "distillation/target_triage.py": "wave_d4_discovery wave_f_reduce_and_preview",
    "distillation/topic_evidence.py": "sql_variant_integration",
    "distillation/usecases.py": (
        "governance_rework native_knowledge_topics native_scenarios_pending "
        "snapshot_approval sql_variant_integration"
    ),
    "documents/batches.py": "cross_doc_migration semantic_generality semantic_wire_v3 stage1_* wave_c_stage1",
    "documents/checkpoints.py": (
        "phase2_checkpoints semantic_generality stage1_* wave_c_stage1 wave_d3_stage1 zone_a_policy"
    ),
    "documents/migrator.py": (
        "cross_doc_migration phase2_checkpoints semantic_generality stage1_adaptive_execution "
        "stage1_obligation_repair stage1_semantic_v2 synthesis_budget wave_c_stage1 "
        "wave_d3_stage1 wave_d3_transport"
    ),
    "documents/models.py": (
        "distillation_auto_approval pg_withdrawal phase2_checkpoints "
        "phase5_holdout_and_mutations postgres_projects semantic_generality "
        "sql_variant_integration stage1_* wave_c_stage1 wave_d3_stage1 wave_d4_preflight "
        "wave_f_reduce_and_preview wave_f_stage1_quarantine zone_a_policy"
    ),
    "documents/notices.py": "cross_doc_migration",
    "documents/parser.py": "phase5_holdout_and_mutations",
    "documents/preflight.py": "wave_d4_preflight",
    "documents/references.py": "cross_doc_migration",
    "documents/review.py": "cross_doc_migration",
    "documents/semantic_extraction.py": (
        "phase5_holdout_and_mutations semantic_wire_v3 stage1_adaptive_execution "
        "stage1_obligation_repair stage1_semantic_v2 stage1_wave_b wave_c_stage1"
    ),
    "documents/semantic_migration.py": (
        "phase5_holdout_and_mutations semantic_generality semantic_wire_v3 stage1_* "
        "wave_c_stage1 wave_d3_stage1 wave_f_stage1_quarantine"
    ),
    "documents/semantic_repair.py": "stage1_obligation_repair stage1_p04_p05 stage1_wave_b wave_c_stage1",
    "documents/semantic_spans.py": "phase5_holdout_and_mutations semantic_generality semantic_wire_v3 stage1_* wave_c_stage1",
    "documents/semantic_wire.py": "semantic_wire_v3 stage1_adaptive_execution stage1_obligation_repair stage1_p04_p05 stage1_wave_b wave_c_stage1",
    "documents/snapshots.py": (
        "governance_rework phase5_holdout_and_mutations semantic_wire_v3 single_asset_topic_read "
        "sql_variant_integration stage1_semantic_v2 stage2_semantic_v2 wave_f_stage1_quarantine"
    ),
    "documents/statements.py": "cross_doc_migration semantic_wire_v3",
    "documents/usecases.py": "eval_cases stage1_semantic_v2 wave_f_stage1_quarantine zone_a_policy",
    "evaluation/models.py": "conversation_sources",
    "jobs/models.py": (
        "budget_ledger cross_doc_migration distillation_auto_approval evidence_only_release "
        "join_proofs migration_delivery pg_retention pg_store phase2_checkpoints "
        "postgres_projects reuse_cross_doc_review scenario_delivery sql_variant_admission "
        "stage2_semantic_v2 synthesis_control synthesis_preview synthesis_tasks synthesis_worker "
        "wave_f_stage2_quarantine_barrier withdrawal_disable_propagation zone_b_publication"
    ),
    "jobs/usecases.py": (
        "budget_ledger cross_doc_migration distillation_auto_approval distillation_scans "
        "document_batches evidence_only_release governance_rework migration_delivery native_adp "
        "native_knowledge_topics pg_publication pg_store phase2_checkpoints "
        "query_business_target reuse_cross_doc_review scenario_combined scenario_delivery "
        "single_asset_topic_read stage2_adaptive_execution stage2_semantic_v2 "
        "synthesis_checkpoints synthesis_tasks synthesis_worker wave_f_stage2_quarantine_barrier "
        "zone_a_policy"
    ),
    "mcp/evidence.py": "single_asset_topic_read",
    "operations/healthcheck.py": "embedding_probe",
    "operations/model_policy.py": "phase5_holdout_and_mutations semantic_generality stage1_semantic_v2 stage1_wave_b wave_d3_stage1 wave_d3_stage2",
    "operations/models.py": "pg_publication pg_store phase2_checkpoints phase5_holdout_and_mutations stage2_semantic_v2 synthesis_tasks",
    "operations/probing.py": "chat_context chat_grants",
    "operations/search.py": "single_storage",
    "projects/models.py": (
        "alignment budget_ledger chat_choices chat_grants distillation_auto_approval "
        "dtb_schedule eval_queries evidence_sources frozen_sources join_proofs native_adp "
        "native_scenarios_pending ossie_export paged_tools query_results regeneration "
        "reuse_cross_doc_review semantic_extensions sql_variant_* stage1_obligation_repair "
        "stage1_semantic_v2 stage2_semantic_v2 synthesis_candidate synthesis_control "
        "ticket_recall tickets "
        "withdrawal_disable_propagation zone_c_git_commit"
    ),
    "projects/usecases.py": "documents semantics zone_a_policy zone_c_git_commit",
    "query/cli_physical.py": "cli_physical_confirmation",
    "query/execution.py": "migrations cli_physical_confirmation native_scoped_metrics",
    "query/mapping.py": "native_scenarios_pending",
    "query/plans.py": "migrations cli_physical_confirmation",
    "query/sample_gateway.py": "dtb_pull",
    "query/syntax.py": "ticket_sanitize",
    "query/validation.py": "native_scoped_metrics withdrawal_disable_propagation",
    "query/worker.py": "cli_physical_confirmation mcp_sdk",
    "retrieval/ranking.py": "chat_runs",
    "retrieval/schemas.py": "single_storage",
    "semantics/baselines.py": "semantic_extensions",
    "semantics/batch_validator.py": "investigation native_adp semantic_extensions sql_variant_integration synthesis_candidate synthesis_preview",
    "semantics/catalog.py": "scenario_catalog",
    "semantics/dependencies.py": "native_adp native_scenarios_pending native_scoped_metrics semantic_extensions",
    "semantics/git_repo.py": "migration_delivery pg_scenario_drafts s17_integration synthesis_recovery",
    "semantics/join_proofs.py": "withdrawal_disable_propagation",
    "semantics/ledger.py": "sql_variant_integration",
    "semantics/mapping_types.py": (
        "cross_doc_migration distillation_scans investigation native_adp "
        "native_scenarios_pending native_scoped_metrics pg_store scenario_catalog "
        "semantic_extensions sql_variant_integration"
    ),
    "semantics/models.py": (
        "distillation_auto_approval distillation_review document_migration feedback "
        "governance_rework investigation migration_delivery native_knowledge_topics "
        "sql_variant_integration synthesis_draft"
    ),
    "semantics/native.py": (
        "distillation_auto_approval native_adp native_plan native_scenarios_pending "
        "native_scoped_metrics ossie_contract_templates scoped_logical_agg semantic_extract "
        "sql_variant_integration stage2_wave_b"
    ),
    "semantics/physical.py": "native_adp native_scoped_metrics",
    "semantics/promotions.py": "sql_variant_integration",
    "semantics/scoped.py": "scoped_logical_agg sql_variant_admission",
    "semantics/topics.py": "native_knowledge_topics ossie_contract_templates",
    "semantics/usecases.py": "distillation_auto_approval native_knowledge_topics synthesis_recovery",
    "semantics/validator.py": "governance_rework native_adp ossie_contract_templates semantic_extensions sql_variant_integration",
    "warehouse/gateway.py": "cli_execution eval_queries eval_runs mcp_sdk query_business_target query_execution remap_pg",
    "warehouse/models.py": "evidence_sources native_adp native_scoped_metrics sql_variant_*",
    "warehouse/publication.py": "join_proofs",
    "warehouse/snapshot_store.py": "native_scoped_metrics sql_variant_integration",
    "workspace/models.py": "cli_physical_confirmation",
}
REQUEST_BUDGET = (
    "invariant_proofs semantic_* document_migration_properties operations_properties "
    "synthesis_recovery_properties operations_audit_pg cross_doc_migration model_policy "
    "evidence_sources pg_store phase2_checkpoints stage1_* stage2_* wave_c_stage2 "
    "wave_d3_transport wave_f_reduce_and_preview"
)
# Exercise benchmark subjects and their fixture providers without invoking a benchmark.
BENCHMARKS = {
    "admin": (
        "agent_runners_and_probes eval_scoring eval_properties pg_retrieval pg_store "
        "operations_properties operations_seed_pg operations_audit operations_audit_pg "
        "system_access system_events"
    ),
    "audit": "audit_properties semantic_audit_core semantic_wire_v3",
    "chat": (
        "agent_runners_and_probes analyze_result build_sources chat_context chat_runs chat_sandbox "
        "chat_sessions personal_model_pool pg_store workspace_properties zone_c_git_commit"
    ),
    "document_tree": (
        "documents document_snapshots document_publication_properties locked_fence "
        "postgres_projects project_pg"
    ),
    "evaluation": (
        "agent_runners_and_probes chat_sessions eval_reports eval_properties eval_rejection "
        "eval_runs eval_queries job_properties personal_model_pool pg_store postgres_projects"
    ),
    "mcp": (
        "build_sources iam_properties join_proofs mcp_metadata mcp_properties pg_store "
        "project_mcp project_pg service_accounts workspace workspace_properties"
    ),
    "migration": (
        "audit_properties cross_doc_migration document_batches document_migration_properties "
        "evidence_ledger model_policy semantic_migration_properties semantic_wire_v3 "
        "stage2_semantic_v2 stage2_wave_b synthesis_recovery_properties wave_c_stage2 "
        "wave_f_reduce_and_preview"
    ),
    "operations": (
        "iam_properties job_properties jobs locked_fence pagination postgres_projects project_pg "
        "rbac synthesis_queries"
    ),
    "proposals": (
        "distillation_review distillation_workflow_properties multifile_revision_freeze "
        "postgres_projects project_pg review_batch scenario_drafts synthesis_checkpoints "
        "synthesis_preview withdrawal_disable_propagation"
    ),
    "query": (
        "build_sources native_scoped_metrics pg_store postgres_projects query_execution "
        "query_execution_pg query_mapping query_properties query_results query_syntax query_worker"
    ),
    "release": "release_pipeline probes_and_version",
    "repair": (
        "audit_properties semantic_migration_properties semantic_wire_v3 "
        "stage1_adaptive_execution stage1_obligation_repair stage1_p04_p05 "
        "stage1_semantic_v2 stage1_wave_b wave_c_stage1"
    ),
    "retrieval": (
        "build_diff builds dtb_schedule dtb_pull join_proofs lineage_regressions "
        "mapping_dependencies mapping_ledger native_knowledge_topics pg_store postgres_projects "
        "project_pg publication_properties remap_pg retrieval_properties semantics "
        "single_asset_topic_read withdrawal_disable_propagation zone_b_lineage zone_c_git_commit"
    ),
    "startup": "migrations postgres_projects operations_seed_pg probes_and_version system_access",
    "synthesis": (
        "distillation_workflow_properties evidence_ledger native_scenarios_pending "
        "publication_properties sql_variant_integration synthesis_preview synthesis_queries "
        "synthesis_recovery_properties synthesis_tasks synthesis_worker wave_d4_discovery "
        "wave_f_stage2_quarantine_barrier zone_b_publication"
    ),
    "tooling": "release_pipeline",
    "variants": "evidence_identity native_plan sql_variant_admission sql_variant_integration",
}
BENCHMARKS["common"] = " ".join(BENCHMARKS.values())
MIGRATIONS = {
    "0063_service_account_pages.py": "workspace_properties service_accounts",
    "0064_user_directory.py": "iam_properties pagination rbac operations_seed_pg",
}
# Component and API prefixes -> test name prefixes.
FRONTEND = {
    "retrieval": "RetrievalFlow RbacFlow WorkbenchShell",
    "build": "BuildFlow DtbPull WorkbenchShell RbacFlow",
    "dtbpull warehouse zoneb": "DtbPull ZoneB MappingLedger",
    "zonea documents knowledgemigration migration usemigration": "ZoneA DistillationMultifile KnowledgeMigration",
    "zonec semantics mapping": "ZoneC MappingLedger DistillationGit semanticsApi",
    "distillation joinevidence feedback reviewbatch reviewregenerate alignmentreview": "KnowledgeMigration ReviewBatch FeedbackPanel FeedbackScan feedbackScan Distillation MappingLedger",
    "evaluation case goldform ticket": "EvaluationFlow CasePanel caseGold TicketFlow ChatSessionsFlow chatRun WorkbenchShell",
    "cliplans query usemessagequery chat usechat useattachments clarification cliclarification": (
        "QueryCard queryPlan queryPreview ChatSessionsFlow Personal WorkbenchShell chatRun sseParser "
        "apiClient"
    ),
    "personal usepersonal workspace askmodel credentials": "ChatSessionsFlow Personal AgentRunners",
    "audit agentrunners platformadmin platformmodel operations": "audit AgentRunners PlatformAdmin PersonalSettings",
    "projects": "Projects WorkbenchShell",
    "system jobs": "System",
    "dingtalk login auth iam rbac": "DingTalk Auth Rbac WorkbenchShell",
}
COMPONENTS = [(tuple(names.split()), tests) for names, tests in FRONTEND.items()]
WEB_CONSUMERS = {
    "migrationreview": "HistoryProperties MigrationReview",
    "usemigration": "HistoryProperties MigrationReview",
    "zonecsemanticspanel": "ScenarioCatalog ScenarioValidation SemanticExtensions",
    "mappingeditor": "ScenarioCatalog",
    "chatsessions": "TicketFlow",
    "chatrun": "TicketFlow",
    "projectsapi": "feedbackScan rbac",
    "authapi": "rbac",
    "rbac": "rbac",
    "rbacmanagementpanel": "rbac",
    "jobsapi": "apiClient",
    "systemapi": "apiClient systemApi",
    "zoneamarkdown": "zoneAMarkdown",
    "zoneatree": "zoneATree",
}
CONTRACT = {"web/contract/openapi.json", "web/src/api/schema.generated.ts"}
CONTRACT_TOOLING = {
    "web/package.json",
    "web/pnpm-lock.yaml",
    "web/scripts/check-contract.mjs",
    "web/scripts/contract-aliases.mjs",
    "web/scripts/contract-aliases.test.mjs",
    "web/scripts/generate-ossie-contract.mjs",
}
API_FILES = {
    "router.py",
    "audit.py",
    "cli_plans.py",
    "analysis.py",
    "cli_execution.py",
    "result_export.py",
    "scans.py",
    "app.py",
    "openapi_export.py",
}


@dataclass
class Plan:
    backend: set[str] = field(default_factory=set)
    web: set[str] = field(default_factory=set)
    all_backend: bool = False
    all_web: bool = False
    contract: bool = False
    typecheck: bool = False
    reasons: set[str] = field(default_factory=set)

    @property
    def parallel(self):
        return bool(self.web) and not (self.all_backend or self.all_web)


_normalize = lru_cache(maxsize=256)(normalize)


@lru_cache(maxsize=256)
def _test_imports(source):
    """Parse only possible consumers and reuse results only for identical source."""
    import ast

    names = set()
    stack = [ast.parse(source)]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.ImportFrom) and node.module not in (None, "tests", "backend.tests"):
            names.add(node.module)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.name for alias in node.names)
        else:
            # Imports are statements and cannot occur inside expressions.
            stack.extend(c for c in ast.iter_child_nodes(node) if not isinstance(c, ast.expr))
    return {
        name.removeprefix(prefix).partition(".")[0]
        for name in names
        for prefix in ("backend.tests.", "tests.")
    }


def _test_consumers(edited):
    """Follow imports through tests and helpers, including cycles and function-local imports."""
    import tokenize

    def read(path):
        try:
            with tokenize.open(path) as f:
                source = f.read()
            # Python normalizes identifiers. Use the original text for the actual parse.
            return path.stem, (_normalize("NFKC", source), source)
        except (LookupError, OSError, SyntaxError, UnicodeError):
            return path.stem, ("", None)

    files = (p for p in (BACK / "tests").glob("*.py") if p.stem not in edited)
    if str(BACK).startswith("/mnt/"):
        # Overlap the small reads on WSL mounts.
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=12) as pool:
            remaining = dict(pool.map(read, files))
    else:
        remaining = dict(map(read, files))
    pending = list(edited)
    while pending:
        parent = pending.pop()
        for child, (text, source) in list(remaining.items()):
            if source is not None:
                try:
                    if parent not in text or parent not in _test_imports(source):
                        continue
                except (RecursionError, SyntaxError, ValueError):
                    pass  # Keep unreadable candidates and their own consumers.
            del remaining[child]
            edited.add(child)
            pending.append(child)
    return {f"tests/{name}.py" for name in edited if name.startswith("test_")}


def select_tests(paths):
    edited = set()
    plan = Plan()
    modules, targets, patterns = set(), set(), set()
    for name in paths:
        filename = name.rsplit("/", 1)[-1]
        if name in CONTRACT:
            plan.contract = True
        elif name == "backend/src/semantica_agent/request_budget.py":
            plan.reasons.add("后台模型窗口和请求预算")
            patterns.update(REQUEST_BUDGET.split())
            plan.backend.update(
                f"tests/test_{key}.py"
                for key in (
                    "synthesis_budget",
                    "budget_ledger",
                    "paged_tools",
                    "investigation",
                    "feedback",
                    "operations_admin",
                    "document_batches",
                    "document_migration",
                )
            )
            plan.web.update(
                {
                    "src/components/PlatformAdminFlow.test.tsx",
                    "src/components/FeedbackPanel.test.tsx",
                }
            )
            plan.contract = True
        elif name == "backend/tests/mcp_sdk_client.py":
            plan.backend.add("tests/test_mcp_sdk.py")
        elif name.startswith("backend/tests/test_") and (ROOT / name).is_file():
            plan.reasons.add("改动的后端用例")
            plan.backend.add(name.removeprefix("backend/"))
            if name == f"backend/tests/{filename}" and filename.endswith(".py"):
                edited.add(filename[:-3])
        elif name.startswith("web/src/") and ".test." in filename and (ROOT / name).is_file():
            plan.reasons.add("改动的前端用例")
            plan.web.add(name.removeprefix("web/"))
        elif name.startswith("backend/migrations/versions/"):
            plan.backend.update(("tests/test_migrations.py", "tests/test_postgres_projects.py"))
            patterns.update(MIGRATIONS.get(filename, "").split())
            plan.reasons.add("数据库迁移")
        elif name.startswith("backend/"):
            module = (
                name.removeprefix(MODULES).partition("/")[0] if name.startswith(MODULES) else ""
            )
            if module not in BACKEND:
                plan.all_backend = True
                plan.reasons.add(f"后端公共或未映射路径 {name}")
            else:
                plan.reasons.add(f"后端 {module} 和相关消费者")
                modules.add(module)
                patterns.update(DIRECT.get(name.removeprefix(MODULES), "").split())
                if filename == "models.py":
                    patterns.add("migrations")
            if filename in API_FILES or filename.endswith("_router.py"):
                plan.contract = True
                if module in {"query", "mcp"}:
                    plan.web.update(
                        {
                            "src/components/ChatSessionsFlow.test.tsx",
                            "src/components/WorkbenchShell.test.tsx",
                        }
                    )
        elif name.startswith("web/"):
            if name in {
                "web/package.json",
                "web/pnpm-lock.yaml",
                "web/scripts/check-typecheck.mjs",
            } or name.startswith("web/tsconfig"):
                plan.typecheck = True
            if name in CONTRACT_TOOLING:
                plan.contract = True
            component = (
                filename.lower() if name.startswith(("web/src/components/", "web/src/lib/")) else ""
            )
            for prefixes, consumers in COMPONENTS:
                if component.startswith(prefixes):
                    plan.reasons.add(f"前端 {consumers}")
                    targets.update(consumers.split())
                    targets.update(WEB_CONSUMERS.get(component.partition(".")[0], "").split())
                    break
            else:
                plan.all_web = True
                plan.reasons.add(f"前端公共或未映射路径 {name}")
        elif name.startswith("deploy/"):
            plan.backend.add("tests/test_release_pipeline.py")
            if name.startswith("deploy/runner/manager/"):
                plan.backend.add("tests/test_session_manager.py")
            plan.reasons.add("部署")
        elif name.startswith("init/c_zone/") and Path(name).suffix in {".yml", ".yaml"}:
            plan.reasons.add("C 区结构化样例")
            plan.backend.update({"tests/test_semantics.py", "tests/test_zone_c_git_commit.py"})
        elif name.startswith(("scripts/", "tests/")) or name == "docs/bug-properties.md":
            plan.reasons.add("仓库脚本及守护测试")
            plan.backend.add("../tests")
            if name.startswith("scripts/bench_") and name.endswith(".py"):
                key = filename.removeprefix("bench_").removesuffix(".py")
                patterns.update(BENCHMARKS.get(key, "").split())
    if edited and not plan.all_backend:
        plan.backend.update(_test_consumers(edited))
    # Resolve the union once per invocation. Newly added tests must be visible next time.
    if modules or patterns:
        patterns.update(p for module in modules for p in BACKEND[module].split())
        patterns.update(test for test, owners in PROPERTY_MODULES.items() if modules & owners)
        if "migrations" in patterns:
            patterns.add("postgres_projects")
        prefixes = tuple("test_" + p[:-1] for p in patterns if p.endswith("*"))
        exact = {f"test_{p}.py" for p in patterns if not p.endswith("*")}
        for test in os.listdir(BACK / "tests"):
            if test in exact or (test.startswith(prefixes) and test.endswith(".py")):
                plan.backend.add("tests/" + test)
    if targets:
        prefixes = tuple(targets)
        base = str(WEB) + os.sep
        for folder, _, files in os.walk(WEB / "src"):
            for file in files:
                if ".test.ts" in file and file.startswith(prefixes):
                    plan.web.add(os.path.join(folder.removeprefix(base), file))
    if plan.contract:
        plan.reasons.add("API 契约")
    if plan.contract and not plan.web:
        plan.all_web = True
    elif plan.contract and not plan.all_web:
        case = "scripts/contract-aliases.test.mjs"
        if (WEB / case).is_file():
            plan.web.add(case)
    return plan


def changed_paths(base):
    def git(*args):
        data = subprocess.check_output(["git", *args], cwd=ROOT)
        return [os.fsdecode(item) for item in data.split(b"\0") if item]

    return git("diff", "--no-renames", "--name-only", "-z", base, "--") + git(
        "ls-files", "--others", "--exclude-standard", "-z"
    )


def native_tools(tmp, need_web):
    """Keep dependency trees off Windows mounts. Never reuse a previous source snapshot."""
    import hashlib
    import shutil

    cache = Path.home() / ".cache" / "semantica-checks"
    # Different checkouts may use different locked Python packages.
    lock = hashlib.sha256((BACK / "uv.lock").read_bytes()).hexdigest()
    venv = cache / lock
    subprocess.run(
        ["uv", "sync", "--offline", "--frozen", "--no-install-project"],
        cwd=BACK,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)},
        check=True,
    )
    if not need_web:
        return venv, WEB
    web = tmp / "web"
    shutil.copytree(
        WEB,
        web,
        ignore=shutil.ignore_patterns("node_modules", "dist", ".env*", "*.tsbuildinfo"),
    )
    key = hashlib.sha256()
    for file in ("package.json", "pnpm-lock.yaml"):
        key.update((web / file).read_bytes())
    for command in ("pnpm", "node"):
        key.update(subprocess.check_output([command, "--version"], cwd=WEB))
    deps = cache / key.hexdigest()
    if not (deps / "ready").exists():
        deps.mkdir(parents=True, exist_ok=True)
        for file in ("package.json", "pnpm-lock.yaml"):
            shutil.copy2(web / file, deps / file)
        store = subprocess.check_output(["pnpm", "store", "path"], cwd=WEB, text=True).strip()
        subprocess.run(
            [
                "pnpm",
                "install",
                "--offline",
                "--store-dir",
                store,
                "--frozen-lockfile",
                "--ignore-scripts",
            ],
            cwd=deps,
            check=True,
        )
        (deps / "ready").touch()
    (web / "node_modules").symlink_to(deps / "node_modules", target_is_directory=True)
    return venv, web


def run(plan, tmp, args):
    need_web = plan.all_web or plan.web or plan.contract or plan.typecheck or args.build
    venv, web = native_tools(tmp, need_web) if args.native else (BACK / ".venv", WEB)
    source = BACK / "src"
    overrides = []
    if args.native and (plan.all_backend or plan.backend or plan.contract):
        import shutil

        # The frontend contract generator reads Ossie from ../backend/src.
        snapshot = tmp / "backend"
        for folder in ("src", "migrations"):
            shutil.copytree(
                BACK / folder,
                snapshot / folder,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        shutil.copy2(BACK / "alembic.ini", snapshot / "alembic.ini")
        source = snapshot / "src"
        overrides = ["-o", "pythonpath="]
    home = tmp / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        # Root checks import scripts.* even when --native disables pytest's pythonpath.
        "PYTHONPATH": os.pathsep.join((str(source), str(ROOT))),
        "PATH": str(venv / "bin") + os.pathsep + os.environ["PATH"],
    }

    def check(cmd, cwd, job_env):
        print("+", " ".join(cmd), flush=True)
        return subprocess.run(cmd, cwd=cwd, env=job_env, check=False).returncode

    def backend():
        targets = ["tests/", "../tests"] if plan.all_backend else sorted(plan.backend)
        if "../tests" not in targets:
            targets.append("../tests/test_agents_size.py")
        return check(
            [str(venv / "bin/python"), "-m", "pytest", "-q", *overrides, *targets],
            BACK,
            env,
        )

    def frontend():
        if not need_web:
            return 0
        if plan.contract and check(["pnpm", "check:contract"], web, os.environ):
            return 1
        if plan.typecheck and check(["pnpm", "check:typecheck"], web, os.environ):
            return 1
        if args.build and check(["pnpm", "build"], web, os.environ):
            return 1
        return check(
            [
                "pnpm",
                "vitest",
                "run",
                "--minWorkers=1",
                "--maxWorkers=4",
                *([] if plan.all_web else sorted(plan.web)),
            ],
            web,
            os.environ,
        )

    if plan.contract:
        output = tmp / "openapi.json"
        if check(
            [
                str(venv / "bin/python"),
                "-c",
                "from semantica_agent.openapi_export import main; main()",
                str(output),
            ],
            BACK,
            env,
        ):
            return 1
        if output.read_bytes() != (web / "contract/openapi.json").read_bytes():
            raise SystemExit("OpenAPI 导出与已保存契约不一致")
    if plan.parallel and not args.serial:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda task: task(), [backend, frontend]))
    else:
        results = [backend(), frontend()]
    return int(any(results))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", default="HEAD", help="compare the working tree against this revision"
    )
    parser.add_argument("--plan", action="store_true", help="print selection only")
    parser.add_argument("--serial", action="store_true")
    parser.add_argument(
        "--native",
        action="store_true",
        help="use Linux-local offline dependencies and temporary web copy",
    )
    parser.add_argument("--build", action="store_true", help="include production web build")
    parser.add_argument("--full", action="store_true", help="run both complete suites serially")
    args = parser.parse_args()
    plan = select_tests(changed_paths(args.base))
    if args.full:
        plan.all_backend = plan.all_web = plan.contract = plan.typecheck = True
        plan.reasons.add("显式全量")
    print("依据", ", ".join(sorted(plan.reasons)) or "仅仓库守护", flush=True)
    print(
        "后端",
        "全量" if plan.all_backend else sorted(plan.backend),
        "含 AGENTS 大小守护",
    )
    print(
        "前端",
        "全量" if plan.all_web else sorted(plan.web),
        "契约",
        plan.contract,
        "类型检查回归",
        plan.typecheck,
    )
    print("局部并行" if plan.parallel and not args.serial else "串行", flush=True)
    if args.plan:
        return 0
    import tempfile

    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="semantica-checks-") as folder:
        result = run(plan, Path(folder), args)
    print(f"耗时 {time.monotonic() - start:.1f} 秒")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
