import type { components, operations } from '../api/schema.generated';
import { apiRequest, querySuffix, type ApiResult } from './apiClient';

export type DistillationProposalSummary = components['schemas']['DistillationProposalSummary'];
export type DistillationProposalDetail = components['schemas']['DistillationProposalDetail'];
export type DistillationRevisionDetail = components['schemas']['DistillationRevisionDetail'];
export type DistillationItemsListData = components['schemas']['DistillationItemsListData'];
export type CreateProposalRequest = components['schemas']['CreateProposalRequest'];
export type PatchDraftRequest = components['schemas']['PatchDraftRequest'];
export type DecideProposalRequest = components['schemas']['DecideProposalRequest'];
export type ReopenProposalRequest = components['schemas']['ReopenProposalRequest'];
export type ProposalFileSnapshot = components['schemas']['ProposalFileSnapshot'];
export type EvidenceAnchorInput = components['schemas']['EvidenceAnchorInput'];
export type PendingVerificationItemInput = components['schemas']['PendingVerificationItemInput'];
export type EvidenceConflictInput = components['schemas']['EvidenceConflictInput'];

type Schema = components['schemas'];
export type InboxRow = Schema['InboxRow'];
export type InboxPage = Schema['InboxPageData'];
export type EvolutionCase = Schema['CaseDetailData'];
export type CaseAction = Schema['CaseAction'];
export type BatchRequest = Schema['BatchRequest'];
export type BatchPreviewResult = Schema['BatchPreviewResult'];
export type ResolutionOp = NonNullable<PatchDraftRequest['resolution_ops']>[number];
type InboxQuery = NonNullable<operations['inbox_api_v1_distillation__project_id__inbox_get']['parameters']['query']>;
export type InboxFilters = Partial<Pick<InboxRow, 'priority' | 'next_action' | 'requires_action'>> & {
  status?: string;
  layer?: string;
  search?: string;
  keyword?: string;
  updatedSince?: number;
  pendingMetric?: boolean;
};
const root = (id: string) => `/api/v1/distillation/${encodeURIComponent(id)}`;

export type AlignmentSide = 'c_head' | 'c_live';
export type AlignmentState = 'open' | 'in_review' | 'pending_publish' | 'ignored' | 'resolved';
type AlignmentFingerprint = {
  reconcile_side: AlignmentSide;
  target_ref: string;
  diff_fingerprint: string;
};
export type AlignmentIgnoreRequest = AlignmentFingerprint & {
  expected_scope_epoch: number;
  reason: string;
};
export type AlignmentIgnore = AlignmentFingerprint & {
  ignore_id: string;
  scope_epoch: number;
  reason: string;
  ignored_at: string;
  ignored_by: string;
};
export type DeclarativeAlignmentItem = Schema['AlignmentItem'] & Partial<AlignmentFingerprint> & {
  alignment_id?: string | null;
  diff_kind?: string;
  scope_epoch?: number;
  state?: AlignmentState;
  severity?: 'hard' | 'soft' | 'diagnostic';
  occurrence_count?: number;
  generation?: number;
};
export type DeclarativeAlignmentReport = Omit<Schema['AlignmentReport'], 'items'> & {
  items?: DeclarativeAlignmentItem[];
  reconcile_side?: AlignmentSide;
  generation?: number;
  coverage_complete?: boolean;
};

export function listAlignmentIgnores(projectId: string, signal?: AbortSignal) {
  return apiRequest<{items: AlignmentIgnore[]}>(`${root(projectId)}/alignment/ignores`, {signal, cache: 'no-store'});
}
export function ignoreAlignmentTarget(projectId: string, body: AlignmentIgnoreRequest, signal?: AbortSignal) {
  return apiRequest<AlignmentIgnore>(`${root(projectId)}/alignment/ignores`, {method: 'POST', body, signal});
}
export function unignoreAlignmentTarget(projectId: string, ignoreId: string, signal?: AbortSignal) {
  return apiRequest<unknown>(`${root(projectId)}/alignment/ignores/${encodeURIComponent(ignoreId)}`, {method: 'DELETE', signal});
}

