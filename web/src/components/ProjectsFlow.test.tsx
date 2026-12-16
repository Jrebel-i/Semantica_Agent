import { render, screen, waitFor } from '@testing-library/react';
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

function sessionOk() {
  return jsonResponse({
    code: 'OK',
    message: 'success',
    request_id: 'req_sess_ok',
    data: {
      session_id: 'sess_1',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_admin',
        username: 'ops-admin',
        display_name: '平台管理员',
        auth_method: 'password',
        status: 'active',
        role_id: 'admin',
        role_name: '平台管理员',
        permissions: ['ask:chat', 'admin:platform'],
      },
      authorized_projects: [],
      credential_status: {
        litellm_sk_bound: false,
        litellm_sk_masked: null,
        dtb_dev_key_bound: false,
        dtb_dev_key_masked: null,
      },
    },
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
        migration_head: '0005_projects_isolation',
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
      migration_head: '0005_projects_isolation',
      expected_migration_head: '0005_projects_isolation',
      detail: 'ready',
      checked_at_utc: '2026-12-14T00:00:00Z',
    },
  });
}

describe('Projects lifecycle and pure-knowledge gating UI', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_admin_123');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('requires an explicit choice to create a PostgreSQL knowledge project', async () => {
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
          storage_backend: 'postgresql', neo4j_db: null, milvus_collection: null,
          status: 'active', last_error: null,
          provision_state: { graph_db: 'pending', vector_collection: 'pending', postgresql: 'done' },
          git_head: null, b_table_count: 0, members_version: 1,
          created_at_utc: '2026-12-14T00:00:00Z', updated_at_utc: '2026-12-14T00:00:00Z',
          archived_at_utc: null,
        });
        return jsonResponse({ code: 'OK', message: 'success', request_id: 'req_create', data: projects[0] });
      }
      return jsonResponse({
        code: 'OK', message: 'success', request_id: 'req_list',
        data: { items: projects, total: projects.length },
      });
    });

    render(<App />);
    await user.click(await screen.findByTestId('btn-open-create-project'));
    const backend = screen.getByLabelText('检索后端');
    expect(backend).toHaveValue('legacy');
    await user.selectOptions(backend, 'postgresql');
    expect(screen.getByRole('dialog')).toHaveTextContent(/支持构建.*检索.*尚未开放/);
    await user.click(screen.getByTestId('btn-type-knowledge'));
    await user.type(screen.getByLabelText('项目标识 (project_id)'), 'kb_pg');
    await user.type(screen.getByLabelText('项目名称'), '知识项目');
    await user.click(screen.getByTestId('btn-submit-create-project'));
    const unavailable = await screen.findByTestId('create-project-error');
    expect(unavailable).toHaveTextContent('当前环境无法开通 PostgreSQL');
    expect(unavailable).not.toHaveTextContent('续建');
    expect(backend).toHaveValue('postgresql');
    await user.click(screen.getByTestId('btn-submit-create-project'));
    expect(submitted).toMatchObject({ type: 'knowledge_only', storage_backend: 'postgresql' });
    expect(await screen.findByTestId('projects-action-banner')).toHaveTextContent(/PostgreSQL.*已就绪/);
    expect(screen.getByTestId('projects-panel')).not.toHaveTextContent(/null|undefined|sda_|Neo4j|Milvus/);
  });

  it.each([
    ['legacy', 'init_failed'],
    ['postgresql', 'init_failed'],
    ['postgresql', 'provisioning'],
  ] as const)('preserves %s on errors and resumes %s before archive/restore', async (backend, status) => {
    const interrupted = status === 'provisioning';
    const pg = backend === 'postgresql';
    let submittedBackend: unknown;
    const user = userEvent.setup();
    window.history.pushState({}, '', '/governance');

    let projectsState: ProjectItem[] = [];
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
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_list_1',
              data: { items: projectsState, total: projectsState.length },
            }),
          );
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
                storage_backend: backend,
                neo4j_db: pg ? null : 'sda_dw_alpha',
                milvus_collection: pg ? null : 'sda_dw_alpha_chunks',
                status,
                provision_state: pg
                  ? { graph_db: 'pending', vector_collection: 'pending', postgresql: interrupted ? 'pending' : 'failed' }
                  : { graph_db: 'done', vector_collection: 'failed' },
                last_error: pg ? 'postgresql: RuntimeError' : 'vector_collection: RuntimeError',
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
                  code: pg ? 'PROJECT_PG_CHECK_FAILED' : 'PROJECT_PROVISION_FAILED',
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
                  provision_state: pg
                    ? { graph_db: 'pending', vector_collection: 'pending', postgresql: 'done' }
                    : { graph_db: 'done', vector_collection: 'done' },
                  last_error: null,
                }
              : p,
          );
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'provisioned',
              request_id: 'req_retry_ok',
              data: projectsState[0],
            }),
          );
        }
        if (url.includes('/api/v1/projects/dw_alpha') && method === 'PATCH') {
          const body = JSON.parse(String(init?.body || '{}'));
          projectsState = projectsState.map((p) =>
            p.project_id === 'dw_alpha' ? { ...p, status: body.status } : p,
          );
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'updated',
              request_id: 'req_patch_ok',
              data: projectsState[0],
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('btn-open-create-project')).toBeInTheDocument();
    });

    await user.click(screen.getByTestId('btn-open-create-project'));
    if (pg) await user.selectOptions(screen.getByLabelText('检索后端'), backend);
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
    expect(submittedBackend).toBe(backend);
    expect(screen.getByLabelText('检索后端')).toHaveValue(backend);
    await user.keyboard('{Escape}');
    const failed = screen.getByTestId('project-card-dw_alpha');
    expect(failed).toHaveTextContent(interrupted ? '初始化中' : '初始化失败');
    expect(failed).not.toHaveTextContent('进入工作台');
    if (pg) {
      expect(failed).toHaveTextContent(interrupted ? /PostgreSQL.*待开通/ : /PostgreSQL.*开通失败/);
      expect(failed).not.toHaveTextContent(/Neo4j|Milvus|RuntimeError|pending/);
    } else {
      expect(failed).toHaveTextContent(/Neo4j.*sda_dw_alpha.*Milvus.*sda_dw_alpha_chunks/);
    }

    await user.click(screen.getByTestId('btn-retry-provision-dw_alpha'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已就绪');
    });

    if (pg) {
      expect(screen.getByTestId('project-card-dw_alpha')).toHaveTextContent(/PostgreSQL.*已开通/);
      expect(screen.getByTestId('projects-action-banner')).toHaveTextContent(/PostgreSQL.*已就绪/);
      expect(screen.getByTestId('projects-panel')).not.toHaveTextContent(/图库|隔离库|集合|RuntimeError/);
    }
    await user.click(screen.getByTestId('btn-archive-project-dw_alpha'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已归档');
    });

    await user.click(screen.getByTestId('btn-restore-project-dw_alpha'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已就绪');
    });
  });

  it.each([
    { backend: 'legacy', warehouseAccess: ['builds:manage', 'retrieval:debug'], knowledgeAccess: [] },
    { backend: 'postgresql', warehouseAccess: ['retrieval:debug'], knowledgeAccess: ['builds:manage'] },
  ])('shows $backend storage and project-specific guidance when switching to knowledge_only', async ({
    backend, warehouseAccess, knowledgeAccess,
  }) => {
    const pg = backend === 'postgresql';
    // A pre-upgrade server omits storage_backend. A migrated project may retain old names.
    const storage = pg ? { storage_backend: backend } : {};
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw_alpha/knowledge/semantics');

    const projects = [
      {
        ...storage,
        project_id: 'dw_alpha',
        name: '数仓甲',
        description: '',
        type: 'warehouse',
        default_dialect: 'Presto',
        git_repo_url: '',
        dtb_pull_configured: true,
        neo4j_db: 'sda_dw_alpha',
        milvus_collection: 'sda_dw_alpha_chunks',
        status: 'active',
        provision_state: { graph_db: 'done', vector_collection: 'done', postgresql: pg ? 'done' : null },
        last_error: null,
        git_head: null,
        b_table_count: 12,
        members_version: 1,
        created_at_utc: '2026-12-14T00:00:00Z',
        updated_at_utc: '2026-12-14T00:00:00Z',
        archived_at_utc: null,
      },
      {
        ...storage,
        project_id: 'kb_gamma',
        name: '纯知识丙',
        description: '',
        type: 'knowledge_only',
        default_dialect: null,
        git_repo_url: '',
        dtb_pull_configured: false,
        neo4j_db: 'sda_kb_gamma',
        milvus_collection: 'sda_kb_gamma_chunks',
        status: 'active',
        provision_state: { graph_db: 'done', vector_collection: 'done', postgresql: pg ? 'done' : null },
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
      expect(card).toHaveTextContent('初始存储绑定');
      expect(card).toHaveTextContent('实际检索后端以生效发布为准。');
      expect(card.textContent?.includes('双轨构建')).toBe(access.includes('builds:manage'));
      expect(card.textContent?.includes('检索调试')).toBe(access.includes('retrieval:debug'));
      expect(card.textContent?.includes('跟随发布')).toBe(access.includes('retrieval:debug'));
    }

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/auth/session')) {
          return Promise.resolve(jsonResponse(member));
        }
        if (url.endsWith('/api/v1/projects')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_list_2',
              data: { items: projects, total: 2 },
            }),
          );
        }
        if (url.includes('/api/v1/projects/dw_alpha/warehouse-overview')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_wh_alpha',
              data: {
                project_id: 'dw_alpha',
                ...storage,
                project_type: 'warehouse',
                default_dialect: 'Presto',
                neo4j_db: 'sda_dw_alpha',
                milvus_collection: 'sda_dw_alpha_chunks',
                dtb_pull_configured: true,
                b_table_count: 12,
                git_head: null,
              },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId('warehouse-binding-detail')).toHaveTextContent(
        pg ? 'PostgreSQL' : /Neo4j.*sda_dw_alpha.*Milvus.*sda_dw_alpha_chunks/,
      );
    });
    const warehouse = screen.getByTestId('warehouse-binding-detail');
    checkGuidance(warehouse, warehouseAccess);
    expect(warehouse).toHaveTextContent('Presto');
    if (pg) expect(warehouse).not.toHaveTextContent(/sda_|图库|向量集合/);
    expect(screen.getByTestId('btn-physical-export')).not.toBeDisabled();
    expect(screen.getByTestId('btn-sql-query-entry')).not.toBeDisabled();

    // Switch to pure knowledge project kb_gamma.
    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-kb_gamma'));

    await waitFor(() => {
      expect(screen.getByTestId('knowledge-only-gating-card')).toHaveTextContent('kb_gamma');
    });
    const knowledge = screen.getByTestId('knowledge-only-gating-card');
    checkGuidance(knowledge, knowledgeAccess);
    expect(knowledge).toHaveTextContent(pg ? 'PostgreSQL' : /Neo4j.*sda_kb_gamma.*Milvus.*sda_kb_gamma_chunks/);
    if (pg) expect(knowledge).not.toHaveTextContent(/sda_|Neo4j|Milvus/);
    expect(screen.queryByTestId('warehouse-binding-detail')).not.toBeInTheDocument();
    expect(screen.queryByText('Presto')).not.toBeInTheDocument();
    expect(screen.getByTestId('subview-disabled-mapping')).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByTestId('subview-disabled-warehouse')).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByTestId('btn-physical-export')).toBeDisabled();
    expect(screen.getByTestId('btn-sql-query-entry')).toBeDisabled();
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
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_list_3',
              data: {
                items: [
                  {
                    project_id: 'kb_gamma',
                    name: '纯知识丙',
                    description: '',
                    type: 'knowledge_only',
                    default_dialect: null,
                    git_repo_url: '',
                    dtb_pull_configured: false,
                    neo4j_db: 'sda_kb_gamma',
                    milvus_collection: 'sda_kb_gamma_chunks',
                    status: 'active',
                    provision_state: { graph_db: 'done', vector_collection: 'done' },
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
              },
            }),
          );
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
