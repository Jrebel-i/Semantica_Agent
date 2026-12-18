import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type PersonalSkillsListData = components['schemas']['PersonalSkillsListData'];
export type PersonalSkillItem = components['schemas']['PersonalSkillItem'];
export type SkillFileEntryModel = components['schemas']['SkillFileEntryModel'];
export type UploadPersonalSkillData = components['schemas']['UploadPersonalSkillData'];
export type SkillUploadPreviewData = components['schemas']['SkillUploadPreviewData'];
export type DeletePersonalSkillData = components['schemas']['DeletePersonalSkillData'];
export type PersonalEnvVarsData = components['schemas']['PersonalEnvVarsData'];
export type PersonalEnvVarItem = components['schemas']['PersonalEnvVarItem'];
export type ServiceAccountItem = components['schemas']['ServiceAccountItem'];
export type ServiceAccountListData = components['schemas']['ServiceAccountListData'];
export type IssuableProjectOption = components['schemas']['IssuableProjectOption'];
export type ServiceAccountScopeOption = components['schemas']['ServiceAccountScopeOption'];
export type CreateServiceAccountData = components['schemas']['CreateServiceAccountData'];
export type RevokeServiceAccountData = components['schemas']['RevokeServiceAccountData'];
export type VerifiedMcpServiceAccount = components['schemas']['VerifiedMcpServiceAccount'];

export async function fetchPersonalSkills(
  signal?: AbortSignal,
): Promise<ApiResult<PersonalSkillsListData>> {
  return apiRequest<PersonalSkillsListData>('/api/v1/me/skills', { method: 'GET', signal });
}

export async function createPersonalSkill(payload: {
  name: string;
  description: string;
  content: string;
  enabled: boolean;
}): Promise<ApiResult<PersonalSkillItem>> {
  return apiRequest<PersonalSkillItem>('/api/v1/me/skills', {
    method: 'POST',
    body: payload,
  });
}

export async function uploadPersonalSkillPackage(payload: {
  files: File[];
  conflictStrategy?: 'error' | 'overwrite' | 'rename';
  customName?: string | null;
  previewOnly?: boolean;
  enabled?: boolean;
}): Promise<ApiResult<UploadPersonalSkillData>> {
  const form = new FormData();
  for (const file of payload.files) {
    form.append('files', file);
    const relPath =
      (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
    form.append('relative_paths', relPath);
  }
  form.set('conflict_strategy', payload.conflictStrategy ?? 'error');
  if (payload.customName) {
    form.set('custom_name', payload.customName);
  }
  form.set('preview_only', payload.previewOnly ? 'true' : 'false');
  form.set('enabled', (payload.enabled ?? true) ? 'true' : 'false');

  return apiRequest<UploadPersonalSkillData>('/api/v1/me/skills/upload', {
    method: 'POST',
    body: form,
  });
}

export async function updatePersonalSkill(
  skillId: string,
  payload: {
    description?: string | null;
    content?: string | null;
    enabled?: boolean | null;
  },
): Promise<ApiResult<PersonalSkillItem>> {
  return apiRequest<PersonalSkillItem>(
    `/api/v1/me/skills/${encodeURIComponent(skillId)}`,
    {
      method: 'PATCH',
      body: payload,
    },
  );
}

export async function deletePersonalSkill(
  skillId: string,
): Promise<ApiResult<DeletePersonalSkillData>> {
  return apiRequest<DeletePersonalSkillData>(
    `/api/v1/me/skills/${encodeURIComponent(skillId)}`,
    {
      method: 'DELETE',
    },
  );
}

export async function fetchPersonalEnvVars(
  signal?: AbortSignal,
): Promise<ApiResult<PersonalEnvVarsData>> {
  return apiRequest<PersonalEnvVarsData>('/api/v1/me/env-vars', { method: 'GET', signal });
}

export async function savePersonalEnvVars(
  envVars: Array<{ key: string; value?: string | null; secret: boolean }>,
): Promise<ApiResult<PersonalEnvVarsData>> {
  return apiRequest<PersonalEnvVarsData>('/api/v1/me/env-vars', {
    method: 'PUT',
    body: { env_vars: envVars },
  });
}

export async function fetchPersonalServiceAccounts(
  params?: {
    projectId?: string;
    search?: string;
    status?: 'all' | 'active' | 'expired' | 'revoked';
    page?: number;
    pageSize?: number;
  },
  signal?: AbortSignal,
): Promise<ApiResult<ServiceAccountListData>> {
  const qs = new URLSearchParams();
  if (params?.projectId) qs.set('project_id', params.projectId);
  if (params?.search) qs.set('search', params.search);
  if (params?.status && params.status !== 'all') qs.set('status', params.status);
  if (params?.page) qs.set('page', String(params.page));
  if (params?.pageSize) qs.set('page_size', String(params.pageSize));
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiRequest<ServiceAccountListData>(`/api/v1/me/service-accounts${suffix}`, {
    method: 'GET',
    signal,
  });
}

export async function createPersonalServiceAccount(payload: {
  project_id: string;
  name_suffix: string;
  scope: string;
  expires_days: number;
}, signal?: AbortSignal): Promise<ApiResult<CreateServiceAccountData>> {
  return apiRequest<CreateServiceAccountData>('/api/v1/me/service-accounts', {
    method: 'POST',
    signal,
    body: payload,
  });
}

export function verifyPersonalServiceAccount(account: ServiceAccountItem, secret: string, signal: AbortSignal) {
  // An SA rejection must not clear the user's independent browser session.
  return apiRequest<VerifiedMcpServiceAccount>('/api/v1/me/service-accounts/verify', {
    method: 'POST', includeAuth: false, cache: 'no-store', signal,
    headers: { Authorization: `Bearer ${secret}` },
    body: { project_id: account.project_id, required_scope: account.scope },
  });
}

export async function revokePersonalServiceAccount(
  saId: string,
): Promise<ApiResult<RevokeServiceAccountData>> {
  return apiRequest<RevokeServiceAccountData>(
    `/api/v1/me/service-accounts/${encodeURIComponent(saId)}`,
    {
      method: 'DELETE',
    },
  );
}

export type PersonalModelPool = components['schemas']['PersonalModelPool'];

export function fetchModelPool(signal: AbortSignal) {
  return apiRequest<PersonalModelPool>('/api/v1/me/agent-model-bindings', { signal });
}

export function saveModelBinding(agent_id: string, model_ids: string[] | null, signal: AbortSignal) {
  return apiRequest<PersonalModelPool>('/api/v1/me/agent-model-bindings', {
    method: 'PUT', body: { agent_id, model_ids }, signal,
  });
}

export function syncModelPool(signal: AbortSignal) {
  return apiRequest<PersonalModelPool>('/api/v1/me/litellm/sync-models', { method: 'POST', signal });
}
