import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { apiRequest, AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
import type { ProjectItem } from '../lib/projectsApi';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function versionAndReady(url: string) {
  if (url.includes('/api/v1/system/version')) {
    return jsonResponse({
      code: 'OK',
      message: 'success',
      request_id: 'req_ver',
      data: {
        app_version: '0.1.0',
        git_sha: 'abc1234',
        build_id: '0.1.0+abc1234',
        migration_head: '0006_rbac_and_member_versions',
        web_build: null,
        build_aligned: true,
        alignment_status: 'aligned',
        alignment_reason: 'ok',
        server_time_utc: '2026-12-14T00:00:00Z',
      },
    });
  }
  return jsonResponse({
    code: 'OK',
    message: 'ready',
    request_id: 'req_ready',
    data: {
      status: 'ready',
      ready: true,
      checks: { database: 'ok', migrations: 'ok' },
      migration_head: '0006_rbac_and_member_versions',
      expected_migration_head: '0006_rbac_and_member_versions',
      detail: 'ready',
      checked_at_utc: '2026-12-14T00:00:00Z',
    },
  });
}

describe('RBAC navigation, deep-link enforcement, and concurrent member editing', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_token');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each(['focus', '403'])('rechecks access on %s and forgets the old user on cross-tab logout', async trigger => {
    window.history.pushState({}, '', '/p/dw_alpha/knowledge/semantics');
    let allowed = true;
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/restricted')) return jsonResponse({code: 'IAM_PERMISSION_DENIED'}, 403);
      if (url.includes('/auth/session')) {
        return jsonResponse({ code: 'OK', data: {
          session_id: 'active-session',
          user: { user_id: 'alice', display_name: '合成成员', status: 'active',
            permissions: ['knowledge:assets'] },
          authorized_projects: allowed ? [{project_id: 'dw_alpha', name: '仅甲项目',
            effective_permissions: ['knowledge:assets']}] : [],
        }});
      }
      if (url.endsWith('/projects')) return jsonResponse({code: 'OK', data: {items: []}});
      return versionAndReady(url);
    });
    render(<App />);
    expect(await screen.findByRole('link', {name: '知识资产'})).toBeVisible();
    allowed = false;
    if (trigger === 'focus') {
      fireEvent(window, new Event('focus'));
    } else {
      await apiRequest('/api/v1/restricted');
    }
    expect(await screen.findByTestId('state-forbidden')).toBeVisible();
    expect(screen.queryByRole('link', {name: '知识资产'})).toBeNull();
    window.localStorage.removeItem(AUTH_TOKEN_STORAGE_KEY);
    fireEvent(window, new StorageEvent('storage', { key: AUTH_TOKEN_STORAGE_KEY }));
    expect(await screen.findByTestId('btn-login-submit')).toBeVisible();
    expect(screen.queryByTestId('state-forbidden')).toBeNull();
  });

  it('hides platform & engineering menus for ordinary user and blocks unauthorized deep links', async () => {
    window.history.pushState({}, '', '/governance');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_sess_user',
              data: {
                session_id: 'sess_u1',
                expires_at_utc: '2026-12-14T20:00:00Z',
                user: {
                  user_id: 'usr_1',
                  username: 'biz-user',
                  display_name: '普通问数成员',
                  auth_method: 'password',
                  status: 'active',
                  role_id: 'user',
                  role_name: '业务问数成员',
                  permissions: ['ask:chat', 'personal:workspace'],
                },
                authorized_projects: [
                  {
                    project_id: 'dw_alpha',
                    name: '数仓甲',
                    effective_permissions: ['ask:chat', 'personal:workspace'],
                  },
                ],
                credential_status: {
                  litellm_sk_bound: false,
                  litellm_sk_masked: null,
                  dtb_dev_key_bound: false,
                  dtb_dev_key_masked: null,
                },
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_p_u1',
              data: { items: [], total: 0 },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('state-forbidden')).toHaveTextContent('IAM_PERMISSION_DENIED');
    });
    expect(screen.queryByRole('link', { name: '权限与运维' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '知识资产' })).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: '问数对话' })).toBeInTheDocument();
    expect(screen.getByTitle('打开个人设置')).toBeInTheDocument();
  });

  it('scopes project manager governance view and preserves draft on 409 member conflict', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/governance');

    const managedProj: ProjectItem = {
      storage_backend: 'legacy',
      project_id: 'dw_alpha',
      name: '数仓甲',
      description: '',
      type: 'warehouse',
      default_dialect: 'Doris',
      git_repo_url: '',
      dtb_pull_configured: false,
      neo4j_db: 'sda_dw_alpha',
      milvus_collection: 'sda_dw_alpha_chunks',
      status: 'active',
      provision_state: { graph_db: 'done', vector_collection: 'done' },
      last_error: null,
      git_head: null,
      b_table_count: 0,
      members_version: 1,
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
      archived_at_utc: null,
    };

    let putAttempt = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || 'GET').toUpperCase();

        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_sess_maint',
              data: {
                session_id: 'sess_m1',
                expires_at_utc: '2026-12-14T20:00:00Z',
                user: {
                  user_id: 'usr_maint',
                  username: 'maint-a',
                  display_name: '项目管理员甲',
                  auth_method: 'password',
                  status: 'active',
                  role_id: 'maintainer',
                  role_name: '知识与项目维护者',
                  permissions: [
                    'ask:chat',
                    'personal:workspace',
                    'knowledge:assets',
                    'builds:manage',
                    'retrieval:debug',
                    'distill:manage',
                    'eval:manage',
                    'iam:grant_users',
                  ],
                },
                authorized_projects: [
                  {
                    project_id: 'dw_alpha',
                    name: '数仓甲',
                    effective_permissions: [
                      'ask:chat',
                      'personal:workspace',
                      'knowledge:assets',
                      'iam:grant_users',
                    ],
                  },
                ],
                credential_status: {
                  litellm_sk_bound: false,
                  litellm_sk_masked: null,
                  dtb_dev_key_bound: false,
                  dtb_dev_key_masked: null,
                },
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/projects') && method === 'GET') {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_proj_list',
              data: { items: [managedProj], total: 1 },
            }),
          );
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_roles',
              data: {
                items: [
                  {
                    role_id: 'admin',
                    name: '平台管理员',
                    description: 'full',
                    permissions: ['admin:platform', 'ask:chat'],
                    is_builtin: true,
                    enabled: true,
                    version: 1,
                    updated_at_utc: '2026-12-14T00:00:00Z',
                  },
                  {
                    role_id: 'maintainer',
                    name: '知识与项目维护者',
                    description: 'project manager',
                    permissions: [
                      'ask:chat',
                      'personal:workspace',
                      'knowledge:assets',
                      'iam:grant_users',
                    ],
                    is_builtin: true,
                    enabled: true,
                    version: 1,
                    updated_at_utc: '2026-12-14T00:00:00Z',
                  },
                  {
                    role_id: 'user',
                    name: '业务问数成员',
                    description: 'chat',
                    permissions: ['ask:chat', 'personal:workspace'],
                    is_builtin: true,
                    enabled: true,
                    version: 1,
                    updated_at_utc: '2026-12-14T00:00:00Z',
                  },
                ],
                permission_catalog: [],
              },
            }),
          );
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_users',
              data: {
                items: [
                  {
                    user_id: 'usr_biz_2',
                    username: 'biz-two',
                    display_name: '待加入业务员',
                    auth_method: 'password',
                    status: 'active',
                    role_id: 'user',
                    role_name: '业务问数成员',
                    authorized_projects: [],
                    created_at_utc: '2026-12-14T00:00:00Z',
                    updated_at_utc: '2026-12-14T00:00:00Z',
                  },
                ],
                page: 1,
                page_size: 50,
                total: 1,
                total_pages: 1,
              },
            }),
          );
        }
        if (url.includes('/api/v1/projects/dw_alpha/members') && method === 'GET') {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_m_get',
              data: {
                project_id: 'dw_alpha',
                members_version: putAttempt === 0 ? 1 : 2,
                items: [
                  {
                    user_id: 'usr_maint',
                    username: 'maint-a',
                    display_name: '项目管理员甲',
                    role_id: 'maintainer',
                    role_name: '知识与项目维护者',
                    user_status: 'active',
                    updated_at_utc: '2026-12-14T00:00:00Z',
                  },
                ],
              },
            }),
          );
        }
        if (url.includes('/api/v1/projects/dw_alpha/members') && method === 'PUT') {
          putAttempt += 1;
          return Promise.resolve(
            jsonResponse(
              {
                code: 'CONFLICT',
                message: 'Project members version conflict: expected 1, current is 2',
                request_id: 'req_conflict_409',
                data: { current_version: 2, current_members: [] },
              },
              409,
            ),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    // Non-admin project manager goes directly to `rbac` tab and does NOT see platform-only tabs or role creation button.
    await waitFor(() => {
      expect(screen.getByTestId('rbac-management-panel')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('tab-gov-projects')).not.toBeInTheDocument();
    expect(screen.queryByTestId('btn-open-create-role')).not.toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByTestId('member-row-usr_maint')).toBeInTheDocument();
    });

    // Add usr_biz_2 to draft, submit stale expected_version=1 -> 409 CONFLICT preserves draft!
    await user.selectOptions(screen.getByTestId('select-add-member-user'), 'usr_biz_2');
    await user.click(screen.getByTestId('btn-add-member-draft'));
    expect(screen.getByTestId('member-row-usr_biz_2')).toBeInTheDocument();

    await user.click(screen.getByTestId('btn-save-project-members'));
    await waitFor(() => {
      expect(screen.getByTestId('members-conflict-banner')).toHaveTextContent('req_conflict_409');
    });
    expect(screen.getByTestId('member-row-usr_biz_2')).toBeInTheDocument();

    // Reloading replaces draft with latest server v2 state.
    await user.click(screen.getByTestId('btn-reload-latest-members'));
    await waitFor(() => {
      expect(screen.getByTestId('members-version-badge')).toHaveTextContent('v2');
    });
    expect(screen.queryByTestId('member-row-usr_biz_2')).not.toBeInTheDocument();
  });

  it('keeps global ask and settings nav accessible when an ordinary user visits an unauthorized project deep link', async () => {
    window.history.pushState({}, '', '/p/unauth_proj/knowledge/semantics');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_sess_unauth_proj',
              data: {
                session_id: 'sess_u2',
                expires_at_utc: '2026-12-14T20:00:00Z',
                user: {
                  user_id: 'usr_1',
                  username: 'biz-user',
                  display_name: '普通问数成员',
                  auth_method: 'password',
                  status: 'active',
                  role_id: 'user',
                  role_name: '业务问数成员',
                  permissions: ['ask:chat', 'personal:workspace'],
                },
                authorized_projects: [],
                credential_status: {
                  litellm_sk_bound: false,
                  litellm_sk_masked: null,
                  dtb_dev_key_bound: false,
                  dtb_dev_key_masked: null,
                },
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_p_u2',
              data: { items: [], total: 0 },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('state-forbidden')).toHaveTextContent('IAM_PERMISSION_DENIED');
    });
    expect(screen.queryByRole('link', { name: '知识资产' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '权限与运维' })).not.toBeInTheDocument();
    const askLink = screen.getByRole('link', { name: '问数对话' });
    expect(askLink).toHaveAttribute('href', '/');
    expect(screen.getByTitle('打开个人设置')).toBeInTheDocument();
  });
});
