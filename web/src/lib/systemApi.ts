export interface WebBuildMeta {
  app_version: string;
  git_sha: string;
  build_id: string;
  bundle_hash: string;
  built_at: string;
  entry_files?: string[];
}

export interface ApiEnvelope<T> {
  code: string;
  message: string;
  request_id: string;
  trace_id?: string | null;
  data: T | null;
}

export interface VersionData {
  app_version: string;
  git_sha: string;
  build_id: string;
  migration_head: string;
  web_build: WebBuildMeta | null;
  build_aligned: boolean;
  alignment_status: 'aligned' | 'mismatch' | 'web_manifest_missing';
  alignment_reason: string;
  server_time_utc: string;
}

export interface ReadinessData {
  status: 'ready' | 'not_ready';
  ready: boolean;
  checks: {
    database: 'ok' | 'unreachable' | 'error';
    migrations: 'ok' | 'out_of_sync' | 'missing' | 'unknown';
  };
  migration_head: string | null;
  expected_migration_head: string;
  detail: string;
  checked_at_utc: string;
}

export interface SystemResult<T> {
  ok: boolean;
  httpStatus: number;
  code: string;
  message: string;
  requestId: string | null;
  data: T | null;
}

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

async function fetchEnvelope<T>(path: string, signal?: AbortSignal): Promise<SystemResult<T>> {
  try {
    const response = await fetch(path, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      signal,
    });
    const headerRequestId = response.headers.get('X-Request-Id');
    let parsed: ApiEnvelope<T> | null = null;
    try {
      parsed = (await response.json()) as ApiEnvelope<T>;
    } catch {
      parsed = null;
    }

    if (!parsed || typeof parsed.code !== 'string') {
      return {
        ok: false,
        httpStatus: response.status,
        code: 'INVALID_RESPONSE',
        message: `服务端返回了非标准响应 (HTTP ${response.status})`,
        requestId: headerRequestId,
        data: null,
      };
    }

    return {
      ok: response.ok && parsed.code === 'OK',
      httpStatus: response.status,
      code: parsed.code,
      message: parsed.message,
      requestId: parsed.request_id || headerRequestId,
      data: parsed.data,
    };
  } catch (error) {
    const isAbort = error instanceof DOMException && error.name === 'AbortError';
    return {
      ok: false,
      httpStatus: 0,
      code: isAbort ? 'ABORTED' : 'NETWORK_ERROR',
      message: isAbort ? '请求已取消' : '无法连接到后端服务',
      requestId: null,
      data: null,
    };
  }
}

export function fetchSystemVersion(signal?: AbortSignal): Promise<SystemResult<VersionData>> {
  return fetchEnvelope<VersionData>('/api/v1/system/version', signal);
}

export function fetchSystemReadiness(signal?: AbortSignal): Promise<SystemResult<ReadinessData>> {
  return fetchEnvelope<ReadinessData>('/api/v1/system/readiness', signal);
}
