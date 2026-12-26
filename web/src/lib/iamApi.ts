import type { components } from '../api/schema.generated';
import { apiGet, apiRequest, apiWrite, pageQuery, type ApiResult } from './apiClient';

export type PermissionCatalogItem = components['schemas']['PermissionCatalogItem'];
export type RoleItem = components['schemas']['RoleItem'];
export type RoleListData = components['schemas']['RoleListData'];
export type CreateRoleInput = components['schemas']['CreateRoleInput'];
export type UpdateRoleInput = components['schemas']['UpdateRoleInput'];
export type IamUserItem = components['schemas']['IamUserItem'];
export type PaginatedIamUsers = components['schemas']['PaginatedData_IamUserItem_'];
export type GrantUserAccessInput = components['schemas']['GrantUserAccessInput'];
export type ProjectMemberItem = components['schemas']['ProjectMemberItem'];
export type ProjectMembersData = components['schemas']['ProjectMembersData'];
export type UpdateProjectMembersInput = components['schemas']['UpdateProjectMembersInput'];

export async function listRoles(signal?: AbortSignal): Promise<ApiResult<RoleListData>> {
  return apiGet<RoleListData>('/api/v1/iam/roles', signal);
}

export async function createRole(input: CreateRoleInput): Promise<ApiResult<RoleItem>> {
  return apiWrite<RoleItem>('POST', '/api/v1/iam/roles', input);
}

export async function updateRole(
  roleId: string,
  input: UpdateRoleInput,
): Promise<ApiResult<RoleItem>> {
  return apiWrite<RoleItem>('PUT', `/api/v1/iam/roles/${encodeURIComponent(roleId)}`, input);
}

export async function listUsers(
  params: { projectId?: string | null; status?: string; search?: string; page?: number; pageSize?: number } = {},
  signal?: AbortSignal,
): Promise<ApiResult<PaginatedIamUsers>> {
  const suffix = pageQuery(params, 50, {
    project_id: params.projectId,
    status: params.status,
    search: params.search,
  });
  return apiRequest<PaginatedIamUsers>(`/api/v1/iam/users${suffix}`, {
    cache: 'no-store',
    method: 'GET',
    signal,
  });
}

export async function grantUserAccess(
  input: GrantUserAccessInput,
): Promise<ApiResult<IamUserItem>> {
  return apiWrite<IamUserItem>('POST', '/api/v1/iam/dingtalk-grants', input);
}

export async function listProjectMembers(
  projectId: string,
  signal?: AbortSignal,
): Promise<ApiResult<ProjectMembersData>> {
  return apiRequest<ProjectMembersData>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/members`,
    { method: 'GET', cache: 'no-store', signal },
  );
}

export async function updateProjectMembers(
  projectId: string,
  input: UpdateProjectMembersInput,
): Promise<ApiResult<ProjectMembersData>> {
  return apiWrite<ProjectMembersData>(
    'PUT',
    `/api/v1/projects/${encodeURIComponent(projectId)}/members`,
    input,
  );
}
