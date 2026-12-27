import { sha256Hex } from './sha256';

export type ApiOutcomeKind = 'ok' | 'unauthorized' | 'forbidden' | 'validation_error' | 'error';

export const RECHECK_ACCESS_EVENT = 'semantica:recheck-access';
export const AUTH_TOKEN_STORAGE_KEY = 'semantica_access_token';

// Restricted contexts may reject both localStorage access and individual operations.
function withTokenStorage<T>(operation: (storage: Storage) => T): T | null {
  if (typeof window === 'undefined') return null;
  try {
    return operation(window.localStorage);
  } catch {
    return null;
  }
}

export function getStoredAccessToken(): string | null {
  return withTokenStorage(store => store.getItem(AUTH_TOKEN_STORAGE_KEY)?.trim() || null);
}

export function setStoredAccessToken(token: string): void {
  withTokenStorage(store => store.setItem(AUTH_TOKEN_STORAGE_KEY, token));
}

export function clearStoredAccessToken(): void {
  withTokenStorage(store => store.removeItem(AUTH_TOKEN_STORAGE_KEY));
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

  private replace(controller: AbortController | null) {
    const previous = this.activeController;
    const generation = ++this.generation;
    this.activeController = controller;
    // Abort listeners run synchronously and can start the next generation.
    previous?.abort();
    return generation;
  }

  next(): { generation: number; signal: AbortSignal } {
    const controller = new AbortController();
    return { generation: this.replace(controller), signal: controller.signal };
  }

  isCurrent(generation: number): boolean {
    return generation === this.generation;
  }

  abort(): void {
    this.replace(null);
  }
}

export interface ApiRequestOptions {
  cache?: RequestCache;
  strictEnvelope?: boolean;
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  headers?: Record<string, string>;
  signal?: AbortSignal;
  includeAuth?: boolean;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function reportUnauthorized(res: ApiResult<unknown>, notify: ApiRequestOptions['onUnauthorized']) {
  if (res.kind !== 'unauthorized') return false;
  notify?.({ code: res.code, message: res.message, requestId: res.requestId });
  return true;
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

type QueryFields = Record<string, string | number | null | undefined>;

// Optional filters omit empty values. Pass a string when zero is a meaningful value.
export function querySuffix(fields: QueryFields): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(fields)) {
    if (value) params.set(key, String(value));
  }
  return params.size ? `?${params}` : '';
}

export function pageQuery(params: { page?: number; pageSize?: number }, defaultSize: number, filters: QueryFields) {
  return querySuffix({
    ...filters,
    page: String(params.page ?? 1),
    page_size: String(params.pageSize ?? defaultSize),
  });
}

export function apiRequest<T>(
  path: string,
  options: ApiRequestOptions = {},
): Promise<ApiResult<T>> {
  return request<T>(path, options);
}

export function apiGet<T>(path: string, signal?: AbortSignal): Promise<ApiResult<T>> {
  return apiRequest<T>(path, { method: 'GET', signal });
}

export function apiWrite<T>(method: 'POST' | 'PUT' | 'PATCH', path: string, body: unknown): Promise<ApiResult<T>> {
  return apiRequest<T>(path, { method, body });
}

function mediaType(response: Response) {
  return response.headers.get('Content-Type')?.split(';')[0];
}

async function verifiedBlob(response: Response, type: string, expected: string, signal?: AbortSignal, length?: number) {
  const bytes = await response.arrayBuffer();
  if (signal?.aborted || (length !== undefined && bytes.byteLength !== length)) return null;
  const actual = await sha256Hex(bytes, signal);
  return signal?.aborted || actual !== expected ? null : new Blob([bytes], { type });
}

export function requestZip(path: string, signal: AbortSignal, expectedSha256: string): Promise<ApiResult<Blob>> {
  const options = { headers: { Accept: 'application/zip, application/json' }, signal, cache: 'no-store' as const };
  return request(path, options, async response => {
    if (mediaType(response) !== 'application/zip' || response.headers.get('X-Archive-SHA256') !== expectedSha256) return null;
    return verifiedBlob(response, 'application/zip', expectedSha256, signal);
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
    const { status: httpStatus } = response;
    const envelope = parsed && typeof parsed.code === 'string' ? parsed : null;
    const rawValidEnvelope = !options.strictEnvelope || (
      !!envelope &&
      typeof envelope.message === 'string' &&
      typeof envelope.request_id === 'string' &&
      !!envelope.request_id.trim() &&
      Object.prototype.hasOwnProperty.call(envelope, 'data')
    );
    const invalidStrict = response.ok && envelope?.code === 'OK' && !rawValidEnvelope;
    const code = invalidStrict ? 'INVALID_RESPONSE' : envelope ? envelope.code : 'INVALID_RESPONSE';
    const message = invalidStrict
      ? '响应信封格式异常。'
      : envelope ? envelope.message : `服务端返回了非标准响应 (HTTP ${httpStatus})`;
    const requestId = options.strictEnvelope
      ? ((envelope && typeof envelope.request_id === 'string' && envelope.request_id.trim()) || headerRequestId)
      : (envelope?.request_id || headerRequestId);
    const data = invalidStrict ? null : (envelope?.data ?? null);
    let kind: ApiOutcomeKind = 'error';
    if (httpStatus === 401) {
      kind = 'unauthorized';
      if (includeAuth) clearStoredAccessToken();
      if (includeAuth || envelope) onUnauthorized?.({ code, message, requestId });
    } else if (httpStatus === 403) {
      kind = 'forbidden';
    } else if (httpStatus === 422 && envelope) {
      kind = 'validation_error';
    } else if (response.ok && code === 'OK' && rawValidEnvelope) {
      kind = 'ok';
    }
    const archiveSha256 = kind === 'ok' && response.headers.get('X-Archive-SHA256');
    return {
      ...(archiveSha256 && { archiveSha256 }),
      kind,
      ok: kind === 'ok',
      httpStatus,
      code,
      message,
      requestId,
      data,
      fieldErrors: kind === 'validation_error' ? extractFieldErrors(data) : [],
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
  }, async response=>mediaType(response) === 'text/event-stream'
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
    if(response.status!==200 || mediaType(response) !== type ||
      headers.get('Content-Disposition')!=='attachment; filename="'+filename+'"' ||
      headers.get('X-Query-Exec-Id')!==id || !expected || !/^[a-f0-9]{64}$/.test(expected) ||
      !length || !/^[1-9]\d*$/.test(length)) return null;
    const blob = await verifiedBlob(response, type, expected, signal, Number(length));
    return blob ? { filename, blob } : null;
  });
}

export function requestAuditCsv(path:string,signal:AbortSignal){
  return request(path,{signal,cache:'no-store',headers:{Accept:'text/csv, application/json'}},async response=>{
    if(response.status!==200 || mediaType(response) !== 'text/csv') return null;
    const file=await response.blob();
    return file.size?file:null;
  });
}