export function getInboxSummary(projectId: string, signal?: AbortSignal) {
  return apiRequest<Schema['InboxSummary']>(`${root(projectId)}/inbox/summary`, {signal, cache:'no-store'});
}

// Forward all queue filters directly to /inbox so each page flip executes a single GET.
export async function getEvolutionInbox(projectId: string, params: InboxQuery & InboxFilters = {}, signal?: AbortSignal) {
  const {
    priority,
    next_action,
    requires_action,
    keyword,
    search,
    updatedSince,
    pendingMetric,
    status,
    layer,
    ...query
  } = params;
  const term = keyword?.trim() || search?.trim() || undefined;
  const res = await apiRequest<InboxPage>(
    `${root(projectId)}/inbox${querySuffix({
      ...query,
      status: status?.trim() || undefined,
      layer: layer?.trim() || undefined,
      search: term,
      priority: priority || undefined,
      next_action: next_action || undefined,
      requires_action: requires_action === undefined ? undefined : String(requires_action),
      updated_since: updatedSince === undefined ? undefined : String(updatedSince),
      pending_metric: pendingMetric ? 'true' : undefined,
    })}`,
    { signal },
  );
  if (!res.ok || !res.data) return res;
  if (
    (query.snapshot_id && res.data.snapshot_id !== query.snapshot_id) ||
    (query.page !== undefined && res.data.page !== query.page)
  ) {
    return { ...res, ok: false, httpStatus: 409, message: '快照已变化，请刷新' };
  }
  return res;
}

export function getEvolutionCase(projectId: string, caseId: string, signal?: AbortSignal) {
  return apiRequest<EvolutionCase>(`${root(projectId)}/cases/${encodeURIComponent(caseId)}`, { signal });
}
export function actOnEvolutionCase(projectId: string, caseId: string, body: CaseAction, signal?: AbortSignal) {
  return apiRequest<Schema['CaseActionResult']>(`${root(projectId)}/cases/${encodeURIComponent(caseId)}/action`, { method: 'POST', body, signal });
}
export function previewBatchDecision(projectId: string, body: BatchRequest, signal?: AbortSignal) {
  return apiRequest<BatchPreviewResult>(`${root(projectId)}/batch-decision/preview`, { method: 'POST', body, signal });
}
export function submitBatchDecision(projectId: string, body: BatchRequest, signal?: AbortSignal) {
  return apiRequest<Schema['BatchResult']>(`${root(projectId)}/batch-decision`, { method: 'POST', body, signal });
}
export function reconcileCommitGroup(projectId: string, groupId: string, signal?: AbortSignal) {
  return apiRequest<Schema['ReconciledGroup']>(`${root(projectId)}/commit-groups/${encodeURIComponent(groupId)}/reconcile`, { method: 'POST', signal });
}

export async function listDistillationItems(
  projectId: string,
  params?: { source?: string; status?: string; layer?:string; keyword?:string; page?:number },
  signal?: AbortSignal,
): Promise<ApiResult<DistillationItemsListData>> {
  const suffix = querySuffix({
    source: params?.source,
    status: params?.status,
    page: params?.page,
    page_size: params?.page ? 20 : undefined,
    layer: params?.layer,
    keyword: params?.keyword,
  });
  return apiRequest<DistillationItemsListData>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/items${suffix}`,
    { method: 'GET', signal },
  );
}

export async function getDistillationItem(
  projectId: string,
  proposalId: string,
  signal?: AbortSignal,
): Promise<ApiResult<DistillationProposalDetail>> {
  return apiRequest<DistillationProposalDetail>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/items/${encodeURIComponent(proposalId)}`,
    { method: 'GET', signal },
  );
}

