export type ApiOutcomeKind = 'ok' | 'unauthorized' | 'forbidden' | 'validation_error' | 'error';

export const RECHECK_ACCESS_EVENT = 'semantica:recheck-access';
export const AUTH_TOKEN_STORAGE_KEY = 'semantica_access_token';

export function getStoredAccessToken(): string | null {
  if (typeof window === 'undefined') {
    return null;
  }
  try {
    const token = window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)?.trim();
    return token || null;
  } catch {
    return null;
  }
}

export function setStoredAccessToken(token: string): void {
  if (typeof window === 'undefined') {
    return;
  }
  try {
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, token);
  } catch {
    // Ignore storage failures in restricted contexts.
  }
}

export function clearStoredAccessToken(): void {
  if (typeof window === 'undefined') {
    return;
  }
  try {
    window.localStorage.removeItem(AUTH_TOKEN_STORAGE_KEY);
  } catch {
    // Ignore storage failures in restricted contexts.
  }
}

export interface ValidationFieldError {
  loc: string[];
  msg: string;
  type: string;
}

export interface ApiResult<T> {
  kind: ApiOutcomeKind;
  ok: boolean;
  httpStatus: number;
  code: string;
  message: string;
  requestId: string | null;
  data: T | null;
  fieldErrors: ValidationFieldError[];
  aborted?: boolean;
  archiveSha256?: string;
}

export interface ApiEnvelopeLike<T> {
  code: string;
  message: string;
  request_id: string;
  trace_id?: string | null;
  data?: T | null;
}

// Unmounting the authenticated workspace also invalidates writes that have no local signal.
let workspaceGeneration = 0;
export function invalidateWorkbenchRequests() {
  workspaceGeneration += 1;
}

export class RequestGenerationGuard {
  private generation = 0;
  private activeController: AbortController | null = null;

  next(): { generation: number; signal: AbortSignal } {
    if (this.activeController) {
      this.activeController.abort();
    }
    this.generation += 1;
    const controller = new AbortController();
    this.activeController = controller;
    return { generation: this.generation, signal: controller.signal };
  }

  isCurrent(generation: number): boolean {
    return generation === this.generation;
  }

  abort(): void {
    this.generation += 1;
    if (this.activeController) {
      this.activeController.abort();
      this.activeController = null;
    }
  }
}

