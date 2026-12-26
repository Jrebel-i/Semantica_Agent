import type { components } from '../api/schema.generated';
import { apiRequest, pageQuery, querySuffix, requestZip, type ApiResult } from './apiClient';

export type ZoneCFilesData = components['schemas']['ZoneCFilesData'];
export type ZoneCFolderNode = components['schemas']['ZoneCFolderNode'];
export type ZoneCFileSummary = components['schemas']['ZoneCFileSummary'];
export type ZoneCFileDetail = components['schemas']['ZoneCFileDetail'];
export type ZoneCDraftSummary = components['schemas']['ZoneCDraftSummary'];
export type ZoneCEntitiesData = components['schemas']['ZoneCEntitiesData'];
export type ZoneCEntitySummary = components['schemas']['ZoneCEntitySummary'];
export type ZoneCEntityDetail = components['schemas']['ZoneCEntityDetail'];
export type ZoneCBindingView = components['schemas']['ZoneCBindingView'];
export type ZoneCDependencyLink = components['schemas']['ZoneCDependencyLink'];
export type ZoneCMappingSummary = components['schemas']['ZoneCMappingSummary'];
export type ValidateZoneCData = components['schemas']['ValidateZoneCData'];
export type ValidationIssueModel = components['schemas']['ValidationIssueModel'];
export type ZoneCCommitData = components['schemas']['ZoneCCommitData'];
export type ZoneCCommitRunDetail = components['schemas']['ZoneCCommitRunDetail'];
export type ZoneCCommitRunsData = components['schemas']['ZoneCCommitRunsData'];

export async function fetchZoneCFiles(
  projectId: string,
  params: {
    folder?: string;
    path?: string;
    commitSha?: string;
    page?: number;
    pageSize?: number;
  } = {},
  signal?: AbortSignal,
): Promise<ApiResult<ZoneCFilesData>> {
  const suffix = pageQuery(params, 8, {
    folder: params.folder,
    path: params.path,
    commit_sha: params.commitSha,
  });
  return apiRequest<ZoneCFilesData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/files${suffix}`,
    { method: 'GET', signal },
  );
}

export async function fetchZoneCEntities(
  projectId: string,
  params: {
    entityKind?: string;
    origin?: string;
    bindingStatus?: string;
    search?: string;
    entityRef?: string;
    page?: number;
    pageSize?: number;
  } = {},
  signal?: AbortSignal,
): Promise<ApiResult<ZoneCEntitiesData>> {
  const suffix = pageQuery(params, 6, {
    entity_kind: params.entityKind,
    origin: params.origin,
    binding_status: params.bindingStatus,
    search: params.search?.trim(),
    entity_ref: params.entityRef,
  });
  return apiRequest<ZoneCEntitiesData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/entities${suffix}`,
    { method: 'GET', signal },
  );
}

export async function validateZoneCDraft(
  projectId: string,
  payload: {
    filePath: string;
    yamlContent?: string | null;
    structuredDoc?: Record<string, unknown> | null;
  },
): Promise<ApiResult<ValidateZoneCData>> {
  return apiRequest<ValidateZoneCData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/validate`,
    {
      method: 'POST',
      body: {
        file_path: payload.filePath,
        yaml_content: payload.yamlContent ?? null,
        structured_doc: payload.structuredDoc ?? null,
      },
    },
  );
}

export async function createZoneCDraft(
  projectId: string,
  payload: {
    filePath: string;
    operation?: 'create' | 'update' | 'delete';
    baseCommit?: string | null;
    yamlContent?: string | null;
    structuredDoc?: Record<string, unknown> | null;
    commitMessage?: string | null;
    scenario?: { scenario_ref: string; a_snapshot_ref: string; expected_revision: number; proposal_id?: string | null };
    mappingVersion?: { batch_id: string; commit_sha: string };
  },
): Promise<ApiResult<ZoneCDraftSummary>> {
  return apiRequest<ZoneCDraftSummary>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/drafts`,
    {
      method: 'POST',
      body: {
        file_path: payload.filePath,
        operation: payload.operation ?? 'update',
        base_commit: payload.baseCommit ?? null,
        yaml_content: payload.yamlContent ?? null,
        structured_doc: payload.structuredDoc ?? null,
        commit_message: payload.commitMessage ?? null,
        ...payload.scenario,
        ...(payload.mappingVersion && {
          mapping_batch_id: payload.mappingVersion.batch_id,
          mapping_commit_sha: payload.mappingVersion.commit_sha,
        }),
      },
    },
  );
}


