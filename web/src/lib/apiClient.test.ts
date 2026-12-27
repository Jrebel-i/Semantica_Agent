import { webcrypto } from 'node:crypto';
import { jsonResponse } from '../test/httpFixtures';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  AUTH_TOKEN_STORAGE_KEY,
  RequestGenerationGuard,
  RECHECK_ACCESS_EVENT,
  apiRequest,
  clearStoredAccessToken,
  getStoredAccessToken,
  invalidateWorkbenchRequests,
  pageQuery,
  querySuffix,
  reportUnauthorized,
  requestQueryExport,
  requestZip,
  setStoredAccessToken,
} from './apiClient';
import { fetchJobs, fetchJobDetail } from './jobsApi';
import { fetchSystemEvents, fetchSystemEventDetail } from './systemApi';

it('omits empty filters, round-trips special characters and preserves explicit paging values', () => {
  for (const search of [null, undefined, '', ' 中文 &+?/# ', '0']) {
    const filters = { search, unused: '', optional: 0 };
    const prefix = querySuffix(filters);
    expect(Boolean(prefix)).toBe(Boolean(search));
    for (const page of [undefined, 0, 1, 5]) for (const pageSize of [undefined, 0, 12]) {
      const actual = new URLSearchParams(pageQuery({ page, pageSize }, 50, filters));
      expect([...actual]).toEqual([
        ...(search ? [['search', search]] : []),
        ['page', String(page ?? 1)], ['page_size', String(pageSize ?? 50)],
      ]);
    }
  }
});

it('reports only unauthorized responses and exposes only the request diagnostics', () => {
  for (const kind of ['ok', 'unauthorized', 'forbidden', 'validation_error', 'error'] as const) {
    for (const requestId of [null, 'request']) {
      const info = { code: 'STATUS', message: 'details', requestId };
      const res = { ...info, kind, httpStatus: 401, ok: false, data: { value: 'private' }, fieldErrors: [] };
      const called = vi.fn();
      const rejected = kind === 'unauthorized';
      expect(reportUnauthorized(res, called)).toBe(rejected);
      expect(called.mock.calls).toEqual(rejected ? [[info]] : []);
      expect(reportUnauthorized(res, undefined)).toBe(rejected);
    }
  }
});

describe('RequestGenerationGuard', () => {
  it('keeps the latest request when an abort listener synchronously starts another request', () => {
    for (const action of ['next', 'abort'] as const) {
      const guard = new RequestGenerationGuard();
      const requests = [guard.next()];
      let staleWasCurrent: boolean | undefined;
      requests[0].signal.addEventListener('abort', () => {
        staleWasCurrent = guard.isCurrent(requests[0].generation);
        requests.push(guard.next());
      });
      const outer = guard[action]();
      const latest = requests[1];
      expect(staleWasCurrent).toBe(false);
      expect(guard.isCurrent(latest.generation)).toBe(true);
      expect(latest.signal.aborted).toBe(false);
      if (outer) expect(outer.signal.aborted).toBe(true);
      guard.abort();
      expect(latest.signal.aborted).toBe(true);
    }
  });

  it('only the latest unrevoked request can publish after any sequence of start / abort', () => {
    for (let mask = 0; mask < 64; mask++) {
      const guard = new RequestGenerationGuard();
      const requests: { generation: number; signal: AbortSignal }[] = [];
      for (let step = 0; step < 6; step++) {
        const cancel = Boolean(mask & (1 << step));
        if (cancel) guard.abort();
        else requests.push(guard.next());
        requests.forEach(({ generation, signal }, i) => {
          const live = !cancel && i === requests.length - 1;
          expect(guard.isCurrent(generation)).toBe(live);
          expect(signal.aborted).toBe(!live);
        });
      }
    }
  });

  it('invalidates older generations and aborts prior signal when next() is called', () => {
    const guard = new RequestGenerationGuard();
    const first = guard.next();
    expect(guard.isCurrent(first.generation)).toBe(true);
    expect(first.signal.aborted).toBe(false);

    const second = guard.next();
    expect(first.signal.aborted).toBe(true);
    expect(guard.isCurrent(first.generation)).toBe(false);
    expect(guard.isCurrent(second.generation)).toBe(true);
  });
});

it('stores the original token, reads trimmed values and tolerates restricted storage', () => {
  for (const token of ['', '  ', ' token ', '中文']) {
    setStoredAccessToken(token);
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBe(token);
    expect(getStoredAccessToken()).toBe(token.trim() || null);
    clearStoredAccessToken();
    expect(getStoredAccessToken()).toBeNull();
  }
  const denied = () => { throw new Error('restricted'); };
  for (const value of [undefined, { get localStorage() { return denied(); } },
    { localStorage: { getItem: denied, setItem: denied, removeItem: denied } }]) {
    vi.stubGlobal('window', value);
    try {
      setStoredAccessToken('unavailable');
      expect(getStoredAccessToken()).toBeNull();
      clearStoredAccessToken();
    } finally {
      vi.unstubAllGlobals();
    }
  }
});

