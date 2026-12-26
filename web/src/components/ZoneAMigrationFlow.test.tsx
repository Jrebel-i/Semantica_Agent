import { projectFixture } from '../test/projectFixtures';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { jsonResponse, okResponse } from '../test/httpFixtures';
import { ZoneADocumentsPanel } from './ZoneADocumentsPanel';

const KB_PROJECT = projectFixture({
  project_id: 'proj_kb', name: '纯知识乙', type: 'knowledge_only',
  default_dialect: null,
}, '2026-12-14T10:00:00Z');

describe('ZoneAMigrationFlow', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each([undefined, [], ['one']].flatMap(questions =>
    [false, true].map(notice => ({ questions, notice })),
  ))('keeps review notices separate from business questions for $questions / $notice', async ({ questions, notice }) => {
    const doc = { project_id: 'proj_kb', doc_id: 'd', folder_path: '', filename: '订单.md', migration_status: 'verify_warning' };
    const version = { version_id: 'v', version_number: 1, migration_status: 'verify_warning', content_sha256: 'a'.repeat(64) };
    const detail = {
      ...doc, active_version: version, versions: [version], sections: [], mentions: [], verification_diffs: [],
      latest_task: { task_id: 't', doc_id: 'd', version_id: 'v', project_id: doc.project_id,
        stage: 'verify_warning', status: 'verify_warning' },
      lines: [{ line_no: 1, text: '订单范围' }, { line_no: 2, text: '排除测试订单' }],
      business_questions: questions?.map(() => ({
        question: '应排除测试订单吗？', impact: '影响数量', first: '订单范围', second: '排除测试订单', start_line: 1, end_line: 2,
      })),
      review_notices: notice ? [{ message: '已定位详情文档', start_line: 1 }] : [],
    };
    vi.stubGlobal('fetch', async (url: string) => jsonResponse({ code: 'OK', data: url.includes('/tree?')
      ? { project_id: 'proj_kb', folders: [], items: [doc], status_counts: { all: 1 } } : detail }));
    const user = userEvent.setup();
    render(<ZoneADocumentsPanel project={KB_PROJECT} />);
    const tab = await screen.findByTestId('tab-doc-candidates');
    expect(tab.textContent?.includes('业务问题')).toBe(Boolean(questions?.length));
    await user.click(tab);
    const panel = screen.getByTestId('zone-a-candidates-panel');
    expect(panel.textContent?.includes('已定位详情文档')).toBe(notice);
    expect(panel.textContent?.includes('应排除测试订单吗？')).toBe(Boolean(questions?.length));
    expect(panel).toHaveTextContent(questions ? '仍有未解决的核验问题' : '本次核验未区分业务问题和技术问题');
    if (notice) {
      await user.click(screen.getByRole('button', { name: '定位原文 L1' }));
      expect(await screen.findByTestId('doc-line-1')).toHaveAttribute('data-highlighted', 'true');
    }
  });

  it.each(['verify_warning', 'awaiting_restage', 'failed', 'verifying'])(
    'keeps the synced baseline until import matches after %s',
    async (initialStage) => {
      let stage = initialStage;
      let deprecated = false;
      let imported = false;
      let taskStatus: 'verify_warning' | 'migrating' | 'synced' | 'failed' =
        stage === 'failed' ? 'failed' :
        stage === 'verify_warning' ? 'verify_warning' : 'migrating';
      const baseline = initialStage === 'verify_warning' ? 'ver_1' : null;
      const retryTask = `retry_${initialStage}`;

      const treePayload = () => ({
        project_id: 'proj_kb',
        project_type: 'knowledge_only',
        folders: [{ path: 'core', name: 'core', doc_count: 1, matching_count: 1, children: [] }],
        status_counts: {
          all: 1,
          synced: taskStatus === 'synced' ? 1 : 0,
          migrating: taskStatus === 'migrating' ? 1 : 0,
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
            published_version_id: taskStatus === 'synced' ? 'ver_2' : baseline,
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

      const taskVersion = () => ({
        version_id: 'ver_2',
        version_number: 2,
        content_sha256: 'a'.repeat(64),
        file_format: 'markdown',
        file_size_bytes: 120,
        parser_version: 'zone_a_parser_v2',
        migration_status: taskStatus,
        created_at_utc: '2026-12-14T10:05:00Z',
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
        published_version_id: taskStatus === 'synced' ? 'ver_2' : baseline,
        active_version: taskVersion(),
        versions: [taskVersion()],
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
          stage,
          attempt_count: 1,
          outstanding_call_id: stage === 'failed' ? 'request_2' : null,
          batches: [
            { number: 1, start_line: 1, end_line: 2, stage: 'verified', context: [] },
            { number: 2, start_line: 3, end_line: 3, start_offset: 3, end_offset: 5,
              stage: taskStatus === 'failed' ? 'verify_failed' : taskStatus === 'verify_warning' ? 'verify_warning' : 'verified',
              context: [{ kind: 'table_header', line_no: 1 }] },
          ],
          failure_stage: taskStatus === 'verify_warning' ? 'verify' : null,
          completed_stages: ['generated', 'verified'],
          generate_model: 'qwen-plus',
          verify_model: 'qwen-max',
          candidate_manifest_sha256: stage === 'awaiting_restage' ? null : 'b'.repeat(64),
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
        pending_verification_items: [{ reason: '上游列血缘未解析', start_line: 3 }],
        business_questions: taskStatus === 'verify_warning' ? [{
          kind: 'scope', question: '有效订单是否计入测试单？', impact: '会改变有效订单数量',
          start_line: 2, end_line: 3, first: '有效订单必须已出票', second: '测试单除外',
        }] : [],
        review_notices: [{ code: 'NAVIGATION_PREVIEW', start_line: 2, message: '已定位详情文档' }],
        mentions: [
          {
            mention_id: 'men_1',
            parser_version: 'zone_a_parser_v2',
            section_id: 'sec_1',
            start_line: 3,
            end_line: 3,
            start_offset: 0,
            end_offset: 3,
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
        candidate_manifest_sha256: stage === 'awaiting_restage' ? null : 'b'.repeat(64),
        editable: false,
      });

      let offline = true;
      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString();
        const method = init?.method ?? 'GET';
        if (url.includes('/zone-a/migration-tasks?')) {
          if (offline) {
            offline = false;
            throw new Error('offline');
          }
          const page = Number(new URL(url, 'https://local.test').searchParams.get('page'));
          if (page === 2) stage = 'staged_candidate';
          const item = detailPayload().latest_task;
          return okResponse('rp', { page, total_pages: 2, items: page === 2 ? [item] : [{ ...item, task_id: 'other' }] }, 'ok');
        }
        if (url.includes('/zone-a/tree')) {
          return okResponse('r1', treePayload());
        }
        if (url.includes('/zone-a/documents/doc_1/flags') && method === 'PATCH') {
          deprecated = !deprecated;
          return okResponse('r2', treePayload().items[0], 'updated');
        }
        if (url.includes('/zone-a/documents/doc_1')) {
          return okResponse('r3', detailPayload());
        }
        if (url.includes('/migration-tasks/tsk_2/retry') && method === 'POST') {
          return okResponse('r4', { ...detailPayload().latest_task, task_id: retryTask, status: 'pending' }, 'retried');
        }
        if (url.includes('/migration-tasks/') && url.endsWith('/run') && method === 'POST') {
          taskStatus = 'migrating';
          stage = 'staged_candidate';
          return okResponse('r5', detailPayload().latest_task, 'executed');
        }
        if (url.endsWith('/proj_kb/zone-a/migration-tasks/tsk_2/confirm') && method === 'POST') {
          if (!imported) {
            return jsonResponse({ code: 'A_SNAPSHOT_MISMATCH', message: '导入清单不匹配', request_id: 'r6' }, 409);
          }
          taskStatus = 'synced';
          stage = 'import_confirmed';
          return okResponse('r7', detailPayload().latest_task, 'confirmed');
        }
        return jsonResponse({ code: 'NOT_FOUND', message: url }, 404);
      });
      vi.stubGlobal('fetch', fetchMock);

      const user = userEvent.setup();
      const { rerender } = render(<ZoneADocumentsPanel project={KB_PROJECT} />);

      await waitFor(() => {
        expect(screen.getByTestId('open-doc-doc_1')).toBeInTheDocument();
      });

      await user.click(screen.getByTestId('open-doc-doc_1'));
      if (initialStage === 'verifying') {
        await screen.findByRole('button', { name: '核对导入清单' }, { timeout: 7500 });
      } else if (initialStage === 'awaiting_restage') {
        const restage = await screen.findByRole('button', { name: '重新核验并暂存' });
        rerender(<ZoneADocumentsPanel project={{ ...KB_PROJECT, status: 'archived' }} />);
        expect(restage).toBeDisabled();
        expect(screen.queryByRole('button', { name: '核对导入清单' })).toBeNull();
        rerender(<ZoneADocumentsPanel project={KB_PROJECT} />);
        await user.click(restage);
      } else if (initialStage === 'failed') {
        const confirmCall = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true);
        vi.stubGlobal('confirm', confirmCall);
        const retry = await screen.findByRole('button', { name: /核对后重试/ });
        expect(screen.getByText(/失败分片 1 片/)).toBeVisible();
        expect(screen.getByText(/计划配置.*qwen-plus.*qwen-max.*实际调用 · 未知/)).toBeVisible();
        expect(screen.getByText(/第 2 片.*核验失败/)).toBeVisible();
        await user.click(retry);
        expect(confirmCall).toHaveBeenCalledWith(expect.stringContaining('request_2'));
        expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/retry'))).toBe(false);
        await user.click(retry);
        expect(fetchMock.mock.calls.some(([url]) =>
          String(url).endsWith('/retry?reconciled_call_id=request_2'))).toBe(true);
      } else {
        await waitFor(() => {
          expect(screen.getByTestId('zone-a-migration-tasks')).toHaveTextContent('ver_1');
        });

        expect(screen.getByText('已核验 1 / 2 片')).toBeVisible();
        await user.click(screen.getByRole('button', { name: /第 2 片.*核验警告.*L3/ }));
        await waitFor(() => expect(screen.getByTestId('doc-line-3').querySelector('mark')).toHaveTextContent('除外'));
        await user.click(screen.getByRole('button', { name: /表头 L1/ }));
        await waitFor(() => expect(screen.getByTestId('doc-line-1')).toHaveAttribute('data-highlighted', 'true'));
        await user.click(screen.getByTestId('tab-doc-candidates'));
        expect(screen.getByText('已定位详情文档')).toBeVisible();
        expect(screen.getByText('有效订单是否计入测试单？')).toBeVisible();
        expect(screen.getByText('会改变有效订单数量')).toBeVisible();
        expect(screen.getByText('上游列血缘未解析').closest('details')).not.toHaveAttribute('open');
        await user.click(screen.getByRole('button', { name: /L3.*测试单除外/ }));
        await waitFor(() => expect(screen.getByTestId('doc-line-3')).toHaveAttribute('data-highlighted','true'));
        await user.click(screen.getByTestId('tab-doc-candidates'));
        await user.click(screen.getByTestId('btn-jump-mention-men_1'));
        await waitFor(() => expect(screen.getByTestId('doc-line-3').querySelector('mark')).toHaveTextContent('测试单'));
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

        await user.click(screen.getByTestId('btn-toggle-deprecated'));
        await waitFor(() => expect(screen.queryByTestId('doc-detail-deprecated-badge')).toBeNull());
        // Verification stages a candidate. Only a matching import advances the synced pointer.
        await user.click(screen.getByTestId('btn-retry-migration'));
      }
      const confirm = await screen.findByRole('button', { name: '核对导入清单' });
      const runs = fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/run'));
      const expectedTask = initialStage === 'awaiting_restage' ? 'tsk_2' : retryTask;
      expect(runs.map(([url]) => String(url).split('/migration-tasks/')[1])).toEqual(
        initialStage === 'verifying' ? [] : [`${expectedTask}/run`],
      );
      expect(screen.getByTestId('doc-detail-migration-status')).toHaveTextContent('待核对导入');
      rerender(<ZoneADocumentsPanel project={{ ...KB_PROJECT, status: 'archived' }} />);
      expect(confirm).toBeDisabled();
      await user.click(confirm);
      expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/confirm'))).toBe(false);
      rerender(<ZoneADocumentsPanel project={KB_PROJECT} />);
      await user.click(confirm);
      expect(await screen.findByRole('alert')).toHaveTextContent('导入清单不匹配');
      expect(screen.getByTestId('zone-a-migration-tasks')).toHaveTextContent(`最近同步：${baseline ?? '尚未同步'}`);
      expect(screen.getByTestId('doc-detail-migration-status')).not.toHaveTextContent('已同步');
      imported = true;
      await user.click(screen.getByRole('button', { name: '核对导入清单' }));
      await waitFor(() => expect(screen.getByTestId('doc-detail-migration-status')).toHaveTextContent('已同步'));
      expect(screen.getByTestId('zone-a-migration-tasks')).toHaveTextContent('最近同步：ver_2');
      expect(screen.getByTestId('zone-a-migration-tasks')).toHaveTextContent('当前生效：暂无发布信息');
      expect(screen.queryByRole('button', { name: '核对导入清单' })).toBeNull();
      const confirms = fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/confirm'));
      expect(confirms.map(([, init]) => JSON.parse(String(init?.body)))).toEqual([
        { manifest_sha256: 'b'.repeat(64) }, { manifest_sha256: 'b'.repeat(64) },
      ]);
    },
    15000,
  );
});
