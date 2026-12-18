import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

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
  return apiRequest<RoleListData>('/api/v1/iam/roles', { method: 'GET', signal });
}

export async function createRole(input: CreateRoleInput): Promise<ApiResult<RoleItem>> {
  return apiRequest<RoleItem>('/api/v1/iam/roles', {
    method: 'POST',
    body: input,
  });
}

export async function updateRole(
  roleId: string,
  input: UpdateRoleInput,
): Promise<ApiResult<RoleItem>> {
  return apiRequest<RoleItem>(`/api/v1/iam/roles/${encodeURIComponent(roleId)}`, {
    method: 'PUT',
    body: input,
  });
}

export async function listUsers(
  params: { projectId?: string | null; status?: string; search?: string; page?: number; pageSize?: number } = {},
  signal?: AbortSignal,
): Promise<ApiResult<PaginatedIamUsers>> {
  const qs = new URLSearchParams();
  if (params.projectId) {
    qs.set('project_id', params.projectId);
  }
  if (params.status) {
    qs.set('status', params.status);
  }
  if (params.search) {
    qs.set('search', params.search);
  }
  qs.set('page', String(params.page ?? 1));
  qs.set('page_size', String(params.pageSize ?? 50));
  return apiRequest<PaginatedIamUsers>(`/api/v1/iam/users?${qs.toString()}`, {
    cache: 'no-store',
    method: 'GET',
    signal,
  });
}

export async function grantUserAccess(
  input: GrantUserAccessInput,
): Promise<ApiResult<IamUserItem>> {
  return apiRequest<IamUserItem>('/api/v1/iam/dingtalk-grants', {
    method: 'POST',
    body: input,
  });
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
  return apiRequest<ProjectMembersData>(
    `/api/v1/projects/${encodeURIComponent(projectId)}/members`,
    {
      method: 'PUT',
      body: input,
    },
  );
}