describe('apiRequest status mapping', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    clearStoredAccessToken();
  });

  it.each(['WebCrypto', 'PureJS'])('only publishes matching downloads to the requesting workspace using %s', async implementation => {
    const compute = vi.fn(webcrypto.subtle.digest.bind(webcrypto.subtle));
    vi.stubGlobal('crypto', implementation === 'WebCrypto' ? { subtle: { digest: compute } } : {});
    const digest = 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad';
    for (const zip of [true, false]) for (const corrupt of [true, false]) {
      for (const change of ['none', 'identity', 'project', 'abort']) {
        setStoredAccessToken('current');
        const controller = new AbortController();
        const { signal } = controller;
        const type = zip ? 'application/zip' : 'text/csv';
        vi.stubGlobal('fetch', async () => {
          const response = new Response(corrupt ? 'abd' : 'abc', { headers: {
            'Content-Type': type + '; charset=utf-8', 'X-Archive-SHA256': digest, 'X-Content-SHA256': digest,
            'X-Query-Exec-Id': 'one', 'Content-Length': '3', 'Content-Disposition': 'attachment; filename="query-one.csv"',
          } });
          const read = response.arrayBuffer.bind(response);
          response.arrayBuffer = async () => {
            const bytes = await read();
            if (change === 'identity') setStoredAccessToken('new');
            if (change === 'project') invalidateWorkbenchRequests();
            if (change === 'abort') controller.abort();
            return bytes;
          };
          return response;
        });
        compute.mockClear();
        const result = zip ? await requestZip('/api/v1/zip', signal, digest) :
          await requestQueryExport('p', 'one', 'csv', signal);
        expect(compute).toHaveBeenCalledTimes(implementation === 'WebCrypto' && change !== 'abort' ? 1 : 0);
        if (change !== 'none') expect(result).toMatchObject({ ok: false, data: null, code: 'ABORTED' });
        else if (corrupt) expect(result).toMatchObject({ ok: false, data: null, code: 'INVALID_RESPONSE' });
        else {
          expect(result.ok).toBe(true);
          const file = result.data instanceof Blob ? result.data : result.data?.blob;
          expect(file).toMatchObject({ type, size: 3 });
        }
      }
    }
  });

  it('rejects a matching ZIP if the available digest implementation fails', async () => {
    const digest = 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad';
    const compute = vi.fn().mockRejectedValue(new Error('digest failed'));
    vi.stubGlobal('crypto', { subtle: { digest: compute } });
    vi.stubGlobal('fetch', async () => new Response('abc', { headers: {
      'Content-Type': 'application/zip', 'X-Archive-SHA256': digest,
    } }));
    const result = await requestZip('/api/v1/zip', new AbortController().signal, digest);
    expect(compute).toHaveBeenCalledOnce();
    expect(result).toMatchObject({ ok: false, data: null });
  });

  it('keeps job and event reads scoped and discards late outcomes after every kind of invalidation', async () => {
    const recheck = vi.fn();
    window.addEventListener(RECHECK_ACCESS_EVENT, recheck);
    const reads = [
      { path: 'jobs', read: fetchJobs },
      { path: 'events', read: fetchSystemEvents },
      { path: 'jobs/id%2F1', read: (o: Parameters<typeof fetchJobs>[0]) => fetchJobDetail('id/1', o) },
      { path: 'events/id%2F1', read: (o: Parameters<typeof fetchJobs>[0]) => fetchSystemEventDetail('id/1', o) },
    ];
    try {
      for (const { path, read } of reads) for (const projectId of [null, 'air-dw']) {
        for (const invalidation of ['none', 'identity', 'project', 'abort']) {
          for (const [status, code] of [[200, 'OK'], [401, 'AUTH_TOKEN_EXPIRED'], [403, 'IAM_PERMISSION_DENIED'],
            [403, 'PROJECT_ARCHIVED'], [422, 'VALIDATION_ERROR'], [503, 'SERVICE_NOT_READY']] as const) {
            const controller = new AbortController();
            const onUnauthorized = vi.fn();
            recheck.mockClear();
            setStoredAccessToken('current');
            const fetch = vi.fn(async (_url: string, _init: RequestInit) => {
              if (invalidation === 'identity') setStoredAccessToken('replacement');
              if (invalidation === 'project') invalidateWorkbenchRequests();
              if (invalidation === 'abort') controller.abort();
              return Response.json({ code, message: code, request_id: 'r', data: { name: 'source' } }, { status });
            });
            vi.stubGlobal('fetch', fetch);
            const result = await read({ projectId, signal: controller.signal, onUnauthorized });
            const [url, init] = fetch.mock.calls[0];
            const request = new URL(url, 'https://local.test');
            expect(request.pathname).toBe('/api/v1/system/' + path);
            expect(request.searchParams.get('project_id')).toBe(projectId);
            expect(new Headers(init.headers).get('X-Semantica-Project')).toBe(projectId);
            const current = invalidation === 'none';
            expect(onUnauthorized).toHaveBeenCalledTimes(current && status === 401 ? 1 : 0);
            expect(recheck).toHaveBeenCalledTimes(current && (status === 401 || code === 'IAM_PERMISSION_DENIED') ? 1 : 0);
            expect(getStoredAccessToken()).toBe(invalidation === 'identity' ? 'replacement' :
              current && status === 401 ? null : 'current');
            if (current) expect(result).toMatchObject({ httpStatus: status, code, ok: status === 200 });
            else expect(result).toMatchObject({ aborted: true, data: null, code: 'ABORTED', ok: false });
          }
        }
      }
    } finally {
      window.removeEventListener(RECHECK_ACCESS_EVENT, recheck);
    }
  });

  it('preserves status, metadata and callback semantics across envelope and authentication modes', async () => {
    for (const includeAuth of [true, false]) for (const malformed of [true, false]) {
      for (const [status, kind] of [[200, 'ok'], [401, 'unauthorized'], [403, 'forbidden'],
        [422, 'validation_error'], [503, 'error']] as const) {
        const data = { errors: [{ loc: ['body', 0], msg: 'invalid', type: 'value_error' }] };
        const code = status === 200 ? 'OK' : 'FAILED';
        const headers = { 'X-Request-Id': 'header', 'X-Archive-SHA256': 'digest' };
        const onUnauthorized = vi.fn();
        setStoredAccessToken('current');
        vi.stubGlobal('fetch', async () => malformed ? new Response('gateway', { status, headers }) :
          Response.json({ code, data, message: code, request_id: 'body' }, { status, headers }));
        const result = await apiRequest('/api/v1/system/jobs', { includeAuth, onUnauthorized });
        expect(result).toMatchObject({
          ok: !malformed && status === 200,
          kind: malformed && status !== 401 && status !== 403 ? 'error' : kind,
          code: malformed ? 'INVALID_RESPONSE' : code,
          requestId: malformed ? 'header' : 'body',
          data: malformed ? null : data,
        });
        expect(result.archiveSha256).toBe(!malformed && status === 200 ? 'digest' : undefined);
        expect(result.fieldErrors.map(e => e.loc)).toEqual(!malformed && status === 422 ? [['body', '0']] : []);
        expect(getStoredAccessToken()).toBe(includeAuth && status === 401 ? null : 'current');
        expect(onUnauthorized).toHaveBeenCalledTimes(status === 401 && (includeAuth || !malformed) ? 1 : 0);
      }
    }
  });

  it('triggers onUnauthorized on 401 AUTH_TOKEN_EXPIRED', async () => {
    const onUnauthorized = vi.fn();
    vi.stubGlobal('fetch', async () => jsonResponse({
      code: 'AUTH_TOKEN_EXPIRED', message: 'Token expired', request_id: 'req_401_test', data: null,
    }, 401));

    const res = await apiRequest('/api/v1/system/events', { onUnauthorized });
    expect(res.kind).toBe('unauthorized');
    expect(res.requestId).toBe('req_401_test');
    expect(onUnauthorized).toHaveBeenCalledWith({
      code: 'AUTH_TOKEN_EXPIRED',
      message: 'Token expired',
      requestId: 'req_401_test',
    });
  });

  it('returns forbidden on 403 and validation_error with fieldErrors on 422', async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(jsonResponse({
        code: 'IAM_PERMISSION_DENIED', message: 'No project access', request_id: 'req_403_test', data: null,
      }, 403))
      .mockResolvedValueOnce(jsonResponse({
        code: 'VALIDATION_ERROR', message: 'Request validation failed', request_id: 'req_422_test',
        data: { errors: [{ loc: ['body', 'title'], msg: 'too short', type: 'string_too_short' }] },
      }, 422)));

    const forbiddenRes = await apiRequest('/api/v1/system/events/1');
    expect(forbiddenRes.kind).toBe('forbidden');
    expect(forbiddenRes.requestId).toBe('req_403_test');

    const validationRes = await apiRequest('/api/v1/system/events', { method: 'POST', body: {} });
    expect(validationRes.kind).toBe('validation_error');
    expect(validationRes.requestId).toBe('req_422_test');
    expect(validationRes.fieldErrors).toEqual([
      { loc: ['body', 'title'], msg: 'too short', type: 'string_too_short' },
    ]);
  });
});

it.each([200, 401])('discards stale %s responses when another tab changes identity', async status => {
  setStoredAccessToken('old');
  vi.stubGlobal('fetch', async () => {
    setStoredAccessToken('new');
    return new Response(JSON.stringify({ code: status === 401 ? 'AUTH_TOKEN_EXPIRED' : 'OK',
      data: { name: 'previous' } }), { status });
  });
  try {
    const result = await apiRequest('/api/v1/auth/session');
    expect(result.aborted).toBe(true);
    expect(result.data).toBeNull();
    expect(getStoredAccessToken()).toBe('new');
  } finally {
    clearStoredAccessToken();
    vi.unstubAllGlobals();
  }
});
