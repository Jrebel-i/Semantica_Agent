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
        migration_head: '0008_credential_vault',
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
      migration_head: '0008_credential_vault',
      expected_migration_head: '0008_credential_vault',
      detail: 'ready',
      checked_at_utc: '2026-12-14T00:00:00Z',
    },
  });
}

describe('Personal Settings account, masked credentials, and Ask readiness', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'jwt_user_1');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('opens settings from avatar, binds/replaces without echoing secret, cancels unbind safely, and updates Ask box on unbind', async () => {
    const user = userEvent.setup();
    const warehouseProj: ProjectItem = {
      project_id: 'proj_dw',
      name: '数仓甲',
      description: '',
      type: 'warehouse',
      default_dialect: 'Doris',
      git_repo_url: '',
      dtb_pull_configured: false,
      neo4j_db: 'sda_proj_dw',
      milvus_collection: 'sda_proj_dw_chunks',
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

    let llmBound = true;
    let llmMasked: string | null = 'sk-••••9999';
    let dtbBound = true;
    let dtbMasked: string | null = 'dtb••••8888';

    window.history.pushState({}, '', '/p/proj_dw');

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
              request_id: 'req_sess',
              data: {
                session_id: 'sess_u1',
                expires_at_utc: '2026-12-14T20:00:00Z',
                user: {
                  user_id: 'usr_1',
                  username: 'dt_alice',
                  display_name: '艾丽斯',
                  auth_method: 'dingtalk',
                  status: 'active',
                  role_id: 'user',
                  role_name: '业务问数成员',
                  permissions: ['ask:chat', 'personal:workspace'],
                },
                authorized_projects: [
                  {
                    project_id: 'proj_dw',
                    name: '数仓甲',
                    effective_permissions: ['ask:chat', 'personal:workspace'],
                  },
                ],
                credential_status: {
                  litellm_sk_bound: llmBound,
                  litellm_sk_masked: llmMasked,
                  litellm_base_url: llmBound ? 'https://litellm-gateway.internal.corp/v1' : null,
                  dtb_dev_key_bound: dtbBound,
                  dtb_dev_key_masked: dtbMasked,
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
              request_id: 'req_projs',
              data: { items: [warehouseProj], total: 1 },
            }),
          );
        }
        if (url.includes('/api/v1/projects/proj_dw/warehouse-overview')) {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_wo',
              data: {
                project_id: 'proj_dw',
                default_dialect: 'Doris',
                neo4j_db: 'sda_proj_dw',
                milvus_collection: 'sda_proj_dw_chunks',
                dtb_pull_configured: false,
                b_table_count: 0,
                git_head: null,
              },
            }),
          );
        }
        if (url.endsWith('/api/v1/me/credentials') && method === 'GET') {
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'success',
              request_id: 'req_me_creds',
              data: {
                litellm_sk_bound: llmBound,
                litellm_sk_masked: llmMasked,
                litellm_base_url: llmBound ? 'https://litellm-gateway.internal.corp/v1' : null,
                litellm_key_version: llmBound ? 'v1' : null,
                litellm_updated_at_utc: '2026-12-14T00:00:00Z',
                dtb_dev_key_bound: dtbBound,
                dtb_dev_key_masked: dtbMasked,
                dtb_key_version: dtbBound ? 'v1' : null,
                dtb_updated_at_utc: '2026-12-14T00:00:00Z',
                approved_litellm_base_urls: ['https://litellm-gateway.internal.corp/v1'],
                online_chat_available: llmBound,
                sql_generation_available: true,
                sql_execution_available: dtbBound,
              },
            }),
          );
        }
        if (url.includes('/api/v1/me/credentials/litellm-sk') && method === 'PUT') {
          llmBound = true;
          llmMasked = 'sk-••••7777';
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'bound',
              request_id: 'req_put_llm',
              data: {
                purpose: 'user_litellm_sk',
                owner_type: 'user',
                owner_id: 'usr_1',
                bound: true,
                masked_key: llmMasked,
                base_url: 'https://litellm-gateway.internal.corp/v1',
                key_version: 'v1',
                updated_at_utc: '2026-12-14T00:01:00Z',
              },
            }),
          );
        }
        if (url.includes('/api/v1/me/credentials/litellm-sk') && method === 'DELETE') {
          llmBound = false;
          llmMasked = null;
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'unbound',
              request_id: 'req_del_llm',
              data: {
                purpose: 'user_litellm_sk',
                owner_type: 'user',
                owner_id: 'usr_1',
                bound: false,
              },
            }),
          );
        }
        if (url.includes('/api/v1/me/credentials/dtb-dev-key') && method === 'DELETE') {
          dtbBound = false;
          dtbMasked = null;
          return Promise.resolve(
            jsonResponse({
              code: 'OK',
              message: 'unbound',
              request_id: 'req_del_dtb',
              data: {
                purpose: 'user_dtb_dev_key',
                owner_type: 'user',
                owner_id: 'usr_1',
                bound: false,
              },
            }),
          );
        }
        return Promise.resolve(versionAndReady(url));
      }),
    );

    render(<App />);

    // 1. Both credentials bound -> Ask readiness enables both chat and read-only SQL execution.
    await waitFor(() => {
      expect(screen.getByTestId('btn-ask-sql-execute')).toBeEnabled();
    });
    expect(screen.getByTestId('btn-ask-send')).toBeEnabled();

    // 2. Click bottom-left avatar to open /settings.
    await user.click(screen.getByTitle('打开个人设置'));
    await waitFor(() => {
      expect(screen.getByTestId('settings-identity-card')).toHaveTextContent('钉钉登录');
    });
    expect(screen.getByTestId('masked-litellm-sk')).toHaveTextContent('sk-••••9999');
    expect(screen.getByTestId('masked-dtb-key')).toHaveTextContent('dtb••••8888');

    // Toggle appearance live preview.
    await user.click(screen.getByTestId('settings-theme-dark'));
    expect(document.documentElement.classList.contains('dark')).toBe(true);

    // Switch settings page selector (mobile bar) and return to account.
    await user.selectOptions(screen.getByTestId('settings-mobile-select'), 'models');
    expect(screen.getByTestId('settings-upcoming-models')).toBeInTheDocument();
    await user.selectOptions(screen.getByTestId('settings-mobile-select'), 'account');

    // 3. Manage LiteLLM SK -> password input starts empty (NEVER echoes old secret) -> replace!
    await user.click(screen.getByTestId('btn-manage-litellm-sk'));
    expect(screen.getByTestId('input-credential-secret')).toHaveValue('');
    expect(screen.getByTestId('modal-bound-masked-state')).toHaveTextContent('sk-••••9999');
    await user.type(screen.getByTestId('input-credential-secret'), 'sk-new-secret-7777');
    await user.click(screen.getByTestId('btn-submit-credential-secret'));
    await waitFor(() => {
      expect(screen.getByTestId('masked-litellm-sk')).toHaveTextContent('sk-••••7777');
    });

    // 4. Manage DTB Dev Key -> open unbind confirm -> explain SQL generation impact -> CANCEL keeps bound!
    await user.click(screen.getByTestId('btn-manage-dtb-dev-key'));
    await user.click(screen.getByTestId('btn-open-unbind-confirm'));
    expect(screen.getByTestId('unbind-confirm-modal')).toHaveTextContent('生成');
    await user.click(screen.getByTestId('btn-cancel-unbind'));
    expect(screen.queryByTestId('unbind-confirm-modal')).not.toBeInTheDocument();
    expect(screen.getByTestId('status-dtb-dev-key')).toHaveTextContent('已绑定');

    // 5. Confirm unbind DTB Dev Key -> return to workbench -> SQL validate still enabled, execute disabled!
    await user.click(screen.getByTestId('btn-open-unbind-confirm'));
    await user.click(screen.getByTestId('btn-confirm-unbind'));
    await waitFor(() => {
      expect(screen.getByTestId('status-dtb-dev-key')).toHaveTextContent('未绑定');
    });

    await user.click(screen.getByTestId('btn-settings-return-workbench'));
    await waitFor(() => {
      expect(screen.getByTestId('ask-credential-readiness')).toBeInTheDocument();
    });
    expect(screen.getByTestId('btn-ask-send')).toBeEnabled();
    expect(screen.getByTestId('btn-ask-sql-validate')).toBeEnabled();
    expect(screen.getByTestId('btn-ask-sql-execute')).toBeDisabled();

    // 6. Unbind LiteLLM SK -> Ask send becomes disabled with 412 prompt.
    await user.click(screen.getByTitle('打开个人设置'));
    await waitFor(() => {
      expect(screen.getByTestId('btn-manage-litellm-sk')).toBeInTheDocument();
    });
    await user.click(screen.getByTestId('btn-manage-litellm-sk'));
    await user.click(screen.getByTestId('btn-open-unbind-confirm'));
    expect(
      screen.getByRole('dialog', { name: '确认解绑对话模型凭据？' }),
    ).toHaveTextContent('412');
    await user.click(screen.getByTestId('btn-confirm-unbind'));
    await waitFor(() => {
      expect(screen.getByTestId('status-litellm-sk')).toHaveTextContent('未绑定');
    });

    await user.click(screen.getByTestId('btn-settings-return-workbench'));
    await waitFor(() => {
      expect(screen.getByTestId('btn-ask-send')).toBeDisabled();
    });
    expect(screen.getByTestId('btn-ask-send')).toHaveTextContent('412');
  });
});
