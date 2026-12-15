import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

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
  const qs = new URLSearchParams();
  if (params.folderPath) {
    qs.set('folder_path', params.folderPath);
  }
  if (params.status && params.status !== 'ALL') {
    qs.set('status', params.status);
  }
  if (params.search && params.search.trim()) {
    qs.set('search', params.search.trim());
  }
  qs.set('page', String(params.page ?? 1));
  qs.set('page_size', String(params.pageSize ?? 6));
  return apiRequest<ZoneATreeData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/tree?${qs.toString()}`,
    { method: 'GET', signal },
  );
}

export async function createZoneAFolder(
  projectId: string,
  folderPath: string,
): Promise<ApiResult<ZoneAFolderNode>> {
  return apiRequest<ZoneAFolderNode>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/folders`,
    {
      method: 'POST',
      body: { folder_path: folderPath },
    },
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
  return apiRequest<ZoneABatchUploadData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/documents`,
    {
      method: 'POST',
      body: form,
    },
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
  const qs = new URLSearchParams();
  if (params.versionId) {
    qs.set('version_id', params.versionId);
  }
  if (params.sectionId) {
    qs.set('section_id', params.sectionId);
  }
  if (params.range) {
    qs.set('start_line', String(params.range.start_line));
    qs.set('end_line', String(params.range.end_line));
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiRequest<ZoneADocumentDetailData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/documents/${encodeURIComponent(docId)}${suffix}`,
    { method: 'GET', signal },
  );
}

export async function fetchZoneAMigrationTasks(
  projectId: string,
  params: { docId?: string; status?: string; page?: number; pageSize?: number } = {},
  signal?: AbortSignal,
): Promise<ApiResult<PaginatedZoneATasks>> {
  const qs = new URLSearchParams();
  if (params.docId) {
    qs.set('doc_id', params.docId);
  }
  if (params.status) {
    qs.set('status', params.status);
  }
  qs.set('page', String(params.page ?? 1));
  qs.set('page_size', String(params.pageSize ?? 10));
  return apiRequest<PaginatedZoneATasks>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-a/migration-tasks?${qs.toString()}`,
    { method: 'GET', signal },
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
