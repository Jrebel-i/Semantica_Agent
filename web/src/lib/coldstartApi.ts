import type { components, operations } from '../api/schema.generated';
import { apiRequest, querySuffix, type ApiRequestOptions, type ApiResult } from './apiClient';
import {
  fetchGrainDeclarations, fetchZoneBCatalogTree, fetchZoneBTableDetail, isValidGrainPage,
  writeGrainDeclarations, type GrainAction, type GrainDeclarationItem,
} from './warehouseApi';

type Schema = components['schemas'];
type TemplateQuery = operations['templates_api_v1_distillation__project_id__coldstart_templates_get']['parameters']['query'];
type Notify = ApiRequestOptions['onUnauthorized'];
const root = (id: string) => `/api/v1/distillation/${encodeURIComponent(id)}/coldstart`;

export function startColdstart(id: string, signal: AbortSignal, onUnauthorized?: Notify) {
  return apiRequest<Schema['BuildItem']>(`/api/v1/builds/${encodeURIComponent(id)}/coldstart`, {
    method: 'POST', signal, onUnauthorized,
  });
}

export function scanColdstart(id: string, body: Schema['HistoryWindow'], signal: AbortSignal, onUnauthorized?: Notify) {
  return apiRequest<Schema['ScanReport']>(`${root(id)}/scan`, { method: 'POST', body, signal, onUnauthorized });
}

export function listTemplates(id: string, query: NonNullable<TemplateQuery>, signal: AbortSignal, onUnauthorized?: Notify) {
  return apiRequest<Schema['TemplatePage']>(`${root(id)}/templates${querySuffix(query)}`, {
    cache: 'no-store', signal, onUnauthorized,
  });
}

export { fetchZoneBCatalogTree };

// Keep one page in flight. Never join declarations from different snapshots.
export async function loadGrains(id: string, batch: string, signal: AbortSignal): Promise<ApiResult<GrainDeclarationItem[]>> {
  const rows = new Map<string, GrainDeclarationItem>();
  for (let page = 1; ; page++) {
    const result = await fetchGrainDeclarations(id, { page, page_size: 200 }, signal);
    const data = result.data;
    if (signal.aborted || !result.ok || !isValidGrainPage(data) || data.page !== page ||
        data.items.some(row => row.batch_id !== batch) || (!data.items.length && page < data.total_pages)) {
      return { ...result, ok: false, data: null };
    }
    for (const row of data.items) rows.set(row.table_fqn, row);
    if (page >= data.total_pages) {
      if (rows.size !== data.total) return { ...result, ok: false, data: null };
      return { ...result, data: Array.from(rows.values()) };
    }
  }
}

export function loadTable(id: string, batchId: string, table: string, signal: AbortSignal) {
  return fetchZoneBTableDetail(id, table, { batchId }, signal);
}

export function confirmGrains(id: string, batch: string, items: GrainAction['items'], signal: AbortSignal) {
  return writeGrainDeclarations(id, { action: 'confirm', expected_batch_id: batch, items }, signal);
}