export async function createDistillationProposal(
  projectId: string,
  payload: CreateProposalRequest,
  signal?: AbortSignal,
  clientRequestId?: string,
): Promise<ApiResult<DistillationProposalDetail>> {
  return apiRequest<DistillationProposalDetail>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/proposals`,
    { method: 'POST', body: payload, signal,
      headers: clientRequestId ? { 'Idempotency-Key': clientRequestId } : undefined },
  );
}

export const pendingProposalMessage = '送审结果待核实。输入已保留，可直接重试本次送审。';

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function isOptionalString(value: unknown): boolean {
  return value === undefined || value === null || typeof value === 'string';
}

function isStringArray(value: unknown): boolean {
  return Array.isArray(value) && value.every((item) => typeof item === 'string');
}

function isConflictSideValid(side: unknown): boolean {
  if (side === undefined || side === null) return true;
  if (!isRecord(side)) return false;
  return (
    isOptionalString(side.source_ref) &&
    isOptionalString(side.doc_id) &&
    isOptionalString(side.version_id) &&
    isOptionalString(side.lines) &&
    isOptionalString(side.claim) &&
    isOptionalString(side.scope) &&
    isOptionalString(side.effective_window)
  );
}

export function proposalReceiptPending(res: ApiResult<DistillationProposalDetail>, projectId: string) {
  if (res.aborted) return false;
  if (!res.ok) {
    return (
      res.httpStatus < 400 ||
      res.httpStatus >= 500 ||
      res.httpStatus === 408 ||
      res.httpStatus === 429 ||
      res.code === 'INVALID_RESPONSE' ||
      res.code === 'NETWORK_ERROR' ||
      !res.code?.trim() ||
      (res.httpStatus === 409 && res.code === 'FEEDBACK_CHANGED')
    );
  }
  const row = res.data;
  if (
    !isRecord(row) ||
    typeof row.proposal_id !== 'string' ||
    !row.proposal_id.trim() ||
    row.project_id !== projectId ||
    typeof row.status !== 'string' ||
    !row.status.trim() ||
    typeof row.source !== 'string' ||
    !row.source.trim() ||
    typeof row.title !== 'string' ||
    typeof row.summary !== 'string' ||
    !isOptionalString(row.manifest_sha256) ||
    !isOptionalString(row.decision_rationale) ||
    !Number.isInteger(row.current_revision) ||
    row.current_revision < 1 ||
    !Array.isArray(row.files) ||
    (row.file_count !== undefined &&
      (!Number.isInteger(row.file_count) || row.file_count !== row.files.length)) ||
    !Array.isArray(row.revisions) ||
    !Array.isArray(row.decisions)
  ) {
    return true;
  }
  const filesValid = row.files.every(
    (file) =>
      isRecord(file) &&
      typeof file.file_path === 'string' &&
      file.file_path.trim().length > 0 &&
      typeof file.operation === 'string' &&
      file.operation.trim().length > 0 &&
      typeof file.yaml_content === 'string' &&
      typeof file.diff_text === 'string' &&
      isOptionalString(file.layer),
  );
  const revisionsValid =
    row.revisions.length > 0 &&
    row.revisions.every(
      (rev) =>
        isRecord(rev) &&
        Number.isInteger(rev.revision) &&
        (rev.revision as number) >= 1 &&
        typeof rev.summary_note === 'string',
    ) &&
    row.revisions.some((rev) => rev.revision === row.current_revision);
  const decisionsValid = row.decisions.every(
    (dec) =>
      isRecord(dec) &&
      typeof dec.decision_id === 'string' &&
      dec.decision_id.trim().length > 0 &&
      typeof dec.action === 'string' &&
      dec.action.trim().length > 0 &&
      Number.isInteger(dec.revision) &&
      (dec.revision as number) >= 1 &&
      typeof dec.comment === 'string' &&
      typeof dec.reviewer_username === 'string' &&
      typeof dec.created_at === 'string',
  );
  const sourcesValid =
    row.revision_sources === undefined ||
    (Array.isArray(row.revision_sources) &&
      row.revision_sources.every(
        (s) =>
          isRecord(s) &&
          typeof s.source_channel === 'string' &&
          isOptionalString(s.source_id) &&
          isOptionalString(s.source_kind) &&
          isOptionalString(s.verification_conclusion),
      ));
  const pendingItemsValid =
    row.pending_items === undefined ||
    (Array.isArray(row.pending_items) &&
      row.pending_items.every(
        (item) =>
          isRecord(item) &&
          typeof item.description === 'string' &&
          isOptionalString(item.item_id) &&
          isOptionalString(item.target_ref) &&
          isOptionalString(item.status) &&
          isOptionalString(item.resolution_note) &&
          (item.required === undefined || typeof item.required === 'boolean'),
      ));
  const conflictsValid =
    row.conflicts === undefined ||
    (Array.isArray(row.conflicts) &&
      row.conflicts.every(
        (item) =>
          isRecord(item) &&
          isOptionalString(item.conflict_id) &&
          isOptionalString(item.status) &&
          isOptionalString(item.resolution_rationale) &&
          isOptionalString(item.summary) &&
          isOptionalString(item.description) &&
          isOptionalString(item.target_ref) &&
          isOptionalString(item.scope) &&
          isOptionalString(item.effective_window) &&
          isConflictSideValid(item.side_a) &&
          isConflictSideValid(item.side_b),
      ));
  const ambiguitiesValid =
    row.ambiguous_candidates === undefined ||
    (Array.isArray(row.ambiguous_candidates) &&
      row.ambiguous_candidates.every(
        (item) =>
          isRecord(item) &&
          isOptionalString(item.item_id) &&
          isOptionalString(item.old_field) &&
          isOptionalString(item.selected_candidate) &&
          isOptionalString(item.question) &&
          (item.candidates === undefined || isStringArray(item.candidates)),
      ));
  const relatedCasesValid =
    row.related_cases === undefined ||
    (Array.isArray(row.related_cases) &&
      row.related_cases.every(
        (item) =>
          isRecord(item) &&
          isOptionalString(item.case_id) &&
          (item.has_conflict === undefined || typeof item.has_conflict === 'boolean'),
      ));
  const joinReportsValid =
    row.join_reports === undefined ||
    (isRecord(row.join_reports) &&
      Object.values(row.join_reports).every(
        (proof) =>
          isRecord(proof) &&
          isOptionalString(proof.error) &&
          isOptionalString(proof.status) &&
          ((typeof proof.error === 'string' && proof.error.trim().length > 0) ||
            (isRecord(proof.scope) &&
              (proof.scope.tables === undefined || isStringArray(proof.scope.tables)))),
      ));
  const semanticDiffsValid =
    row.semantic_diffs === undefined ||
    (Array.isArray(row.semantic_diffs) &&
      row.semantic_diffs.every(
        (diff) =>
          isRecord(diff) &&
          typeof diff.file_path === 'string' &&
          isOptionalString(diff.ref) &&
          isOptionalString(diff.file_sha256) &&
          (diff.field_diffs === undefined ||
            (Array.isArray(diff.field_diffs) && diff.field_diffs.every((fd) => isRecord(fd)))),
      ));
  const semanticDiffFactsValid =
    row.semantic_diff_facts === undefined ||
    row.semantic_diff_facts === null ||
    (isRecord(row.semantic_diff_facts) &&
      (row.semantic_diff_facts.items === undefined ||
        (Array.isArray(row.semantic_diff_facts.items) &&
          row.semantic_diff_facts.items.every((it) => isRecord(it)))));
  const evidenceItemsValid =
    row.evidence_items === undefined ||
    (Array.isArray(row.evidence_items) && row.evidence_items.every((item) => isRecord(item)));
  const evidenceRefsValid = row.evidence_refs === undefined || isStringArray(row.evidence_refs);
  const affectedMetricsValid =
    row.affected_metrics === undefined || isStringArray(row.affected_metrics);
  const fieldPairsValid =
    row.field_pairs === undefined ||
    (Array.isArray(row.field_pairs) && row.field_pairs.every((item) => isRecord(item)));
  const clarificationsValid =
    row.clarifications === undefined ||
    (isRecord(row.clarifications) &&
      Object.values(row.clarifications).every((v) => typeof v === 'string'));
  const deliveryValid =
    row.delivery === undefined || row.delivery === null || isRecord(row.delivery);
  const impact = row.impact_summary;
  const impactValid =
    impact === undefined ||
    (isRecord(impact) &&
      (impact.reverse_dependencies === undefined ||
        (Array.isArray(impact.reverse_dependencies) &&
          impact.reverse_dependencies.every((dep) => isRecord(dep)))) &&
      (impact.unedited_checked_files === undefined ||
        isStringArray(impact.unedited_checked_files)) &&
      (impact.changed_keys === undefined ||
        (Array.isArray(impact.changed_keys) &&
          impact.changed_keys.every((ck) => isRecord(ck) && isOptionalString(ck.kind)))) &&
      (impact.topic_evidence === undefined ||
        (Array.isArray(impact.topic_evidence) &&
          impact.topic_evidence.every(
            (t) =>
              isRecord(t) &&
              typeof t.knowledge_ref === 'string' &&
              typeof t.section_anchor === 'string' &&
              isStringArray(t.heading_path) &&
              Array.isArray(t.source_evidence_refs) &&
              Number.isInteger(t.start_line) &&
              Number.isInteger(t.end_line),
          ))) &&
      (impact.affected_metrics === undefined || isStringArray(impact.affected_metrics)));
  return !(
    filesValid &&
    revisionsValid &&
    decisionsValid &&
    sourcesValid &&
    pendingItemsValid &&
    conflictsValid &&
    ambiguitiesValid &&
    relatedCasesValid &&
    joinReportsValid &&
    semanticDiffsValid &&
    semanticDiffFactsValid &&
    evidenceItemsValid &&
    evidenceRefsValid &&
    affectedMetricsValid &&
    fieldPairsValid &&
    clarificationsValid &&
    deliveryValid &&
    impactValid
  );
}

export async function patchDistillationDraft(
  projectId: string,
  proposalId: string,
  payload: PatchDraftRequest,
  signal?: AbortSignal,
): Promise<ApiResult<DistillationProposalDetail>> {
  return apiRequest<DistillationProposalDetail>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/items/${encodeURIComponent(proposalId)}/draft`,
    { method: 'PATCH', body: payload, signal },
  );
}

export async function decideDistillationItem(
  projectId: string,
  proposalId: string,
  payload: DecideProposalRequest,
  signal?: AbortSignal,
): Promise<ApiResult<DistillationProposalDetail>> {
  return apiRequest<DistillationProposalDetail>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/items/${encodeURIComponent(proposalId)}/decide`,
    { method: 'POST', body: payload, signal },
  );
}

export async function reopenDistillationItem(
  projectId: string,
  proposalId: string,
  payload: ReopenProposalRequest,
  signal?: AbortSignal,
): Promise<ApiResult<DistillationProposalDetail>> {
  return apiRequest<DistillationProposalDetail>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/items/${encodeURIComponent(proposalId)}/reopen`,
    { method: 'POST', body: payload, signal },
  );
}

export async function getDistillationRevision(
  projectId: string,
  proposalId: string,
  revision: number,
  signal?: AbortSignal,
): Promise<ApiResult<DistillationRevisionDetail>> {
  return apiRequest<DistillationRevisionDetail>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/items/${encodeURIComponent(proposalId)}/revisions/${revision}`,
    { method: 'GET', signal },
  );
}
