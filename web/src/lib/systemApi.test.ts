import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  compareBuildIdentity,
  fetchSystemReadiness,
  fetchSystemVersion,
  type VersionData,
  type WebBuildMeta,
} from './systemApi';

const BASE_API_VERSION: VersionData = {
  app_version: '0.1.0',
  git_sha: 'abc1234',
  build_id: '0.1.0+abc1234',
  migration_head: '0001_foundation_bootstrap',
  web_build: {
    app_version: '0.1.0',
    git_sha: 'abc1234',
    build_id: '0.1.0+abc1234',
    bundle_hash: 'aa11bb22cc33',
    built_at: '2026-12-14T00:00:00Z',
    entry_files: [],
  },
  build_aligned: true,
  alignment_status: 'aligned',
  alignment_reason: 'ok',
  server_time_utc: '2026-12-14T00:00:00Z',
};

const BASE_CLIENT_BUILD: WebBuildMeta = {
  app_version: '0.1.0',
  git_sha: 'abc1234',
  build_id: '0.1.0+abc1234',
  bundle_hash: 'aa11bb22cc33',
  built_at: '2026-12-14T00:00:00Z',
  entry_files: [],
};

describe('compareBuildIdentity', () => {
  it.each<{
    name: string;
    client: WebBuildMeta | null;
    api: VersionData | null;
    expectedStatus: 'aligned' | 'mismatch' | 'unknown';
  }>([
    {
      name: 'aligned client and backend',
      client: BASE_CLIENT_BUILD,
      api: BASE_API_VERSION,
      expectedStatus: 'aligned',
    },
    {
      name: 'dev-server client matches aligned build_id',
      client: { ...BASE_CLIENT_BUILD, bundle_hash: 'dev-server' },
      api: BASE_API_VERSION,
      expectedStatus: 'aligned',
    },
    {
      name: 'backend reports unaligned manifest',
      client: BASE_CLIENT_BUILD,
      api: {
        ...BASE_API_VERSION,
        build_aligned: false,
        alignment_status: 'mismatch',
        alignment_reason: 'build_id mismatch',
      },
      expectedStatus: 'mismatch',
    },
    {
      name: 'stale browser build_id diverges from api',
      client: { ...BASE_CLIENT_BUILD, build_id: '0.1.0+oldsha' },
      api: BASE_API_VERSION,
      expectedStatus: 'mismatch',
    },
    {
      name: 'stale browser bundle_hash diverges from api manifest',
      client: { ...BASE_CLIENT_BUILD, bundle_hash: 'stale0000000' },
      api: BASE_API_VERSION,
      expectedStatus: 'mismatch',
    },
    {
      name: 'missing api version returns unknown',
      client: BASE_CLIENT_BUILD,
      api: null,
      expectedStatus: 'unknown',
    },
  ])('$name', ({ client, api, expectedStatus }) => {
    expect(compareBuildIdentity(client, api).status).toBe(expectedStatus);
  });
});

describe('systemApi fetch helpers', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('parses 503 readiness envelope with request_id preserved', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            code: 'SERVICE_NOT_READY',
            message: 'Database storage file is unavailable',
            request_id: 'req_deadbeef1234',
            data: {
              status: 'not_ready',
              ready: false,
              checks: { database: 'unreachable', migrations: 'unknown' },
              migration_head: null,
              expected_migration_head: '0001_foundation_bootstrap',
              detail: 'Database storage file is unavailable',
              checked_at_utc: '2026-12-14T00:00:00Z',
            },
          }),
          { status: 503, headers: { 'Content-Type': 'application/json' } },
        ),
      ),
    );

    const res = await fetchSystemReadiness();
    expect(res.ok).toBe(false);
    expect(res.httpStatus).toBe(503);
    expect(res.code).toBe('SERVICE_NOT_READY');
    expect(res.requestId).toBe('req_deadbeef1234');
    expect(res.data?.ready).toBe(false);
  });

  it('handles non-json gateway errors safely', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response('Bad Gateway', { status: 502, headers: { 'X-Request-Id': 'req_gw_502' } }),
      ),
    );

    const res = await fetchSystemVersion();
    expect(res.ok).toBe(false);
    expect(res.code).toBe('INVALID_RESPONSE');
    expect(res.requestId).toBe('req_gw_502');
  });
});
