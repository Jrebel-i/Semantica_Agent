import type { components } from '../api/schema.generated';
import { apiRequest } from './apiClient';
import { readSystem, type RequestOptions, type SystemPageOptions, type SystemReadOptions } from './systemApi';

export type JobItem = components['schemas']['JobItem'];
export type JobDetailItem = components['schemas']['JobDetailItem'];
export type PaginatedJobs = components['schemas']['PaginatedData_JobItem_'];
export type SubmitJobInput = components['schemas']['SubmitJobInput'];
export type RecoverySummary = components['schemas']['RecoverySummary'];
export type JobState = JobItem['state'];

export interface ListJobsParams extends SystemPageOptions {
  state?: JobState | '';
}

export function fetchJobs(params: ListJobsParams = {}) {
  return readSystem<PaginatedJobs>('jobs', params, {
    state: params.state,
    page: String(params.page ?? 1),
    page_size: String(params.pageSize ?? 5),
  });
}

export function fetchJobDetail(jobId: string, options: SystemReadOptions = {}) {
  return readSystem<JobDetailItem>(`jobs/${encodeURIComponent(jobId)}`, options);
}

export function submitJob(payload: SubmitJobInput, options: RequestOptions = {}) {
  return apiRequest<JobDetailItem>('/api/v1/system/jobs', {
    method: 'POST',
    body: payload,
    headers: { 'X-Semantica-Project': payload.project_id },
    signal: options.signal,
    onUnauthorized: options.onUnauthorized,
  });
}

export function recoverJobs(options: RequestOptions & { executeInline?: boolean } = {}) {
  return apiRequest<RecoverySummary>('/api/v1/system/jobs/recover', {
    method: 'POST',
    body: { execute_inline: options.executeInline ?? true },
    signal: options.signal,
    onUnauthorized: options.onUnauthorized,
  });
}
