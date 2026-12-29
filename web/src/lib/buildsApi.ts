import type { components } from '../api/schema.generated';
import { apiRequest } from './apiClient';

export type BuildItem = components['schemas']['BuildItem'];
export type BuildPage = Pick<components['schemas']['BuildPage'],
  'items' | 'page' | 'page_size' | 'total' | 'total_pages' | 'current' | 'active_job_id' |
  'latest_b_version' | 'latest_c_commit' | 'b_index_equivalent'>;

function jobs(projectId: string) {
  return `/api/v1/builds/${encodeURIComponent(projectId)}/jobs`;
}

export function listBuilds(projectId: string, page: number, signal: AbortSignal) {
  return apiRequest<BuildPage>(`${jobs(projectId)}?page=${page}&page_size=20`, { signal, cache: 'no-store' });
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
