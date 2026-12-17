import type { components } from '../api/schema.generated';
import { apiRequest, requestZip, type ApiResult } from './apiClient';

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
export type ImportLegacyData = components['schemas']['ImportLegacyData'];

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
  const qs = new URLSearchParams();
  if (params.folder) {
    qs.set('folder', params.folder);
  }
  if (params.path) {
    qs.set('path', params.path);
  }
  if (params.commitSha) {
    qs.set('commit_sha', params.commitSha);
  }
  qs.set('page', String(params.page ?? 1));
  qs.set('page_size', String(params.pageSize ?? 8));
  return apiRequest<ZoneCFilesData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/files?${qs.toString()}`,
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
  const qs = new URLSearchParams();
  if (params.entityKind) {
    qs.set('entity_kind', params.entityKind);
  }
  if (params.origin) {
    qs.set('origin', params.origin);
  }
  if (params.bindingStatus) {
    qs.set('binding_status', params.bindingStatus);
  }
  if (params.search && params.search.trim()) {
    qs.set('search', params.search.trim());
  }
  if (params.entityRef) {
    qs.set('entity_ref', params.entityRef);
  }
  qs.set('page', String(params.page ?? 1));
  qs.set('page_size', String(params.pageSize ?? 6));
  return apiRequest<ZoneCEntitiesData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/entities?${qs.toString()}`,
    { method: 'GET', signal },
  );
}

export async function validateZoneCDraft(
  projectId: string,
  payload: {
    filePath: string;
    snapshot?: string;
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
        a_snapshot_ref: payload.snapshot,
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

export async function importZoneCLegacy(
  projectId: string,
  payload: {
    domain: string;
    legacyConceptsYaml?: string | null;
    legacyMetricsYaml?: string | null;
  },
): Promise<ApiResult<ImportLegacyData>> {
  return apiRequest<ImportLegacyData>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/import-legacy`,
    {
      method: 'POST',
      body: {
        domain: payload.domain,
        legacy_concepts_yaml: payload.legacyConceptsYaml ?? null,
        legacy_metrics_yaml: payload.legacyMetricsYaml ?? null,
      },
    },
  );
}

export async function listZoneCCommits(
  projectId: string,
  params?: { proposalId?: string },
  signal?: AbortSignal,
): Promise<ApiResult<ZoneCCommitRunsData>> {
  const qs = new URLSearchParams();
  if (params?.proposalId) qs.set('proposal_id', params.proposalId);
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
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
  const query = new URLSearchParams();
  for (const key of ['commit_sha', 'batch_id', 'entity_ref'] as const) {
    const value = version[key];
    if (value) query.set(key, value);
  }
  return apiRequest<MappingLedger>(
    `/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/mapping-ledger${query.size ? '?' + query : ''}`,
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

export function downloadOssie(projectId: string, releaseId: string, signal: AbortSignal, scope: OssieScope, digest: string) {
  const params = new URLSearchParams({ release_id: releaseId, scope, expected_sha256: digest });
  return requestZip(`${ossiePath(projectId)}?${params}`, signal, digest);
}

export type ScenarioCatalog = components['schemas']['ScenarioCatalog'];
export type ScenarioDetail = components['schemas']['ScenarioDetail'];
export type ScenarioTarget = components['schemas']['ScenarioTarget'];
export type ScenarioDocument = components['schemas']['ScenarioDocument'];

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

export function previewRevision(projectId: string, files: BatchChange[], snapshot?: string | null, signal?: AbortSignal) {
  return apiRequest<BatchPreview>(`/api/v1/knowledge/${encodeURIComponent(projectId)}/zone-c/validate-batch`, {
    method: 'POST', body: { files, a_snapshot_ref: snapshot }, signal,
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