export interface ApiRequestOptions {
  cache?: RequestCache;
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  headers?: Record<string, string>;
  signal?: AbortSignal;
  includeAuth?: boolean;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

function extractFieldErrors(data: unknown): ValidationFieldError[] {
  if (!data || typeof data !== 'object') {
    return [];
  }
  const maybeErrors = (data as { errors?: unknown }).errors;
  if (!Array.isArray(maybeErrors)) {
    return [];
  }
  return maybeErrors
    .filter((entry): entry is Record<string, unknown> => Boolean(entry && typeof entry === 'object'))
    .map((entry) => ({
      loc: Array.isArray(entry.loc) ? entry.loc.map(String) : [],
      msg: typeof entry.msg === 'string' ? entry.msg : '输入不合法',
      type: typeof entry.type === 'string' ? entry.type : 'value_error',
    }));
}

export function apiRequest<T>(
  path: string,
  options: ApiRequestOptions = {},
): Promise<ApiResult<T>> {
  return request<T>(path, options);
}

export function requestZip(path: string, signal: AbortSignal, expectedSha256: string): Promise<ApiResult<Blob>> {
  const options = { headers: { Accept: 'application/zip, application/json' }, signal, cache: 'no-store' as const };
  return request(path, options, async (response) => {
    if (response.headers.get('Content-Type')?.split(';')[0] !== 'application/zip' ||
        response.headers.get('X-Archive-SHA256') !== expectedSha256) return null;
    const bytes = await response.arrayBuffer();
    const hash = await crypto.subtle.digest('SHA-256', bytes);
    const actual = Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
    return actual === expectedSha256 ? new Blob([bytes], { type: 'application/zip' }) : null;
  });
}

async function request<T>(
  path: string,
  options: ApiRequestOptions,
  decode?: (response: Response) => Promise<T | null>,
): Promise<ApiResult<T>> {
  const {
    method = 'GET',
    body,
    headers = {},
    signal,
    includeAuth = true,
    onUnauthorized,
  } = options;
  const reqHeaders: Record<string, string> = {
    Accept: 'application/json',
    ...headers,
  };
  const token = getStoredAccessToken();
  const scoped = includeAuth && !path.startsWith('/api/v1/auth/') && !path.startsWith('/api/v1/system/version') && !path.startsWith('/api/v1/system/readiness');
  const generation = workspaceGeneration;
  function checkCurrentRequest() {
    if (signal?.aborted || token !== getStoredAccessToken() || (scoped && generation !== workspaceGeneration)) {
      throw new DOMException('Cancelled', 'AbortError');
    }
  }
  if (includeAuth && token && !reqHeaders.Authorization) {
    reqHeaders.Authorization = `Bearer ${token}`;
  }
  let serializedBody: BodyInit | undefined;
  if (body instanceof FormData) {
    serializedBody = body;
  } else if (body !== undefined) {
    reqHeaders['Content-Type'] = 'application/json';
    serializedBody = JSON.stringify(body);
  }

  try {
    const response = await fetch(path, {
      cache: options.cache,
      method,
      headers: reqHeaders,
      body: serializedBody,
      credentials: 'same-origin',
      signal,
    });
    const headerRequestId = response.headers.get('X-Request-Id');
    let parsed: ApiEnvelopeLike<T> | null = null;
    if (response.ok && decode) {
      const data = await decode(response);
      checkCurrentRequest();
      if (data !== null) {
        return { kind: 'ok', ok: true, httpStatus: response.status, code: 'OK', message: '',
          requestId: headerRequestId, data, fieldErrors: [] };
      }
    } else {
      try {
        parsed = (await response.json()) as ApiEnvelopeLike<T>;
      } catch {
        parsed = null;
      }
    }

    // A cancelled response must not clear a later session's token.
    checkCurrentRequest();
    if (scoped && (response.status === 401 ||
      (response.status === 403 && parsed?.code === 'IAM_PERMISSION_DENIED'))) {
      window.dispatchEvent(new CustomEvent(RECHECK_ACCESS_EVENT, { detail: {
        status: response.status, code: parsed?.code ?? 'INVALID_RESPONSE',
        message: parsed?.message || '当前访问权限已失效，请重新核验。', requestId: parsed?.request_id || headerRequestId,
      } }));
    }
    if (!parsed || typeof parsed.code !== 'string') {
      const outcome: ApiResult<T> = {
        kind: response.status === 401 ? 'unauthorized' : response.status === 403 ? 'forbidden' : 'error',
        ok: false,
        httpStatus: response.status,
        code: 'INVALID_RESPONSE',
        message: `服务端返回了非标准响应 (HTTP ${response.status})`,
        requestId: headerRequestId,
        data: null,
        fieldErrors: [],
      };
      if (includeAuth && outcome.kind === 'unauthorized') {
        clearStoredAccessToken();
        onUnauthorized?.({
          code: outcome.code,
          message: outcome.message,
          requestId: outcome.requestId,
        });
      }
      return outcome;
    }

    const requestId = parsed.request_id || headerRequestId;
    const data = (parsed.data ?? null) as T | null;

    if (response.status === 401) {
      if (includeAuth) {
        clearStoredAccessToken();
      }
      onUnauthorized?.({ code: parsed.code, message: parsed.message, requestId });
      return {
        kind: 'unauthorized',
        ok: false,
        httpStatus: 401,
        code: parsed.code,
        message: parsed.message,
        requestId,
        data,
        fieldErrors: [],
      };
    }

    if (response.status === 403) {
      return {
        kind: 'forbidden',
        ok: false,
        httpStatus: 403,
        code: parsed.code,
        message: parsed.message,
        requestId,
        data,
        fieldErrors: [],
      };
    }

    if (response.status === 422) {
      return {
        kind: 'validation_error',
        ok: false,
        httpStatus: 422,
        code: parsed.code,
        message: parsed.message,
        requestId,
        data,
        fieldErrors: extractFieldErrors(data),
      };
    }

    if (response.ok && parsed.code === 'OK') {
      const archiveSha256 = response.headers.get('X-Archive-SHA256');
      return {
        ...(archiveSha256 && { archiveSha256 }),
        kind: 'ok',
        ok: true,
        httpStatus: response.status,
        code: parsed.code,
        message: parsed.message,
        requestId,
        data,
        fieldErrors: [],
      };
    }

    return {
      kind: 'error',
      ok: false,
      httpStatus: response.status,
      code: parsed.code,
      message: parsed.message,
      requestId,
      data,
      fieldErrors: [],
    };
  } catch (error) {
    const aborted = (scoped && generation !== workspaceGeneration) || token !== getStoredAccessToken() ||
      (error instanceof DOMException && error.name === 'AbortError');
    return {
      kind: 'error',
      ok: false,
      httpStatus: 0,
      code: aborted ? 'ABORTED' : 'NETWORK_ERROR',
      message: aborted ? '请求已取消' : '无法连接到后端服务',
      requestId: null,
      data: null,
      fieldErrors: [],
      aborted,
    };
  }
}

export function requestEventStream(path:string, options:ApiRequestOptions) {
  return request<Response>(path, {
    ...options, cache:'no-store', headers:{Accept:'text/event-stream, application/json'},
  }, async response=>response.headers.get('Content-Type')?.split(';')[0]==='text/event-stream'
    ? response : null);
}

const queryTypes={
  csv:'text/csv',
  xlsx:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  json:'application/json',
};
export type ExportFormat=keyof typeof queryTypes;

export function requestQueryExport(projectId:string,id:string,format:ExportFormat,signal:AbortSignal){
  const path='/api/v1/chat/queries/'+encodeURIComponent(id)+'/export?'+new URLSearchParams({format,project_id:projectId});
  const type=queryTypes[format];
  const filename='query-'+id+'.'+format;
  return request(path,{signal,cache:'no-store',headers:{Accept:type}},async response=>{
    const headers=response.headers;
    const expected=headers.get('X-Content-SHA256');
    const length=headers.get('Content-Length');
    if(response.status!==200 || headers.get('Content-Type')?.split(';')[0]!==type ||
      headers.get('Content-Disposition')!=='attachment; filename="'+filename+'"' ||
      headers.get('X-Query-Exec-Id')!==id || !expected || !/^[a-f0-9]{64}$/.test(expected) ||
      !length || !/^[1-9]\d*$/.test(length)) return null;
    const bytes=await response.arrayBuffer();
    if(signal.aborted || bytes.byteLength!==Number(length)) return null;
    const hash=await crypto.subtle.digest('SHA-256',bytes);
    const actual=Array.from(new Uint8Array(hash),b=>b.toString(16).padStart(2,'0')).join('');
    if(signal.aborted || expected!==actual) return null;
    return {filename,blob:new Blob([bytes],{type})};
  });
}

export function requestAuditCsv(path:string,signal:AbortSignal){
  return request(path,{signal,cache:'no-store',headers:{Accept:'text/csv, application/json'}},async response=>{
    if(response.status!==200 || response.headers.get('Content-Type')?.split(';')[0]!=='text/csv') return null;
    const file=await response.blob();
    return file.size?file:null;
  });
}
