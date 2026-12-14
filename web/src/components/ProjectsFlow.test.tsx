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

  it('creates both project types, preserves input on 422/502, retries init_failed, and archives/restores', async () => {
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
                neo4j_db: 'sda_dw_alpha',
                milvus_collection: 'sda_dw_alpha_chunks',
                status: 'init_failed',
                provision_state: { graph_db: 'done', vector_collection: 'failed' },
                last_error: 'vector_collection: RuntimeError',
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
                  code: 'PROJECT_PROVISION_FAILED',
                  message: 'Vector collection provisioning failed',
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
                  provision_state: { graph_db: 'done', vector_collection: 'done' },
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
    await user.keyboard('{Escape}');

    await user.click(screen.getByTestId('btn-retry-provision-dw_alpha'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已就绪');
    });

    await user.click(screen.getByTestId('btn-archive-project-dw_alpha'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已归档');
    });

    await user.click(screen.getByTestId('btn-restore-project-dw_alpha'));
    await waitFor(() => {
      expect(screen.getByTestId('project-status-dw_alpha')).toHaveTextContent('已就绪');
    });
  });

  it('clears previous warehouse binding detail on switch to knowledge_only and blocks direct warehouse deep links', async () => {
    const user = userEvent.setup();
    window.history.pushState({}, '', '/p/dw_alpha/knowledge/semantics');

    const projects: ProjectItem[] = [
      {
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
        provision_state: { graph_db: 'done', vector_collection: 'done' },
        last_error: null,
        git_head: null,
        b_table_count: 12,
        members_version: 1,
        created_at_utc: '2026-12-14T00:00:00Z',
        updated_at_utc: '2026-12-14T00:00:00Z',
        archived_at_utc: null,
      },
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
    ];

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
      expect(screen.getByTestId('warehouse-binding-detail')).toHaveTextContent('sda_dw_alpha');
    });
    expect(screen.getByTestId('warehouse-binding-detail')).toHaveTextContent('Presto');
    expect(screen.getByTestId('btn-physical-export')).not.toBeDisabled();
    expect(screen.getByTestId('btn-sql-query-entry')).not.toBeDisabled();

    // Switch to pure knowledge project kb_gamma.
    await user.click(screen.getByTestId('header-project-context'));
    await user.click(screen.getByTestId('project-option-kb_gamma'));

    await waitFor(() => {
      expect(screen.getByTestId('knowledge-only-gating-card')).toHaveTextContent('kb_gamma');
    });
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
