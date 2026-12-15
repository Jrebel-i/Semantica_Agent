import type { components } from '../api/schema.generated';
import { apiRequest } from './apiClient';

export type BuildItem = components['schemas']['BuildItem'];
export type BuildPage = components['schemas']['BuildPage'];

function jobs(projectId: string) {
  return `/api/v1/builds/${encodeURIComponent(projectId)}/jobs`;
}

export function listBuilds(projectId: string, page: number, signal: AbortSignal) {
  return apiRequest<BuildPage>(`${jobs(projectId)}?page=${page}&page_size=20`, { signal });
}

export function startFullBuild(projectId: string, reason: string, signal: AbortSignal) {
  const body: components['schemas']['BuildInput'] = { mode: 'full', trigger_reason: reason };
  return apiRequest<BuildItem>(jobs(projectId), { method: 'POST', body, signal });
}
