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
      session_id: 'sess_dtb',
      expires_at_utc: '2026-12-14T20:00:00Z',
      user: {
        user_id: 'usr_maint',
        username: 'maint',
        display_name: 'Maintainer',
        auth_method: 'password',
        status: 'active',
        role_id: 'maintainer',
        role_name: '知识与项目维护者',
        permissions: ['ask:chat', 'builds:manage', 'knowledge:assets', 'personal:workspace'],
      },
      authorized_projects: [
        {
          project_id: 'proj_dw',
          name: '数仓甲',
          type: 'warehouse',
          status: 'active',
          effective_permissions: ['ask:chat', 'builds:manage', 'knowledge:assets'],
        },
        {
          project_id: 'proj_kb',
          name: '纯知识丙',
          type: 'knowledge_only',
          status: 'active',
          effective_permissions: ['ask:chat', 'builds:manage', 'knowledge:assets'],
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

describe('DtbPullFlow integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, 'valid.jwt');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it(
    'saves authorized scope config, triggers manual pull, resumes mid-poll batch, and restricts knowledge_only project',
    async () => {
      const user = userEvent.setup();
      window.history.pushState({}, '', '/p/proj_dw/builds/dtb-pull');

      const config = {
        project_id: 'proj_dw',
        enabled: true,
        cron_expr: '0 2 * * *',
        timezone: 'UTC',
        next_trigger_at_utc: '2026-12-15T02:00:00Z',
        catalog_whitelist: ['hive.air_dw'],
        include_lineage: true,
        sync_dim_index: false,
        dim_index_source: null as string | null,
        approved_dim_index_sources: [],
        scope_hash: 'hash_initial_1234',
        pull_key_bound: true,
        pull_key_masked: 'dtb••••2026',
        gateway_base_url: 'https://ai-gov-dtb.internal.invalid/api/v1/gateway/call/ai-dtb',
        updated_at_utc: '2026-12-14T00:00:00Z',
      };

      const batches: Array<Record<string, unknown>> = [
        {
          batch_id: 'dtb_fail_old',
          project_id: 'proj_dw',
          trigger_mode: 'manual',
          triggered_by_user_id: 'usr_maint',
          status: 'failed',
          current_stage: 'poll',
          failure_stage: 'poll',
          failure_category: 'auth_error',
          error_code: 'DTB_GATEWAY_AUTH_FAILED',
          error_message: 'HTTP 200 wrapped 403',
          catalog_whitelist: ['hive.air_dw'],
          include_lineage: true,
          scope_hash: 'hash_initial_1234',
          scope_changed: false,
          deletion_inference_allowed: false,
          table_query_key: 'qk_old',
          task_query_key: null,
          table_row_count: 0,
          table_expected_total: null,
          table_pages_received: 0,
          table_pages_expected: null,
          task_row_count: 0,
          task_expected_total: null,
          task_pages_received: 0,
          task_pages_expected: null,
          table_artifact_sha256: null,
          table_artifact_bytes: 0,
          task_artifact_sha256: null,
          task_artifact_bytes: 0,
          changed_table_count: 0,
          table_fqns: [],
          integrity_checks: {
            business_status_ok: false,
            attachment_complete: false,
            pagination_contiguous: false,
            total_count_matched: false,
            scope_authorized: false,
            snapshot_immutable_staged: false,
          },
          snapshot_status: 'rejected',
          build_status: 'not_triggered',
          deadline_at_utc: '2026-12-14T01:05:00Z',
          started_at_utc: '2026-12-14T01:00:00Z',
          finished_at_utc: '2026-12-14T01:01:00Z',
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
            request_id: 'req_p',
            data: {
              items: [
                {
                  project_id: 'proj_dw',
                  name: '数仓甲',
                  description: '',
                  type: 'warehouse',
                  default_dialect: 'Doris',
                  git_repo_url: '',
                  dtb_pull_configured: true,
                  neo4j_db: 'sda_proj_dw',
                  milvus_collection: 'sda_proj_dw_docs',
                  status: 'active',
                  provision_state: { graph_db: 'done', vector_collection: 'done' },
                  b_table_count: 0,
                  members_version: 1,
                  created_at_utc: '2026-12-14T00:00:00Z',
                  updated_at_utc: '2026-12-14T00:00:00Z',
                },
                {
                  project_id: 'proj_kb',
                  name: '纯知识丙',
                  description: '',
                  type: 'knowledge_only',
                  default_dialect: null,
                  git_repo_url: '',
                  dtb_pull_configured: false,
                  neo4j_db: 'sda_proj_kb',
                  milvus_collection: 'sda_proj_kb_docs',
                  status: 'active',
                  provision_state: { graph_db: 'done', vector_collection: 'done' },
                  b_table_count: 0,
                  members_version: 1,
                  created_at_utc: '2026-12-14T00:00:00Z',
                  updated_at_utc: '2026-12-14T00:00:00Z',
                },
              ],
              total: 2,
            },
          });
        }
        if (path === '/api/v1/projects/proj_dw/warehouse-overview') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_wo',
            data: {
              project_id: 'proj_dw',
              project_name: '数仓甲',
              project_type: 'warehouse',
              default_dialect: 'Doris',
              status: 'active',
              dtb_pull_configured: true,
              b_table_count: 2,
            },
          });
        }
        if (path === '/api/v1/builds/proj_dw/dtb-pull' && method === 'GET') {
          return jsonResponse({
            code: 'OK',
            message: 'success',
            request_id: 'req_ov',
            data: {
              project_id: 'proj_dw',
              project_name: '数仓甲',
              project_type: 'warehouse',
              config,
              items: batches,
              total: batches.length,
              page: 1,
              page_size: 5,
              active_batch_id:
                batches.find((b) => b.status === 'polling')?.batch_id ?? null,
              latest_succeeded_batch_id: null,
            },
          });
        }
        if (path === '/api/v1/builds/proj_dw/dtb-pull/config' && method === 'PUT') {
          const body = JSON.parse(String(init?.body || '{}')) as {
            sync_dim_index: boolean;
            catalog_whitelist: string[];
          };
          if (body.sync_dim_index) {
            return jsonResponse(
              {
                code: 'DIM_INDEX_SOURCE_NOT_APPROVED',
                message: 'Dimension source not approved',
                request_id: 'req_dim_err',
              },
              422,
            );
          }
          config.catalog_whitelist = body.catalog_whitelist;
          config.scope_hash = 'hash_updated_9999';
          return jsonResponse({ code: 'OK', message: 'updated', request_id: 'req_cfg', data: config });
        }
        if (path === '/api/v1/builds/proj_dw/dtb-pull/trigger' && method === 'POST') {
          const created = {
            batch_id: 'dtb_poll_01',
            project_id: 'proj_dw',
            trigger_mode: 'manual',
            triggered_by_user_id: 'usr_maint',
            status: 'polling',
            current_stage: 'poll_tables',
            failure_stage: null,
            failure_category: null,
            error_code: null,
            error_message: null,
            catalog_whitelist: config.catalog_whitelist,
            include_lineage: true,
            scope_hash: config.scope_hash,
            scope_changed: true,
            deletion_inference_allowed: false,
            table_query_key: 'qk_tbl_resumable',
            task_query_key: null,
            table_row_count: 0,
            table_expected_total: null,
            table_pages_received: 0,
            table_pages_expected: null,
            task_row_count: 0,
            task_expected_total: null,
            task_pages_received: 0,
            task_pages_expected: null,
            table_artifact_sha256: null,
            table_artifact_bytes: 0,
            task_artifact_sha256: null,
            task_artifact_bytes: 0,
            changed_table_count: 0,
            table_fqns: [],
            integrity_checks: {
              business_status_ok: false,
              attachment_complete: false,
              pagination_contiguous: false,
              total_count_matched: false,
              scope_authorized: false,
              snapshot_immutable_staged: false,
            },
            snapshot_status: 'not_staged',
            build_status: 'not_triggered',
            deadline_at_utc: '2026-12-14T02:05:00Z',
            started_at_utc: '2026-12-14T02:00:00Z',
            finished_at_utc: null,
          };
          batches.unshift(created);
          return jsonResponse(
            { code: 'OK', message: 'triggered', request_id: 'req_trig', data: created },
            201,
          );
        }
        if (
          path === '/api/v1/builds/proj_dw/dtb-pull/batches/dtb_poll_01/resume' &&
          method === 'POST'
        ) {
          const target = batches.find((b) => b.batch_id === 'dtb_poll_01')!;
          target.status = 'succeeded';
          target.current_stage = 'completed';
          target.table_row_count = 16;
          target.table_expected_total = 16;
          target.table_pages_received = 1;
          target.table_pages_expected = 1;
          target.task_row_count = 10;
          target.changed_table_count = 3;
          target.table_artifact_sha256 = 'abc123def456';
          target.snapshot_status = 'staged_readonly';
          target.integrity_checks = {
            business_status_ok: true,
            attachment_complete: true,
            pagination_contiguous: true,
            total_count_matched: true,
            scope_authorized: true,
            snapshot_immutable_staged: true,
          };
          return jsonResponse({ code: 'OK', message: 'resumed', request_id: 'req_res', data: target });
        }
        throw new Error(`Unexpected fetch: ${method} ${path}`);
      });

      vi.stubGlobal('fetch', fetchMock);
      render(<App />);

      expect(await screen.findByTestId('dtb-pull-panel')).toBeInTheDocument();
      expect(screen.getByTestId('dtb-pull-key-status')).toHaveTextContent('Service Pull Key 已绑定');
      expect(screen.getByTestId('dtb-batch-error-dtb_fail_old')).toHaveTextContent('auth_error');

      // Disallowed sync_dim_index returns error banner cleanly
      await user.click(screen.getByTestId('checkbox-dtb-dim-index'));
      await user.click(screen.getByTestId('btn-save-dtb-config'));
      expect(await screen.findByTestId('dtb-pull-banner')).toHaveTextContent(
        'DIM_INDEX_SOURCE_NOT_APPROVED',
      );

      // Save valid whitelist
      await user.click(screen.getByTestId('checkbox-dtb-dim-index'));
      await user.clear(screen.getByTestId('input-dtb-whitelist'));
      await user.type(screen.getByTestId('input-dtb-whitelist'), 'hive.air_dw, hive.hotel_dw');
      await user.click(screen.getByTestId('btn-save-dtb-config'));
      expect(await screen.findByTestId('dtb-pull-banner')).toHaveTextContent('hash_updated');

      // Trigger pull -> stops in polling -> resume completes
      await user.click(screen.getByTestId('btn-trigger-dtb-pull'));
      expect(await screen.findByTestId('dtb-batch-status-dtb_poll_01')).toHaveTextContent('轮询中');
      await user.click(screen.getByTestId('btn-resume-dtb-batch-dtb_poll_01'));
      await waitFor(() => {
        expect(screen.getByTestId('dtb-batch-status-dtb_poll_01')).toHaveTextContent('已就绪');
      });

      // Switch to knowledge_only project -> redirects off warehouse-only subview & disables dtb-pull
      await user.click(screen.getByTestId('header-project-context'));
      await user.click(await screen.findByTestId('project-option-proj_kb'));
      await waitFor(() => {
        expect(screen.queryByTestId('dtb-pull-panel')).not.toBeInTheDocument();
      });
      expect(await screen.findByTestId('subview-disabled-dtb-pull')).toHaveAttribute(
        'aria-disabled',
        'true',
      );
    },
    15000,
  );
});
