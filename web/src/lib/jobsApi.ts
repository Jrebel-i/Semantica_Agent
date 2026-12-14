import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type JobItem = components['schemas']['JobItem'];
export type JobDetailItem = components['schemas']['JobDetailItem'];
export type PaginatedJobs = components['schemas']['PaginatedData_JobItem_'];
export type SubmitJobInput = components['schemas']['SubmitJobInput'];
export type RecoverySummary = components['schemas']['RecoverySummary'];
export type JobState = JobItem['state'];

export interface ListJobsParams {
  projectId?: string | null;
  state?: JobState | '';
  page?: number;
  pageSize?: number;
  signal?: AbortSignal;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function fetchJobs(params: ListJobsParams = {}): Promise<ApiResult<PaginatedJobs>> {
  const qs = new URLSearchParams();
  if (params.projectId) {
    qs.set('project_id', params.projectId);
  }
  if (params.state) {
    qs.set('state', params.state);
  }
  qs.set('page', String(params.page ?? 1));
  qs.set('page_size', String(params.pageSize ?? 5));

  const headers: Record<string, string> = {};
  if (params.projectId) {
    headers['X-Semantica-Project'] = params.projectId;
  }

  return apiRequest<PaginatedJobs>(`/api/v1/system/jobs?${qs.toString()}`, {
    headers,
    signal: params.signal,
    onUnauthorized: params.onUnauthorized,
  });
}

export function fetchJobDetail(
  jobId: string,
  options: {
    projectId?: string | null;
    signal?: AbortSignal;
    onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
  } = {},
): Promise<ApiResult<JobDetailItem>> {
  const qs = new URLSearchParams();
  const headers: Record<string, string> = {};
  if (options.projectId) {
    qs.set('project_id', options.projectId);
    headers['X-Semantica-Project'] = options.projectId;
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiRequest<JobDetailItem>(`/api/v1/system/jobs/${encodeURIComponent(jobId)}${suffix}`, {
    headers,
    signal: options.signal,
    onUnauthorized: options.onUnauthorized,
  });
}

export function submitJob(
  payload: SubmitJobInput,
  options: {
    signal?: AbortSignal;
    onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
  } = {},
): Promise<ApiResult<JobDetailItem>> {
  return apiRequest<JobDetailItem>('/api/v1/system/jobs', {
    method: 'POST',
    body: payload,
    headers: { 'X-Semantica-Project': payload.project_id },
    signal: options.signal,
    onUnauthorized: options.onUnauthorized,
  });
}

export function recoverJobs(
  options: {
    executeInline?: boolean;
    signal?: AbortSignal;
    onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
  } = {},
): Promise<ApiResult<RecoverySummary>> {
  return apiRequest<RecoverySummary>('/api/v1/system/jobs/recover', {
    method: 'POST',
    body: { execute_inline: options.executeInline ?? true },
    signal: options.signal,
    onUnauthorized: options.onUnauthorized,
  });
}
