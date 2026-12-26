import type { SessionData, SessionUser } from '../lib/authApi';

export function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

export function okResponse(requestId: string, data: unknown, message = 'success'): Response {
  return jsonResponse({ code: 'OK', message, request_id: requestId, data });
}

type ActiveSession = Pick<SessionData, 'session_id' | 'authorized_projects'> & {
  expires_at_utc?: string;
  user: Omit<SessionUser, 'auth_method' | 'status'> & { auth_method?: string };
  credential_status?: Partial<NonNullable<SessionData['credential_status']>>;
};

export function activeSessionResponse(requestId: string, session: ActiveSession) {
  const { user_id, username, display_name, auth_method = 'password', role_id, role_name, permissions } = session.user;
  const {
    litellm_sk_bound = false, litellm_sk_masked = null, litellm_base_url,
    dtb_dev_key_bound = false, dtb_dev_key_masked = null,
  } = session.credential_status ?? {};
  return okResponse(requestId, {
    session_id: session.session_id,
    expires_at_utc: session.expires_at_utc ?? '2026-12-14T20:00:00Z',
    user: { user_id, username, display_name, auth_method, status: 'active', role_id, role_name, permissions },
    authorized_projects: session.authorized_projects ?? [],
    credential_status: { litellm_sk_bound, litellm_sk_masked, litellm_base_url, dtb_dev_key_bound, dtb_dev_key_masked },
  } satisfies SessionData);
}

export function deferredResponse() {
  let resolve!: (value: Response) => void;
  const promise = new Promise<Response>(done => { resolve = done; });
  return { promise, resolve };
}

export function systemResponses(migrationHead: string) {
  return (url: string) => {
    if (url.includes('/api/v1/system/version')) {
      return okResponse('req_ver', {
        app_version: '0.1.0',
        git_sha: 'abc1234',
        build_id: '0.1.0+abc1234',
        migration_head: migrationHead,
        web_build: null,
        build_aligned: true,
        alignment_status: 'aligned',
        alignment_reason: 'ok',
        server_time_utc: '2026-12-14T00:00:00Z',
      });
    }
    return okResponse('req_ready', {
      status: 'ready',
      ready: true,
      checks: { database: 'ok', migrations: 'ok' },
      migration_head: migrationHead,
      expected_migration_head: migrationHead,
      detail: 'ready',
      checked_at_utc: '2026-12-14T00:00:00Z',
    }, 'ready');
  };
}
