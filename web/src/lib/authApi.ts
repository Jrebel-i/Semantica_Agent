import type { components } from '../api/schema.generated';
import {
  apiRequest,
  clearStoredAccessToken,
  setStoredAccessToken,
  type ApiResult,
} from './apiClient';

export type AdminLoginInput = components['schemas']['AdminLoginInput'];
export type AdminLoginData = components['schemas']['AdminLoginData'];
export type SessionData = components['schemas']['SessionData'];
export type SessionUser = components['schemas']['SessionUser'];
export type LogoutData = components['schemas']['LogoutData'];

export async function loginWithAdminPassword(
  payload: AdminLoginInput,
): Promise<ApiResult<AdminLoginData>> {
  const res = await apiRequest<AdminLoginData>('/api/v1/auth/admin/login', {
    method: 'POST',
    body: payload,
    includeAuth: false,
  });
  if (res.kind === 'ok' && res.data?.access_token) {
    setStoredAccessToken(res.data.access_token);
  }
  return res;
}

export function fetchCurrentSession(
  signal?: AbortSignal,
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void,
): Promise<ApiResult<SessionData>> {
  return apiRequest<SessionData>('/api/v1/auth/session', {
    signal,
    onUnauthorized,
  });
}

export async function logoutCurrentSession(): Promise<ApiResult<LogoutData>> {
  const res = await apiRequest<LogoutData>('/api/v1/auth/logout', {
    method: 'POST',
  });
  clearStoredAccessToken();
  return res;
}
