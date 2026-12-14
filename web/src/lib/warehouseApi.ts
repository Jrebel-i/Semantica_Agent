import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type DtbIntegrityChecks = components['schemas']['DtbIntegrityChecks'];
export type DtbPullConfigItem = components['schemas']['DtbPullConfigItem'];
export type DtbPullBatchItem = components['schemas']['DtbPullBatchItem'];
export type DtbPullOverviewData = components['schemas']['DtbPullOverviewData'];
export type UpdateDtbPullConfigInput = components['schemas']['UpdateDtbPullConfigInput'];

export async function fetchDtbPullOverview(
  projectId: string,
  params?: { page?: number; pageSize?: number },
  signal?: AbortSignal,
): Promise<ApiResult<DtbPullOverviewData>> {
  const qs = new URLSearchParams();
  if (params?.page) qs.set('page', String(params.page));
  if (params?.pageSize) qs.set('page_size', String(params.pageSize));
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiRequest<DtbPullOverviewData>(
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull${suffix}`,
    { method: 'GET', signal },
  );
}

export async function updateDtbPullConfig(
  projectId: string,
  payload: UpdateDtbPullConfigInput,
): Promise<ApiResult<DtbPullConfigItem>> {
  return apiRequest<DtbPullConfigItem>(
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull/config`,
    {
      method: 'PUT',
      body: payload,
    },
  );
}

export async function triggerDtbPull(
  projectId: string,
  reason = 'manual_trigger',
): Promise<ApiResult<DtbPullBatchItem>> {
  return apiRequest<DtbPullBatchItem>(
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull/trigger`,
    {
      method: 'POST',
      body: { reason },
    },
  );
}

export async function resumeDtbPullBatch(
  projectId: string,
  batchId: string,
  reconcileAction: 'continue_poll' | 'mark_failed_to_retry' = 'continue_poll',
): Promise<ApiResult<DtbPullBatchItem>> {
  return apiRequest<DtbPullBatchItem>(
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull/batches/${encodeURIComponent(batchId)}/resume`,
    {
      method: 'POST',
      body: { reconcile_action: reconcileAction },
    },
  );
}
