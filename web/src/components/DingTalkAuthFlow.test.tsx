import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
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
        migration_head: '0007_dingtalk_oauth_and_identities',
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
      migration_head: '0007_dingtalk_oauth_and_identities',
      expected_migration_head: '0007_dingtalk_oauth_and_identities',
      detail: 'ready',
      checked_at_utc: '2026-12-14T00:00:00Z',
    },
  });
}

describe('DingTalk OAuth login, pending isolation, and admin approval UI', () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('displays structured error when DingTalk is unconfigured on login tab', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/login');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/dingtalk/start')) {
          return Promise.resolve(
            jsonResponse(
              {
                code: 'AUTH_DINGTALK_NOT_CONFIGURED',
                message: 'DingTalk OAuth is not configured for this environment',
                request_id: 'req_dt_unconf',
                trace_id: 'tr_1',
                data: null,
              },
              503,
            ),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);
    await user.click(screen.getByRole('tab', { name: '钉钉企业 SSO' }));
    await user.click(screen.getByTestId('btn-dingtalk-start'));

    await waitFor(() => {
      expect(screen.getByTestId('login-error-box')).toHaveTextContent('AUTH_DINGTALK_NOT_CONFIGURED');
    });
    expect(screen.getByTestId('login-error-box')).toHaveTextContent('req_dt_unconf');
  });

  it.each(['switch', 'retry'])('scrubs pending callback and handles %s without replay', async mode => {
    window.history.pushState({}, '', '/login/callback?authCode=code_pending_1&state=state_abc_1');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/dingtalk/callback')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'pending',
              request_id: 'req_cb_pending',
              data: {
                status: 'pending',
                access_token: null,
                token_type: null,
                expires_in: null,
                expires_at_utc: null,
                session_id: null,
                user: {
                  user_id: 'usr_dt_1',
                  username: 'dt_abcd123456',
                  display_name: '钉钉待审成员',
                  auth_method: 'dingtalk',
                  status: 'pending',
                  role_id: 'user',
                  role_name: '待准入成员',
                  permissions: [],
                },
                pending_reason: '账号已登记，等待平台管理员审批准入。',
                return_to: '/',
              },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    const view = render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('dingtalk-pending-card')).toBeInTheDocument();
    });
    expect(window.location.search).toBe('');
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBeNull();
    expect(screen.getByTestId('dingtalk-pending-card')).toHaveTextContent('钉钉待审成员');
    expect(screen.getByTestId('dingtalk-pending-card')).toHaveTextContent('获批后刷新');
    const oauthRequests: string[] = [];
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/auth/dingtalk/')) {
        oauthRequests.push(url);
        return jsonResponse({ code: 'AUTH_DINGTALK_UNAVAILABLE', message: '暂不可用' }, 503);
      }
      if (url.endsWith('/auth/session')) {
        return jsonResponse({ code: 'OK', data: {
          session_id: 'other', authorized_projects: [],
          user: { user_id: 'other', display_name: '替换身份', status: 'active', permissions: [] },
        }});
      }
      if (url.endsWith('/projects')) return jsonResponse({ code: 'OK', data: { items: [] } });
      return versionAndReady(url);
    });
    if (mode === 'switch') {
      localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'other');
      fireEvent(window, new StorageEvent('storage', { key: AUTH_TOKEN_STORAGE_KEY }));
      await waitFor(() => expect(window.location.pathname).toBe('/'));
      expect(screen.queryByTestId('dingtalk-pending-card')).toBeNull();
      expect(oauthRequests).toEqual([]);
      return;
    }
    view.unmount();
    for (let retry = 0; retry < 2; retry += 1) {
      const reload = render(<App />);
      expect(await screen.findByTestId('dingtalk-callback-error')).toHaveTextContent(
        'AUTH_DINGTALK_UNAVAILABLE',
      );
      expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBeNull();
      reload.unmount();
    }
    expect(oauthRequests).toEqual(Array(2).fill('/api/v1/auth/dingtalk/start?return_to=%2F'));
  });

  it('explains revoked admission without retrying login or storing a session', async () => {
    window.history.pushState({}, '', '/login/callback?authCode=revoked&state=old');
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      if (String(input).includes('/auth/dingtalk/callback')) {
        return jsonResponse({ code: 'AUTH_USER_DISABLED', message: 'disabled', request_id: 'req_revoked' }, 403);
      }
      return versionAndReady(String(input));
    });
    render(<App />);
    const error = await screen.findByTestId('dingtalk-callback-error');
    expect(error).toHaveTextContent('平台准入已撤销');
    expect(error).toHaveTextContent('联系平台管理员');
    expect(error).toHaveTextContent('req_revoked');
    expect(localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBeNull();
  });

  it('shows callback error on cross-corp/replay failure and enters scoped workbench when active', async () => {
    window.history.pushState({}, '', '/login/callback?authCode=code_foreign&state=state_replayed');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/dingtalk/callback')) {
          return Promise.resolve(
            jsonResponse(
              {
                code: 'AUTH_DINGTALK_CORP_FORBIDDEN',
                message: 'Your enterprise corpId is not authorized to access this workspace',
                request_id: 'req_corp_denied',
                trace_id: 'tr_2',
                data: null,
              },
              403,
            ),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    const { unmount } = render(<App />);
    await waitFor(() => {
      expect(screen.getByTestId('dingtalk-callback-error')).toHaveTextContent(
        'AUTH_DINGTALK_CORP_FORBIDDEN',
      );
    });
    expect(screen.queryByText(/获批后刷新/)).toBeNull();
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBeNull();
    unmount();

    // Now simulate approved DingTalk callback -> active JWT -> scoped workbench with proj_alpha only.
    window.history.pushState({}, '', '/login/callback?authCode=code_alice&state=state_active_1');
    const alphaProj: ProjectItem = {
      storage_backend: 'postgresql',
      project_id: 'proj_alpha',
      name: '数仓甲',
      description: '',
      type: 'warehouse',
      default_dialect: 'Doris',
      git_repo_url: '',
      dtb_pull_configured: false,
      status: 'active',
      provision_state: { postgresql: 'done' },
      last_error: null,
      git_head: null,
      b_table_count: 0,
      members_version: 1,
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
      archived_at_utc: null,
    };

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/dingtalk/callback')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'authenticated',
              request_id: 'req_cb_ok',
              data: {
                status: 'active',
                access_token: 'dt_jwt_active_alice',
                token_type: 'Bearer',
                expires_in: 28800,
                expires_at_utc: '2026-12-14T20:00:00Z',
                session_id: 'sess_alice',
                user: {
                  user_id: 'usr_alice',
                  username: 'dt_alice001',
                  display_name: '艾丽斯',
                  auth_method: 'dingtalk',
                  status: 'active',
                  role_id: 'user',
                  role_name: '业务问数成员',
                  permissions: ['ask:chat', 'personal:workspace'],
                },
                pending_reason: null,
                return_to: '/',
              },
            }),
          );
        }
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_sess_alice',
              data: {
                session_id: 'sess_alice',
                expires_at_utc: '2026-12-14T20:00:00Z',
                user: {
                  user_id: 'usr_alice',
                  username: 'dt_alice001',
                  display_name: '艾丽斯',
                  auth_method: 'dingtalk',
                  status: 'active',
                  role_id: 'user',
                  role_name: '业务问数成员',
                  permissions: ['ask:chat', 'personal:workspace'],
                },
                authorized_projects: [
                  {
                    project_id: 'proj_alpha',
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
              request_id: 'req_projs_alice',
              data: { items: [alphaProj], total: 1 },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    const user = userEvent.setup();
    render(<App />);
    await waitFor(() => {
      expect(screen.getByTitle('打开个人设置')).toHaveTextContent('艾丽斯');
    });
    expect(screen.getByText('钉钉登录')).toBeInTheDocument();
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBe('dt_jwt_active_alice');
    await waitFor(() => {
      expect(screen.getByTestId('header-project-context')).toHaveTextContent('数仓甲');
    });
    await user.click(screen.getByTestId('header-project-context'));
    expect(await screen.findByTestId('project-option-proj_alpha')).toBeInTheDocument();
    expect(screen.queryByTestId('project-option-proj_beta')).not.toBeInTheDocument();
  });

  it('approves pending DingTalk user and revokes active user inside governance RBAC panel', async () => {
    const user = userEvent.setup();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_admin');
    window.history.pushState({}, '', '/governance');

    const projAlpha: ProjectItem = {
      storage_backend: 'postgresql',
      project_id: 'proj_alpha',
      name: '数仓甲',
      description: '',
      type: 'warehouse',
      default_dialect: 'Doris',
      git_repo_url: '',
      dtb_pull_configured: false,
      status: 'active',
      provision_state: { postgresql: 'done' },
      last_error: null,
      git_head: null,
      b_table_count: 0,
      members_version: 1,
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
      archived_at_utc: null,
    };

    let aliceStatus: 'pending' | 'active' | 'disabled' = 'pending';
    let aliceProjects: string[] = [];
    const grantPayloads: Array<Record<string, unknown>> = [];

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
              request_id: 'req_sess_admin',
              data: {
                session_id: 'sess_adm',
                expires_at_utc: '2026-12-14T20:00:00Z',
                user: {
                  user_id: 'usr_admin',
                  username: 'ops-admin',
                  display_name: '平台管理员',
                  auth_method: 'password',
                  status: 'active',
                  role_id: 'admin',
                  role_name: '平台管理员',
                  permissions: ['ask:chat', 'iam:grant_users', 'admin:platform'],
                },
                authorized_projects: [
                  {
                    project_id: 'proj_alpha',
                    name: '数仓甲',
                    effective_permissions: ['ask:chat', 'iam:grant_users', 'admin:platform'],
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
              request_id: 'req_p',
              data: { items: [projAlpha], total: 1 },
            }),
          );
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_r',
              data: {
                items: [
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
          if (aliceStatus === 'disabled' && !url.includes('page=2')) {
            return Promise.resolve(jsonResponse({
              code: 'OK', message: 'success', request_id: 'req_local',
              data: {
                items: [{ user_id: 'local', auth_method: 'local', status: 'disabled' }],
                page: 1, page_size: 1, total: 2, total_pages: 2,
              },
            }));
          }
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_u',
              data: {
                items: [
                  {
                    user_id: 'usr_dt_alice',
                    username: 'dt_alice01',
                    display_name: '钉钉艾丽斯',
                    auth_method: 'dingtalk',
                    status: aliceStatus,
                    role_id: 'user',
                    role_name: '业务问数成员',
                    dingtalk_corp_id: 'corp_allowed_1',
                    authorized_projects: aliceProjects,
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
        if (url.includes('/api/v1/projects/proj_alpha/members')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_pm',
              data: { project_id: 'proj_alpha', members_version: 1, items: aliceProjects.length ? [{user_id:'usr_dt_alice',role_id:'user',display_name:'钉钉艾丽斯'}] : [] },
            }),
          );
        }
        if (url.includes('/api/v1/iam/dingtalk-grants') && method === 'POST') {
          const parsed = JSON.parse(String(init?.body || '{}')) as Record<string, unknown>;
          grantPayloads.push(parsed);
          if (grantPayloads.length === 3) {
            return Promise.resolve(jsonResponse({ code: 'SERVICE_NOT_READY', message: '暂不可用' }, 503));
          }
          aliceStatus = parsed.status === 'disabled' ? 'disabled' : 'active';
          aliceProjects = Array.isArray(parsed.authorized_projects)
            ? parsed.authorized_projects.map(String)
            : [];
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'updated',
              request_id: 'req_grant_ok',
              data: {
                user_id: 'usr_dt_alice',
                username: 'dt_alice01',
                display_name: '钉钉艾丽斯',
                auth_method: 'dingtalk',
                status: aliceStatus,
                role_id: 'user',
                role_name: '业务问数成员',
                dingtalk_corp_id: 'corp_allowed_1',
                authorized_projects: aliceProjects,
                created_at_utc: '2026-12-14T00:00:00Z',
                updated_at_utc: '2026-12-14T00:00:00Z',
              },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);
    await user.click(await screen.findByTestId('tab-gov-rbac'));

    await waitFor(() => {
      expect(screen.getByTestId('pending-user-row-usr_dt_alice')).toBeInTheDocument();
    });
    const project = screen.getByTestId('checkbox-approve-project-usr_dt_alice-proj_alpha');
    await user.click(project);
    await user.click(project);
    await user.click(screen.getByTestId('btn-approve-user-usr_dt_alice'));
    expect(grantPayloads).toEqual([]);
    expect(await screen.findByRole('dialog')).toHaveTextContent(/proj_alpha.*user/);
    await user.click(screen.getByText('确认批准'));

    await waitFor(() => {
      expect(screen.getByTestId('active-user-row-usr_dt_alice')).toBeInTheDocument();
    });
    expect(grantPayloads[0]).toMatchObject({
      user_id: 'usr_dt_alice',
      role_id: 'user',
      authorized_projects: ['proj_alpha'],
      status: 'active',
    });

    await user.click(screen.getByTestId('btn-revoke-user-usr_dt_alice'));
    expect(await screen.findByRole('dialog')).toHaveTextContent(/旧会话.*失效/);
    await user.click(await screen.findByText('确认撤销'));
    await waitFor(() => {
      expect(screen.queryByTestId('active-user-row-usr_dt_alice')).not.toBeInTheDocument();
    });
    expect(grantPayloads[1]).toMatchObject({
      user_id: 'usr_dt_alice',
      authorized_projects: [],
      status: 'disabled',
    });
    const restore = await screen.findByRole('button', { name: '重新批准准入' });
    expect(screen.getByTestId('checkbox-approve-project-usr_dt_alice-proj_alpha')).not.toBeChecked();
    expect(screen.getByTestId('select-approve-role-usr_dt_alice')).toHaveValue('');
    expect(restore).toBeDisabled();
    await user.selectOptions(screen.getByTestId('select-approve-role-usr_dt_alice'),'user');
    await user.click(screen.getByTestId('checkbox-approve-project-usr_dt_alice-proj_alpha'));
    await user.click(restore);
    await user.click(await screen.findByText('确认重新授权'));
    expect(await screen.findByText(/暂不可用/)).toBeVisible();
    expect(grantPayloads[2]).toMatchObject({ authorized_projects: ['proj_alpha'], status: 'active' });
    await user.click(restore);
    await user.click(await screen.findByText('确认重新授权'));
    expect(await screen.findByTestId('active-user-row-usr_dt_alice')).toBeVisible();
    expect(grantPayloads[3]).toMatchObject({
      user_id: 'usr_dt_alice', role_id: 'user', authorized_projects: ['proj_alpha'], status: 'active',
    });
    await user.click(screen.getByTestId('btn-revoke-user-usr_dt_alice'));
    await user.click(await screen.findByText('确认撤销'));
    await screen.findByRole('button', { name: '重新批准准入' });
    expect(screen.getByTestId('checkbox-approve-project-usr_dt_alice-proj_alpha')).not.toBeChecked();
  });

  it('preserves existing stored access token on invalid DingTalk callback parameters', async () => {
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'existing.tab.jwt');
    window.history.pushState({}, '', '/login/callback?state=missing_code');
    vi.stubGlobal('fetch', vi.fn().mockImplementation((input: RequestInfo | URL) => Promise.resolve(versionAndReady(String(input)))));

    render(<App />);

    expect(await screen.findByText(/缺少 authCode 或 state 参数/)).toBeVisible();
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBe('existing.tab.jwt');
  });
});
