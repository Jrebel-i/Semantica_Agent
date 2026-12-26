import type { components } from '../api/schema.generated';
import { apiGet, apiRequest, apiWrite, pageQuery, querySuffix, type ApiResult } from './apiClient';

export type ZoneATreeData = components['schemas']['ZoneATreeData'];
export type ZoneAFolderNode = components['schemas']['ZoneAFolderNode'];
export type ZoneADocumentListItem = components['schemas']['ZoneADocumentListItem'];
export type ZoneABatchUploadData = components['schemas']['ZoneABatchUploadData'];
export type ZoneABatchUploadItemResult = components['schemas']['ZoneABatchUploadItemResult'];
export type ZoneADocumentDetailData = components['schemas']['ZoneADocumentDetailData'];
export type ZoneAConceptMentionItem = components['schemas']['ZoneAConceptMentionItem'];
export type ZoneAMigrationTaskItem = components['schemas']['ZoneAMigrationTaskItem'];
export type PaginatedZoneATasks = components['schemas']['PaginatedData_ZoneAMigrationTaskItem_'];

export async function fetchZoneATree(
  projectId: string,
  params: {
    folderPath?: string;
    status?: string;
    search?: string;
    page?: number;
    pageSize?: number;
  } = {},
  signal?: AbortSignal,
): Promise<ApiResult<ZoneATreeData>> {
  const suffix = pageQuery(params, 6, {
    folder_path: params.folderPath,
    status: params.status === 'ALL' ? undefined : params.status,
    search: params.search?.trim(),
  });
  return apiGet<ZoneATreeData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/tree${suffix}`,
    signal,
  );
}

export async function createZoneAFolder(
  projectId: string,
  folderPath: string,
): Promise<ApiResult<ZoneAFolderNode>> {
  return apiWrite<ZoneAFolderNode>(
    'POST',
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/folders`,
    { folder_path: folderPath },
  );
}

export async function uploadZoneADocuments(
  projectId: string,
  files: File[],
  folderPath: string,
): Promise<ApiResult<ZoneABatchUploadData>> {
  const form = new FormData();
  form.set('folder_path', folderPath);
  for (const f of files) {
    form.append('files', f);
  }
  return apiWrite<ZoneABatchUploadData>(
    'POST',
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/documents`,
    form,
  );
}

export async function fetchZoneADocumentDetail(
  projectId: string,
  docId: string,
  params: {
    versionId?: string | null;
    sectionId?: string | null;
    range?: { start_line: number; end_line: number } | null;
  } = {},
  signal?: AbortSignal,
): Promise<ApiResult<ZoneADocumentDetailData>> {
  const suffix = querySuffix({
    version_id: params.versionId,
    section_id: params.sectionId,
    start_line: params.range ? String(params.range.start_line) : undefined,
    end_line: params.range ? String(params.range.end_line) : undefined,
  });
  return apiGet<ZoneADocumentDetailData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/documents/${encodeURIComponent(docId)}${suffix}`,
    signal,
  );
}

export async function fetchZoneAMigrationTasks(
  projectId: string,
  params: { docId?: string; status?: string; page?: number; pageSize?: number } = {},
  signal?: AbortSignal,
): Promise<ApiResult<PaginatedZoneATasks>> {
  const suffix = pageQuery(params, 10, { doc_id: params.docId, status: params.status });
  return apiGet<PaginatedZoneATasks>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/migration-tasks${suffix}`,
    signal,
  );
}

export async function runZoneAMigrationTask(
  projectId: string,
  taskId: string,
): Promise<ApiResult<ZoneAMigrationTaskItem>> {
  return apiRequest<ZoneAMigrationTaskItem>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/migration-tasks/${encodeURIComponent(taskId)}/run`,
    { method: 'POST' },
  );
}

export async function retryZoneAMigrationTask(
  projectId: string,
  taskId: string,
  reconciledCallId?: string,
): Promise<ApiResult<ZoneAMigrationTaskItem>> {
  const suffix = reconciledCallId ? `?reconciled_call_id=${encodeURIComponent(reconciledCallId)}` : '';
  return apiRequest<ZoneAMigrationTaskItem>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/migration-tasks/${encodeURIComponent(taskId)}/retry${suffix}`,
    { method: 'POST' },
  );
}

export async function updateZoneADocumentFlags(
  projectId: string,
  docId: string,
  payload: { is_deprecated?: boolean; is_frozen?: boolean },
): Promise<ApiResult<ZoneADocumentListItem>> {
  return apiRequest<ZoneADocumentListItem>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/documents/${encodeURIComponent(docId)}/flags`,
    { method: 'PATCH', body: payload },
  );
}

export async function confirmZoneAImport(
  projectId: string,
  taskId: string,
  manifestSha256: string,
): Promise<ApiResult<ZoneAMigrationTaskItem>> {
  return apiRequest<ZoneAMigrationTaskItem>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/migration-tasks/${encodeURIComponent(taskId)}/confirm`,
    { method: 'POST', body: { manifest_sha256: manifestSha256 } },
  );
}
