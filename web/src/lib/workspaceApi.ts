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
