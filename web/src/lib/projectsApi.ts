import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';
import type { WorkbenchViewId } from './routes';

export type ProjectType = 'warehouse' | 'knowledge_only';
export type SqlDialect = 'Doris' | 'Presto';
export type ProjectStatus = 'provisioning' | 'active' | 'init_failed' | 'archived';

export type ProvisionStepState = components['schemas']['ProvisionStepState'];
export type ProjectItem = components['schemas']['ProjectItem'];
export type ProjectListData = components['schemas']['ProjectListData'];
export type WarehouseOverviewData = components['schemas']['WarehouseOverviewData'];
export type CreateProjectInput = components['schemas']['CreateProjectInput'];
export type UpdateProjectInput = components['schemas']['UpdateProjectInput'];

export async function listProjects(signal?: AbortSignal): Promise<ApiResult<ProjectListData>> {
  return apiRequest<ProjectListData>('/api/v1/projects', { method: 'GET', signal });
}

export async function createProject(input: CreateProjectInput): Promise<ApiResult<ProjectItem>> {
  return apiRequest<ProjectItem>('/api/v1/projects', {
    method: 'POST',
    body: input,
  });
}

export async function updateProject(
  projectId: string,
  input: UpdateProjectInput,
): Promise<ApiResult<ProjectItem>> {
  return apiRequest<ProjectItem>(`/api/v1/projects/${encodeURIComponent(projectId)}`, {
    method: 'PATCH',
    body: input,
  });
}

export async function retryProjectProvisioning(
  projectId: string,
): Promise<ApiResult<ProjectItem>> {
  return apiRequest<ProjectItem>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/provision/retry`,
    { method: 'POST' },
  );
}

export async function fetchWarehouseOverview(
  projectId: string,
  signal?: AbortSignal,
): Promise<ApiResult<WarehouseOverviewData>> {
  return apiRequest<WarehouseOverviewData>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/warehouse-overview`,
    { method: 'GET', signal },
  );
}

export function isWarehouseOnlySubView(view: WorkbenchViewId, subView: string | null): boolean {
  if (view === 'knowledge' && (subView === 'warehouse' || subView === 'mapping')) {
    return true;
  }
  if (view === 'builds' && (subView === 'dtb-pull' || subView === 'diff')) {
    return true;
  }
  if (view === 'distillation' && (subView === 'alignment' || subView === 'coldstart')) {
    return true;
  }
  return false;
}