export async function listZoneCCommits(
  projectId: string,
  params?: { proposalId?: string },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneCCommitRunsData>> {
  const suffix = querySuffix({ proposal_id: params?.proposalId });
  return apiRequest<ZoneCCommitRunsData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/commits${suffix}`,
    { method: 'GET', signal },
  );
}

export async function commitApprovedRevision(
  projectId: string,
  payload: {
    proposal_id: string;
    revision: number;
    expected_manifest_sha256?: string | null;
    commit_message?: string | null;
  },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneCCommitRunDetail>> {
  return apiRequest<ZoneCCommitRunDetail>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/commits`,
    { method: 'POST', body: payload, signal },
  );
}

export async function reconcileZoneCCommit(
  projectId: string,
  payload: { proposal_id: string; revision: number },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneCCommitRunDetail>> {
  return apiRequest<ZoneCCommitRunDetail>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/commits/reconcile`,
    { method: 'POST', body: payload, signal },
  );
}

export type MappingAsset = components['schemas']['MappingAsset'];
export type MappingLedger = components['schemas']['MappingLedger'];
export type MappingChange = components['schemas']['MappingChange'];
export type MappingPreview = components['schemas']['MappingPreview'];

export function fetchMappingLedger(
  projectId: string,
  version: { commit_sha?: string | null; batch_id?: string | null; entity_ref?: string | null },
  signal: AbortSignal,
) {
  const { commit_sha, batch_id, entity_ref } = version;
  const suffix = querySuffix({ commit_sha, batch_id, entity_ref });
  return apiRequest<MappingLedger>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/mapping-ledger${suffix}`,
    { signal },
  );
}

export function previewMappingChange(projectId: string, change: MappingChange, signal: AbortSignal) {
  return apiRequest<MappingPreview>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/mapping-ledger/preview`,
    { method: 'POST', body: change, signal },
  );
}

export type OssieReport = components['schemas']['OssieReport'];

function ossiePath(projectId: string) {
  return `/api/v1/knowledge/${encodeURIComponent(projectId)}/export/ossie`;
}

export type OssieScope = OssieReport['export_scope'];

export function previewOssie(projectId: string, signal: AbortSignal, scope: OssieScope, releaseId?: string) {
  const params = new URLSearchParams({ preview: 'true', scope });
  if (releaseId) params.set('release_id', releaseId);
  return apiRequest<OssieReport>(`${ossiePath(projectId)}?${params}`, { signal, cache: 'no-store' });
}

export function downloadOssie(projectId: string, releaseId: string, signal: AbortSignal, scope: OssieScope, digest: string, options?: { activeOnly: boolean }) {
  const params = new URLSearchParams({ release_id: releaseId, scope, expected_sha256: digest });
  if (options?.activeOnly) params.set('active_only', 'true');
  return requestZip(`${ossiePath(projectId)}?${params}`, signal, digest);
}

export type ScenarioCatalog = components['schemas']['ScenarioCatalog'];
export type ScenarioDetail = components['schemas']['ScenarioDetail'];
export type ScenarioTarget = components['schemas']['ScenarioTarget'];

export function fetchScenarios(
  projectId: string,
  params: Record<string, string | undefined>,
  signal: AbortSignal,
) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value) query.set(key, value);
  }
  return apiRequest<ScenarioCatalog>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/entities/scenarios?${query}`,
    { method: 'GET', signal },
  );
}

export type ScenarioEditorData = components['schemas']['ScenarioEditorData'];
export type ScenarioSelection = { scenario_ref?: string; proposal_id?: string };

export function fetchScenarioEditor(projectId: string, selection: ScenarioSelection, signal: AbortSignal) {
  const query = new URLSearchParams(selection);
  return apiRequest<ScenarioEditorData>(
    '/api/v1/knowledge/' + encodeURIComponent(projectId) + '/zone-c/scenario-editor?' + query,
    { method: 'GET', signal },
  );
}

export type BatchChange = components['schemas']['ZoneCBatchFileInput'];
export type BatchPreview = components['schemas']['ValidateZoneCBatchData'];

export function previewRevision(projectId: string, files: BatchChange[], signal?: AbortSignal) {
  return apiRequest<BatchPreview>(`/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/validate-batch`, {
    method: 'POST', body: { files }, signal,
  });
}

export type PublishedCatalog = components['schemas']['PublishedCatalog'];

export function readPublishedModels(projectId: string, release: string, signal: AbortSignal) {
  const query = release ? '?' + new URLSearchParams({release_id: release}) : '';
  return apiRequest<PublishedCatalog>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/published${query}`,
    { signal },
  );
}
