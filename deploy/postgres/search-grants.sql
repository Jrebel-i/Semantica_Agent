-- Execute as the migration owner after creating the two restricted logins.
-- Project creation registers immutable ownership. Only the builder registers releases.
GRANT USAGE ON SCHEMA semantica_search TO semantica_runtime, semantica_builder;
GRANT SELECT ON semantica_search.projects, semantica_search.releases
    TO semantica_runtime, semantica_builder;
GRANT INSERT ON semantica_search.projects TO semantica_runtime;
GRANT INSERT ON semantica_search.releases TO semantica_builder;

-- 0032. Shared content remains immutable. Retirement requires a separate scoped operation.
GRANT SELECT ON semantica_search.knowledge_candidates, semantica_search.knowledge_search_cards,
    semantica_search.knowledge_embeddings, semantica_search.knowledge_release_items,
    semantica_search.knowledge_dim_values, semantica_search.zone_c_approved_join_proofs
    TO semantica_runtime, semantica_builder;
GRANT INSERT ON semantica_search.knowledge_candidates, semantica_search.knowledge_search_cards,
    semantica_search.knowledge_embeddings, semantica_search.knowledge_release_items,
    semantica_search.knowledge_dim_values, semantica_search.zone_c_approved_join_proofs
    TO semantica_builder;
GRANT UPDATE (sealed) ON semantica_search.knowledge_candidates TO semantica_builder;
GRANT DELETE ON semantica_search.knowledge_candidates TO semantica_builder;

-- Existing S07 switch runs in the same builder transaction as release registration.
GRANT UPDATE (updated_at) ON public.projects TO semantica_builder;
GRANT UPDATE (updated_at) ON public.infra_services TO semantica_builder;
GRANT UPDATE (state, lease_token, lease_until, result_json, error_code, error_message, updated_at)
    ON public.background_jobs TO semantica_builder;
GRANT UPDATE (report_json, release_id, published_digest, stage)
    ON public.knowledge_builds TO semantica_builder;
GRANT INSERT, UPDATE ON public.knowledge_current TO semantica_builder;
GRANT DELETE ON public.knowledge_disables TO semantica_builder;
GRANT INSERT ON public.auth_audit_logs TO semantica_builder;

-- Explicit maintenance only. Retention never removes source files or historical manifests.
GRANT SELECT ON semantica_search.release_holders TO semantica_builder;
GRANT SELECT, INSERT, DELETE ON semantica_search.release_holders TO semantica_runtime;
GRANT DELETE ON semantica_search.knowledge_search_cards, semantica_search.knowledge_embeddings
    TO semantica_builder;
GRANT SELECT ON public.chat_sessions, public.knowledge_rollbacks,
    public.distillation_proposals, public.zone_c_commit_runs TO semantica_builder;
GRANT SELECT (sa_id, project_id, release_id) ON public.mcp_sessions TO semantica_builder;
GRANT SELECT (sa_id, expires_at, revoked_at) ON public.mcp_service_accounts TO semantica_builder;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.mcp_sessions TO semantica_runtime;

-- Retention uses identifiers and workflow state only, never questions or evidence.
GRANT SELECT (project_id, release_id, status) ON public.feedback_items TO semantica_builder;
GRANT SELECT (project_id, release_id, backend) ON public.chat_runs TO semantica_builder;

-- S12 approval and withdrawal update the scoped projection in the same transaction.
GRANT SELECT, INSERT, DELETE ON public.ticket_recall TO semantica_runtime;

-- Publication rechecks in-flight document migrations and revoked join evidence.
GRANT SELECT (project_id, status, doc_id, version_id, stage)
    ON public.zone_a_migration_tasks TO semantica_builder;
GRANT SELECT (decision_id, project_id, action, evidence_sha256, proposal_id, revision,
              reviewer_user_id, manifest_sha256, base_c_commit)
    ON public.distillation_decisions TO semantica_builder;
GRANT SELECT (project_id, proposal_id, revision, evidence_sha256, manifest_sha256, base_c_commit)
    ON public.distillation_revisions TO semantica_builder;

-- 0065..0069. Builders can read only grain fingerprints and commit verification fields.
GRANT USAGE ON SCHEMA semantica_evolution TO semantica_runtime, semantica_builder;
GRANT SELECT, INSERT, UPDATE ON semantica_evolution.zone_b_grain_declarations,
    semantica_evolution.project_evolution_policies,
    semantica_evolution.project_daily_budgets,
    semantica_evolution.evolution_cases,
    semantica_evolution.evolution_signals,
    semantica_evolution.evolution_case_signals,
    semantica_evolution.evolution_revision_sources,
    semantica_evolution.evolution_rejections,
    semantica_evolution.domain_assignments,
    semantica_evolution.cli_evolution_clues,
    semantica_evolution.zone_c_commit_groups,
    semantica_evolution.zone_c_commit_group_members,
    semantica_evolution.evolution_verification_runs,
    semantica_evolution.evolution_governance_audits,
    semantica_evolution.coldstart_sql_templates TO semantica_runtime;
REVOKE ALL ON semantica_evolution.zone_b_grain_declarations,
    semantica_evolution.project_evolution_policies,
    semantica_evolution.project_daily_budgets,
    semantica_evolution.evolution_cases,
    semantica_evolution.evolution_signals,
    semantica_evolution.evolution_case_signals,
    semantica_evolution.evolution_revision_sources,
    semantica_evolution.evolution_rejections,
    semantica_evolution.domain_assignments,
    semantica_evolution.cli_evolution_clues,
    semantica_evolution.zone_c_commit_groups,
    semantica_evolution.zone_c_commit_group_members,
    semantica_evolution.evolution_verification_runs,
    semantica_evolution.evolution_governance_audits,
    semantica_evolution.coldstart_sql_templates FROM semantica_builder;
GRANT SELECT (project_id, declaration_id, batch_id, table_fqn, scope_hash,
              schema_core_hash, grain_digest, state, version)
    ON semantica_evolution.zone_b_grain_declarations TO semantica_builder;
GRANT SELECT (project_id, group_id, state, base_c_commit, committed_sha, sealed_digest, member_count)
    ON semantica_evolution.zone_c_commit_groups TO semantica_builder;
GRANT SELECT (project_id, group_id, proposal_id, revision, revision_id, decision_id,
              approved_by_user_id, manifest_sha256, evidence_sha256, state)
    ON semantica_evolution.zone_c_commit_group_members TO semantica_builder;

-- Private interaction bodies are never available to the search builder.
GRANT SELECT, INSERT, UPDATE, DELETE ON public.interaction_traces TO semantica_runtime;
REVOKE ALL ON public.interaction_traces FROM semantica_builder;
