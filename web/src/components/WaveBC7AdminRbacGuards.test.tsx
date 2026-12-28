import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { invalidateWorkbenchRequests } from '../lib/apiClient';
import type { SessionData } from '../lib/authApi';
import { deferredResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { managedWarehouse } from '../test/projectFixtures';
import { ProjectsPanel } from './ProjectsPanel';
import { RbacManagementPanel } from './RbacManagementPanel';
import { SystemEventsPanel } from './SystemEventsPanel';
import { SystemJobsPanel } from './SystemJobsPanel';

let sessionSeq = 0;

function makeAdminSession(sessionId = `sess_admin_${++sessionSeq}`): SessionData {
  return {
    session_id: sessionId,
    expires_at_utc: '2026-12-14T20:00:00Z',
    user: {
      user_id: 'usr_admin',
      username: 'ops-admin',
      display_name: '平台管理员',
      auth_method: 'password',
      status: 'active',
      role_id: 'admin',
      role_name: '平台管理员',
      permissions: ['ask:chat', 'personal:workspace', 'iam:grant_users', 'admin:platform'],
    },
    authorized_projects: [],
    credential_status: {
      litellm_sk_bound: false,
      litellm_sk_masked: null,
      litellm_base_url: null,
      dtb_dev_key_bound: false,
      dtb_dev_key_masked: null,
    },
  };
}

const permissionCatalog = [
  { code: 'ask:chat', label: '问数对话', module: '/ask', description: 'chat' },
  { code: 'personal:workspace', label: '个人工作台', module: '/settings', description: 'me' },
  { code: 'admin:platform', label: '平台全局管理', module: '/governance', description: 'admin' },
];

const baseRoles = [
  {
    role_id: 'admin',
    name: '平台管理员',
    description: 'built-in admin',
    permissions: ['ask:chat', 'personal:workspace', 'admin:platform'],
    is_builtin: true,
    enabled: true,
    version: 1,
    updated_at_utc: '2026-12-14T00:00:00Z',
  },
  {
    role_id: 'custom_reviewer',
    name: '自定义审校员',
    description: 'custom role',
    permissions: ['ask:chat'],
    is_builtin: false,
    enabled: true,
    version: 1,
    updated_at_utc: '2026-12-14T00:00:00Z',
  },
];

describe('Wave BC7 Admin & RBAC frontend guards', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('FE-P2-05 (N5): ignores late initial platform credential GET after PUT bind and DELETE unbind', async () => {
    const user = userEvent.setup();
    const initialCredGet = deferredResponse();
    const project = managedWarehouse('dw_alpha');

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'GET') {
          return initialCredGet.promise;
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'PUT') {
          return Promise.resolve(
            okResponse('req_bind_ok', {
              bound: true,
              masked_key: 'sk-••••9999',
              key_version: 'v2',
              updated_at_utc: '2026-12-14T01:00:00Z',
            }),
          );
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'DELETE') {
          return Promise.resolve(
            okResponse('req_unbind_ok', {
              bound: false,
              masked_key: null,
              key_version: null,
              updated_at_utc: '2026-12-14T01:05:00Z',
            }),
          );
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    render(<RbacManagementPanel session={makeAdminSession()} projects={[project]} initialProjectId="dw_alpha" />);

    const section = await screen.findByTestId('platform-credentials-section');
    expect(section).toHaveTextContent('绑定状态未知');

    await user.type(screen.getByTestId('input-platform-sk'), 'sk-new-platform-9999');
    await user.click(screen.getByTestId('btn-save-platform-sk'));

    await waitFor(() => {
      expect(section).toHaveTextContent('已绑定');
    });

    // Late-arriving initial GET returns bound=false; must NOT overwrite 已绑定 -> 未绑定!
    await act(async () => {
      initialCredGet.resolve(
        okResponse('req_late_get', {
          bound: false,
          masked_key: null,
          key_version: null,
          updated_at_utc: null,
        }),
      );
      await Promise.resolve();
    });

    expect(section).toHaveTextContent('已绑定');
    expect(section).not.toHaveTextContent('未绑定');

    // Now unbind with confirmation and verify state transitions to 未绑定 cleanly.
    await user.click(screen.getByTestId('btn-unbind-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-unbind-platform-sk'));
    await waitFor(() => {
      expect(section).toHaveTextContent('未绑定');
    });
  });

  it('B2: keeps Directory mounted when projects load asynchronously ([] -> [p1]), avoiding duplicate /iam/users GET and preserving in-flight SK bind', async () => {
    const user = userEvent.setup();
    const bindDeferred = deferredResponse();
    let usersGetCount = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), 'http://localhost');
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.pathname === '/api/v1/iam/users') {
          usersGetCount += 1;
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.pathname === '/api/v1/admin/credentials/platform-sk' && method === 'GET') {
          return Promise.resolve(okResponse('req_cred_get', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }));
        }
        if (url.pathname === '/api/v1/admin/credentials/platform-sk' && method === 'PUT') {
          return bindDeferred.promise;
        }
        if (url.pathname === '/api/v1/projects/dw_alpha/members') {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url.pathname}`);
      }),
    );

    const adminSession = makeAdminSession();
    const { rerender } = render(
      <RbacManagementPanel session={adminSession} projects={[]} initialProjectId={null} />,
    );

    const section = await screen.findByTestId('platform-credentials-section');
    await waitFor(() => {
      expect(section).toHaveTextContent('未绑定');
    });
    expect(usersGetCount).toBe(1);

    // Start in-flight SK bind before projects arrive
    await user.type(screen.getByTestId('input-platform-sk'), 'sk-inflight-1234');
    await user.click(screen.getByTestId('btn-save-platform-sk'));

    // Async projects arrive ([] -> [dw_alpha]); Directory must NOT remount!
    rerender(
      <RbacManagementPanel
        session={adminSession}
        projects={[managedWarehouse('dw_alpha')]}
        initialProjectId="dw_alpha"
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId('members-version-badge')).toHaveTextContent('v1');
    });
    expect(usersGetCount).toBe(1);

    // Resolve in-flight bind; badge must show 已绑定!
    await act(async () => {
      bindDeferred.resolve(
        okResponse('req_bind_inflight', {
          bound: true,
          masked_key: 'sk-••••1234',
          key_version: 'v1',
          updated_at_utc: '2026-12-14T01:00:00Z',
        }),
      );
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定');
    });
    expect(usersGetCount).toBe(1);
  });

  it('FE-P2-07: locks role creation modal while submitting and prevents duplicate POSTs on rapid double-click', async () => {
    const user = userEvent.setup();
    const createDeferred = deferredResponse();
    let createPostCount = 0;
    const project = managedWarehouse('dw_alpha');

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.endsWith('/api/v1/iam/roles') && method === 'POST') {
          createPostCount += 1;
          return createDeferred.promise;
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk')) {
          return Promise.resolve(okResponse('req_cred', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    render(<RbacManagementPanel session={makeAdminSession()} projects={[project]} initialProjectId="dw_alpha" />);

    await user.click(await screen.findByTestId('btn-open-create-role'));
    const roleIdInput = screen.getByLabelText('角色标识');
    const roleNameInput = screen.getByLabelText('角色名称');
    await user.type(roleIdInput, 'audit_viewer');
    await user.type(roleNameInput, '审计查看员');

    const submitBtn = screen.getByTestId('btn-submit-create-role');
    await user.dblClick(submitBtn);

    expect(createPostCount).toBe(1);
    expect(submitBtn).toBeDisabled();
    expect(roleIdInput).toBeDisabled();
    expect(roleNameInput).toBeDisabled();
    expect(screen.getByRole('button', { name: '取消' })).toBeDisabled();

    createDeferred.resolve(
      jsonResponse(
        {
          code: 'OK',
          message: 'created',
          request_id: 'req_role_created',
          data: {
            role_id: 'audit_viewer',
            name: '审计查看员',
            description: '',
            permissions: ['ask:chat', 'personal:workspace'],
            is_builtin: false,
            enabled: true,
            version: 1,
            updated_at_utc: '2026-12-14T01:00:00Z',
          },
        },
        201,
      ),
    );

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
    expect(createPostCount).toBe(1);
  });

  it('FE-P2-13 + B1: handles bounded paging, search, last-page fallback, and dirty/editingUser confirmation', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const userRequests: string[] = [];
    let page2Shrinks = false;

    const userPage1 = {
      user_id: 'usr_p1',
      username: 'alice',
      display_name: '甲成员',
      auth_method: 'dingtalk',
      status: 'active',
      role_id: 'user',
      role_name: '业务问数成员',
      authorized_projects: ['dw_alpha'],
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };
    const userPage2 = {
      ...userPage1,
      user_id: 'usr_p2',
      username: 'bob',
      display_name: '乙成员',
    };
    const userSearchMatch = {
      ...userPage1,
      user_id: 'usr_search',
      username: 'charlie',
      display_name: '查理专员',
    };

    const confirmMock = vi.fn(() => false);
    vi.stubGlobal('confirm', confirmMock);

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), 'http://localhost');
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.pathname === '/api/v1/iam/users') {
          userRequests.push(url.search);
          const page = Number(url.searchParams.get('page') || '1');
          const search = url.searchParams.get('search') || '';
          if (search === 'charlie') {
            return Promise.resolve(
              okResponse('req_users_search', { items: [userSearchMatch], page: 1, page_size: 50, total: 1, total_pages: 1 }),
            );
          }
          if (page >= 2) {
            if (page2Shrinks) {
              return Promise.resolve(
                okResponse('req_users_empty', { items: [], page, page_size: 50, total: 50, total_pages: 1 }),
              );
            }
            return Promise.resolve(
              okResponse('req_users_p2', { items: [userPage2], page: 2, page_size: 50, total: 120, total_pages: 3 }),
            );
          }
          return Promise.resolve(
            okResponse('req_users_p1', {
              items: [userPage1],
              page: 1,
              page_size: 50,
              total: page2Shrinks ? 50 : 120,
              total_pages: page2Shrinks ? 1 : 3,
            }),
          );
        }
        if (url.pathname === '/api/v1/projects/dw_alpha/members') {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        if (url.pathname === '/api/v1/admin/credentials/platform-sk') {
          return Promise.resolve(okResponse('req_cred', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url.pathname}`);
      }),
    );

    render(<RbacManagementPanel session={makeAdminSession()} projects={[project]} initialProjectId="dw_alpha" />);

    await waitFor(() => {
      expect(screen.getByTestId('active-user-row-usr_p1')).toBeInTheDocument();
    });
    expect(userRequests).toEqual(['?page=1&page_size=50']);

    // Start editing user on page 1; cancelling confirm blocks paging and preserves editing state
    await user.click(within(screen.getByTestId('active-user-row-usr_p1')).getByRole('button', { name: '修改授权' }));
    await user.click(screen.getByTestId('btn-iam-users-next-page'));
    expect(confirmMock).toHaveBeenCalledTimes(1);
    expect(userRequests).toEqual(['?page=1&page_size=50']);
    expect(screen.getByTestId('pending-user-row-usr_p1')).toBeInTheDocument();

    // Confirming navigation clears editing state and loads page 2
    confirmMock.mockReturnValue(true);
    await user.click(screen.getByTestId('btn-iam-users-next-page'));
    await waitFor(() => {
      expect(screen.getByTestId('active-user-row-usr_p2')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('pending-user-row-usr_p1')).toBeNull();
    expect(userRequests).toEqual(['?page=1&page_size=50', '?page=2&page_size=50']);

    // B1: If page 3 shrinks to total_pages=1 with empty items, auto-falls back to page 1!
    page2Shrinks = true;
    await user.click(screen.getByTestId('btn-iam-users-next-page'));
    await waitFor(() => {
      expect(screen.getByTestId('active-user-row-usr_p1')).toBeInTheDocument();
    });
    expect(userRequests.slice(-2)).toEqual(['?page=3&page_size=50', '?page=1&page_size=50']);

    // Search works
    await user.type(screen.getByTestId('input-iam-user-search'), 'charlie');
    await user.click(screen.getByTestId('btn-search-iam-users'));
    await waitFor(() => {
      expect(screen.getByTestId('active-user-row-usr_search')).toBeInTheDocument();
    });
    expect(userRequests.at(-1)).toContain('search=charlie');
    expect(userRequests.at(-1)).toContain('page=1');
  });

  it('B4 + N3: keeps rolesError isolated from user search and clears stale users on search failure', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    let searchShouldFail = false;

    const userRow = {
      user_id: 'usr_1',
      username: 'alice',
      display_name: '甲成员',
      auth_method: 'dingtalk',
      status: 'active',
      role_id: 'user',
      role_name: '业务问数成员',
      authorized_projects: ['dw_alpha'],
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(jsonResponse({ code: 'SERVICE_UNAVAILABLE', message: 'roles down', request_id: 'req_roles_503' }, 503));
        }
        if (url.pathname === '/api/v1/iam/users') {
          if (searchShouldFail) {
            return Promise.resolve(jsonResponse({ code: 'SERVICE_UNAVAILABLE', message: 'users down', request_id: 'req_users_503' }, 503));
          }
          return Promise.resolve(okResponse('req_users', { items: [userRow], page: 1, page_size: 50, total: 1, total_pages: 1 }));
        }
        if (url.pathname === '/api/v1/projects/dw_alpha/members') {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        if (url.pathname === '/api/v1/admin/credentials/platform-sk') {
          return Promise.resolve(okResponse('req_cred', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }));
        }
        throw new Error(`Unexpected fetch: ${url.pathname}`);
      }),
    );

    render(<RbacManagementPanel session={makeAdminSession()} projects={[project]} initialProjectId="dw_alpha" />);

    const saveBtn = await screen.findByTestId('btn-save-project-members');
    expect(saveBtn).toBeDisabled();
    expect(screen.getByTestId('input-iam-user-search')).toHaveAttribute('maxLength', '100');

    // Successful user search must NOT clear rolesError or re-enable saveBtn!
    await user.type(screen.getByTestId('input-iam-user-search'), 'alice');
    await user.click(screen.getByTestId('btn-search-iam-users'));
    await waitFor(() => {
      expect(within(screen.getByTestId('select-add-member-user')).getByText(/甲成员/)).toBeInTheDocument();
    });
    expect(saveBtn).toBeDisabled();

    // Failing user search displays usersError and clears stale user options!
    searchShouldFail = true;
    await user.clear(screen.getByTestId('input-iam-user-search'));
    await user.type(screen.getByTestId('input-iam-user-search'), 'nobody');
    await user.click(screen.getByTestId('btn-search-iam-users'));
    expect(await screen.findByTestId('iam-users-error')).toBeVisible();
    expect(within(screen.getByTestId('select-add-member-user')).queryByText(/甲成员/)).toBeNull();
    expect(saveBtn).toBeDisabled();
  });

  it('FE-P2-09 & FE-P2-15 + B5/N4: validates required/minLength(3)/maxLength, locks inputs while submitting, and renders 422 fieldErrors', async () => {
    const user = userEvent.setup();
    const postDeferred = deferredResponse();
    let postCount = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (method === 'POST' && url.endsWith('/api/v1/system/events')) {
          postCount += 1;
          return postDeferred.promise;
        }
        return Promise.resolve(
          okResponse('req_events', { items: [], page: 1, page_size: 5, total: 0, total_pages: 0 }),
        );
      }),
    );

    render(
      <MemoryRouter>
        <SystemEventsPanel projectId="air-dw" />
      </MemoryRouter>,
    );

    await user.click(await screen.findByTestId('btn-open-create-event'));

    // 1. Empty submission triggers client required validation with zero network POSTs.
    await user.click(screen.getByRole('button', { name: '提交保存' }));
    const errBox = await screen.findByTestId('create-event-error');
    expect(errBox).toHaveTextContent('VALIDATION_ERROR');
    expect(errBox).toHaveTextContent('事件标题不能为空');
    expect(errBox).toHaveTextContent('详细说明不能为空');
    expect(postCount).toBe(0);

    // 2. Short title (< 3 chars) blocked client-side (0 POSTs).
    const titleInput = screen.getByLabelText(/事件标题/);
    const detailInput = screen.getByLabelText('详细说明');
    expect(titleInput).not.toHaveAttribute('maxLength');
    expect(detailInput).not.toHaveAttribute('maxLength');

    await user.type(titleInput, 'ab');
    await user.type(detailInput, '详细情况说明');
    await user.click(screen.getByRole('button', { name: '提交保存' }));
    expect(await screen.findByTestId('create-event-error')).toHaveTextContent('至少 3 个字符');
    expect(postCount).toBe(0);

    // 3. Oversized title (>160) via direct change also blocked client-side.
    fireEvent.change(titleInput, { target: { value: 'x'.repeat(161) } });
    await user.click(screen.getByRole('button', { name: '提交保存' }));
    expect(await screen.findByTestId('create-event-error')).toHaveTextContent('最多 160 个字符');
    expect(postCount).toBe(0);

    // 4. Valid-length input locks form while submitting and renders backend 422 fieldErrors.
    await user.clear(titleInput);
    await user.type(titleInput, '系统公告标题');
    const submitBtn = screen.getByRole('button', { name: '提交保存' });
    await user.click(submitBtn);

    expect(postCount).toBe(1);
    expect(titleInput).toBeDisabled();
    expect(detailInput).toBeDisabled();
    expect(screen.getByLabelText('事件分类')).toBeDisabled();
    expect(screen.getByLabelText('严重级别')).toBeDisabled();
    expect(screen.getByRole('button', { name: '提交中…' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '取消' })).toBeDisabled();

    postDeferred.resolve(
      jsonResponse(
        {
          code: 'VALIDATION_ERROR',
          message: 'Request validation failed',
          request_id: 'req_422_fields',
          data: {
            errors: [{ loc: ['body', 'title'], msg: 'title rejected by policy', type: 'value_error' }],
          },
        },
        422,
      ),
    );

    await waitFor(() => {
      const box = screen.getByTestId('create-event-error');
      expect(box).toHaveTextContent('req_422_fields');
      expect(box).toHaveTextContent('body.title: title rejected by policy');
    });
    expect(titleInput).toBeEnabled();
  });

  it('FE-P2-20: requires secondary confirmation for project archive and global job recovery', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    let patchCount = 0;
    let recoverCount = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (method === 'PATCH' && url.endsWith('/api/v1/projects/dw_alpha')) {
          patchCount += 1;
          return Promise.resolve(okResponse('req_arch', { ...project, status: 'archived' }));
        }
        if (method === 'POST' && url.endsWith('/api/v1/system/jobs/recover')) {
          recoverCount += 1;
          return Promise.resolve(
            okResponse('req_rec', {
              dispatched_pending: 1,
              requeued_expired: 0,
              marked_needs_reconcile: 0,
              marked_failed: 0,
              executed_inline: 1,
              recovered_job_ids: ['job-1'],
              reconcile_job_ids: [],
            }),
          );
        }
        if (url.includes('/api/v1/system/jobs')) {
          return Promise.resolve(
            okResponse('req_jobs', {
              items: [{ job_id: 'job-1', project_id: 'dw_alpha', state: 'pending_dispatch', kind: 'system.noop', dedupe_key: 'k1' }],
              page: 1,
              page_size: 5,
              total: 1,
              total_pages: 1,
            }),
          );
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    const { unmount } = render(
      <MemoryRouter>
        <ProjectsPanel projects={[project]} isLoading={false} errorState={null} canManageProjects onRefresh={vi.fn()} />
      </MemoryRouter>,
    );

    await user.click(screen.getByTestId('btn-archive-project-dw_alpha'));
    expect(screen.getByTestId('archive-project-confirm-modal')).toBeInTheDocument();
    expect(patchCount).toBe(0);

    await user.click(screen.getByTestId('btn-cancel-archive-project'));
    expect(screen.queryByTestId('archive-project-confirm-modal')).toBeNull();
    expect(patchCount).toBe(0);

    await user.click(screen.getByTestId('btn-archive-project-dw_alpha'));
    await user.click(screen.getByTestId('btn-confirm-archive-project'));
    await waitFor(() => expect(patchCount).toBe(1));
    unmount();

    render(<SystemJobsPanel projectId="dw_alpha" />);
    await screen.findByText('job-1');

    await user.click(screen.getByTestId('btn-recover-jobs'));
    expect(screen.getByTestId('recover-jobs-confirm-modal')).toBeInTheDocument();
    expect(recoverCount).toBe(0);

    await user.click(screen.getByTestId('btn-cancel-recover-jobs'));
    expect(screen.queryByTestId('recover-jobs-confirm-modal')).toBeNull();
    expect(recoverCount).toBe(0);

    await user.click(screen.getByTestId('btn-recover-jobs'));
    await user.click(screen.getByTestId('btn-confirm-recover-jobs'));
    await waitFor(() => expect(recoverCount).toBe(1));
  });

  it('FE-P2-20 + B3 + N2: requires confirmations, deduplicates role toggle PUTs, and isolates modal busy by action type', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const rotateDeferred = deferredResponse();
    const rolePutDeferred = deferredResponse();
    let unbindCount = 0;
    let rotateCount = 0;
    let disableRoleCount = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'GET') {
          return Promise.resolve(
            okResponse('req_cred', {
              bound: true,
              masked_key: 'sk-••••1234',
              key_version: 'v1',
              updated_at_utc: '2026-12-14T00:00:00Z',
            }),
          );
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'DELETE') {
          unbindCount += 1;
          return Promise.resolve(
            okResponse('req_unbind', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }),
          );
        }
        if (url.includes('/api/v1/admin/credentials/rotate') && method === 'POST') {
          rotateCount += 1;
          return rotateDeferred.promise;
        }
        if (url.endsWith('/api/v1/iam/roles/custom_reviewer') && method === 'PUT') {
          disableRoleCount += 1;
          return rolePutDeferred.promise;
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    render(<RbacManagementPanel session={makeAdminSession()} projects={[project]} initialProjectId="dw_alpha" />);

    // 1. KEK rotation confirmation (keep in-flight to verify B3 action isolation!)
    await user.click(await screen.findByTestId('btn-rotate-keks'));
    expect(screen.getByTestId('rotate-keks-confirm-modal')).toBeInTheDocument();
    expect(rotateCount).toBe(0);
    await user.click(screen.getByTestId('btn-cancel-rbac-confirm'));
    expect(rotateCount).toBe(0);

    await user.click(screen.getByTestId('btn-rotate-keks'));
    await user.click(screen.getByTestId('btn-confirm-rotate-keks'));
    await waitFor(() => expect(rotateCount).toBe(1));

    // 2. While KEK rotation (credAdminBusy) is in-flight, role disable modal must NOT be locked!
    const roleRow = screen.getByTestId('role-card-custom_reviewer');
    await user.click(within(roleRow).getByRole('button', { name: '停用' }));
    const roleModal = screen.getByTestId('disable-role-confirm-modal');
    expect(roleModal).toHaveTextContent('已绑定该角色的项目成员或平台账号权限也将同步失效或受限');
    expect(screen.getByTestId('btn-cancel-rbac-confirm')).toBeEnabled();
    expect(screen.getByTestId('btn-confirm-disable-role')).toBeEnabled();

    await user.click(screen.getByTestId('btn-cancel-rbac-confirm'));
    expect(disableRoleCount).toBe(0);

    // 3. Rapid double-click on btn-confirm-disable-role fires ONLY 1 PUT
    await user.click(within(roleRow).getByRole('button', { name: '停用' }));
    await user.dblClick(screen.getByTestId('btn-confirm-disable-role'));
    expect(disableRoleCount).toBe(1);

    // Clicking 停用 again while role PUT is still in-flight is ignored
    await user.click(within(roleRow).getByRole('button', { name: '停用' }));
    expect(screen.queryByTestId('disable-role-confirm-modal')).toBeNull();
    expect(disableRoleCount).toBe(1);

    await act(async () => {
      rolePutDeferred.resolve(okResponse('req_role_upd', { ...baseRoles[1], enabled: false, version: 2 }));
      rotateDeferred.resolve(okResponse('req_rotate', { run_id: 'rot_1', status: 'succeeded', verified_count: 2, total_count: 2 }));
      await Promise.resolve();
    });

    await waitFor(() => expect(screen.getByTestId('rotation-run-summary')).toBeInTheDocument());

    // 4. Platform SK unbind confirmation
    await user.click(screen.getByTestId('btn-unbind-platform-sk'));
    expect(screen.getByTestId('unbind-platform-sk-confirm-modal')).toBeInTheDocument();
    expect(unbindCount).toBe(0);
    await user.click(screen.getByTestId('btn-cancel-rbac-confirm'));
    expect(unbindCount).toBe(0);

    await user.click(screen.getByTestId('btn-unbind-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-unbind-platform-sk'));
    await waitFor(() => expect(unbindCount).toBe(1));
  });

  it('R2-B1: prevents stale grant/revoke from polluting newly arrived project members or cross-project writes', async () => {
    const user = userEvent.setup();
    const grantDeferred = deferredResponse();
    const projB = { ...managedWarehouse('proj_b'), name: '项目乙' };
    const submittedBodies: Array<{ url: string; body: unknown }> = [];

    const activeUser = {
      user_id: 'usr_dt_active',
      username: 'dt-active',
      display_name: '待撤权钉钉成员',
      auth_method: 'dingtalk',
      status: 'active',
      role_id: 'user',
      role_name: '业务问数成员',
      authorized_projects: [],
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };
    const memberB = {
      user_id: 'usr_b_existing',
      username: 'b-member',
      display_name: '乙项目原成员',
      role_id: 'user',
      role_name: '业务问数成员',
      user_status: 'active',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), 'http://localhost');
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(
            okResponse('req_roles', {
              items: [
                ...baseRoles,
                {
                  role_id: 'user',
                  name: '业务问数成员',
                  description: 'chat',
                  permissions: ['ask:chat'],
                  is_builtin: true,
                  enabled: true,
                  version: 1,
                  updated_at_utc: '2026-12-14T00:00:00Z',
                },
              ],
              permission_catalog: permissionCatalog,
            }),
          );
        }
        if (url.pathname === '/api/v1/iam/users') {
          return Promise.resolve(
            okResponse('req_users', { items: [activeUser], page: 1, page_size: 50, total: 1, total_pages: 1 }),
          );
        }
        if (url.pathname === '/api/v1/admin/credentials/platform-sk') {
          return Promise.resolve(
            okResponse('req_cred', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }),
          );
        }
        if (url.pathname === '/api/v1/iam/dingtalk-grants' && method === 'POST') {
          return grantDeferred.promise;
        }
        if (url.pathname === '/api/v1/projects/proj_b/members' && method === 'GET') {
          return Promise.resolve(
            okResponse('req_b_members', { project_id: 'proj_b', members_version: 4, items: [memberB] }),
          );
        }
        if (url.pathname === '/api/v1/projects/proj_b/members' && method === 'PUT') {
          submittedBodies.push({ url: url.pathname, body: JSON.parse(String(init?.body || '{}')) });
          return Promise.resolve(
            okResponse('req_b_put', { project_id: 'proj_b', members_version: 5, items: [memberB] }),
          );
        }
        throw new Error(`Unexpected fetch: ${method} ${url.pathname}`);
      }),
    );

    const adminSession = makeAdminSession();
    // Mount with empty projects (selectedProjectId = ''), open revoke while empty
    const { rerender } = render(
      <RbacManagementPanel session={adminSession} projects={[]} initialProjectId={null} />,
    );

    await user.click(await screen.findByTestId('btn-revoke-user-usr_dt_active'));
    const confirmBtn = await screen.findByRole('button', { name: '确认撤销' });
    await user.click(confirmBtn);

    // While revoke POST is in-flight, projects arrives with proj_b
    rerender(<RbacManagementPanel session={adminSession} projects={[projB]} initialProjectId="proj_b" />);
    await waitFor(() => {
      expect(screen.getByTestId('member-row-usr_b_existing')).toBeInTheDocument();
    });

    // Now resolve the revoke POST that started when selectedProjectId was ''
    await act(async () => {
      grantDeferred.resolve(
        okResponse('req_grant_ok', { ...activeUser, status: 'disabled', role_id: 'user', authorized_projects: [] }),
      );
      await Promise.resolve();
    });

    // proj_b must still retain memberB (not wiped by stale '' selectedProjectId!)
    await waitFor(() => {
      expect(screen.getByTestId('member-row-usr_b_existing')).toBeInTheDocument();
      expect(screen.getByTestId('members-version-badge')).toHaveTextContent('v4');
    });

    await user.click(screen.getByTestId('btn-save-project-members'));
    await waitFor(() => {
      expect(submittedBodies).toHaveLength(1);
    });
    expect(submittedBodies[0]).toEqual({
      url: '/api/v1/projects/proj_b/members',
      body: {
        expected_version: 4,
        members: [{ user_id: 'usr_b_existing', role_id: 'user' }],
      },
    });
  });

  it('R2-B2: strips removed projects on scope shrink and releases in-flight savingMembers lock', async () => {
    const user = userEvent.setup();
    const putADeferred = deferredResponse();
    const projA = { ...managedWarehouse('proj_a'), name: '项目甲' };
    const projB = { ...managedWarehouse('proj_b'), name: '项目乙' };

    const maintainerSession: SessionData = {
      session_id: 'sess_maint_shrink',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_maint',
        username: 'maint',
        display_name: '项目管理员',
        auth_method: 'password',
        status: 'active',
        role_id: 'maintainer',
        role_name: '知识与项目维护者',
        permissions: ['ask:chat', 'iam:grant_users'],
      },
      authorized_projects: [
        { project_id: 'proj_a', name: '项目甲', effective_permissions: ['ask:chat', 'iam:grant_users'] },
        { project_id: 'proj_b', name: '项目乙', effective_permissions: ['ask:chat', 'iam:grant_users'] },
      ],
    };

    const pendingUser = {
      user_id: 'usr_dt_1',
      username: 'dt-1',
      display_name: '待审批甲',
      auth_method: 'dingtalk',
      status: 'pending',
      role_id: 'user',
      role_name: '业务问数成员',
      authorized_projects: [],
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };
    const memberA = {
      user_id: 'usr_a_mem',
      username: 'a-mem',
      display_name: '甲成员',
      role_id: 'user',
      role_name: '业务问数成员',
      user_status: 'active',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };
    const memberB = {
      user_id: 'usr_b_mem',
      username: 'b-mem',
      display_name: '乙成员',
      role_id: 'user',
      role_name: '业务问数成员',
      user_status: 'active',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), 'http://localhost');
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(
            okResponse('req_roles', {
              items: [
                {
                  role_id: 'user',
                  name: '业务问数成员',
                  description: 'chat',
                  permissions: ['ask:chat'],
                  is_builtin: true,
                  enabled: true,
                  version: 1,
                  updated_at_utc: '2026-12-14T00:00:00Z',
                },
              ],
              permission_catalog: permissionCatalog,
            }),
          );
        }
        if (url.pathname === '/api/v1/iam/users') {
          return Promise.resolve(
            okResponse('req_users', { items: [pendingUser], page: 1, page_size: 50, total: 1, total_pages: 1 }),
          );
        }
        if (url.pathname === '/api/v1/projects/proj_a/members' && method === 'GET') {
          return Promise.resolve(
            okResponse('req_a_get', { project_id: 'proj_a', members_version: 1, items: [memberA] }),
          );
        }
        if (url.pathname === '/api/v1/projects/proj_a/members' && method === 'PUT') {
          return putADeferred.promise;
        }
        if (url.pathname === '/api/v1/projects/proj_b/members' && method === 'GET') {
          return Promise.resolve(
            okResponse('req_b_get', { project_id: 'proj_b', members_version: 2, items: [memberB] }),
          );
        }
        throw new Error(`Unexpected fetch: ${method} ${url.pathname}`);
      }),
    );

    const { rerender } = render(
      <RbacManagementPanel session={maintainerSession} projects={[projA, projB]} initialProjectId="proj_a" />,
    );

    await waitFor(() => {
      expect(screen.getByTestId('member-row-usr_a_mem')).toBeInTheDocument();
    });
    expect(screen.getByTestId('checkbox-approve-project-usr_dt_1-proj_a')).toBeChecked();

    // Start in-flight PUT on proj_a
    await user.click(screen.getByTestId('btn-save-project-members'));
    expect(screen.getByTestId('btn-save-project-members')).toHaveTextContent('保存中…');

    // Scope shrinks to [proj_b] while proj_a PUT is in-flight
    const shrunkSession: SessionData = {
      ...maintainerSession,
      authorized_projects: [
        { project_id: 'proj_b', name: '项目乙', effective_permissions: ['ask:chat', 'iam:grant_users'] },
      ],
    };
    rerender(<RbacManagementPanel session={shrunkSession} projects={[projB]} initialProjectId="proj_a" />);

    await waitFor(() => {
      expect(screen.getByTestId('member-row-usr_b_mem')).toBeInTheDocument();
    });
    // savingMembers must be released so proj_b is NOT stuck in 保存中…!
    expect(screen.getByTestId('btn-save-project-members')).toHaveTextContent('保存成员变更');
    expect(screen.getByTestId('btn-save-project-members')).toBeEnabled();
    expect(screen.queryByTestId('checkbox-approve-project-usr_dt_1-proj_a')).toBeNull();

    // Even if aborted proj_a PUT settles late, proj_b remains usable and unpolluted
    await act(async () => {
      putADeferred.resolve(
        okResponse('req_a_late', { project_id: 'proj_a', members_version: 2, items: [memberA] }),
      );
      await Promise.resolve();
    });
    expect(screen.getByTestId('member-row-usr_b_mem')).toBeInTheDocument();
    expect(screen.getByTestId('btn-save-project-members')).toBeEnabled();
  });

  it('R2-B3: locks stale rows and add-member controls while usersLoading and clears stale editingUser/addUserId on new page', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const page2Deferred = deferredResponse();

    const userPage1 = {
      user_id: 'usr_old_1',
      username: 'old-one',
      display_name: '旧页成员',
      auth_method: 'dingtalk',
      status: 'active',
      role_id: 'user',
      role_name: '业务问数成员',
      authorized_projects: ['dw_alpha'],
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };
    const userPage2 = {
      ...userPage1,
      user_id: 'usr_new_2',
      username: 'new-two',
      display_name: '新页成员',
    };

    vi.stubGlobal('confirm', vi.fn(() => true));

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.pathname === '/api/v1/iam/users') {
          const page = Number(url.searchParams.get('page') || '1');
          if (page === 2) {
            return page2Deferred.promise;
          }
          return Promise.resolve(
            okResponse('req_p1', { items: [userPage1], page: 1, page_size: 50, total: 80, total_pages: 2 }),
          );
        }
        if (url.pathname === '/api/v1/projects/dw_alpha/members') {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        if (url.pathname === '/api/v1/admin/credentials/platform-sk') {
          return Promise.resolve(okResponse('req_cred', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }));
        }
        throw new Error(`Unexpected fetch: ${url.pathname}`);
      }),
    );

    render(<RbacManagementPanel session={makeAdminSession()} projects={[project]} initialProjectId="dw_alpha" />);

    await waitFor(() => {
      expect(screen.getByTestId('active-user-row-usr_old_1')).toBeInTheDocument();
    });

    // Select usr_old_1 in add-member select, then start paging to page 2
    await user.selectOptions(screen.getByTestId('select-add-member-user'), 'usr_old_1');
    await user.click(screen.getByTestId('btn-iam-users-next-page'));

    // While page 2 is loading (usersLoading=true), old row actions and add-member controls must be disabled!
    expect(within(screen.getByTestId('active-user-row-usr_old_1')).getByRole('button', { name: '修改授权' })).toBeDisabled();
    expect(screen.getByTestId('btn-revoke-user-usr_old_1')).toBeDisabled();
    expect(screen.getByTestId('select-add-member-user')).toBeDisabled();
    expect(screen.getByTestId('btn-add-member-draft')).toBeDisabled();

    await act(async () => {
      page2Deferred.resolve(
        okResponse('req_p2', { items: [userPage2], page: 2, page_size: 50, total: 80, total_pages: 2 }),
      );
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByTestId('active-user-row-usr_new_2')).toBeInTheDocument();
    });
    expect(screen.getByTestId('select-add-member-user')).toHaveValue('');
    expect(within(screen.getByTestId('active-user-row-usr_new_2')).getByRole('button', { name: '修改授权' })).toBeEnabled();
  });

  it('R2-B4: preserves in-flight unbind DELETE across real unmount and remount even when remount GET returns stale bound=true first', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const unbindDeferred = deferredResponse();
    const remountGetDeferred = deferredResponse();
    let credGetCount = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'GET') {
          credGetCount += 1;
          if (credGetCount === 1) {
            return Promise.resolve(
              okResponse('req_cred_1', {
                bound: true,
                masked_key: 'sk-••••1234',
                key_version: 'v1',
                updated_at_utc: '2026-12-14T00:00:00Z',
              }),
            );
          }
          return remountGetDeferred.promise;
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'DELETE') {
          return unbindDeferred.promise;
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    const sharedSession = makeAdminSession('sess_unmount_remount_b4');
    const first = render(
      <RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />,
    );

    await waitFor(() => {
      expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定');
    });

    await user.click(screen.getByTestId('btn-unbind-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-unbind-platform-sk'));

    // Unmount while DELETE is in-flight, then remount with same session
    first.unmount();
    render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);

    const remountedSection = await screen.findByTestId('platform-credentials-section');

    // Remount's GET resolves first with stale bound=true
    await act(async () => {
      remountGetDeferred.resolve(
        okResponse('req_cred_stale_remount', {
          bound: true,
          masked_key: 'sk-••••1234',
          key_version: 'v1',
          updated_at_utc: '2026-12-14T00:00:00Z',
        }),
      );
      await Promise.resolve();
    });
    expect(remountedSection).toHaveTextContent('已绑定');

    // In-flight DELETE from before unmount resolves -> coordinator updates remounted UI to 未绑定!
    await act(async () => {
      unbindDeferred.resolve(
        okResponse('req_unbind_done', {
          bound: false,
          masked_key: null,
          key_version: null,
          updated_at_utc: '2026-12-14T01:00:00Z',
        }),
      );
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(remountedSection).toHaveTextContent('未绑定');
      expect(remountedSection).not.toHaveTextContent('已绑定');
    });
  });

  it('N4: counts Unicode code points so 81 emoji in SystemEventsPanel title are neither truncated nor rejected', async () => {
    const user = userEvent.setup();
    const emojiTitle = '😀'.repeat(81); // 81 code points, 162 UTF-16 code units
    let postedTitle = '';

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (method === 'POST' && url.endsWith('/api/v1/system/events')) {
          const payload = JSON.parse(String(init?.body || '{}')) as { title: string };
          postedTitle = payload.title;
          return Promise.resolve(
            jsonResponse(
              {
                code: 'OK',
                message: 'created',
                request_id: 'req_emoji_201',
                data: {
                  id: 'evt_emoji',
                  project_id: 'air-dw',
                  category: 'note',
                  severity: 'info',
                  title: payload.title,
                  detail: '说明',
                  request_id: 'req_emoji_201',
                  created_at_utc: '2026-12-14T01:00:00Z',
                },
              },
              201,
            ),
          );
        }
        return Promise.resolve(
          okResponse('req_events', { items: [], page: 1, page_size: 5, total: 0, total_pages: 0 }),
        );
      }),
    );

    render(
      <MemoryRouter>
        <SystemEventsPanel projectId="air-dw" />
      </MemoryRouter>,
    );

    await user.click(await screen.findByTestId('btn-open-create-event'));
    const titleInput = screen.getByLabelText(/事件标题/);
    const detailInput = screen.getByLabelText('详细说明');
    fireEvent.change(titleInput, { target: { value: emojiTitle } });
    await user.type(detailInput, '说明');
    await user.click(screen.getByRole('button', { name: '提交保存' }));

    await waitFor(() => {
      expect(screen.queryByTestId('create-event-modal')).toBeNull();
    });
    expect([...postedTitle]).toHaveLength(81);
  });

  it('R3-B1: scopes savingMembers finally release by save generation so late A PUT never unlocks in-flight B PUT', async () => {
    const user = userEvent.setup();
    const putADeferred = deferredResponse();
    const putBDeferred = deferredResponse();
    const projA = { ...managedWarehouse('proj_a'), name: '项目甲' };
    const projB = { ...managedWarehouse('proj_b'), name: '项目乙' };

    const maintainerSession: SessionData = {
      session_id: 'sess_r3_b1',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_maint',
        username: 'maint',
        display_name: '项目管理员',
        auth_method: 'password',
        status: 'active',
        role_id: 'maintainer',
        role_name: '知识与项目维护者',
        permissions: ['ask:chat', 'iam:grant_users'],
      },
      authorized_projects: [
        { project_id: 'proj_a', name: '项目甲', effective_permissions: ['ask:chat', 'iam:grant_users'] },
        { project_id: 'proj_b', name: '项目乙', effective_permissions: ['ask:chat', 'iam:grant_users'] },
      ],
    };

    const memberA = {
      user_id: 'usr_a',
      username: 'a',
      display_name: '甲成员',
      role_id: 'user',
      role_name: '业务问数成员',
      user_status: 'active',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };
    const memberB = { ...memberA, user_id: 'usr_b', username: 'b', display_name: '乙成员' };

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), 'http://localhost');
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(
            okResponse('req_roles', {
              items: [{ role_id: 'user', name: '业务问数成员', description: 'c', permissions: ['ask:chat'], is_builtin: true, enabled: true, version: 1, updated_at_utc: '2026-12-14T00:00:00Z' }],
              permission_catalog: permissionCatalog,
            }),
          );
        }
        if (url.pathname === '/api/v1/iam/users') {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.pathname === '/api/v1/projects/proj_a/members' && method === 'GET') {
          return Promise.resolve(okResponse('req_a', { project_id: 'proj_a', members_version: 1, items: [memberA] }));
        }
        if (url.pathname === '/api/v1/projects/proj_a/members' && method === 'PUT') {
          return putADeferred.promise;
        }
        if (url.pathname === '/api/v1/projects/proj_b/members' && method === 'GET') {
          return Promise.resolve(okResponse('req_b', { project_id: 'proj_b', members_version: 1, items: [memberB] }));
        }
        if (url.pathname === '/api/v1/projects/proj_b/members' && method === 'PUT') {
          return putBDeferred.promise;
        }
        throw new Error(`Unexpected fetch: ${method} ${url.pathname}`);
      }),
    );

    const { rerender } = render(
      <RbacManagementPanel session={maintainerSession} projects={[projA, projB]} initialProjectId="proj_a" />,
    );

    await waitFor(() => expect(screen.getByTestId('member-row-usr_a')).toBeInTheDocument());
    await user.click(screen.getByTestId('btn-save-project-members'));
    expect(screen.getByTestId('btn-save-project-members')).toBeDisabled();

    // Shrink scope to [proj_b] while A PUT is pending -> loads B and unlocks button
    rerender(
      <RbacManagementPanel
        session={{
          ...maintainerSession,
          authorized_projects: [{ project_id: 'proj_b', name: '项目乙', effective_permissions: ['ask:chat', 'iam:grant_users'] }],
        }}
        projects={[projB]}
        initialProjectId="proj_a"
      />,
    );
    await waitFor(() => expect(screen.getByTestId('member-row-usr_b')).toBeInTheDocument());

    // Start B PUT
    await user.click(screen.getByTestId('btn-save-project-members'));
    expect(screen.getByTestId('btn-save-project-members')).toBeDisabled();
    expect(screen.getByTestId('btn-save-project-members')).toHaveTextContent('保存中…');

    // Late A PUT settles -> its finally MUST NOT release B's savingMembers lock!
    await act(async () => {
      putADeferred.resolve(okResponse('req_a_late', { project_id: 'proj_a', members_version: 2, items: [memberA] }));
      await Promise.resolve();
    });
    expect(screen.getByTestId('btn-save-project-members')).toBeDisabled();
    expect(screen.getByTestId('btn-save-project-members')).toHaveTextContent('保存中…');

    await act(async () => {
      putBDeferred.resolve(okResponse('req_b_ok', { project_id: 'proj_b', members_version: 2, items: [memberB] }));
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByTestId('btn-save-project-members')).toBeEnabled());
  });

  it('R3-B2: preserves unsaved draft of project B when unrelated project A is removed from scope', async () => {
    const user = userEvent.setup();
    const projA = { ...managedWarehouse('proj_a'), name: '项目甲' };
    const projB = { ...managedWarehouse('proj_b'), name: '项目乙' };
    let bMemberGets = 0;

    const maintainerSession: SessionData = {
      session_id: 'sess_r3_b2',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_maint',
        username: 'maint',
        display_name: '项目管理员',
        auth_method: 'password',
        status: 'active',
        role_id: 'maintainer',
        role_name: '知识与项目维护者',
        permissions: ['ask:chat', 'iam:grant_users'],
      },
      authorized_projects: [
        { project_id: 'proj_a', name: '项目甲', effective_permissions: ['ask:chat', 'iam:grant_users'] },
        { project_id: 'proj_b', name: '项目乙', effective_permissions: ['ask:chat', 'iam:grant_users'] },
      ],
    };

    const memberB1 = {
      user_id: 'usr_b1',
      username: 'b1',
      display_name: '乙成员一',
      role_id: 'user',
      role_name: '业务问数成员',
      user_status: 'active',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };
    const memberB2 = { ...memberB1, user_id: 'usr_b2', username: 'b2', display_name: '乙成员二' };

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(
            okResponse('req_roles', {
              items: [{ role_id: 'user', name: '业务问数成员', description: 'c', permissions: ['ask:chat'], is_builtin: true, enabled: true, version: 1, updated_at_utc: '2026-12-14T00:00:00Z' }],
              permission_catalog: permissionCatalog,
            }),
          );
        }
        if (url.pathname === '/api/v1/iam/users') {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.pathname === '/api/v1/projects/proj_b/members') {
          bMemberGets += 1;
          return Promise.resolve(okResponse('req_b', { project_id: 'proj_b', members_version: 1, items: [memberB1, memberB2] }));
        }
        throw new Error(`Unexpected fetch: ${url.pathname}`);
      }),
    );

    const { rerender } = render(
      <RbacManagementPanel session={maintainerSession} projects={[projA, projB]} initialProjectId="proj_b" />,
    );

    await waitFor(() => expect(screen.getByTestId('member-row-usr_b1')).toBeInTheDocument());
    expect(bMemberGets).toBe(1);

    // Remove usr_b2 from B's draft (unsaved)
    await user.click(screen.getByTestId('btn-remove-member-usr_b2'));
    expect(screen.queryByTestId('member-row-usr_b2')).toBeNull();

    // Remove unrelated proj_a from scope -> B's draft MUST stay intact without reloading B!
    rerender(
      <RbacManagementPanel
        session={{
          ...maintainerSession,
          authorized_projects: [{ project_id: 'proj_b', name: '项目乙', effective_permissions: ['ask:chat', 'iam:grant_users'] }],
        }}
        projects={[projB]}
        initialProjectId="proj_b"
      />,
    );

    expect(screen.getByTestId('member-row-usr_b1')).toBeInTheDocument();
    expect(screen.queryByTestId('member-row-usr_b2')).toBeNull();
    expect(bMemberGets).toBe(1);
  });

  it('R3-B3: clears editingUser when refreshed user stays on page but transitions to disabled, unlocking other rows', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    let disabledX = false;

    const userX = () => ({
      user_id: 'usr_x',
      username: 'user-x',
      display_name: '成员X',
      auth_method: 'dingtalk',
      status: disabledX ? 'disabled' : 'active',
      role_id: 'user',
      role_name: '业务问数成员',
      authorized_projects: disabledX ? [] : ['dw_alpha'],
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
    });
    const userY = {
      user_id: 'usr_y',
      username: 'user-y',
      display_name: '成员Y',
      auth_method: 'dingtalk',
      status: 'active',
      role_id: 'user',
      role_name: '业务问数成员',
      authorized_projects: ['dw_alpha'],
      created_at_utc: '2026-12-14T00:00:00Z',
      updated_at_utc: '2026-12-14T00:00:00Z',
    };

    vi.stubGlobal('confirm', vi.fn(() => true));

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost');
        if (url.pathname === '/api/v1/iam/roles') {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.pathname === '/api/v1/iam/users') {
          return Promise.resolve(okResponse('req_users', { items: [userX(), userY], page: 1, page_size: 50, total: 2, total_pages: 1 }));
        }
        if (url.pathname === '/api/v1/projects/dw_alpha/members') {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        if (url.pathname === '/api/v1/admin/credentials/platform-sk') {
          return Promise.resolve(okResponse('req_cred', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }));
        }
        throw new Error(`Unexpected fetch: ${url.pathname}`);
      }),
    );

    render(<RbacManagementPanel session={makeAdminSession()} projects={[project]} initialProjectId="dw_alpha" />);

    await waitFor(() => expect(screen.getByTestId('active-user-row-usr_x')).toBeInTheDocument());
    await user.click(within(screen.getByTestId('active-user-row-usr_x')).getByRole('button', { name: '修改授权' }));
    expect(within(screen.getByTestId('active-user-row-usr_y')).getByRole('button', { name: '修改授权' })).toBeDisabled();

    // Refresh directory while usr_x transitions to disabled (still in nextItems, but no longer active)
    disabledX = true;
    await user.click(screen.getByRole('button', { name: '刷新全局目录' }));

    await waitFor(() => {
      expect(within(screen.getByTestId('active-user-row-usr_y')).getByRole('button', { name: '修改授权' })).toBeEnabled();
    });
  });

  it('R3-B4: enforces cross-mount write mutual exclusion while unmounted DELETE is in-flight', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const unbindDeferred = deferredResponse();

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'GET') {
          return Promise.resolve(
            okResponse('req_cred', { bound: true, masked_key: 'sk-••••1234', key_version: 'v1', updated_at_utc: '2026-12-14T00:00:00Z' }),
          );
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'DELETE') {
          return unbindDeferred.promise;
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    const sharedSession = makeAdminSession('sess_r3_b4');
    const first = render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定'));

    await user.click(screen.getByTestId('btn-unbind-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-unbind-platform-sk'));

    first.unmount();
    render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);

    await user.type(await screen.findByTestId('input-platform-sk'), 'sk-concurrent-put');
    expect(screen.getByTestId('btn-save-platform-sk')).toBeDisabled();
    expect(screen.getByTestId('btn-unbind-platform-sk')).toBeDisabled();
    expect(screen.getByTestId('btn-rotate-keks')).toBeDisabled();

    await act(async () => {
      unbindDeferred.resolve(okResponse('req_unbind', { bound: false, masked_key: null, key_version: null, updated_at_utc: '2026-12-14T01:00:00Z' }));
      await Promise.resolve();
    });

    await waitFor(() => expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('未绑定'));
    expect(screen.getByTestId('btn-save-platform-sk')).toBeEnabled();
  });

  it('R3-B5: triggers re-verification GET on active mount when unmounted DELETE settles as ABORTED', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const unbindDeferred = deferredResponse();
    let unboundOnServer = false;
    let credGetCount = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'GET') {
          credGetCount += 1;
          return Promise.resolve(
            okResponse('req_cred_' + credGetCount, {
              bound: !unboundOnServer,
              masked_key: unboundOnServer ? null : 'sk-••••1234',
              key_version: unboundOnServer ? null : 'v1',
              updated_at_utc: '2026-12-14T00:00:00Z',
            }),
          );
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'DELETE') {
          return unbindDeferred.promise;
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    const sharedSession = makeAdminSession('sess_r3_b5');
    const first = render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定'));

    await user.click(screen.getByTestId('btn-unbind-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-unbind-platform-sk'));

    // Simulate project switch invalidating in-flight DELETE while remount initially reads stale 已绑定
    invalidateWorkbenchRequests();
    first.unmount();
    render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(credGetCount).toBe(2));
    expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定');

    // Server completed unbind; now aborted DELETE settles -> triggers reverify GET #3 -> 未绑定!
    unboundOnServer = true;
    await act(async () => {
      unbindDeferred.resolve(okResponse('req_unbind_aborted', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }));
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(credGetCount).toBe(3);
      expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('未绑定');
    });
  });

  it('R3-B6: invalidates and clears platformCred on remounted instance when in-flight DELETE returns 403', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const unbindDeferred = deferredResponse();

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'GET') {
          return Promise.resolve(
            okResponse('req_cred', { bound: true, masked_key: 'sk-••••1234', key_version: 'v1', updated_at_utc: '2026-12-14T00:00:00Z' }),
          );
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'DELETE') {
          return unbindDeferred.promise;
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    const sharedSession = makeAdminSession('sess_r3_b6');
    const first = render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定'));

    await user.click(screen.getByTestId('btn-unbind-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-unbind-platform-sk'));

    first.unmount();
    render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定'));

    await act(async () => {
      unbindDeferred.resolve(jsonResponse({ code: 'IAM_PERMISSION_DENIED', message: 'forbidden', request_id: 'req_403_cred' }, 403));
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByText(/成员管理权限已失效/)).toHaveTextContent('req_403_cred');
    });
    expect(screen.queryByTestId('btn-unbind-platform-sk')).toBeNull();
    expect(screen.queryByText('已绑定')).toBeNull();
  });

  it('R4-B1: enrolls KEK rotation in shared credential coordinator for cross-mount mutual exclusion and 403 invalidation', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const rotateDeferred = deferredResponse();

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'GET') {
          return Promise.resolve(
            okResponse('req_cred', { bound: true, masked_key: 'sk-••••1234', key_version: 'v1', updated_at_utc: '2026-12-14T00:00:00Z' }),
          );
        }
        if (url.includes('/api/v1/admin/credentials/rotate') && method === 'POST') {
          return rotateDeferred.promise;
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    const sharedSession = makeAdminSession('sess_r4_b1');
    const first = render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定'));

    await user.click(screen.getByTestId('btn-rotate-keks'));
    await user.click(screen.getByTestId('btn-confirm-rotate-keks'));

    // Unmount and remount while KEK rotation POST is still in-flight -> all 3 credential write actions stay locked!
    first.unmount();
    render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(screen.getByTestId('btn-rotate-keks')).toBeDisabled());
    expect(screen.getByTestId('btn-save-platform-sk')).toBeDisabled();
    expect(screen.getByTestId('btn-unbind-platform-sk')).toBeDisabled();

    // Old rotation POST settles with 403 -> invalidates and clears platformCred on remounted instance
    await act(async () => {
      rotateDeferred.resolve(jsonResponse({ code: 'IAM_PERMISSION_DENIED', message: 'forbidden', request_id: 'req_403_rot' }, 403));
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByText(/成员管理权限已失效/)).toHaveTextContent('req_403_rot');
    });
    expect(screen.queryByTestId('btn-unbind-platform-sk')).toBeNull();
    expect(screen.queryByText('已绑定')).toBeNull();
  });

  it('R4-B2: keeps credential writes locked and clears stale bound state while aborted reverify GET is pending or fails with 503', async () => {
    const user = userEvent.setup();
    const project = managedWarehouse('dw_alpha');
    const unbindDeferred = deferredResponse();
    const reverifyDeferred = deferredResponse();
    let credGetCount = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'GET') {
          credGetCount += 1;
          if (credGetCount <= 2) {
            return Promise.resolve(
              okResponse('req_cred', { bound: true, masked_key: 'sk-••••1234', key_version: 'v1', updated_at_utc: '2026-12-14T00:00:00Z' }),
            );
          }
          return reverifyDeferred.promise;
        }
        if (url.includes('/api/v1/admin/credentials/platform-sk') && method === 'DELETE') {
          return unbindDeferred.promise;
        }
        if (url.includes('/api/v1/iam/roles')) {
          return Promise.resolve(okResponse('req_roles', { items: baseRoles, permission_catalog: permissionCatalog }));
        }
        if (url.includes('/api/v1/iam/users')) {
          return Promise.resolve(okResponse('req_users', { items: [], page: 1, page_size: 50, total: 0, total_pages: 1 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/members')) {
          return Promise.resolve(okResponse('req_members', { project_id: 'dw_alpha', members_version: 1, items: [] }));
        }
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }),
    );

    const sharedSession = makeAdminSession('sess_r4_b2');
    const first = render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('已绑定'));

    await user.click(screen.getByTestId('btn-unbind-platform-sk'));
    await user.click(screen.getByTestId('btn-confirm-unbind-platform-sk'));

    invalidateWorkbenchRequests();
    first.unmount();
    render(<RbacManagementPanel session={sharedSession} projects={[project]} initialProjectId="dw_alpha" />);
    await waitFor(() => expect(credGetCount).toBe(2));

    // Aborted DELETE settles -> clears stale 已绑定, keeps buttons disabled while reverify GET #3 is pending
    await act(async () => {
      unbindDeferred.resolve(okResponse('req_unbind_aborted', { bound: false, masked_key: null, key_version: null, updated_at_utc: null }));
      await Promise.resolve();
    });

    await waitFor(() => expect(credGetCount).toBe(3));
    expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('绑定状态未知');
    expect(screen.getByTestId('btn-save-platform-sk')).toBeDisabled();
    expect(screen.getByTestId('btn-rotate-keks')).toBeDisabled();
    expect(screen.queryByTestId('btn-unbind-platform-sk')).toBeNull();

    // Reverify GET fails with 503 -> stale 已绑定 stays cleared and write actions remain disabled
    await act(async () => {
      reverifyDeferred.resolve(jsonResponse({ code: 'UPSTREAM_UNAVAILABLE', message: 'db down', request_id: 'req_503' }, 503));
      await Promise.resolve();
    });

    expect(screen.getByTestId('platform-credentials-section')).toHaveTextContent('绑定状态未知');
    expect(screen.getByTestId('btn-save-platform-sk')).toBeDisabled();
    expect(screen.getByTestId('btn-rotate-keks')).toBeDisabled();
    expect(screen.queryByTestId('btn-unbind-platform-sk')).toBeNull();
  });
});
