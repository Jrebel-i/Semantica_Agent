import type { components } from '../api/schema.generated';
import {
  apiRequest,
  clearStoredAccessToken,
  setStoredAccessToken,
  type ApiResult,
} from './apiClient';

export type AdminLoginInput = components['schemas']['AdminLoginInput'];
export type AdminLoginData = components['schemas']['AdminLoginData'];
export type DingTalkStartData = components['schemas']['DingTalkStartData'];
export type DingTalkCallbackInput = components['schemas']['DingTalkCallbackInput'];
export type DingTalkCallbackData = components['schemas']['DingTalkCallbackData'];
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

export async function startDingTalkLogin(
  returnTo?: string,
  redirectUri?: string,
): Promise<ApiResult<DingTalkStartData>> {
  const qs = new URLSearchParams();
  if (returnTo && returnTo.startsWith('/') && !returnTo.startsWith('//')) {
    qs.set('return_to', returnTo);
  }
  if (redirectUri) {
    qs.set('redirect_uri', redirectUri);
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiRequest<DingTalkStartData>(`/api/v1/auth/dingtalk/start${suffix}`, {
    method: 'GET',
    includeAuth: false,
  });
}

export async function completeDingTalkCallback(
  payload: DingTalkCallbackInput,
): Promise<ApiResult<DingTalkCallbackData>> {
  const res = await apiRequest<DingTalkCallbackData>('/api/v1/auth/dingtalk/callback', {
    method: 'POST',
    body: payload,
    includeAuth: false,
  });
  if (res.kind === 'ok' && res.data?.status === 'active' && res.data.access_token) {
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
  if (!res.aborted) clearStoredAccessToken();
  return res;
}
