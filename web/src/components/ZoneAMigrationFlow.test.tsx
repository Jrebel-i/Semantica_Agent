import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { components } from '../api/schema.generated';
import { ZoneADocumentsPanel } from './ZoneADocumentsPanel';

type ProjectItem = components['schemas']['ProjectItem'];

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const KB_PROJECT: ProjectItem = {
  project_id: 'proj_kb',
  name: '纯知识乙',
  description: '',
  type: 'knowledge_only',
  status: 'active',
  b_table_count: 0,
  default_dialect: null,
  dtb_pull_configured: false,
  git_repo_url: '',
  members_version: 1,
  neo4j_db: 'neo4j_kb',
  milvus_collection: 'col_kb',
  provision_state: { graph_db: 'done', vector_collection: 'done' },
  created_at_utc: '2026-12-14T10:00:00Z',
  updated_at_utc: '2026-12-14T10:00:00Z',
};

describe('ZoneAMigrationFlow', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it(
    'displays independent deprecated flag, diffs, jumps back to highlighted lines, and retries task keeping published baseline',
    async () => {
      let deprecated = false;
      let taskStatus: 'verify_warning' | 'synced' = 'verify_warning';

      const treePayload = () => ({
        project_id: 'proj_kb',
        project_type: 'knowledge_only',
        folders: [{ path: 'core', name: 'core', doc_count: 1, matching_count: 1, children: [] }],
        status_counts: {
          all: 1,
          synced: taskStatus === 'synced' ? 1 : 0,
          migrating: 0,
          verify_warning: taskStatus === 'verify_warning' ? 1 : 0,
          pending: 0,
          failed: 0,
        },
        items: [
          {
            doc_id: 'doc_1',
            project_id: 'proj_kb',
            folder_path: 'core',
            filename: 'rules.md',
            title: '出票规范',
            file_format: 'markdown',
            latest_version_id: 'ver_2',
            latest_version_number: 2,
            published_version_id: taskStatus === 'synced' ? 'ver_2' : 'ver_1',
            migration_status: taskStatus,
            is_deprecated: deprecated,
            is_frozen: false,
            latest_task_id: 'tsk_2',
            updated_at_utc: '2026-12-14T10:05:00Z',
          },
        ],
        page: 1,
        page_size: 6,
        total: 1,
        total_pages: 1,
      });

      const detailPayload = () => ({
        doc_id: 'doc_1',
        project_id: 'proj_kb',
        folder_path: 'core',
        filename: 'rules.md',
        title: '出票规范',
        file_format: 'markdown',
        is_deprecated: deprecated,
        is_frozen: false,
        published_version_id: taskStatus === 'synced' ? 'ver_2' : 'ver_1',
        active_version: {
          version_id: 'ver_2',
          version_number: 2,
          content_sha256: 'a'.repeat(64),
          file_format: 'markdown',
          file_size_bytes: 120,
          parser_version: 'zone_a_parser_v2',
          migration_status: taskStatus,
          created_at_utc: '2026-12-14T10:05:00Z',
        },
        versions: [
          {
            version_id: 'ver_2',
            version_number: 2,
            content_sha256: 'a'.repeat(64),
            file_format: 'markdown',
            file_size_bytes: 120,
            parser_version: 'zone_a_parser_v2',
            migration_status: taskStatus,
            created_at_utc: '2026-12-14T10:05:00Z',
          },
        ],
        sections: [{ section_id: 'sec_1', title: '出票规范', level: 1, start_line: 1, end_line: 3, occurrence: 1 }],
        lines: [
          { line_no: 1, text: '# 出票规范', section_id: 'sec_1' },
          { line_no: 2, text: '有效订单必须已出票。', section_id: 'sec_1' },
          { line_no: 3, text: '测试单除外。', section_id: 'sec_1' },
        ],
        highlighted_range: null,
        outbound_hints: [],
        parser_warnings: [],
        latest_task: {
          task_id: 'tsk_2',
          project_id: 'proj_kb',
          doc_id: 'doc_1',
          version_id: 'ver_2',
          job_id: null,
          status: taskStatus,
          stage: taskStatus === 'synced' ? 'staged_candidate' : 'verify_warning',
          attempt_count: 1,
          failure_stage: taskStatus === 'verify_warning' ? 'verify' : null,
          completed_stages: ['generated', 'verified'],
          generate_model: 'qwen-plus',
          verify_model: 'qwen-max',
          candidate_manifest_sha256: 'b'.repeat(64),
          stale_ignored: false,
          requires_human_review: true,
          error_code: null,
          error_detail: null,
          created_at_utc: '2026-12-14T10:05:00Z',
          updated_at_utc: '2026-12-14T10:05:00Z',
        },
        structured_candidates: [{ term: '有效订单', start_line: 2, end_line: 3 }],
        verification_diffs:
          taskStatus === 'verify_warning'
            ? [
                {
                  diff_id: 'd1',
                  code: 'FABRICATED_MAPPING_BLOCKED',
                  severity: 'warning',
                  section_id: 'sec_1',
                  start_line: 2,
                  end_line: 2,
                  message: '禁止虚构物理表映射',
                },
              ]
            : [],
        pending_verification_items: [],
        mentions: [
          {
            mention_id: 'men_1',
            parser_version: 'zone_a_parser_v2',
            section_id: 'sec_1',
            start_line: 2,
            end_line: 3,
            normalized_term: '有效订单',
            triage_category: 'DEFINITIONAL',
            mention_role: 'primary_def',
            summary_claim: '已出票且非测试单',
            unresolved_terms: [],
            business_domain: '机票',
            applicable_scope: '运营',
            effective_from: null,
            effective_to: null,
            statement_type: '定义',
            source_authority: null,
            matched_entity_ref: null,
          },
        ],
        requires_human_review: true,
        candidate_manifest_sha256: 'b'.repeat(64),
        editable: false,
      });

      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString();
        const method = init?.method ?? 'GET';
        if (url.includes('/zone-a/tree')) {
          return jsonResponse({ code: 'OK', message: 'success', request_id: 'r1', data: treePayload() });
        }
        if (url.includes('/zone-a/documents/doc_1/flags') && method === 'PATCH') {
          deprecated = true;
          return jsonResponse({
            code: 'OK',
            message: 'updated',
            request_id: 'r2',
            data: treePayload().items[0],
          });
        }
        if (url.includes('/zone-a/documents/doc_1')) {
          return jsonResponse({ code: 'OK', message: 'success', request_id: 'r3', data: detailPayload() });
        }
        if (url.includes('/migration-tasks/tsk_2/retry') && method === 'POST') {
          return jsonResponse({
            code: 'OK',
            message: 'retried',
            request_id: 'r4',
            data: { ...detailPayload().latest_task, status: 'pending' },
          });
        }
        if (url.includes('/migration-tasks/tsk_2/run') && method === 'POST') {
          taskStatus = 'synced';
          return jsonResponse({
            code: 'OK',
            message: 'executed',
            request_id: 'r5',
            data: detailPayload().latest_task,
          });
        }
        return jsonResponse({ code: 'NOT_FOUND', message: url }, 404);
      });
      vi.stubGlobal('fetch', fetchMock);

      const user = userEvent.setup();
      render(<ZoneADocumentsPanel project={KB_PROJECT} />);

      await waitFor(() => {
        expect(screen.getByTestId('open-doc-doc_1')).toBeInTheDocument();
      });

      await user.click(screen.getByTestId('open-doc-doc_1'));
      await waitFor(() => {
        expect(screen.getByTestId('zone-a-migration-tasks')).toHaveTextContent('ver_1');
      });

      // Toggle `已废弃` independently from `verify_warning`
      await user.click(screen.getByTestId('btn-toggle-deprecated'));
      await waitFor(() => {
        expect(screen.getByTestId('doc-detail-deprecated-badge')).toHaveTextContent('已废弃');
        expect(screen.getByTestId('doc-detail-migration-status')).toHaveTextContent('校验警告');
      });

      // Inspect diffs tab & jump back to line 2 in original text
      await user.click(screen.getByTestId('tab-doc-diffs'));
      await user.click(screen.getByTestId('btn-jump-diff-0'));
      await waitFor(() => {
        expect(screen.getByTestId('doc-line-2')).toHaveAttribute('data-highlighted', 'true');
      });

      // Retry migration and verify published_version_id advances to ver_2
      await user.click(screen.getByTestId('btn-retry-migration'));
      await waitFor(() => {
        expect(screen.getByTestId('zone-a-migration-tasks')).toHaveTextContent('ver_2');
      });
    },
    15000,
  );
});
