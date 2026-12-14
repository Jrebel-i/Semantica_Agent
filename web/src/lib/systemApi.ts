import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from './apiClient';

export type WebBuildMeta = components['schemas']['WebBuildMeta'];
export type VersionData = components['schemas']['VersionData'];
export type ReadinessData = components['schemas']['ReadinessData'];
export type SystemEventItem = components['schemas']['SystemEventItem'];
export type PaginatedSystemEvents = components['schemas']['PaginatedData_SystemEventItem_'];
export type CreateSystemEventInput = components['schemas']['CreateSystemEventInput'];
export type EventCategory = SystemEventItem['category'];
export type EventSeverity = SystemEventItem['severity'];

export type SystemResult<T> = ApiResult<T>;

export interface BuildComparisonResult {
  status: 'aligned' | 'mismatch' | 'unknown';
  reason: string;
}

declare global {
  interface Window {
    __SEMANTICA_BUILD__?: WebBuildMeta;
  }
}

function readMetaTag(name: string): string | null {
  if (typeof document === 'undefined') {
    return null;
  }
  const el = document.querySelector(`meta[name="${name}"]`);
  const content = el?.getAttribute('content')?.trim();
  return content || null;
}

export function readClientBuildMeta(): WebBuildMeta | null {
  if (typeof window !== 'undefined' && window.__SEMANTICA_BUILD__) {
    return window.__SEMANTICA_BUILD__;
  }
  const appVersion = readMetaTag('semantica-app-version');
  const buildId = readMetaTag('semantica-build-id');
  const bundleHash = readMetaTag('semantica-bundle-hash');
  if (!buildId || !bundleHash) {
    return null;
  }
  const [, gitSha = 'unknown'] = buildId.split('+');
  return {
    app_version: appVersion || '0.1.0',
    git_sha: gitSha,
    build_id: buildId,
    bundle_hash: bundleHash,
    built_at: '',
    entry_files: [],
  };
}

export function compareBuildIdentity(
  clientBuild: WebBuildMeta | null,
  apiVersion: VersionData | null,
): BuildComparisonResult {
  if (!apiVersion) {
    return {
      status: 'unknown',
      reason: '尚未获取到后端版本信息',
    };
  }
  if (!apiVersion.build_aligned) {
    return {
      status: 'mismatch',
      reason: apiVersion.alignment_reason || '后端与静态资源构建清单不一致',
    };
  }
  if (clientBuild) {
    if (clientBuild.build_id !== apiVersion.build_id) {
      return {
        status: 'mismatch',
        reason: `浏览器构建标识 (${clientBuild.build_id}) 与后端 (${apiVersion.build_id}) 不一致`,
      };
    }
    if (
      clientBuild.bundle_hash !== 'dev-server' &&
      apiVersion.web_build &&
      clientBuild.bundle_hash !== apiVersion.web_build.bundle_hash
    ) {
      return {
        status: 'mismatch',
        reason: `浏览器静态资源哈希 (${clientBuild.bundle_hash}) 与服务端清单 (${apiVersion.web_build.bundle_hash}) 不一致`,
      };
    }
  }
  return {
    status: 'aligned',
    reason: `前后端构建已对齐 (${apiVersion.build_id})`,
  };
}

export function fetchSystemVersion(signal?: AbortSignal): Promise<ApiResult<VersionData>> {
  return apiRequest<VersionData>('/api/v1/system/version', { signal });
}

export function fetchSystemReadiness(signal?: AbortSignal): Promise<ApiResult<ReadinessData>> {
  return apiRequest<ReadinessData>('/api/v1/system/readiness', { signal });
}

export interface ListSystemEventsParams {
  projectId?: string | null;
  category?: EventCategory | '';
  search?: string;
  page?: number;
  pageSize?: number;
  signal?: AbortSignal;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function fetchSystemEvents(
  params: ListSystemEventsParams = {},
): Promise<ApiResult<PaginatedSystemEvents>> {
  const qs = new URLSearchParams();
  if (params.projectId) {
    qs.set('project_id', params.projectId);
  }
  if (params.category) {
    qs.set('category', params.category);
  }
  if (params.search?.trim()) {
    qs.set('search', params.search.trim());
  }
  qs.set('page', String(params.page ?? 1));
  qs.set('page_size', String(params.pageSize ?? 10));

  const headers: Record<string, string> = {};
  if (params.projectId) {
    headers['X-Semantica-Project'] = params.projectId;
  }

  return apiRequest<PaginatedSystemEvents>(`/api/v1/system/events?${qs.toString()}`, {
    headers,
    signal: params.signal,
    onUnauthorized: params.onUnauthorized,
  });
}

export function fetchSystemEventDetail(
  eventId: string,
  options: {
    projectId?: string | null;
    signal?: AbortSignal;
    onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
  } = {},
): Promise<ApiResult<SystemEventItem>> {
  const qs = new URLSearchParams();
  const headers: Record<string, string> = {};
  if (options.projectId) {
    qs.set('project_id', options.projectId);
    headers['X-Semantica-Project'] = options.projectId;
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiRequest<SystemEventItem>(
    `/api/v1/system/events/${encodeURIComponent(eventId)}${suffix}`,
    {
      headers,
      signal: options.signal,
      onUnauthorized: options.onUnauthorized,
    },
  );
}

export function createSystemEvent(
  payload: CreateSystemEventInput,
  options: {
    signal?: AbortSignal;
    onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
  } = {},
): Promise<ApiResult<SystemEventItem>> {
  return apiRequest<SystemEventItem>('/api/v1/system/events', {
    method: 'POST',
    body: payload,
    headers: { 'X-Semantica-Project': payload.project_id },
    signal: options.signal,
    onUnauthorized: options.onUnauthorized,
  });
}
