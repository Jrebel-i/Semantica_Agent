import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  RequestGenerationGuard,
  apiRequest,
  clearStoredAccessToken,
  getStoredAccessToken,
  setStoredAccessToken,
} from './apiClient';

describe('RequestGenerationGuard', () => {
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

describe('apiRequest status mapping', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('triggers onUnauthorized on 401 AUTH_TOKEN_EXPIRED', async () => {
    const onUnauthorized = vi.fn();
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            code: 'AUTH_TOKEN_EXPIRED',
            message: 'Token expired',
            request_id: 'req_401_test',
            data: null,
          }),
          { status: 401, headers: { 'Content-Type': 'application/json' } },
        ),
      ),
    );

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
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(
          new Response(
            JSON.stringify({
              code: 'IAM_PERMISSION_DENIED',
              message: 'No project access',
              request_id: 'req_403_test',
              data: null,
            }),
            { status: 403, headers: { 'Content-Type': 'application/json' } },
          ),
        )
        .mockResolvedValueOnce(
          new Response(
            JSON.stringify({
              code: 'VALIDATION_ERROR',
              message: 'Request validation failed',
              request_id: 'req_422_test',
              data: {
                errors: [{ loc: ['body', 'title'], msg: 'too short', type: 'string_too_short' }],
              },
            }),
            { status: 422, headers: { 'Content-Type': 'application/json' } },
          ),
        ),
    );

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
