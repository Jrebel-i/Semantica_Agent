import type { components } from '../api/schema.generated';
import { apiRequest, type ApiRequestOptions, type ApiResult } from './apiClient';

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

export type RequestOptions = Pick<ApiRequestOptions, 'signal' | 'onUnauthorized'>;
export interface SystemReadOptions extends RequestOptions {
  projectId?: string | null;
}

export interface SystemPageOptions extends SystemReadOptions {
  page?: number;
  pageSize?: number;
}

export interface ListSystemEventsParams extends SystemPageOptions {
  category?: EventCategory | '';
  search?: string;
}

// The project in the query and header always comes from a single selection.
export function readSystem<T>(
  path: 'jobs' | 'events' | `jobs/${string}` | `events/${string}`,
  { projectId, signal, onUnauthorized }: SystemReadOptions,
  params: Partial<Record<'page' | 'page_size' | 'category' | 'search' | 'state', string>> = {},
) {
  const query = new URLSearchParams();
  if (projectId) query.set('project_id', projectId);
  for (const [key, value] of Object.entries(params)) {
    if (value) query.set(key, value);
  }
  const suffix = query.toString();
  return apiRequest<T>(`/api/v1/system/${path}${suffix ? '?' + suffix : ''}`, {
    headers: projectId ? { 'X-Semantica-Project': projectId } : {},
    signal,
    onUnauthorized,
  });
}

export function fetchSystemEvents(params: ListSystemEventsParams = {}) {
  return readSystem<PaginatedSystemEvents>('events', params, {
    category: params.category,
    search: params.search?.trim(),
    page: String(params.page ?? 1),
    page_size: String(params.pageSize ?? 10),
  });
}

export function fetchSystemEventDetail(eventId: string, options: SystemReadOptions = {}) {
  return readSystem<SystemEventItem>(`events/${encodeURIComponent(eventId)}`, options);
}

export function createSystemEvent(payload: CreateSystemEventInput, options: RequestOptions = {}) {
  return apiRequest<SystemEventItem>('/api/v1/system/events', {
    method: 'POST',
    body: payload,
    headers: { 'X-Semantica-Project': payload.project_id },
    signal: options.signal,
    onUnauthorized: options.onUnauthorized,
  });
}
