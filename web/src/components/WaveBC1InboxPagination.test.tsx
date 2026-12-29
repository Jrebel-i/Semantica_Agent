import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getEvolutionInbox, type InboxRow } from '../lib/distillationApi';
import { deferredResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { projectFixture } from '../test/projectFixtures';
import { DistillationReviewPanel } from './DistillationReviewPanel';

const project = projectFixture({ project_id: 'dw', type: 'warehouse', name: '航旅' });
const ok = (data: unknown) => okResponse('bc1', data, 'OK');

function makeRow(idx: number, overrides: Partial<InboxRow> = {}): InboxRow {
  return {
    work_key: `case:${idx}`,
    case_id: `case_${idx}`,
    proposal_id: `prop_${idx}`,
    generation: 1,
    priority: idx % 2 === 0 ? 'P1' : 'P2',
    next_action: 'review_proposal',
    requires_action: true,
    signal_count: 2,
    unique_reporters: 1,
    has_conflict: false,
    status: 'NEEDS_REVIEW',
    target_ref: 'concept:air__order',
    source_channels: ['correction'],
    title: `事项_${idx}`,
    updated_at: '2026-12-28T10:00:00Z',
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('FE-P2-12: server-side filtered inbox pagination', () => {
  it('pushes all filter parameters directly to /inbox in a single GET without sweeping pages', async () => {
    const urls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        urls.push(url);
        return ok({
          items: [makeRow(21)],
          page: 2,
          page_size: 20,
          total: 120,
          total_pages: 6,
          snapshot_id: 'snap_filtered',
          outstanding_total: 200,
          by_source: { correction: 120 },
          non_additive: true,
          truncated: false,
        });
      }),
    );

    const res = await getEvolutionInbox('dw', {
      view: 'actionable',
      source: 'correction',
      status: 'NEEDS_REVIEW',
      layer: 'ontology',
      keyword: '  订单口径  ',
      priority: 'P1',
      next_action: 'review_proposal',
      requires_action: false,
      updatedSince: 1735344000000,
      pendingMetric: true,
      page: 2,
      page_size: 20,
      snapshot_id: 'snap_filtered',
    });

    expect(res.ok).toBe(true);
    expect(urls).toHaveLength(1);
    const sp = new URL(urls[0], location.origin).searchParams;
    expect(sp.get('view')).toBe('actionable');
    expect(sp.get('source')).toBe('correction');
    expect(sp.get('status')).toBe('NEEDS_REVIEW');
    expect(sp.get('layer')).toBe('ontology');
    expect(sp.get('search')).toBe('订单口径');
    expect(sp.get('priority')).toBe('P1');
    expect(sp.get('next_action')).toBe('review_proposal');
    expect(sp.get('requires_action')).toBe('false');
    expect(sp.get('updated_since')).toBe('1735344000000');
    expect(sp.get('pending_metric')).toBe('true');
    expect(sp.get('page')).toBe('2');
    expect(sp.get('page_size')).toBe('20');
    expect(sp.get('snapshot_id')).toBe('snap_filtered');
  });

  it('falls back to search when keyword is whitespace and rejects mismatched snapshot_id or page with 409', async () => {
    const urls: string[] = [];
    let mode: 'ok' | 'snap_mismatch' | 'page_mismatch' = 'ok';
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        urls.push(url);
        return ok({
          items: [makeRow(1)],
          page: mode === 'page_mismatch' ? 1 : 2,
          page_size: 20,
          total: 40,
          total_pages: 2,
          snapshot_id: mode === 'snap_mismatch' ? 'other_snap' : 'snap_1',
          outstanding_total: 40,
          by_source: { correction: 40 },
          non_additive: true,
          truncated: false,
        });
      }),
    );

    const okRes = await getEvolutionInbox('dw', {
      keyword: '   ',
      search: '航段映射',
      page: 2,
      snapshot_id: 'snap_1',
    });
    expect(okRes.ok).toBe(true);
    expect(new URL(urls[0], location.origin).searchParams.get('search')).toBe('航段映射');

    mode = 'snap_mismatch';
    const snapMismatch = await getEvolutionInbox('dw', { page: 2, snapshot_id: 'snap_1' });
    expect(snapMismatch.ok).toBe(false);
    expect(snapMismatch.httpStatus).toBe(409);

    mode = 'page_mismatch';
    const pageMismatch = await getEvolutionInbox('dw', { page: 2, snapshot_id: 'snap_1' });
    expect(pageMismatch.ok).toBe(false);
    expect(pageMismatch.httpStatus).toBe(409);
  });

  it('executes exactly 1 GET per page flip on filtered inbox results and preserves snapshot stability', async () => {
    const inboxCalls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.includes('/items?')) return ok({ items: [], total: 0 });
        if (url.endsWith('/inbox/summary')) return ok({actionable_total:200, by_stage:{}, by_source:{}});
        if (url.includes('/inbox')) {
          inboxCalls.push(url);
          const sp = new URL(url, location.origin).searchParams;
          const page = Number(sp.get('page') ?? '1');
          const hasFilter = sp.get('priority') === 'P1' || sp.get('search') === '订单';
          const total = hasFilter ? 115 : 200;
          const totalPages = Math.ceil(total / 20);
          return ok({
            items: [makeRow(page)],
            page,
            page_size: 20,
            total,
            total_pages: totalPages,
            snapshot_id: hasFilter ? 'snap_p1' : 'snap_all',
            outstanding_total: 200,
            by_source: { correction: 120 },
            non_additive: true,
            truncated: false,
          });
        }
        return ok(null);
      }),
    );

    render(<DistillationReviewPanel project={project} subView="all" canAlign canReadBuilds />);
    await screen.findByTestId('distill-item-prop_1');
    expect(inboxCalls).toHaveLength(1);

    // Apply priority filter (simulates 6 total pages on server).
    fireEvent.click(screen.getByRole('button', {name:/筛选/}));
    fireEvent.change(screen.getByLabelText('优先级'), { target: { value: 'P1' } });
    await waitFor(() => expect(inboxCalls).toHaveLength(2));
    const filterSp = new URL(inboxCalls[1], location.origin).searchParams;
    expect(filterSp.get('priority')).toBe('P1');
    expect(filterSp.get('page')).toBe('1');
    expect(filterSp.get('snapshot_id')).toBeNull();

    // Flip to page 2 -> strictly 1 GET (not 6 serial GETs!), reusing snapshot_id=snap_p1.
    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    await screen.findByTestId('distill-item-prop_2');
    expect(inboxCalls).toHaveLength(3);
    const page2Sp = new URL(inboxCalls[2], location.origin).searchParams;
    expect(page2Sp.get('priority')).toBe('P1');
    expect(page2Sp.get('page')).toBe('2');
    expect(page2Sp.get('snapshot_id')).toBe('snap_p1');

    // Flip to page 3 -> strictly 1 GET, reusing snapshot_id=snap_p1.
    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    await screen.findByTestId('distill-item-prop_3');
    expect(inboxCalls).toHaveLength(4);
    const page3Sp = new URL(inboxCalls[3], location.origin).searchParams;
    expect(page3Sp.get('page')).toBe('3');
    expect(page3Sp.get('snapshot_id')).toBe('snap_p1');

    // Changing keyword filter resets snapshot_id & page=1 in 1 single GET.
    fireEvent.change(screen.getByLabelText('事项关键词'), { target: { value: '订单' } });
    fireEvent.click(screen.getByRole('button', { name: '搜索' }));
    await waitFor(() => expect(inboxCalls).toHaveLength(5));
    const searchSp = new URL(inboxCalls[4], location.origin).searchParams;
    expect(searchSp.get('search')).toBe('订单');
    expect(searchSp.get('priority')).toBe('P1');
    expect(searchSp.get('page')).toBe('1');
    expect(searchSp.get('snapshot_id')).toBeNull();
  });

  it('discards stale filtered page responses via generation guard and handles 409 refresh in 1 GET', async () => {
    const slowPage2 = deferredResponse();
    let inboxCount = 0;
    const urls: string[] = [];

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.includes('/items?')) return ok({ items: [], total: 0 });
        if (url.endsWith('/inbox/summary')) return ok({actionable_total:200, by_stage:{}, by_source:{}});
        if (!url.includes('/inbox')) return ok(null);
        inboxCount += 1;
        urls.push(url);
        const sp = new URL(url, location.origin).searchParams;
        const page = Number(sp.get('page') ?? '1');
        if (page === 2 && inboxCount === 3) {
          return slowPage2.promise;
        }
        if (page === 2 && sp.get('snapshot_id') === 'snap_v1') {
          return jsonResponse({ code: 'INBOX_SNAPSHOT_EXPIRED', message: '快照过期' }, 409);
        }
        return ok({
          items: [makeRow(sp.get('search') === '新词' ? 99 : page)],
          page,
          page_size: 20,
          total: 60,
          total_pages: 3,
          snapshot_id: 'snap_v1',
          outstanding_total: 60,
          by_source: { correction: 60 },
          non_additive: true,
          truncated: false,
        });
      }),
    );

    render(<DistillationReviewPanel project={project} subView="all" canAlign canReadBuilds />);
    await screen.findByTestId('distill-item-prop_1');

    // Preset filter sends 1 GET for page 1.
    fireEvent.click(screen.getByRole('button', {name:/筛选/}));
    fireEvent.change(screen.getByLabelText('个人筛选预设'), { target: { value: '待转正指标' } });
    await waitFor(() => expect(urls).toHaveLength(2));
    expect(new URL(urls[1], location.origin).searchParams.get('pending_metric')).toBe('true');

    // Trigger page 2 (in-flight), then immediately change search before page 2 settles.
    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    await waitFor(() => expect(urls).toHaveLength(3));
    fireEvent.change(screen.getByLabelText('事项关键词'), { target: { value: '新词' } });
    fireEvent.click(screen.getByRole('button', { name: '搜索' }));
    await screen.findByTestId('distill-item-prop_99');

    // Late page 2 response resolves; generation guard must prevent it from overwriting prop_99.
    await act(async () => {
      slowPage2.resolve(
        ok({
          items: [makeRow(2)],
          page: 2,
          page_size: 20,
          total: 60,
          total_pages: 3,
          snapshot_id: 'snap_v1',
          outstanding_total: 60,
          by_source: { correction: 60 },
          non_additive: true,
          truncated: false,
        }),
      );
    });
    expect(screen.getByTestId('distill-item-prop_99')).toBeVisible();
    expect(screen.queryByTestId('distill-item-prop_2')).toBeNull();

    // Paging into expired snapshot returns 409; clicking refresh recovers in 1 GET.
    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    expect(await screen.findByText(/草稿已保留/)).toBeVisible();
    const beforeRefresh = urls.length;
    fireEvent.click(screen.getByRole('button', { name: '刷新列表' }));
    await waitFor(() => expect(screen.queryByText(/草稿已保留/)).toBeNull());
    expect(urls.length - beforeRefresh).toBe(1);
    const refreshSp = new URL(urls.at(-1)!, location.origin).searchParams;
    expect(refreshSp.get('page')).toBe('1');
    expect(refreshSp.get('snapshot_id')).toBeNull();
  });
});
