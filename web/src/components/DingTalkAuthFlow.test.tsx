import { managedWarehouse } from '../test/projectFixtures';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSessionResponse, jsonResponse, okResponse, systemResponses } from '../test/httpFixtures';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';

const versionAndReady = systemResponses('0007_dingtalk_oauth_and_identities');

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

  it.each(['switch', 'retry'].flatMap(mode =>
    ['/', '/p/alpha/knowledge/documents?search=订单', '//other.invalid'].map(returnTo => ({ mode, returnTo })),
  ))('scrubs pending callback and handles $mode without replay for $returnTo', async ({ mode, returnTo }) => {
    window.history.pushState({}, '', '/login/callback?authCode=code_pending_1&state=state_abc_1');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/dingtalk/callback')) {
          return Promise.resolve(okResponse('req_cb_pending', {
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
            return_to: returnTo,
          }, 'pending'));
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
        if (oauthRequests.length === 3) {
          // A same-page fragment lets jsdom perform the real location.replace.
          return okResponse('req_retry', { authorize_url: '#fresh-authorization' });
        }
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
    const query = returnTo.startsWith('//') ? '' : `?return_to=${encodeURIComponent(returnTo)}`;
    const start = `/api/v1/auth/dingtalk/start${query}`;
    expect(oauthRequests).toEqual([start, start]);
    render(<App />);
    await waitFor(() => expect(window.location.hash).toBe('#fresh-authorization'));
    expect(oauthRequests).toEqual([start, start, start]);
    expect(window.location.search).toBe('');
    expect(window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY)).toBeNull();
  });

  it.each(['authCode', 'code'])('explains revoked admission without retrying %s or storing a session', async key => {
    const requestId = `req_revoked_${key}`;
    const requests: string[] = [];
    window.history.pushState({}, '', `/login/callback?${key}=revoked&state=old`);
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      if (String(input).includes('/auth/dingtalk/')) requests.push(String(input));
      if (String(input).includes('/auth/dingtalk/callback')) {
        return jsonResponse({ code: 'AUTH_USER_DISABLED', message: 'disabled', request_id: requestId }, 403);
      }
      return versionAndReady(String(input));
    });
    render(<App />);
    const error = await screen.findByTestId('dingtalk-callback-error');
    expect(error).toHaveTextContent('平台准入已撤销');
    expect(error).toHaveTextContent('联系平台管理员');
    expect(error).toHaveTextContent(requestId);
    expect(requests).toEqual(['/api/v1/auth/dingtalk/callback']);
    expect(window.location.search).toBe('');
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
    const alphaProj = managedWarehouse('proj_alpha');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/dingtalk/callback')) {
          return Promise.resolve(okResponse('req_cb_ok', {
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
          }, 'authenticated'));
        }
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(activeSessionResponse('req_sess_alice', {
            session_id: 'sess_alice',
            user: {
              user_id: 'usr_alice', username: 'dt_alice001', display_name: '艾丽斯',
              auth_method: 'dingtalk',
              role_id: 'user', role_name: '业务问数成员',
              permissions: ['ask:chat', 'personal:workspace'],
            },
            authorized_projects: [
              { project_id: 'proj_alpha', name: '数仓甲', effective_permissions: ['ask:chat', 'personal:workspace'] },
            ],
          }));
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_projs_alice', { items: [alphaProj], total: 1 }));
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

  it.each([1, 2, 3])('approves, revokes and restores the DingTalk user on directory page %i', async lastPage => {
    const user = userEvent.setup();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_admin');
    window.history.pushState({}, '', '/governance');

    const projAlpha = managedWarehouse('proj_alpha');

    let aliceStatus: 'pending' | 'active' | 'disabled' = 'pending';
    let aliceProjects: string[] = [];
    const grantPayloads: Array<Record<string, unknown>> = [];

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || 'GET').toUpperCase();
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(activeSessionResponse('req_sess_admin', {
            session_id: 'sess_adm',
            user: {
              user_id: 'usr_admin', username: 'ops-admin', display_name: '平台管理员',
              role_id: 'admin', role_name: '平台管理员',
              permissions: ['ask:chat', 'iam:grant_users', 'admin:platform'],
            },
            authorized_projects: [
              {
                project_id: 'proj_alpha', name: '数仓甲',
                effective_permissions: ['ask:chat', 'iam:grant_users', 'admin:platform'],
              },
            ],
          }));
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_p', { items: [projAlpha], total: 1 }));
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_r', {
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
          }));
        }
        if (url.includes('/api/v1/iam/users')) {
          const page = Number(new URL(url, location.href).searchParams.get('page') ?? 1);
          const pages = aliceStatus === 'disabled' ? lastPage : 1;
          const pagination = { page, page_size: 1, total: pages, total_pages: pages };
          if (page > pages) return Promise.resolve(okResponse('req_empty', { items: [], ...pagination }));
          if (page < pages) {
            return Promise.resolve(okResponse('req_local', {
              items: [{ user_id: `local-${page}`, auth_method: 'local', status: 'disabled' }],
              ...pagination,
            }));
          }
          return Promise.resolve(okResponse('req_u', {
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
            ...pagination,
          }));
        }
        if (url.includes('/api/v1/projects/proj_alpha/members')) {
          return Promise.resolve(okResponse('req_pm', { project_id: 'proj_alpha', members_version: 1, items: aliceProjects.length ? [{user_id:'usr_dt_alice',role_id:'user',display_name:'钉钉艾丽斯'}] : [] }));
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
          return Promise.resolve(okResponse('req_grant_ok', {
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
          }, 'updated'));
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
    const findRestore = async () => {
      for (let page = 1; page < lastPage; page++) {
        await waitFor(() => expect(screen.getByTestId('btn-iam-users-next-page')).toBeEnabled());
        await user.click(screen.getByTestId('btn-iam-users-next-page'));
      }
      return screen.findByRole('button', { name: '重新批准准入' });
    };
    const restore = await findRestore();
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
    await findRestore();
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
