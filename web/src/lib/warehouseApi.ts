import type { components } from '../api/schema.generated';
import { apiGet, apiRequest, apiWrite, querySuffix, type ApiResult } from './apiClient';

export type DtbIntegrityChecks = components['schemas']['DtbIntegrityChecks'];
interface PullPolicyWrite {
  max_table_drop_ratio?: number;
  max_column_drop_ratio?: number;
  max_single_table_column_drop_ratio?: number;
  auto_deliver_and_publish?: boolean;
}
interface PullRuntimeState {
  current_batch_id?: string | null;
  scope_epoch?: number;
}

export type DtbPullConfigItem = components['schemas']['DtbPullConfigItem'] & PullPolicyWrite & PullRuntimeState;
export type DtbPullBatchItem = components['schemas']['DtbPullBatchItem'] & {
  manual_recovery_allowed?: boolean;
};
export type DtbPullOverviewData = Omit<components['schemas']['DtbPullOverviewData'], 'config' | 'items'> & {
  config: DtbPullConfigItem;
  items: DtbPullBatchItem[];
};
export type UpdateDtbPullConfigInput = components['schemas']['UpdateDtbPullConfigInput'] & PullPolicyWrite;

export interface TableAlignment {
  grain_status?: string | null;
  c_coverage?: string | number | null;
  live_risk?: string | number | null;
  realtime_risk?: string | number | null;
}

export type ZoneBCatalogTreeData = Omit<components['schemas']['ZoneBCatalogTreeData'], 'catalogs'> & { catalogs?: ZoneBCatalogNode[] };
export type ZoneBCatalogNode = Omit<components['schemas']['ZoneBCatalogNode'], 'databases'> & { databases?: ZoneBCatalogDatabaseNode[] };
export type ZoneBCatalogDatabaseNode = Omit<components['schemas']['ZoneBCatalogDatabaseNode'], 'tables'> & { tables?: ZoneBCatalogTableEntry[] };
export type ZoneBCatalogTableEntry = components['schemas']['ZoneBCatalogTableEntry'] & TableAlignment;
export type ZoneBTableDetailData = components['schemas']['ZoneBTableDetailData'] & TableAlignment;
export type ZoneBColumnDetail = components['schemas']['ZoneBColumnDetail'];
export type ZoneBLineageGraphData = components['schemas']['ZoneBLineageGraphData'] & {
  truncated?: boolean;
};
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
    maxNodes?: number;
    includeDetails?: boolean;
  },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneBLineageGraphData>> {
  const suffix = querySuffix({
    column_name: params?.columnName,
    direction: params?.direction,
    hops: params?.hops === undefined ? undefined : String(params.hops),
    batch_id: params?.batchId,
    max_nodes: params?.maxNodes === undefined ? undefined : String(params.maxNodes),
    include_details:
      params?.includeDetails === undefined ? undefined : String(params.includeDetails),
  });
  return apiGet<ZoneBLineageGraphData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-b/tables/${encodeURIComponent(tableFqn)}/lineage-graph${suffix}`,
    signal,
  );
}

export type GrainAction = components['schemas']['GrainAction'];
export type GrainState = 'UNCONFIRMED' | 'CONFIRMED' | 'REVOKED' | 'INVALID';
export type GrainQuery = {
  database?: string;
  table_name?: string;
  state?: GrainState;
  page: number;
  page_size: number;
};

// Both response schemas are generic dictionaries in the generated contract.
export interface GrainResult {
  table_fqn: string;
  state?: GrainState;
  declaration_id?: string;
  version?: number;
  grain_digest?: string;
  error_code?: string;
}
export interface GrainDeclarationItem extends GrainResult {
  state: GrainState;
  database_name: string;
  table_name: string;
  batch_id: string;
  scope_hash: string;
  schema_core_hash: string;
  raw_grain_candidates: string[];
  inferred_grain_candidates: string[][];
  columns: string[];
}
export interface GrainPage {
  items: GrainDeclarationItem[];
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
}

const VALID_GRAIN_STATES = new Set<string>(['UNCONFIRMED', 'CONFIRMED', 'REVOKED', 'INVALID']);

function isOptionalString(value: unknown): boolean {
  return value === undefined || value === null || typeof value === 'string';
}

function isOptionalNumber(value: unknown): boolean {
  return value === undefined || value === null || (typeof value === 'number' && Number.isFinite(value));
}

export function isValidGrainResult(raw: unknown): raw is GrainResult {
  if (!raw || typeof raw !== 'object') return false;
  const item = raw as Record<string, unknown>;
  return (
    typeof item.table_fqn === 'string' &&
    (item.state === undefined || item.state === null || (typeof item.state === 'string' && VALID_GRAIN_STATES.has(item.state))) &&
    isOptionalString(item.declaration_id) &&
    isOptionalNumber(item.version) &&
    isOptionalString(item.grain_digest) &&
    isOptionalString(item.error_code)
  );
}

export function isValidGrainDeclarationItem(raw: unknown): raw is GrainDeclarationItem {
  if (!isValidGrainResult(raw)) return false;
  const item = raw as unknown as Record<string, unknown>;
  return (
    typeof item.batch_id === 'string' &&
    typeof item.scope_hash === 'string' &&
    typeof item.schema_core_hash === 'string' &&
    typeof item.state === 'string' &&
    VALID_GRAIN_STATES.has(item.state) &&
    Array.isArray(item.raw_grain_candidates) &&
    item.raw_grain_candidates.every(col => typeof col === 'string') &&
    Array.isArray(item.inferred_grain_candidates) &&
    item.inferred_grain_candidates.every(
      group => Array.isArray(group) && group.every(col => typeof col === 'string'),
    ) &&
    Array.isArray(item.columns) &&
    item.columns.every(col => typeof col === 'string')
  );
}

export function isValidGrainPage(raw: unknown): raw is GrainPage {
  if (!raw || typeof raw !== 'object') return false;
  const page = raw as Record<string, unknown>;
  return (
    Array.isArray(page.items) &&
    page.items.every(isValidGrainDeclarationItem) &&
    typeof page.page === 'number' &&
    typeof page.page_size === 'number' &&
    typeof page.total === 'number' &&
    typeof page.total_pages === 'number'
  );
}

function grainPath(projectId: string) {
  return `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-b/grain-declarations`;
}

export function fetchGrainDeclarations(projectId: string, query: GrainQuery, signal: AbortSignal) {
  return apiGet<GrainPage>(grainPath(projectId) + querySuffix(query), signal);
}

export function writeGrainDeclarations(projectId: string, body: GrainAction, signal: AbortSignal) {
  return apiRequest<{ items: GrainResult[] }>(grainPath(projectId), { method: 'POST', body, signal });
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
