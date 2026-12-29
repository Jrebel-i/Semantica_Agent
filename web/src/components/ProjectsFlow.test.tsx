import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSessionResponse, jsonResponse, okResponse, systemResponses } from '../test/httpFixtures';
import { managedWarehouse } from '../test/projectFixtures';
import { App } from '../App';
import { AUTH_TOKEN_STORAGE_KEY } from '../lib/apiClient';
import type { ProjectItem } from '../lib/projectsApi';

function sessionOk() {
  return activeSessionResponse('req_sess_ok', {
    session_id: 'sess_1',
    user: {
      user_id: 'usr_admin', username: 'ops-admin', display_name: '平台管理员',
      role_id: 'admin', role_name: '平台管理员',
      permissions: ['ask:chat', 'admin:platform'],
    },
  });
}

const versionAndReady = systemResponses('0005_projects_isolation');

describe('Projects lifecycle and pure-knowledge gating UI', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_admin_123');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('preserves draft and readonly error on project-scoped governance route when concurrently archived', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw_alpha/governance?tab=projects');
    let project = managedWarehouse('dw_alpha');
    let patches = 0;
    let projectReads = 0;
    vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
      if (path.endsWith('/auth/session')) return sessionOk();
      if (path.endsWith('/projects')) {
        projectReads++;
        return okResponse('list', { items: [project], total: 1 });
      }
      if (path.endsWith('/projects/dw_alpha') && init?.method === 'PATCH') {
        patches++;
        return okResponse('patch', project);
      }
      return versionAndReady(path);
    });
    render(<App />);
    await user.click(await screen.findByRole('button', { name: '编辑' }));
    await user.type(screen.getByLabelText('项目名称'), '改');
    project = { ...project, status: 'archived' };
    await user.click(screen.getByRole('button', { name: '保存修改' }));
    expect(await screen.findByTestId('edit-project-error')).toHaveTextContent(/已归档.*只读/);
    expect(screen.getByRole('dialog')).toBeVisible();
    expect(screen.getByLabelText('项目名称')).toHaveValue('数仓甲改');
    expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已归档');
    expect(screen.getByRole('button', { name: '保存修改' })).toBeDisabled();
    expect(patches).toBe(0);
    // Window focus refreshes session/projects; governance view must keep modal, draft, error and disabled submit
    const readsBeforeFocus = projectReads;
    fireEvent(window, new Event('focus'));
    await waitFor(() => expect(projectReads).toBeGreaterThan(readsBeforeFocus));
    expect(await screen.findByTestId('project-archived-banner')).toBeVisible();
    expect(screen.getByRole('dialog')).toBeVisible();
    expect(screen.getByLabelText('项目名称')).toHaveValue('数仓甲改');
    expect(screen.getByTestId('edit-project-error')).toHaveTextContent(/已归档.*只读/);
    expect(screen.getByRole('button', { name: '保存修改' })).toBeDisabled();
    const readsBeforeClose = projectReads;
    await user.click(screen.getByRole('button', { name: '取消' }));
    await user.click(await screen.findByRole('button', { name: '放弃更改' }));
    await waitFor(() => expect(projectReads).toBeGreaterThan(readsBeforeClose));
  });

  it('locks submit button when PATCH response is lost and readback does not confirm the update', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/governance');
    const project = managedWarehouse('dw_alpha');
    let patches = 0;
    vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
      if (path.endsWith('/auth/session')) return sessionOk();
      if (path.endsWith('/projects')) return okResponse('list', { items: [project], total: 1 });
      if (path.endsWith('/projects/dw_alpha') && init?.method === 'PATCH') {
        patches++;
        throw new TypeError('Network error');
      }
      return versionAndReady(path);
    });
    render(<App />);
    await user.click(await screen.findByRole('button', { name: '编辑' }));
    await user.type(screen.getByLabelText('项目名称'), '改');
    await user.click(screen.getByRole('button', { name: '保存修改' }));
    expect(await screen.findByTestId('edit-project-error')).toHaveTextContent(/未能确认修改/);
    expect(screen.getByLabelText('项目名称')).toHaveValue('数仓甲改');
    expect(screen.getByRole('button', { name: '保存修改' })).toBeDisabled();
    expect(patches).toBe(1);
  });

  it.each(['archived-before', 'archived-response', 'lost-response'] as const)('checks project status when editing: %s', async scenario => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/governance');
    let project = managedWarehouse('dw_alpha');
    let patches = 0;
    vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
      if (path.endsWith('/auth/session')) return sessionOk();
      if (path.endsWith('/projects')) return okResponse('list', { items: [project], total: 1 });
      if (path.endsWith('/projects/dw_alpha') && init?.method === 'PATCH') {
        patches++;
        project = { ...project, ...JSON.parse(String(init.body)) };
        if (scenario === 'lost-response') throw new TypeError('Network error');
        project.status = 'archived';
        return okResponse('patch', project);
      }
      return versionAndReady(path);
    });
    render(<App />);
    await user.click(await screen.findByRole('button', { name: '编辑' }));
    await user.type(screen.getByLabelText('项目名称'), '改');
    if (scenario === 'archived-before') project.status = 'archived';
    await user.click(screen.getByRole('button', { name: '保存修改' }));
    if (scenario === 'lost-response') {
      expect(await screen.findByTestId('projects-action-banner')).toHaveTextContent('已确认');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.getByTestId('project-card-dw_alpha')).toHaveTextContent('数仓甲改');
    } else {
      expect(await screen.findByTestId('edit-project-error')).toHaveTextContent(/已归档.*只读/);
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已归档');
      expect(screen.getByLabelText('项目名称')).toHaveValue('数仓甲改');
      expect(screen.getByRole('button', { name: '保存修改' })).toBeDisabled();
      expect(screen.queryByTestId('projects-action-banner')).toBeNull();
    }
    expect(patches).toBe(scenario === 'archived-before' ? 0 : 1);
  });

  it('creates a PostgreSQL knowledge project', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/governance');
    let submitted: unknown;
    const projects: ProjectItem[] = [];
    vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/v1/auth/session')) return sessionOk();
      if (!url.endsWith('/api/v1/projects')) return versionAndReady(url);
      if (init?.method === 'POST') {
        const firstAttempt = !submitted;
        submitted = JSON.parse(String(init.body));
        if (firstAttempt) {
          return jsonResponse({
            code: 'PROJECT_PG_UNAVAILABLE', message: 'PostgreSQL unavailable',
            request_id: 'req_pg_unavailable', data: null,
          }, 503);
        }
        projects.push({
          project_id: 'kb_pg', name: '知识项目', type: 'knowledge_only', description: '',
          default_dialect: null, git_repo_url: '', dtb_pull_configured: false,
          storage_backend: 'postgresql',
          status: 'active', last_error: null,
          provision_state: { postgresql: 'done' },
          git_head: null, b_table_count: 0, members_version: 1,
          created_at_utc: '2026-12-14T00:00:00Z', updated_at_utc: '2026-12-14T00:00:00Z',
          archived_at_utc: null,
        });
        return okResponse('req_create', projects[0]);
      }
      return okResponse('req_list', { items: projects, total: projects.length });
    });

    render(<App />);
    await user.click(await screen.findByTestId('btn-open-create-project'));
    expect(screen.queryByRole('combobox', { name: '检索后端' })).not.toBeInTheDocument();
    expect(screen.getByRole('dialog')).toHaveTextContent('PostgreSQL');
    await user.click(screen.getByTestId('btn-type-knowledge'));
    await user.type(screen.getByLabelText('项目标识 (project_id)'), 'kb_pg');
    await user.type(screen.getByLabelText('项目名称'), '知识项目');
    await user.click(screen.getByTestId('btn-submit-create-project'));
    const unavailable = await screen.findByTestId('create-project-error');
    expect(unavailable).toHaveTextContent('当前环境无法开通 PostgreSQL');
    expect(unavailable).not.toHaveTextContent('续建');
    await user.click(screen.getByTestId('btn-submit-create-project'));
    expect(submitted).toMatchObject({ type: 'knowledge_only', storage_backend: 'postgresql' });
    expect(await screen.findByTestId('projects-action-banner')).toHaveTextContent(/PostgreSQL.*已就绪/);
    expect(screen.getByTestId('projects-panel')).not.toHaveTextContent(/null|undefined|sda_/);
  });

  it.each(['init_failed', 'provisioning'] as const)('resumes %s before archive/restore', async (status) => {
    const interrupted = status === 'provisioning';
    let submittedBackend: unknown;
    const user = userEvent.setup();
    window.history.pushState({}, '', '/governance');

    let projectsState: ProjectItem[] = [];
    let editPayload: unknown;
    let createAttempt = 0;

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || 'GET').toUpperCase();

        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(sessionOk());
        }
        if (url.endsWith('/api/v1/projects') && method === 'GET') {
          return Promise.resolve(okResponse('req_list_1', { items: projectsState, total: projectsState.length }));
        }
        if (url.endsWith('/api/v1/projects') && method === 'POST') {
          createAttempt += 1;
          const body = JSON.parse(String(init?.body || '{}'));
          submittedBackend = body.storage_backend;
          if (createAttempt === 1) {
            return Promise.resolve(
              jsonResponse(
                {
                  code: 'PROJECT_INVALID_ID',
                  message: 'project id must not contain hyphens',
                  request_id: 'req_bad_pid_422',
                  data: null,
                },
                422,
              ),
            );
          }
          if (body.id === 'dw_alpha' && body.type === 'warehouse') {
            projectsState = [
              {
                project_id: 'dw_alpha',
                name: body.name,
                description: body.description || '',
                type: 'warehouse',
                default_dialect: 'Doris',
                git_repo_url: '',
                dtb_pull_configured: false,
                storage_backend: 'postgresql',
                status,
                provision_state: { postgresql: interrupted ? 'pending' : 'failed' },
                last_error: 'postgresql: RuntimeError',
                git_head: null,
                b_table_count: 0,
                members_version: 1,
                created_at_utc: '2026-12-14T00:00:00Z',
                updated_at_utc: '2026-12-14T00:00:00Z',
                archived_at_utc: null,
              },
            ];
            return Promise.resolve(
              jsonResponse(
                {
                  code: 'PROJECT_PG_CHECK_FAILED',
                  message: 'Project provisioning failed',
                  request_id: 'req_prov_fail_502',
                  data: null,
                },
                502,
              ),
            );
          }
        }
        if (url.includes('/api/v1/projects/dw_alpha/provision/retry') && method === 'POST') {
          projectsState = projectsState.map((p) =>
            p.project_id === 'dw_alpha'
              ? {
                  ...p,
                  status: 'active',
                  provision_state: { postgresql: 'done' },
                  last_error: null,
                }
              : p,
          );
          return Promise.resolve(okResponse('req_retry_ok', projectsState[0], 'provisioned'));
        }
        if (url.includes('/api/v1/projects/dw_alpha') && method === 'PATCH') {
          const body = JSON.parse(String(init?.body || '{}'));
          if ('name' in body) editPayload = body;
          projectsState = projectsState.map((p) =>
            p.project_id === 'dw_alpha' ? { ...p, ...body } : p,
          );
          return Promise.resolve(okResponse('req_patch_ok', projectsState[0], 'updated'));
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('btn-open-create-project')).toBeInTheDocument();
    });

    await user.click(screen.getByTestId('btn-open-create-project'));
    await user.type(screen.getByLabelText('项目标识 (project_id)'), 'bad-id');
    await user.type(screen.getByLabelText('项目名称'), '数仓测试甲');
    await user.click(screen.getByTestId('btn-submit-create-project'));

    await waitFor(() => {
      expect(screen.getByTestId('create-project-error')).toHaveTextContent('req_bad_pid_422');
    });
    expect(screen.getByLabelText('项目名称')).toHaveValue('数仓测试甲');

    // Toggle to pure knowledge hides dialect & DTB fields, then switch back to warehouse.
    await user.click(screen.getByTestId('btn-type-knowledge'));
    expect(screen.queryByLabelText('默认 SQL 方言')).not.toBeInTheDocument();
    await user.click(screen.getByTestId('btn-type-warehouse'));

    const idInput = screen.getByLabelText('项目标识 (project_id)');
    await user.clear(idInput);
    await user.type(idInput, 'dw_alpha');
    await user.click(screen.getByTestId('btn-submit-create-project'));

    // Partial failure persists init_failed project with resume action.
    await waitFor(() => {
      expect(screen.getByTestId('btn-retry-provision-dw_alpha')).toBeInTheDocument();
    });
    expect(screen.getByTestId('create-project-error')).toHaveTextContent('按原 ID 续建');
    expect(submittedBackend).toBe('postgresql');
    await user.keyboard('{Escape}');
    expect(screen.getAllByRole('dialog').at(-1)).toHaveAccessibleName('放弃未保存的更改？');
    await user.click(await screen.findByText('放弃更改'));
    const failed = screen.getByTestId('project-card-dw_alpha');
    expect(failed).toHaveTextContent(interrupted ? '初始化中' : '初始化失败');
    expect(failed).not.toHaveTextContent('进入工作台');
    expect(failed).toHaveTextContent(interrupted ? /PostgreSQL.*待开通/ : /PostgreSQL.*开通失败/);
    expect(failed).not.toHaveTextContent(/RuntimeError|pending/);

    expect(screen.getByRole('table', { name: '项目空间' })).toContainElement(failed);
    expect(screen.queryByRole('button', { name: '编辑' })).toBeNull();
    await user.click(screen.getByTestId('btn-retry-provision-dw_alpha'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已就绪');
    });

    expect(screen.getByTestId('project-card-dw_alpha')).toHaveTextContent(/PostgreSQL.*已开通/);
    expect(screen.getByTestId('projects-action-banner')).toHaveTextContent(/PostgreSQL.*已就绪/);
    expect(screen.getByTestId('projects-panel')).not.toHaveTextContent(/图库|隔离库|集合|RuntimeError/);
    await user.click(screen.getByRole('button', { name: '编辑' }));
    await user.type(screen.getByLabelText('项目名称'), '改');
    await user.type(screen.getByLabelText('描述（可选）'), '业务说明');
    await user.click(screen.getByRole('button', { name: '保存修改' }));
    await waitFor(() => expect(screen.getByTestId('project-card-dw_alpha')).toHaveTextContent('数仓测试甲改'));
    expect(editPayload).toEqual({ name: '数仓测试甲改', description: '业务说明' });
    await user.click(screen.getByTestId('btn-archive-project-dw_alpha'));
    await user.click(screen.getByTestId('btn-confirm-archive-project'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已归档');
    });

    expect(screen.queryByRole('button', { name: '编辑' })).toBeNull();
    await user.click(screen.getByTestId('btn-restore-project-dw_alpha'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已就绪');
    });
  });

  const grants = Array.from({ length: 4 }, (_, mask) =>
    ['builds:manage', 'retrieval:debug'].filter((_, i) => mask & (1 << i)),
  );
  it.each(grants.flatMap(warehouseAccess => grants.map(knowledgeAccess => ({
    warehouseAccess, knowledgeAccess,
  }))))('shows PostgreSQL storage and project-specific guidance for $warehouseAccess → $knowledgeAccess', async ({
    warehouseAccess, knowledgeAccess,
  }) => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw_alpha/knowledge/semantics');

    const projects = [
      {
        storage_backend: 'postgresql',
        project_id: 'dw_alpha',
        name: '数仓甲',
        description: '',
        type: 'warehouse',
        default_dialect: 'Presto',
        git_repo_url: '',
        dtb_pull_configured: true,
        status: 'active',
        provision_state: { postgresql: 'done' },
        last_error: null,
        git_head: null,
        b_table_count: 12,
        members_version: 1,
        created_at_utc: '2026-12-14T00:00:00Z',
        updated_at_utc: '2026-12-14T00:00:00Z',
        archived_at_utc: null,
      },
      {
        storage_backend: 'postgresql',
        project_id: 'kb_gamma',
        name: '纯知识丙',
        description: '',
        type: 'knowledge_only',
        default_dialect: null,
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
      },
    ];

    const member = await sessionOk().json();
    Object.assign(member.data.user, {
      role_id: 'member', role_name: '成员',
      permissions: ['knowledge:assets', 'builds:manage', 'retrieval:debug'],
    });
    member.data.authorized_projects = [
      { project_id: 'dw_alpha', effective_permissions: ['knowledge:assets', ...warehouseAccess] },
      { project_id: 'kb_gamma', effective_permissions: ['knowledge:assets', ...knowledgeAccess] },
    ];

    function checkGuidance(card: HTMLElement, access: string[]) {
      expect(card).toHaveTextContent('检索后端');
      expect(card).toHaveTextContent('检索使用当前生效版本。');
      expect(card.textContent?.includes('双轨构建')).toBe(access.includes('builds:manage'));
      expect(card.textContent?.includes('检索调试')).toBe(access.includes('retrieval:debug'));
    }

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(jsonResponse(member));
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_list_2', { items: projects, total: 2 }));
        }
        if (url.includes('/api/v1/projects/dw_alpha/warehouse-overview')) {
          return Promise.resolve(okResponse('req_wh_alpha', {
            project_id: 'dw_alpha',
            storage_backend: 'postgresql',
            project_type: 'warehouse',
            default_dialect: 'Presto',
            dtb_pull_configured: true,
            b_table_count: 12,
            git_head: null,
          }));
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await user.click(await screen.findByRole('button', {name:'更多操作'}));

    await waitFor(() => {
      expect(screen.getByTestId('warehouse-binding-detail')).toHaveTextContent('PostgreSQL');
    });
    const warehouse = screen.getByTestId('warehouse-binding-detail');
    checkGuidance(warehouse, warehouseAccess);
    expect(warehouse).toHaveTextContent('Presto');
    expect(warehouse).not.toHaveTextContent(/sda_|图库|向量集合/);
    expect(screen.getByRole('link', { name: '数仓与血缘' })).toHaveAttribute('href', '/p/dw_alpha/knowledge/warehouse');
    expect(screen.queryByRole('link', { name: '物理映射' })).toBeNull();

    // Switch to pure knowledge project kb_gamma.
    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-kb_gamma'));

    await user.click(await screen.findByRole('button', {name:'更多操作'}));
    await waitFor(() => {
      expect(screen.getByTestId('knowledge-only-gating-card')).toHaveTextContent('kb_gamma');
    });
    const knowledge = screen.getByTestId('knowledge-only-gating-card');
    checkGuidance(knowledge, knowledgeAccess);
    expect(knowledge).toHaveTextContent('PostgreSQL');
    expect(knowledge).not.toHaveTextContent(/sda_/);
    expect(screen.queryByTestId('warehouse-binding-detail')).not.toBeInTheDocument();
    expect(screen.queryByText('Presto')).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '物理映射' })).toBeNull();
    expect(screen.queryByRole('link', { name: '数仓与血缘' })).toBeNull();
    expect(screen.queryByTestId('btn-physical-export')).toBeNull();
    expect(screen.queryByTestId('btn-sql-query-entry')).toBeNull();
  });

  it('blocks direct URL visit to /p/kb_gamma/knowledge/mapping', async () => {
    window.history.pushState({}, '', '/p/kb_gamma/knowledge/mapping');

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(sessionOk());
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(okResponse('req_list_3', {
            items: [
              {
                project_id: 'kb_gamma',
                name: '纯知识丙',
                description: '',
                type: 'knowledge_only',
                default_dialect: null,
                git_repo_url: '',
                dtb_pull_configured: false,
                storage_backend: 'postgresql',
                status: 'active',
                provision_state: { postgresql: 'done' },
                last_error: null,
                git_head: null,
                b_table_count: 0,
                members_version: 1,
                created_at_utc: '2026-12-14T00:00:00Z',
                updated_at_utc: '2026-12-14T00:00:00Z',
                archived_at_utc: null,
              },
            ],
            total: 1,
          }));
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('knowledge-only-restricted')).toBeInTheDocument();
    });
  });
});
