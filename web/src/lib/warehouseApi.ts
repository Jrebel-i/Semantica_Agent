import type { components } from '../api/schema.generated';
import { apiGet, apiRequest, apiWrite, querySuffix, type ApiResult } from './apiClient';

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
export type ZoneBLineageGraphData = components['schemas']['ZoneBLineageGraphData'];
export type ZoneBLineageNode = components['schemas']['ZoneBLineageNode'];
export type ZoneBLineageEdgeItem = components['schemas']['ZoneBLineageEdgeItem'];
export type ZoneBTaskProjection = components['schemas']['ZoneBTaskProjection'];
export type ZoneBB3StatementItem = components['schemas']['ZoneBB3StatementItem'];

export async function fetchDtbPullOverview(
  projectId: string,
  params?: { page?: number; pageSize?: number },
  signal?: AbortSignal,
): Promise<ApiResult<DtbPullOverviewData>> {
  const suffix = querySuffix({ page: params?.page, page_size: params?.pageSize });
  return apiGet<DtbPullOverviewData>(
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull${suffix}`,
    signal,
  );
}

export async function updateDtbPullConfig(
  projectId: string,
  payload: UpdateDtbPullConfigInput,
): Promise<ApiResult<DtbPullConfigItem>> {
  return apiWrite<DtbPullConfigItem>(
    'PUT',
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull/config`,
    payload,
  );
}

export async function triggerDtbPull(
  projectId: string,
  reason = 'manual_trigger',
): Promise<ApiResult<DtbPullBatchItem>> {
  return apiWrite<DtbPullBatchItem>(
    'POST',
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull/trigger`,
    { reason },
  );
}

export async function confirmDtbPullImport(
  projectId: string,
  batchId: string,
): Promise<ApiResult<DtbPullBatchItem>> {
  return apiRequest<DtbPullBatchItem>(
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull/batches/${encodeURIComponent(batchId)}/confirm-import`,
    { method: 'POST' },
  );
}

export async function resumeDtbPullBatch(
  projectId: string,
  batchId: string,
  reconcileAction: 'continue_poll' | 'mark_failed_to_retry' = 'continue_poll',
): Promise<ApiResult<DtbPullBatchItem>> {
  return apiWrite<DtbPullBatchItem>(
    'POST',
    `/api/v1/builds/${encodeURIComponent(projectId)}/dtb-pull/batches/${encodeURIComponent(batchId)}/resume`,
    { reconcile_action: reconcileAction },
  );
}

export async function fetchZoneBCatalogTree(
  projectId: string,
  params?: { q?: string; queryPolicy?: string; batchId?: string },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneBCatalogTreeData>> {
  const suffix = querySuffix({ q: params?.q, query_policy: params?.queryPolicy, batch_id: params?.batchId });
  return apiGet<ZoneBCatalogTreeData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-b/catalog-tree${suffix}`,
    signal,
  );
}

export async function fetchZoneBTableDetail(
  projectId: string,
  tableFqn: string,
  params?: { batchId?: string },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneBTableDetailData>> {
  const suffix = querySuffix({ batch_id: params?.batchId });
  return apiGet<ZoneBTableDetailData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-b/tables/${encodeURIComponent(tableFqn)}${suffix}`,
    signal,
  );
}

export async function fetchZoneBLineageGraph(
  projectId: string,
  tableFqn: string,
  params?: {
    columnName?: string;
    direction?: 'upstream' | 'downstream' | 'both';
    hops?: number;
    batchId?: string;
  },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneBLineageGraphData>> {
  const suffix = querySuffix({
    column_name: params?.columnName,
    direction: params?.direction,
    hops: params?.hops === undefined ? undefined : String(params.hops),
    batch_id: params?.batchId,
  });
  return apiGet<ZoneBLineageGraphData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-b/tables/${encodeURIComponent(tableFqn)}/lineage-graph${suffix}`,
    signal,
  );
}

export type SampleResult = components['schemas']['SampleResult'];

export function sampleZoneBTable(
  projectId: string,
  tableFqn: string,
  body: components['schemas']['SampleInput'],
  signal: AbortSignal,
): Promise<ApiResult<SampleResult>> {
  return apiRequest<SampleResult>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-b/tables/${encodeURIComponent(tableFqn)}/sample`,
    { method: 'POST', body, signal, cache: 'no-store' },
  );
}
