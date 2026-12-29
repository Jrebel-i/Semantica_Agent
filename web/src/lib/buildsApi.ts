import type { components } from '../api/schema.generated';
import { apiRequest, type ApiRequestOptions } from './apiClient';

export type BuildItem = components['schemas']['BuildItem'];
export type BuildPage = components['schemas']['BuildPage'];

function jobs(projectId: string) {
  return `/api/v1/builds/${encodeURIComponent(projectId)}/jobs`;
}

export function listBuilds(projectId: string, page: number, signal: AbortSignal, jobId?: string) {
  const focus = jobId ? `&job_id=${encodeURIComponent(jobId)}` : '';
  return apiRequest<BuildPage>(`${jobs(projectId)}?page=${page}&page_size=20${focus}`, { signal, cache: 'no-store' });
}

export function startColdstartBuild(projectId: string, signal: AbortSignal, options?: Pick<ApiRequestOptions, 'onUnauthorized'>) {
  return apiRequest<BuildItem>(`/api/v1/builds/${encodeURIComponent(projectId)}/coldstart`, {
    method: 'POST', signal, cache: 'no-store', ...options,
  });
}

export type BuildMode = components['schemas']['BuildInput']['mode'];

export function startBuild(projectId: string, mode: BuildMode, reason: string, signal: AbortSignal) {
  const body: components['schemas']['BuildInput'] = { mode, trigger_reason: reason };
  return apiRequest<BuildItem>(jobs(projectId), { method: 'POST', body, signal });
}

export type RollbackPreview = components['schemas']['RollbackPreview'];

export function rollbackRelease(projectId: string, releaseId: string, signal: AbortSignal,
  body?: components['schemas']['RollbackInput']) {
  const path = `/api/v1/builds/${encodeURIComponent(projectId)}/snapshots/${encodeURIComponent(releaseId)}/rollback`;
  return apiRequest<RollbackPreview>(path, { method: body ? 'POST' : 'GET', body, signal });
}

export type PolicyPreview = components['schemas']['PolicyPreview'];
export type PolicyChange = components['schemas']['PolicyChange'];

function documentPolicy(projectId: string) {
  return `/api/v1/builds/${encodeURIComponent(projectId)}/zone-a-policy`;
}

export function previewPolicy(projectId: string, signal: AbortSignal) {
  return apiRequest<PolicyPreview>(documentPolicy(projectId), { signal });
}

export function changePolicy(projectId: string, body: PolicyChange, signal: AbortSignal) {
  return apiRequest<BuildItem>(documentPolicy(projectId), { method: 'POST', body, signal });
}
