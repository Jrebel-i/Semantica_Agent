import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type ChangeAdminPasswordData = components['schemas']['ChangeAdminPasswordData'];
export type PlatformSkConfigData = components['schemas']['PlatformSkConfigData'];
export type UpdatePlatformSkConfigInput = components['schemas']['UpdatePlatformSkConfigInput'];
export type InfraServiceItem = components['schemas']['InfraServiceItem'];
export type InfraServicesListData = components['schemas']['InfraServicesListData'];
export type UpdateInfraServiceInput = components['schemas']['UpdateInfraServiceInput'];

export async function changeAdminPassword(payload: {
  old_password: string;
  new_password: string;
}): Promise<ApiResult<ChangeAdminPasswordData>> {
  return apiRequest<ChangeAdminPasswordData>('/api/v1/admin/password', {
    method: 'PUT',
    body: payload,
  });
}

export async function fetchPlatformSkConfig(
  signal?: AbortSignal,
): Promise<ApiResult<PlatformSkConfigData>> {
  return apiRequest<PlatformSkConfigData>('/api/v1/admin/platform-sk', {
    method: 'GET',
    signal,
  });
}

export async function updatePlatformSkConfig(
  payload: UpdatePlatformSkConfigInput,
): Promise<ApiResult<PlatformSkConfigData>> {
  return apiRequest<PlatformSkConfigData>('/api/v1/admin/platform-sk', {
    method: 'PUT',
    body: payload,
  });
}

export async function fetchInfraServices(
  signal?: AbortSignal,
): Promise<ApiResult<InfraServicesListData>> {
  return apiRequest<InfraServicesListData>('/api/v1/admin/infra/services', {
    method: 'GET',
    signal,
  });
}

export async function updateInfraService(
  serviceId: string,
  payload: UpdateInfraServiceInput,
): Promise<ApiResult<InfraServiceItem>> {
  return apiRequest<InfraServiceItem>(
    `/api/v1/admin/infra/services/${encodeURIComponent(serviceId)}`,
    {
      method: 'PUT',
      body: payload,
    },
  );
}

export async function runInfraServiceHealthcheck(
  serviceId: string,
): Promise<ApiResult<InfraServiceItem>> {
  return apiRequest<InfraServiceItem>(
    `/api/v1/admin/infra/services/${encodeURIComponent(serviceId)}/healthcheck`,
    {
      method: 'POST',
    },
  );
}
