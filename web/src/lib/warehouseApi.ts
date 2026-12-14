import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type DtbIntegrityChecks = components['schemas']['DtbIntegrityChecks'];
export type DtbPullConfigItem = components['schemas']['DtbPullConfigItem'];
export type DtbPullBatchItem = components['schemas']['DtbPullBatchItem'];
export type DtbPullOverviewData = components['schemas']['DtbPullOverviewData'];
export type UpdateDtbPullConfigInput = components['schemas']['UpdateDtbPullConfigInput'];
export type ZoneBCatalogTreeData = components['schemas']['ZoneBCatalogTreeData'];
export type ZoneBCatalogNode = components['schemas']['ZoneBCatalogNode'];
export type ZoneBCatalogDatabaseNode = components['schemas']['ZoneBCatalogDatabaseNode'];
export type ZoneBCatalogTableEntry = components['schemas']['ZoneBCatalogTableEntry'];
export type ZoneBTableDetailData = components['schemas']['ZoneBTableDetailData'];
export type ZoneBColumnDetail = components['schemas']['ZoneBColumnDetail'];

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

export async function fetchZoneBCatalogTree(
  projectId: string,
  params?: { q?: string; queryPolicy?: string; batchId?: string },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneBCatalogTreeData>> {
  const qs = new URLSearchParams();
  if (params?.q) qs.set('q', params.q);
  if (params?.queryPolicy) qs.set('query_policy', params.queryPolicy);
  if (params?.batchId) qs.set('batch_id', params.batchId);
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiRequest<ZoneBCatalogTreeData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-b/catalog-tree${suffix}`,
    { method: 'GET', signal },
  );
}

export async function fetchZoneBTableDetail(
  projectId: string,
  tableFqn: string,
  params?: { batchId?: string },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneBTableDetailData>> {
  const qs = new URLSearchParams();
  if (params?.batchId) qs.set('batch_id', params.batchId);
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiRequest<ZoneBTableDetailData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-b/tables/${encodeURIComponent(tableFqn)}${suffix}`,
    { method: 'GET', signal },
  );
}
