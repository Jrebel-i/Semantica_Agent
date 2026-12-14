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

function sessionOk() {
  return jsonResponse({
    code: 'OK',
    message: 'success',
    request_id: 'req_sess',
    data: {
      session_id: 'sess_sa',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_alice',
        username: 'alice',
        display_name: 'Alice',
        auth_method: 'password',
        status: 'active',
        role_id: 'user',
        role_name: '业务问数成员',
        permissions: ['ask:chat', 'personal:workspace'],
      },
      authorized_projects: [
        {
          project_id: 'proj_dw',
          name: '数仓甲',
          type: 'warehouse',
          status: 'active',
          effective_permissions: ['ask:chat', 'personal:workspace'],
        },
      ],
      credential_status: {
        litellm_sk_bound: true,
        litellm_sk_masked: 'sk-••••1234',
        litellm_base_url: 'https://litellm-gateway.internal.corp/v1',
        dtb_dev_key_bound: false,
        dtb_dev_key_masked: null,
      },
    },
  });
}

describe('PersonalMcpSaFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it(
    'lists caller SAs only, validates pre-issue scope bounds, clears one-time secret on close, cancels or confirms revoke',
    async () => {
      const user = userEvent.setup();
      window.history.pushState({}, '', '/p/proj_dw/settings');

      const accounts: Array<Record<string, unknown>> = [
        {
          sa_id: 'sa_existing01',
          owner_user_id: 'usr_alice',
          owner_username: 'alice',
          project_id: 'proj_dw',
          project_name: '数仓甲',
          project_type: 'warehouse',
          client_id: 'sa_proj_dw_alice_legacy_cli',
          name_suffix: 'legacy_cli',
          scope: 'knowledge_read',
          scope_label: '仅知识检索',
          required_permissions: ['ask:chat'],
          secret_prefix: 'sda_sa_••••9z8y',
          status: 'active',
          expires_at_utc: '2027-03-14T00:00:00Z',
          revoked_at_utc: null,
          last_used_at_utc: null,
          created_at_utc: '2026-12-10T00:00:00Z',
          mcp_endpoint_path: '/mcp/proj_dw',
        },
      ];

      const issuableProjects = [
        {
          project_id: 'proj_dw',
          name: '数仓甲',
          project_type: 'warehouse',
          mcp_endpoint_path: '/mcp/proj_dw',
          cli_command_template:
            'claude mcp add --transport http semantica-proj_dw <YOUR_SEMANTICA_ORIGIN>/mcp/proj_dw --header "Authorization: Bearer <YOUR_MCP_SA_SECRET>"',
          scopes: [
            {
              code: 'knowledge_read',
              label: '仅知识检索',
              description: '仅限知识检索',
              required_permissions: ['ask:chat'],
              disabled_reason: null,
            },
            {
              code: 'knowledge_and_query',
              label: '知识检索与只读取数',
              description: '含只读取数',
              required_permissions: ['ask:chat'],
              disabled_reason: '请先在「账号与凭据」绑定个人 DTB Dev Key 后再签发取数范围',
            },
          ],
        },
      ];

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const rawUrl = typeof input === 'string' ? input : input.toString();
        const url = new URL(rawUrl, 'http://localhost');
        const path = url.pathname;
        const method = (init?.method || 'GET').toUpperCase();

        if (path === '/api/v1/auth/session') return sessionOk();
        if (path === '/api/v1/projects') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_proj',
            data: {
              items: [
                {
                  project_id: 'proj_dw',
                  name: '数仓甲',
                  description: '',
                  type: 'warehouse',
                  default_dialect: 'Doris',
                  git_repo_url: '',
                  dtb_pull_configured: false,
                  neo4j_db: 'sda_proj_dw',
                  milvus_collection: 'sda_proj_dw_docs',
                  status: 'active',
                  provision_state: { graph_db: 'done', vector_collection: 'done' },
                  b_table_count: 0,
                  members_version: 1,
                  created_at_utc: '2026-12-14T00:00:00Z',
                  updated_at_utc: '2026-12-14T00:00:00Z',
                },
              ],
              total: 1,
            },
          });
        }
        if (path === '/api/v1/me/credentials') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_creds',
            data: {
              litellm_sk_bound: true,
              litellm_sk_masked: 'sk-••••1234',
              litellm_base_url: 'https://litellm-gateway.internal.corp/v1',
              dtb_dev_key_bound: false,
              dtb_dev_key_masked: null,
              approved_litellm_base_urls: ['https://litellm-gateway.internal.corp/v1'],
            },
          });
        }
        if (path === '/api/v1/me/service-accounts' && method === 'GET') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_sa_list',
            data: {
              items: accounts,
              total: accounts.length,
              page: 1,
              page_size: 5,
              issuable_projects: issuableProjects,
            },
          });
        }
        if (path === '/api/v1/me/service-accounts' && method === 'POST') {
          const body = JSON.parse(String(init?.body || '{}')) as {
            project_id: string;
            name_suffix: string;
            scope: string;
            expires_days: number;
          };
          if (body.name_suffix === 'dup') {
            return jsonResponse(
              {
                code: 'SA_NAME_CONFLICT',
                message: 'Service account already exists',
                request_id: 'req_sa_dup',
              },
              409,
            );
          }
          const created = {
            sa_id: 'sa_new123456',
            owner_user_id: 'usr_alice',
            owner_username: 'alice',
            project_id: body.project_id,
            project_name: '数仓甲',
            project_type: 'warehouse',
            client_id: `sa_${body.project_id}_alice_${body.name_suffix}`,
            name_suffix: body.name_suffix,
            scope: body.scope,
            scope_label: '仅知识检索',
            required_permissions: ['ask:chat'],
            secret_prefix: 'sda_sa_••••7788',
            status: 'active',
            expires_at_utc: '2027-03-14T00:00:00Z',
            revoked_at_utc: null,
            last_used_at_utc: null,
            created_at_utc: '2026-12-14T00:00:00Z',
            mcp_endpoint_path: `/mcp/${body.project_id}`,
          };
          accounts.unshift(created);
          return jsonResponse(
            {
              code: 'OK',
              message: 'created',
              request_id: 'req_sa_create',
              data: {
                service_account: created,
                client_secret: 'sda_sa_sa_new123456.ONETIME_PLAIN_SECRET_7788',
                mcp_endpoint_path: `/mcp/${body.project_id}`,
                cli_command_template: issuableProjects[0].cli_command_template,
                one_time_notice: '仅展示一次，关闭后清除。',
              },
            },
            201,
          );
        }
        if (path.startsWith('/api/v1/me/service-accounts/') && method === 'DELETE') {
          const saId = path.split('/').pop()!;
          const target = accounts.find((item) => item.sa_id === saId);
          if (target) {
            target.status = 'revoked';
            target.revoked_at_utc = '2026-12-14T01:00:00Z';
          }
          return jsonResponse({
            code: 'OK',
            message: 'revoked',
            request_id: 'req_sa_revoke',
            data: {
              sa_id: saId,
              client_id: String(target?.client_id ?? saId),
              project_id: 'proj_dw',
              status: 'revoked',
              revoked_at_utc: '2026-12-14T01:00:00Z',
              already_revoked: false,
            },
          });
        }
        throw new Error(`Unexpected fetch: ${method} ${path}`);
      });

      vi.stubGlobal('fetch', fetchMock);
      render(<App />);

      await user.click(await screen.findByTestId('settings-tab-mcp_sa'));
      expect(await screen.findByTestId('sa-row-sa_existing01')).toBeInTheDocument();
      expect(screen.getByTestId('mcp-cli-command-template').textContent).toContain(
        '<YOUR_MCP_SA_SECRET>',
      );

      // Open issue modal, verify DTB-gated scope is disabled and pre-issue summary updates live
      await user.click(screen.getByTestId('btn-open-issue-sa'));
      expect(await screen.findByTestId('issue-sa-modal')).toBeInTheDocument();
      const scopeSelect = screen.getByTestId('select-sa-scope') as HTMLSelectElement;
      const dtbOption = Array.from(scopeSelect.options).find(
        (opt) => opt.value === 'knowledge_and_query',
      );
      expect(dtbOption?.disabled).toBe(true);

      // Conflict feedback keeps issue modal open
      await user.type(screen.getByTestId('input-sa-name-suffix'), 'dup');
      await user.click(screen.getByTestId('btn-submit-issue-sa'));
      expect(await screen.findByTestId('issue-sa-error')).toHaveTextContent('SA_NAME_CONFLICT');

      // Issue valid SA -> one-time secret modal appears
      await user.clear(screen.getByTestId('input-sa-name-suffix'));
      await user.type(screen.getByTestId('input-sa-name-suffix'), 'cursor_cli');
      expect(screen.getByTestId('sa-issue-review-summary')).toHaveTextContent(
        'sa_proj_dw_alice_cursor_cli',
      );
      await user.click(screen.getByTestId('btn-submit-issue-sa'));

      const secretEl = await screen.findByTestId('sa-one-time-plaintext-secret');
      expect(secretEl.textContent).toBe('sda_sa_sa_new123456.ONETIME_PLAIN_SECRET_7788');
      expect(screen.getByTestId('sa-one-time-cli-template').textContent).toContain(
        '<YOUR_MCP_SA_SECRET>',
      );
      expect(screen.getByTestId('sa-one-time-cli-template').textContent).not.toContain(
        'ONETIME_PLAIN_SECRET_7788',
      );

      // Close one-time modal -> plaintext immediately disappears from DOM
      await user.click(screen.getByTestId('btn-close-one-time-secret'));
      await waitFor(() => {
        expect(screen.queryByTestId('sa-one-time-secret-modal')).not.toBeInTheDocument();
      });
      expect(document.body.textContent).not.toContain('ONETIME_PLAIN_SECRET_7788');
      expect(screen.getByTestId('sa-row-sa_new123456')).toBeInTheDocument();

      // Open revoke confirmation modal -> cancel keeps SA active
      await user.click(screen.getByTestId('btn-revoke-sa-sa_new123456'));
      expect(await screen.findByTestId('sa-revoke-confirm-modal')).toHaveTextContent(
        'sa_proj_dw_alice_cursor_cli',
      );
      await user.click(screen.getByTestId('btn-cancel-revoke-sa'));
      await waitFor(() => {
        expect(screen.queryByTestId('sa-revoke-confirm-modal')).not.toBeInTheDocument();
      });
      expect(screen.getByTestId('sa-status-sa_new123456')).toHaveTextContent('有效');

      // Confirm revoke -> list displays 已吊销 and removes revoke button
      await user.click(screen.getByTestId('btn-revoke-sa-sa_new123456'));
      await user.click(await screen.findByTestId('btn-confirm-revoke-sa'));
      await waitFor(() => {
        expect(screen.getByTestId('sa-status-sa_new123456')).toHaveTextContent('已吊销');
      });
      expect(screen.queryByTestId('btn-revoke-sa-sa_new123456')).not.toBeInTheDocument();
    },
    15000,
  );
});
