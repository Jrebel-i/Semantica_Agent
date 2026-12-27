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
export type InboxFilters = Partial<Pick<InboxRow, 'priority' | 'next_action' | 'requires_action'>> & { keyword?: string; updatedSince?: number; pendingMetric?: boolean };
const root = (id: string) => `/api/v1/distillation/${encodeURIComponent(id)}`;

// Only view, source and paging are server filters. Refine a frozen snapshot, never just one page.
export async function getEvolutionInbox(projectId: string, params: InboxQuery & InboxFilters = {}, signal?: AbortSignal) {
  const { priority, next_action, requires_action, keyword, updatedSince, pendingMetric, ...query } = params;
  const read = (page: InboxQuery) => apiRequest<InboxPage>(`${root(projectId)}/inbox${querySuffix(page)}`, { signal });
  const term = keyword?.trim().toLowerCase();
  if (!priority && !next_action && requires_action === undefined && !term && !updatedSince && !pendingMetric) return read(query);
  const result = await read({ ...query, page: 1 });
  if (!result.ok || !result.data?.snapshot_id) return result;
  const first = result.data;
  const rows = [...first.items];
  for (let page = 2; page <= first.total_pages; page++) {
    const next = await read({ ...query, page, snapshot_id: first.snapshot_id });
    if (!next.ok || !next.data) return next;
    if (next.data.snapshot_id !== first.snapshot_id || next.data.page !== page)
      return { ...next, ok: false, httpStatus: 409, message: '快照已变化，请刷新' };
    rows.push(...next.data.items);
  }
  const items = [...new Map(rows.map(row => [row.case_id ?? row.proposal_id, row])).values()].filter(row =>
    (!updatedSince || Date.parse(row.updated_at) >= updatedSince) &&
    (!pendingMetric || /待转正|待绑定|pending_metric:/.test(`${row.target_ref} ${row.title}`)) &&
    (!priority || row.priority === priority) && (!next_action || row.next_action === next_action) &&
    (requires_action === undefined || row.requires_action === requires_action) &&
    (!term || [row.title, row.target_ref, row.proposal_id, row.case_id].some(v => v?.toLowerCase().includes(term))));
  const page = query.page ?? 1;
  const size = first.page_size;
  return { ...result, data: { ...first, page, total: items.length, total_pages: Math.ceil(items.length / size),
    items: items.slice((page - 1) * size, page * size) } };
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
): Promise<ApiResult<DistillationProposalDetail>> {
  return apiRequest<DistillationProposalDetail>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/proposals`,
    { method: 'POST', body: payload, signal },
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
