import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, Link, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ProjectItem } from '../lib/projectsApi';
import { okResponse } from '../test/httpFixtures';
import { clearEvidenceDrafts, hasDirtyEvidenceDrafts, MigrationEvidence } from './MigrationEvidence';
import { KnowledgeMigration } from './KnowledgeMigration';
import { MigrationReview } from './MigrationReview';
import { MigrationRun } from './MigrationRun';
import { MigrationTasks } from './MigrationTasks';
import { UnsavedChanges } from './UnsavedChanges';
import type { Run } from './useMigration';
import { ZoneADocumentsPanel } from './ZoneADocumentsPanel';

const KB_PROJECT = {
  project_id: 'kb',
  name: '知识库',
  type: 'knowledge_only',
  status: 'active',
} as ProjectItem;

const EMPTY_TREE = {
  project_id: 'kb',
  folders: [],
  items: [],
  status_counts: { all: 0, synced: 0, migrating: 0, verify_warning: 0, pending: 0, failed: 0 },
  page: 1,
  page_size: 6,
  total: 0,
  total_pages: 0,
};

afterEach(() => {
  cleanup();
  clearEvidenceDrafts();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('FE-P2-08: ZoneADocumentsPanel folder creation submit lock & generation guard', () => {
  it('locks folder modal input, submit, cancel, and blocks same-tick double submit while pending', async () => {
    const user = userEvent.setup();
    let resolveCreate!: (res: Response) => void;
    let createCalls = 0;

    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (url.includes('/zone-a/folders') && init?.method === 'POST') {
        createCalls += 1;
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      return okResponse('r', EMPTY_TREE, 'ok');
    });

    render(<ZoneADocumentsPanel project={KB_PROJECT} />);
    await user.click(await screen.findByTestId('btn-open-create-folder'));

    const input = screen.getByTestId('input-new-folder-path');
    const submitBtn = screen.getByTestId('btn-submit-create-folder');
    const cancelBtn = screen.getByRole('button', { name: '取消' });
    const form = input.closest('form')!;

    await user.type(input, 'air/core');
    // Same-tick double submit inside one act must only fire a single POST.
    act(() => {
      fireEvent.submit(form);
      fireEvent.submit(form);
    });

    expect(createCalls).toBe(1);
    expect(input).toBeDisabled();
    expect(submitBtn).toBeDisabled();
    expect(submitBtn).toHaveAttribute('aria-busy', 'true');
    expect(cancelBtn).toBeDisabled();

    // Attempting Escape or a second form submit while pending must not close or double-post.
    fireEvent.keyDown(window, { key: 'Escape' });
    fireEvent.submit(form);
    expect(createCalls).toBe(1);
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    await act(async () => {
      resolveCreate(
        okResponse('r', { path: 'air/core', name: 'core', doc_count: 0, matching_count: 0, children: [] }, 'created'),
      );
    });

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('ignores stale folder creation responses after modal is invalidated and reopened', async () => {
    const user = userEvent.setup();
    const pendingResolvers: Array<(res: Response) => void> = [];
    const onUnauthorized = vi.fn();

    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (url.includes('/zone-a/folders') && init?.method === 'POST') {
        return new Promise<Response>((resolve) => {
          pendingResolvers.push(resolve);
        });
      }
      return okResponse('r', EMPTY_TREE, 'ok');
    });

    const { rerender } = render(
      <ZoneADocumentsPanel project={KB_PROJECT} onUnauthorized={onUnauthorized} />,
    );
    await user.click(await screen.findByTestId('btn-open-create-folder'));
    await user.type(screen.getByTestId('input-new-folder-path'), 'old/path');
    await user.click(screen.getByTestId('btn-submit-create-folder'));
    expect(pendingResolvers).toHaveLength(1);

    rerender(
      <ZoneADocumentsPanel
        project={{ ...KB_PROJECT, project_id: 'kb2', name: '知识库2' }}
        onUnauthorized={onUnauthorized}
      />,
    );
    await user.click(await screen.findByTestId('btn-open-create-folder'));
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    await act(async () => {
      pendingResolvers[0](
        new Response(JSON.stringify({ code: 'UNAUTHORIZED', message: 'expired', request_id: 'r0' }), {
          status: 401,
        }),
      );
    });

    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(onUnauthorized).not.toHaveBeenCalled();
  });
});

describe('FE-P2-17: MigrationEvidence unsaved exclusion draft guard', () => {
  const anchor1 = {
    doc_id: 'doc1',
    version_id: 'v5',
    parser_version: 'parser1',
    section_id: 'intro',
    start_line: 4,
    end_line: 4,
  };
  const anchor2 = {
    doc_id: 'doc2',
    version_id: 'v5',
    parser_version: 'parser1',
    section_id: 'rules',
    start_line: 8,
    end_line: 8,
  };
  const evidence1 = {
    anchor: anchor1,
    required: true,
    status: 'PENDING' as const,
    fingerprint: 'fp-1',
    rules: [],
    reason: '需核实1',
  };
  const evidence2 = {
    anchor: anchor2,
    required: true,
    status: 'PENDING' as const,
    fingerprint: 'fp-2',
    rules: [],
    reason: '需核实2',
  };
  const baseRun = {
    synthesis_run_id: 'run1',
    project_id: 'kb',
    task_id: 'task1',
    target: '合规订单',
    phase: 'blocked',
    version: 3,
    release_id: 'rel-1',
    available_actions: [],
    coverage: {
      denominator: 2,
      verified: 0,
      merged: 0,
      verification_rate: 0,
      merge_rate: 0,
      required_statements: 1,
      routed_statements: 0,
      blocked: true,
      by_status: { PENDING: 2, EXCLUDED: 0, FAILED: 0 },
    },
    usage: { batches: 1, input_tokens: 10, input_limit: 100, output_tokens: 10, output_limit: 100 },
  } as unknown as Run;

  function stubEvidenceFetch(opts: { failSecondRunFetch?: boolean } = {}) {
    let evidenceCalls = 0;
    let runVersion = 3;
    let runFetchCount = 0;
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.endsWith('/synthesis-runs/run1')) {
        runFetchCount += 1;
        if (opts.failSecondRunFetch && runFetchCount === 2) {
          return new Response(JSON.stringify({ code: 'SERVER_ERROR', message: 'boom', request_id: 'err' }), {
            status: 500,
          });
        }
        return okResponse('r', { ...baseRun, version: runVersion }, 'ok');
      }
      if (url.includes('/evidence?')) {
        evidenceCalls += 1;
        return okResponse(
          'r',
          { items: [evidence1, evidence2], page: 1, page_size: 10, total: 12, total_pages: 2, version: runVersion },
          'ok',
        );
      }
      if (url.includes('/documents/doc1')) {
        return okResponse(
          'r',
          {
            project_id: 'kb',
            doc_id: 'doc1',
            active_version: anchor1,
            lines: [{ line_no: 4, section_id: 'intro', text: '仅作示例原文1' }],
          },
          'ok',
        );
      }
      if (url.includes('/documents/doc2')) {
        return okResponse(
          'r',
          {
            project_id: 'kb',
            doc_id: 'doc2',
            active_version: anchor2,
            lines: [{ line_no: 8, section_id: 'rules', text: '仅作示例原文2' }],
          },
          'ok',
        );
      }
      if (url.endsWith('/exclude')) {
        runVersion += 1;
        return okResponse('r', { synthesis_run_id: 'run1', version: runVersion }, 'ok');
      }
      return okResponse('r', {}, 'ok');
    });
    return () => evidenceCalls;
  }

  it('preserves unsaved exclusion drafts across page/filter switches and collapse', async () => {
    const user = userEvent.setup();
    stubEvidenceFetch();
    const confirmSpy = vi.spyOn(window, 'confirm');
    const refresh = vi.fn();

    render(
      <MigrationEvidence
        access={{ projectId: 'kb', onDenied: vi.fn() }}
        run={baseRun}
        path="runs/run1"
        refresh={refresh}
      />,
    );

    const readButtons = await screen.findAllByRole('button', { name: '核对原文' });
    await user.click(readButtons[0]);
    const textarea = await screen.findByLabelText('排除理由');
    await user.type(textarea, '此条款仅适用于测试单');

    // Collapse & re-expand preserves draft.
    await user.click(screen.getByRole('button', { name: '收起原文' }));
    await user.click(screen.getAllByRole('button', { name: '核对原文' })[0]);
    expect(screen.getByLabelText('排除理由')).toHaveValue('此条款仅适用于测试单');

    // Switching page and returning preserves draft without discarding.
    await user.click(screen.getByRole('button', { name: /下一页/ }));
    await user.click(screen.getByRole('button', { name: /上一页/ }));
    await user.click((await screen.findAllByRole('button', { name: '核对原文' }))[0]);
    expect(screen.getByLabelText('排除理由')).toHaveValue('此条款仅适用于测试单');

    // Switching filter and returning preserves draft without discarding.
    await user.selectOptions(screen.getByLabelText('证据状态'), 'PENDING');
    await user.selectOptions(screen.getByLabelText('证据状态'), '');
    await user.click((await screen.findAllByRole('button', { name: '核对原文' }))[0]);
    expect(screen.getByLabelText('排除理由')).toHaveValue('此条款仅适用于测试单');
    expect(confirmSpy).not.toHaveBeenCalled();
  });

  it('stays on page 2 with 12 evidence items after submitting A and lets sibling B remain readable & submittable (B2)', async () => {
    const user = userEvent.setup();
    const twelve = Array.from({ length: 12 }, (_, idx) => {
      const n = idx + 1;
      return {
        anchor: {
          doc_id: `doc${n}`,
          version_id: 'v5',
          parser_version: 'parser1',
          section_id: `sec${n}`,
          start_line: n,
          end_line: n,
        },
        required: true,
        status: 'PENDING' as const,
        fingerprint: `fp-${n}`,
        rules: [],
        reason: `需核实${n}`,
      };
    });

    let runVersion = 3;
    const excluded: string[] = [];
    const excludePayloads: Array<{ fp: string; expected_version: number; reason: string }> = [];
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (url.endsWith('/synthesis-runs/run1')) {
        return okResponse('r', { ...baseRun, version: runVersion }, 'ok');
      }
      if (url.includes('/evidence?')) {
        const parsed = new URL(url, 'https://local.test');
        const page = Number(parsed.searchParams.get('page') ?? '1');
        const slice = (page === 1 ? twelve.slice(0, 10) : twelve.slice(10, 12)).map((item) =>
          excluded.includes(item.fingerprint) ? { ...item, status: 'EXCLUDED' as const } : item,
        );
        return okResponse(
          'r',
          { items: slice, page, page_size: 10, total: 12, total_pages: 2, version: runVersion },
          'ok',
        );
      }
      const docMatch = url.match(/\/documents\/(doc\d+)/);
      if (docMatch) {
        const n = Number(docMatch[1].replace('doc', ''));
        return okResponse(
          'r',
          {
            project_id: 'kb',
            doc_id: `doc${n}`,
            active_version: twelve[n - 1].anchor,
            lines: [{ line_no: n, section_id: `sec${n}`, text: `第${n}条原文` }],
          },
          'ok',
        );
      }
      const exclMatch = url.match(/\/evidence\/([^/]+)\/exclude$/);
      if (exclMatch) {
        const body = JSON.parse(String(init?.body ?? '{}')) as {
          expected_version: number;
          reason: string;
        };
        excluded.push(exclMatch[1]);
        excludePayloads.push({
          fp: exclMatch[1],
          expected_version: body.expected_version,
          reason: body.reason,
        });
        runVersion += 1;
        return okResponse('r', { synthesis_run_id: 'run1', version: runVersion }, 'ok');
      }
      return okResponse('r', {}, 'ok');
    });

    render(<MigrationRun access={{ projectId: 'kb', onDenied: vi.fn() }} id="run1" onChange={vi.fn()} />);

    // Flip to page 2 (items 11 and 12).
    await user.click(await screen.findByRole('button', { name: /下一页/ }));
    expect(await screen.findByText(/doc11/)).toBeVisible();
    expect(screen.getByText(/doc12/)).toBeVisible();

    const readButtons = screen.getAllByRole('button', { name: '核对原文' });
    await user.click(readButtons[0]);
    await user.click(readButtons[1]);
    expect(await screen.findByText(/第11条原文/)).toBeVisible();
    expect(await screen.findByText(/第12条原文/)).toBeVisible();

    const textareas = screen.getAllByLabelText('排除理由');
    await user.type(textareas[0], '第11条排除理由A');
    await user.type(textareas[1], '第12条排除理由B');

    // Submit A on page 2 -> run.version bumps from 3 to 4 and A transitions to EXCLUDED.
    const submitButtons = screen.getAllByRole('button', { name: '排除此条并记录' });
    await user.click(submitButtons[0]);

    // Still on page 2, A is refreshed to EXCLUDED, and sibling B remains expanded, readable, and submittable with v4!
    expect(await screen.findByText(/已排除 · doc11/)).toBeVisible();
    expect(screen.getByText(/2 \/ 2/)).toBeVisible();
    expect(screen.getByText(/第12条原文/)).toBeVisible();
    const remainingTextarea = screen.getByLabelText('排除理由');
    expect(remainingTextarea).toHaveValue('第12条排除理由B');

    await user.click(screen.getByRole('button', { name: '排除此条并记录' }));
    await waitFor(() => expect(excluded).toEqual(['fp-11', 'fp-12']));
    expect(excludePayloads[1]).toEqual({
      fp: 'fp-12',
      expected_version: 4,
      reason: '第12条排除理由B',
    });
  });

  it('preserves sibling draft B when refresh fails temporarily and recovers on manual refresh (B2)', async () => {
    const user = userEvent.setup();
    stubEvidenceFetch({ failSecondRunFetch: true });

    render(<MigrationRun access={{ projectId: 'kb', onDenied: vi.fn() }} id="run1" onChange={vi.fn()} />);

    const readButtons = await screen.findAllByRole('button', { name: '核对原文' });
    await user.click(readButtons[0]);
    await user.click(readButtons[1]);

    const textareas = await screen.findAllByLabelText('排除理由');
    await user.type(textareas[0], '排除条目的理由A');
    await user.type(textareas[1], '未提交的草稿B');

    const submitButtons = screen.getAllByRole('button', { name: '排除此条并记录' });
    await user.click(submitButtons[0]);
    expect(await screen.findByRole('alert')).toBeVisible();

    await user.click(screen.getByRole('button', { name: '刷新执行' }));
    const refreshedReadButtons = await screen.findAllByRole('button', { name: '核对原文' });
    await user.click(refreshedReadButtons[1]);
    expect(await screen.findByLabelText('排除理由')).toHaveValue('未提交的草稿B');
  });

  it('confirms before parent exit in MigrationTasks, MigrationReview modal, and ZoneADocumentsPanel tab/Escape (B3)', async () => {
    const user = userEvent.setup();
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);

    vi.stubGlobal('fetch', async (url: string) => {
      if (url.includes('zone-a/tree?')) return okResponse('r', EMPTY_TREE, 'ok');
      if (url.includes('synthesis-tasks?')) {
        return okResponse(
          'r',
          { items: [{ mode: 'full', task_id: 'task1', total: 1, merged: 0, blocked: 1, release_id: 'r1', created_at: '2026-12-28T00:00:00Z' }], page: 1, page_size: 10, total: 1, total_pages: 1 },
          'ok',
        );
      }
      if (url.includes('tasks/task1?')) {
        return okResponse('r', { items: [baseRun], page: 1, page_size: 10, total: 1, total_pages: 1 }, 'ok');
      }
      if (url.endsWith('/synthesis-runs/run1')) return okResponse('r', baseRun, 'ok');
      if (url.includes('/evidence?')) {
        return okResponse('r', { items: [evidence1], page: 1, page_size: 10, total: 1, total_pages: 1, version: 3 }, 'ok');
      }
      if (url.includes('/documents/doc1')) {
        return okResponse(
          'r',
          { project_id: 'kb', doc_id: 'doc1', active_version: anchor1, lines: [{ line_no: 4, section_id: 'intro', text: '仅作示例原文1' }] },
          'ok',
        );
      }
      if (url.includes('/synthesis-reviews/')) {
        return okResponse(
          'r',
          { items: [], runs: [{ ...baseRun, proposal_id: 'prop-1', revision: 2 }], page: 1, page_size: 10, total: 0, total_pages: 0, version: 2 },
          'ok',
        );
      }
      return okResponse('r', {}, 'ok');
    });

    // 1) MigrationTasks "返回概念列表" guard
    const tasksApp = render(
      <MigrationTasks access={{ projectId: 'kb', onDenied: vi.fn() }} initial="task1" back={vi.fn()} />,
    );
    await user.click(await screen.findByRole('button', { name: /合规订单/ }));
    await user.click(await screen.findByRole('button', { name: '核对原文' }));
    await user.type(await screen.findByLabelText('排除理由'), '待确认草稿');
    await user.click(screen.getByRole('button', { name: '返回概念列表' }));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('排除理由')).toHaveValue('待确认草稿');
    confirmSpy.mockReturnValueOnce(true);
    await user.click(screen.getByRole('button', { name: '返回概念列表' }));
    expect(await screen.findByRole('button', { name: /合规订单/ })).toBeVisible();
    tasksApp.unmount();

    // 2) ZoneADocumentsPanel tab switch & Escape guard
    confirmSpy.mockClear();
    confirmSpy.mockReturnValue(false);
    const panelApp = render(<ZoneADocumentsPanel project={KB_PROJECT} canMigrate />);
    await user.click(screen.getByRole('tab', { name: '迁移任务' }));
    await user.click(await screen.findByRole('button', { name: /全量.*task1/ }));
    await user.click(await screen.findByRole('button', { name: /合规订单/ }));
    await user.click(await screen.findByRole('button', { name: '核对原文' }));
    await user.type(await screen.findByLabelText('排除理由'), '标签页未保存草稿');

    await user.click(screen.getByRole('tab', { name: '文档库' }));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('排除理由')).toHaveValue('标签页未保存草稿');

    fireEvent.keyDown(screen.getByLabelText('排除理由'), { key: 'Escape' });
    expect(confirmSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByLabelText('排除理由')).toHaveValue('标签页未保存草稿');

    confirmSpy.mockReturnValueOnce(true);
    await user.click(screen.getByRole('tab', { name: '文档库' }));
    expect(confirmSpy).toHaveBeenCalledTimes(3);
    expect(screen.queryByLabelText('排除理由')).toBeNull();
    panelApp.unmount();

    // 3) MigrationReview modal close guard
    confirmSpy.mockClear();
    confirmSpy.mockReturnValue(false);
    render(<MigrationReview access={{ projectId: 'kb', onDenied: vi.fn() }} proposal="prop-1" revision={2} />);
    await user.click(screen.getByRole('button', { name: '核对迁移去向与出处' }));
    await user.click(await screen.findByRole('button', { name: '查看合规订单的执行详情' }));
    await user.click(await screen.findByRole('button', { name: '核对原文' }));
    await user.type(await screen.findByLabelText('排除理由'), '弹窗未保存草稿');

    await user.click(screen.getByRole('button', { name: '关闭弹窗' }));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    confirmSpy.mockReturnValueOnce(true);
    await user.click(screen.getByRole('button', { name: '关闭弹窗' }));
    expect(confirmSpy).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('intercepts KnowledgeMigration modal Escape/close (B3-1) and MigrationRun reanalyze while keeping drafts on cancel/failure (B3-2)', async () => {
    const user = userEvent.setup();
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
    let reanalyzeCalls = 0;
    let reanalyzeFail = true;

    vi.stubGlobal('fetch', async (url: string) => {
      if (url.includes('synthesis-tasks?')) {
        return okResponse(
          'r',
          { items: [{ mode: 'full', task_id: 'task1', total: 1, merged: 0, blocked: 1, release_id: 'r1', created_at: '2026-12-28T00:00:00Z' }], page: 1, page_size: 10, total: 1, total_pages: 1 },
          'ok',
        );
      }
      if (url.includes('tasks/task1?')) {
        return okResponse('r', { items: [{ ...baseRun, available_actions: ['reanalyze', 'cancel'] }], page: 1, page_size: 10, total: 1, total_pages: 1 }, 'ok');
      }
      if (url.endsWith('/synthesis-runs/run1')) {
        return okResponse('r', { ...baseRun, available_actions: ['reanalyze', 'cancel'] }, 'ok');
      }
      if (url.endsWith('/synthesis-runs/run2')) {
        return okResponse('r', { ...baseRun, synthesis_run_id: 'run2', version: 1, available_actions: [] }, 'ok');
      }
      if (url.includes('/evidence?')) {
        return okResponse('r', { items: [evidence1], page: 1, page_size: 10, total: 1, total_pages: 1, version: 3 }, 'ok');
      }
      if (url.includes('/documents/doc1')) {
        return okResponse(
          'r',
          { project_id: 'kb', doc_id: 'doc1', active_version: anchor1, lines: [{ line_no: 4, section_id: 'intro', text: '仅作示例原文1' }] },
          'ok',
        );
      }
      if (url.endsWith('/reanalyze')) {
        reanalyzeCalls += 1;
        if (reanalyzeFail) {
          return new Response(JSON.stringify({ code: 'SERVER_ERROR', message: 'boom', request_id: 'e1' }), { status: 500 });
        }
        return okResponse('r', { previous_id: 'run1', synthesis_run_id: 'run2' }, 'ok');
      }
      return okResponse('r', {}, 'ok');
    });

    // B3-1: KnowledgeMigration modal Escape & close interception.
    const kmApp = render(
      <KnowledgeMigration
        projectId="kb"
        proposal={{ proposal_id: 'prop-1', current_revision: 2 }}
      />,
    );
    await user.click(screen.getByRole('button', { name: '跨篇归并' }));
    await user.click(await screen.findByRole('button', { name: '迁移任务' }));
    await user.click(await screen.findByRole('button', { name: /全量.*task1/ }));
    await user.click(await screen.findByRole('button', { name: /合规订单/ }));
    await user.click(await screen.findByRole('button', { name: '核对原文' }));
    await user.type(await screen.findByLabelText('排除理由'), '归并弹窗草稿');

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByLabelText('排除理由')).toHaveValue('归并弹窗草稿');

    confirmSpy.mockReturnValueOnce(true);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(confirmSpy).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    kmApp.unmount();

    // B3-2: MigrationRun reanalyze confirmation (cancel -> keeps draft, API error -> keeps draft, success -> clears draft).
    confirmSpy.mockClear();
    confirmSpy.mockReturnValue(false);
    const onChange = vi.fn();
    render(<MigrationRun access={{ projectId: 'kb', onDenied: vi.fn() }} id="run1" onChange={onChange} />);
    await user.click(await screen.findByRole('button', { name: '核对原文' }));
    await user.type(await screen.findByLabelText('排除理由'), '重分析前草稿');

    await user.click(screen.getByRole('button', { name: '用最新版重新分析' }));
    await user.click(screen.getByRole('button', { name: '确认用最新版重新分析' }));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(reanalyzeCalls).toBe(0);
    expect(screen.getByLabelText('排除理由')).toHaveValue('重分析前草稿');

    // Confirm while reanalyze fails -> draft must still survive in store and reappear after refresh!
    confirmSpy.mockReturnValueOnce(true);
    await user.click(screen.getByRole('button', { name: '确认用最新版重新分析' }));
    expect(reanalyzeCalls).toBe(1);
    expect(await screen.findByRole('alert')).toBeVisible();
    expect(hasDirtyEvidenceDrafts('kb', 'run1')).toBe(true);

    await user.click(screen.getByRole('button', { name: '刷新执行' }));
    await user.click(await screen.findByRole('button', { name: '核对原文' }));
    expect(await screen.findByLabelText('排除理由')).toHaveValue('重分析前草稿');

    // Confirm while reanalyze succeeds -> switches run and clears draft.
    reanalyzeFail = false;
    confirmSpy.mockReturnValueOnce(true);
    await user.click(screen.getByRole('button', { name: '用最新版重新分析' }));
    await user.click(screen.getByRole('button', { name: '确认用最新版重新分析' }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith('run2'));
    expect(hasDirtyEvidenceDrafts('kb', 'run1')).toBe(false);
  });

  it('clears dirty state after successful exclude, registers route guard, and skips confirm on 401 cleanup', async () => {
    const user = userEvent.setup();
    stubEvidenceFetch();
    const confirmSpy = vi.spyOn(window, 'confirm');
    const refresh = vi.fn();

    const router = createMemoryRouter(
      [
        {
          path: '/p/kb/migration',
          element: (
            <UnsavedChanges>
              <div>
                <Link to="/p/kb/other">离开页面</Link>
                <MigrationEvidence
                  access={{ projectId: 'kb', onDenied: vi.fn() }}
                  run={baseRun}
                  path="runs/run1"
                  refresh={refresh}
                />
              </div>
            </UnsavedChanges>
          ),
        },
        { path: '/p/kb/other', element: <div>其他页面</div> },
      ],
      { initialEntries: ['/p/kb/migration'] },
    );

    const view = render(<RouterProvider router={router} />);

    const readButtons = await screen.findAllByRole('button', { name: '核对原文' });
    await user.click(readButtons[0]);
    await user.type(await screen.findByLabelText('排除理由'), '不适用原因说明');

    await user.click(screen.getByRole('link', { name: '离开页面' }));
    expect(await screen.findByText('有未保存的更改')).toBeVisible();
    await user.click(screen.getByRole('button', { name: '取消留在当前页' }));

    await user.click(screen.getByRole('button', { name: '排除此条并记录' }));
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(confirmSpy).not.toHaveBeenCalled();

    await user.selectOptions(screen.getByLabelText('证据状态'), 'PENDING');
    expect(confirmSpy).not.toHaveBeenCalled();
    view.unmount();

    // 401 unauthorized in ZoneADocumentsPanel revokes access and clears drafts without blocking via confirm.
    const onUnauthorized = vi.fn();
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.includes('zone-a/tree?')) return okResponse('r', EMPTY_TREE, 'ok');
      if (url.includes('synthesis-tasks?')) {
        return okResponse(
          'r',
          { items: [{ mode: 'full', task_id: 'task1', total: 1, merged: 0, blocked: 1, release_id: 'r1', created_at: '2026-12-28T00:00:00Z' }], page: 1, page_size: 10, total: 1, total_pages: 1 },
          'ok',
        );
      }
      if (url.includes('tasks/task1?')) {
        return okResponse('r', { items: [baseRun], page: 1, page_size: 10, total: 1, total_pages: 1 }, 'ok');
      }
      if (url.endsWith('/synthesis-runs/run1')) return okResponse('r', baseRun, 'ok');
      if (url.includes('/evidence?')) {
        return okResponse('r', { items: [evidence1], page: 1, page_size: 10, total: 1, total_pages: 1, version: 3 }, 'ok');
      }
      if (url.includes('/documents/doc1')) {
        return okResponse(
          'r',
          { project_id: 'kb', doc_id: 'doc1', active_version: anchor1, lines: [{ line_no: 4, section_id: 'intro', text: '仅作示例原文1' }] },
          'ok',
        );
      }
      if (url.endsWith('/exclude')) {
        return new Response(JSON.stringify({ code: 'UNAUTHORIZED', message: 'expired', request_id: 'u1' }), { status: 401 });
      }
      return okResponse('r', {}, 'ok');
    });

    render(<ZoneADocumentsPanel project={KB_PROJECT} canMigrate onUnauthorized={onUnauthorized} />);
    await user.click(screen.getByRole('tab', { name: '迁移任务' }));
    await user.click(await screen.findByRole('button', { name: /全量.*task1/ }));
    await user.click(await screen.findByRole('button', { name: /合规订单/ }));
    await user.click(await screen.findByRole('button', { name: '核对原文' }));
    await user.type(await screen.findByLabelText('排除理由'), '即将触发401');
    await user.click(screen.getByRole('button', { name: '排除此条并记录' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('文档访问权限已变化');
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(confirmSpy).not.toHaveBeenCalled();
  });
});
