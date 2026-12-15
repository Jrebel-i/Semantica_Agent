import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type DistillationProposalSummary = components['schemas']['DistillationProposalSummary'];
export type DistillationProposalDetail = components['schemas']['DistillationProposalDetail'];
export type DistillationRevisionDetail = components['schemas']['DistillationRevisionDetail'];
export type DistillationItemsListData = components['schemas']['DistillationItemsListData'];
export type CreateProposalRequest = components['schemas']['CreateProposalRequest'];
export type ConvertLegacyImportRequest = components['schemas']['ConvertLegacyImportRequest'];
export type PatchDraftRequest = components['schemas']['PatchDraftRequest'];
export type DecideProposalRequest = components['schemas']['DecideProposalRequest'];
export type ReopenProposalRequest = components['schemas']['ReopenProposalRequest'];
export type ProposalFileSnapshot = components['schemas']['ProposalFileSnapshot'];
export type EvidenceAnchorInput = components['schemas']['EvidenceAnchorInput'];
export type PendingVerificationItemInput = components['schemas']['PendingVerificationItemInput'];
export type EvidenceConflictInput = components['schemas']['EvidenceConflictInput'];

export async function listDistillationItems(
  projectId: string,
  params?: { source?: string; status?: string; layer?:string; keyword?:string; page?:number },
  signal?: AbortSignal,
): Promise<ApiResult<DistillationItemsListData>> {
  const qs = new URLSearchParams();
  if (params?.source) qs.set('source', params.source);
  if (params?.status) qs.set('status', params.status);
  if(params?.page){qs.set('page',String(params.page));qs.set('page_size','20');}
  if(params?.layer) qs.set('layer',params.layer);
  if(params?.keyword) qs.set('keyword',params.keyword);
  const query = qs.toString();
  const suffix = query ? `?${query}` : '';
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

export async function convertLegacyImportToProposal(
  projectId: string,
  payload: ConvertLegacyImportRequest,
): Promise<ApiResult<DistillationProposalDetail>> {
  return apiRequest<DistillationProposalDetail>(
    `/api/v1/distillation/${encodeURIComponent(projectId)}/proposals/from-legacy-import`,
    { method: 'POST', body: payload },
  );
}
