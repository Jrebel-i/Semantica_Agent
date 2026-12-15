import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function sessionForRole(roleId: 'admin' | 'maintainer') {
  const isAdmin = roleId === 'admin';
  return jsonResponse({
    code: 'OK',
    message: 'success',
    request_id: 'req_sess',
    data: {
      session_id: 'sess_ops',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: isAdmin ? 'usr_admin' : 'usr_maint',
        username: isAdmin ? 'ops-admin' : 'maint',
        display_name: isAdmin ? 'Ops Admin' : 'Maintainer',
        auth_method: 'password',
        status: 'active',
        role_id: roleId,
        role_name: isAdmin ? '平台管理员' : '知识与项目维护者',
        permissions: isAdmin
          ? ['ask:chat', 'personal:workspace', 'iam:grant_users', 'admin:platform']
          : ['ask:chat', 'personal:workspace', 'iam:grant_users'],
      },
      authorized_projects: [],
      credential_status: {
        litellm_sk_bound: false,
        litellm_sk_masked: null,
        litellm_base_url: null,
        dtb_dev_key_bound: false,
        dtb_dev_key_masked: null,
      },
    },
  });
}

describe('PlatformAdminFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it(
    'hides platform tab for non-admin, preserves Platform SK on field edits, rejects failing infra candidate, probes live health, and logs out on password change',
    async () => {
      const user = userEvent.setup();

      // 1. Non-admin maintainer visiting /governance cannot see tab-gov-platform
      window.history.pushState({}, '', '/governance');
      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
          const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
          if (url.pathname === '/api/v1/auth/session') return sessionForRole('maintainer');
          if (url.pathname === '/api/v1/projects') {
            return jsonResponse({ code: 'OK', message: 'success', request_id: 'r', data: { items: [], total: 0 } });
          }
          if (url.pathname === '/api/v1/iam/users') {
            return jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'r',
              data: { items: [], total: 0, page: 1, page_size: 20 },
            });
          }
          if (url.pathname === '/api/v1/iam/roles') {
            return jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'r',
              data: { items: [], permission_catalog: [] },
            });
          }
          throw new Error(`Unexpected maintainer fetch: ${url.pathname}`);
        }),
      );

      render(<App />);
      expect(await screen.findByTestId('tab-gov-rbac')).toBeInTheDocument();
      expect(screen.queryByTestId('tab-gov-platform')).not.toBeInTheDocument();
      cleanup();
      vi.unstubAllGlobals();

      // 2. Platform admin flow
      window.history.pushState({}, '', '/governance');
      const platformState = {
        bound: false,
        masked_key: null as string | null,
        key_version: null as string | null,
        base_url: 'https://litellm-gateway.internal.corp/v1',
        approved_base_urls: ['https://litellm-gateway.internal.corp/v1'],
        default_distill_model: '',
        default_verify_model: '',
        version: 1,
        updated_at_utc: '2026-12-14T00:00:00Z',
      };

      const embeddingState = {
        service_id: 'embedding',
        display_name: 'Embedding 向量化服务',
        component: 'TEI',
        endpoint: '',
        params: { model: 'BAAI/bge-m3', dim: 1024 },
        secret_bound: false,
        secret_masked: null as string | null,
        key_version: null as string | null,
        version: 1,
        requires_rebuild: false,
        health_status: 'unconfigured',
        snapshot_stale: false,
        last_latency_ms: null as number | null,
        last_checked_at_utc: null as string | null,
        last_error: null as string | null,
        last_probe_resource: null as string | null,
        last_probe_cleaned: true,
        updated_at_utc: '2026-12-14T00:00:00Z',
      };

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost');
        const path = url.pathname;
        const method = (init?.method || 'GET').toUpperCase();

        if (path === '/api/v1/auth/session') return sessionForRole('admin');
        if (path === '/api/v1/projects') {
          return jsonResponse({ code: 'OK', message: 'success', request_id: 'r', data: { items: [], total: 0 } });
        }
        if (path === '/api/v1/admin/platform-sk' && method === 'GET') {
          return jsonResponse({ code: 'OK', message: 'success', request_id: 'r', data: platformState });
        }
        if (path === '/api/v1/admin/platform-sk' && method === 'PUT') {
          const body = JSON.parse(String(init?.body || '{}')) as {
            secret_action: string;
            default_distill_model: string;
          };
          if (body.secret_action === 'replace') {
            platformState.bound = true;
            platformState.masked_key = 'sk-••••8888';
            platformState.key_version = 'v1';
          }
          platformState.default_distill_model = body.default_distill_model;
          platformState.version += 1;
          return jsonResponse({ code: 'OK', message: 'updated', request_id: 'r', data: platformState });
        }
        if (path === '/api/v1/admin/infra/services' && method === 'GET') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'r',
            data: {
              items: [embeddingState, {
                ...embeddingState, service_id: 'postgresql', display_name: 'PostgreSQL 检索',
                health_status: 'unhealthy', last_error: '请由数据库管理员在 public 安装 pg_trgm 扩展',
              }],
              stale_threshold_seconds: 600,
              search_backends: [
                { project_id: 'north', release_id: 'north-3', backend: 'postgresql',
                  required_services: ['embedding', 'postgresql'], model_version: 'v7', dim: 768,
                  requires_rebuild: true },
                { project_id: 'south', release_id: 'south-1', backend: 'legacy',
                  required_services: ['embedding', 'milvus', 'neo4j'], model: 'old', dim: 384, shadow: {model: 'trial', model_version: 'new-v1', dim: 1024} },
              ],
            },
          });
        }
        if (path === '/api/v1/admin/agent-runners' && method === 'GET') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'r',
            data: { items: [], selectable_count: 0, platform_config_version: platformState.version },
          });
        }
        if (path === '/api/v1/admin/litellm/models/capabilities' && method === 'GET') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'r',
            data: {
              items: [],
              platform_config_version: platformState.version,
              platform_gateway_base_url: platformState.base_url,
              stale_threshold_seconds: 3600,
            },
          });
        }
        if (path === '/api/v1/admin/infra/services/embedding' && method === 'PUT') {
          const body = JSON.parse(String(init?.body || '{}')) as { endpoint: string };
          if (body.endpoint.includes('bad-tei')) {
            return jsonResponse(
              {
                code: 'INFRA_CANDIDATE_VALIDATION_FAILED',
                message: 'Candidate endpoint HTTP 503',
                request_id: 'req_bad_infra',
              },
              422,
            );
          }
          embeddingState.endpoint = body.endpoint;
          embeddingState.secret_bound = true;
          embeddingState.secret_masked = 'tei••••9999';
          embeddingState.health_status = 'healthy';
          embeddingState.last_latency_ms = 14;
          embeddingState.last_checked_at_utc = '2026-12-14T01:00:00Z';
          embeddingState.last_probe_resource = 'test_hc_embedding_1';
          embeddingState.version += 1;
          return jsonResponse({ code: 'OK', message: 'updated', request_id: 'r', data: embeddingState });
        }
        if (path === '/api/v1/admin/infra/services/embedding/healthcheck' && method === 'POST') {
          embeddingState.health_status = 'healthy';
          embeddingState.last_latency_ms = 9;
          embeddingState.last_checked_at_utc = '2026-12-14T01:05:00Z';
          return jsonResponse({ code: 'OK', message: 'checked', request_id: 'r', data: embeddingState });
        }
        if (path === '/api/v1/admin/password' && method === 'PUT') {
          return jsonResponse({
            code: 'OK',
            message: 'password_changed',
            request_id: 'r_pw',
            data: {
              changed: true,
              user_id: 'usr_admin',
              username: 'ops-admin',
              revoked_sessions_count: 1,
              requires_relogin: true,
              updated_at_utc: '2026-12-14T01:10:00Z',
            },
          });
        }
        if (path === '/api/v1/auth/logout' && method === 'POST') {
          return jsonResponse({
            code: 'OK',
            message: 'logged_out',
            request_id: 'r_out',
            data: { revoked: true, session_id: 'sess_ops' },
          });
        }
        throw new Error(`Unexpected admin fetch: ${method} ${path}`);
      });

      vi.stubGlobal('fetch', fetchMock);
      render(<App />);

      await user.click(await screen.findByTestId('tab-gov-platform'));
      expect(await screen.findByTestId('platform-admin-panel')).toBeInTheDocument();

      // Bind Platform SK -> edit distill model with keep -> masked_key remains bound
      await user.selectOptions(screen.getByTestId('select-platform-secret-action'), 'replace');
      await user.type(screen.getByTestId('input-platform-sk'), 'sk-platform-secret-8888');
      await user.type(screen.getByTestId('input-platform-distill-model'), 'claude-sonnet-4');
      await user.click(screen.getByTestId('btn-save-platform-sk'));
      expect(await screen.findByTestId('platform-sk-bound-badge')).toHaveTextContent('sk-••••8888');

      await user.clear(screen.getByTestId('input-platform-distill-model'));
      await user.type(screen.getByTestId('input-platform-distill-model'), 'claude-sonnet-4-5');
      await user.click(screen.getByTestId('btn-save-platform-sk'));
      await waitFor(() => {
        expect(screen.getByTestId('platform-admin-banner')).toHaveTextContent('v3');
      });
      expect(screen.getByTestId('platform-sk-bound-badge')).toHaveTextContent('sk-••••8888');

      const north = screen.getByTestId('search-backend-north');
      expect(north).toHaveTextContent('north-3');
      expect(north).toHaveTextContent('v7');
      expect(north).toHaveTextContent('768');
      expect(north).toHaveTextContent('需重建');
      expect(north).not.toHaveTextContent('Neo4j');
      expect(screen.getByTestId('search-backend-south')).toHaveTextContent('Neo4j');
      expect(screen.getByTestId('search-backend-south')).toHaveTextContent('影子');
      expect(screen.getByTestId('search-backend-south')).toHaveTextContent('old');
      expect(screen.getByTestId('search-backend-south')).toHaveTextContent('384');
      expect(screen.getByTestId('search-backend-south')).toHaveTextContent('trial new-v1');
      expect(screen.getByTestId('search-backend-south')).toHaveTextContent('1024');
      expect(screen.queryByTestId('btn-edit-infra-postgresql')).not.toBeInTheDocument();
      expect(screen.getByTestId('infra-error-postgresql')).toHaveTextContent('pg_trgm');

      // Candidate failure keeps modal open & does not change unconfigured endpoint
      await user.click(screen.getByTestId('btn-edit-infra-embedding'));
      await user.type(screen.getByTestId('input-infra-endpoint'), 'http://bad-tei.internal.corp:8080/embed');
      await user.click(screen.getByTestId('btn-submit-infra-save'));
      expect(await screen.findByTestId('infra-edit-error')).toHaveTextContent(
        'INFRA_CANDIDATE_VALIDATION_FAILED',
      );

      // Update with valid endpoint + live probe
      await user.clear(screen.getByTestId('input-infra-endpoint'));
      await user.type(screen.getByTestId('input-infra-endpoint'), 'http://good-tei.internal.corp:8080/embed');
      await user.click(screen.getByTestId('btn-submit-infra-save'));
      await waitFor(() => {
        expect(screen.queryByTestId('infra-edit-modal')).not.toBeInTheDocument();
      });
      expect(screen.getByTestId('infra-status-embedding')).toHaveTextContent('可用');

      await user.click(screen.getByTestId('btn-healthcheck-embedding'));
      expect(await screen.findByTestId('infra-latency-embedding')).toHaveTextContent('9 ms');

      // Password change logs out & redirects to login
      await user.type(screen.getByTestId('input-admin-old-password'), 'ValidAdminPass!2026');
      await user.type(screen.getByTestId('input-admin-new-password'), 'RotatedAdminPass!2026');
      await user.type(screen.getByTestId('input-admin-confirm-password'), 'RotatedAdminPass!2026');
      await user.click(screen.getByTestId('btn-submit-admin-password'));
      expect(await screen.findByTestId('btn-login-submit')).toBeInTheDocument();
    },
    15000,
  );
});
