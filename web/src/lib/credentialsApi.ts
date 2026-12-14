import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type PersonalCredentialsData = components['schemas']['PersonalCredentialsData'];
export type CredentialBindResult = components['schemas']['CredentialBindResult'];
export type BindLiteLlmSkInput = components['schemas']['BindLiteLlmSkInput'];
export type BindDtbDevKeyInput = components['schemas']['BindDtbDevKeyInput'];
export type BindProjectDtbPullKeyInput = components['schemas']['BindProjectDtbPullKeyInput'];
export type BindPlatformSkInput = components['schemas']['BindPlatformSkInput'];
export type RotateCredentialsInput = components['schemas']['RotateCredentialsInput'];
export type CredentialRotationRunData = components['schemas']['CredentialRotationRunData'];

export async function fetchPersonalCredentials(
  signal?: AbortSignal,
): Promise<ApiResult<PersonalCredentialsData>> {
  return apiRequest<PersonalCredentialsData>('/api/v1/me/credentials', {
    method: 'GET',
    signal,
  });
}

export async function bindPersonalLiteLlmSk(
  input: BindLiteLlmSkInput,
): Promise<ApiResult<CredentialBindResult>> {
  return apiRequest<CredentialBindResult>('/api/v1/me/credentials/litellm-sk', {
    method: 'PUT',
    body: input,
  });
}

export async function unbindPersonalLiteLlmSk(): Promise<ApiResult<CredentialBindResult>> {
  return apiRequest<CredentialBindResult>('/api/v1/me/credentials/litellm-sk', {
    method: 'DELETE',
  });
}

export async function bindPersonalDtbDevKey(
  input: BindDtbDevKeyInput,
): Promise<ApiResult<CredentialBindResult>> {
  return apiRequest<CredentialBindResult>('/api/v1/me/credentials/dtb-dev-key', {
    method: 'PUT',
    body: input,
  });
}

export async function unbindPersonalDtbDevKey(): Promise<ApiResult<CredentialBindResult>> {
  return apiRequest<CredentialBindResult>('/api/v1/me/credentials/dtb-dev-key', {
    method: 'DELETE',
  });
}

export async function fetchPlatformCredential(
  signal?: AbortSignal,
): Promise<ApiResult<CredentialBindResult>> {
  return apiRequest<CredentialBindResult>('/api/v1/admin/credentials/platform-sk', {
    method: 'GET',
    signal,
  });
}

export async function bindPlatformCredential(
  input: BindPlatformSkInput,
): Promise<ApiResult<CredentialBindResult>> {
  return apiRequest<CredentialBindResult>('/api/v1/admin/credentials/platform-sk', {
    method: 'PUT',
    body: input,
  });
}

export async function unbindPlatformCredential(): Promise<ApiResult<CredentialBindResult>> {
  return apiRequest<CredentialBindResult>('/api/v1/admin/credentials/platform-sk', {
    method: 'DELETE',
  });
}

export async function rotateCredentialsKek(
  input: RotateCredentialsInput = {},
): Promise<ApiResult<CredentialRotationRunData>> {
  return apiRequest<CredentialRotationRunData>('/api/v1/admin/credentials/rotate', {
    method: 'POST',
    body: input,
  });
}
