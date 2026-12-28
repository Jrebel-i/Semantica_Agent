import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { deferredResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { catalogWarehouse } from '../test/projectFixtures';
import { UnsavedChanges } from './UnsavedChanges';
import { ZoneBGrainPanel } from './ZoneBGrainPanel';
import { ZoneBLineagePanel } from './ZoneBLineagePanel';
import { ZoneBWarehousePanel } from './ZoneBWarehousePanel';

const project = catalogWarehouse();
const orders = {
  table_fqn: 'hive.air_dw.orders',
  database_name: 'air_dw',
  table_name: 'orders',
  batch_id: 'dtb_batch_2',
  scope_hash: 'scope',
  schema_core_hash: 'core',
  state: 'UNCONFIRMED',
  columns: [],
  raw_grain_candidates: [],
  inferred_grain_candidates: [['order_no']],
};
const refunds = {
  ...orders,
  table_fqn: 'hive.air_dw.refunds',
  table_name: 'refunds',
  schema_core_hash: 'core_refunds',
};
const confirmedOrders = {
  ...orders,
  state: 'CONFIRMED',
  columns: ['order_no', 'client_os'],
  declaration_id: 'decl-3',
  version: 3,
};
const confirmedSecondary = {
  ...confirmedOrders,
  table_fqn: 'hive.air_dw.confirmed_orders',
  table_name: 'confirmed_orders',
  schema_core_hash: 'core_confirmed',
  declaration_id: 'decl-4',
};

function grainPage(items: unknown[], current = 1, total = items.length) {
  return okResponse('grain-list', {
    items,
    page: current,
    page_size: 50,
    total,
    total_pages: total > 0 ? Math.ceil(total / 50) : 0,
  });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('FE-P2-16 & N3/N4: ManualGrainBadge explicit error, request_id, local retry & switch race', () => {
  it('distinguishes load failure with request_id from absent record, retries only grain, and ignores stale retry on table switch', async () => {
    const tableDetail = {
      ...orders,
      catalog_name: 'hive',
      query_policy: 'queryable',
      project_id: 'proj_dw',
      grain_candidates: [],
      b1_sha256: 'abc',
      columns: [{ column_name: 'order_no', data_type: 'string' }],
    };
    const refundsDetail = {
      ...refunds,
      catalog_name: 'hive',
      query_policy: 'queryable',
      project_id: 'proj_dw',
      grain_candidates: [],
      b1_sha256: 'def',
      columns: [{ column_name: 'order_no', data_type: 'string' }],
    };
    const tree = {
      project_id: 'proj_dw',
      batch_id: orders.batch_id,
      total_tables: 2,
      catalogs: [{ catalog_name: 'hive', databases: [{ database_name: 'air_dw', tables: [tableDetail, refundsDetail] }] }],
    };

    const lateRetry = deferredResponse();
    let treeCalls = 0;
    let detailCalls = 0;
    let grainCalls = 0;
    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith('/catalog-tree')) {
        treeCalls += 1;
        return okResponse('tree', tree);
      }
      if (url.includes('/tables/hive.air_dw.orders?')) {
        detailCalls += 1;
        return okResponse('detail', tableDetail);
      }
      if (url.includes('/tables/hive.air_dw.refunds?')) {
        detailCalls += 1;
        return okResponse('detail', refundsDetail);
      }
      if (url.includes('/grain-declarations')) {
        grainCalls += 1;
        if (grainCalls === 1) {
          return jsonResponse({ code: 'INTERNAL_ERROR', message: 'db timeout', request_id: 'req_grain_500' }, 500);
        }
        if (grainCalls === 2) return grainPage([confirmedOrders]);
        if (grainCalls === 3) return jsonResponse({ code: 'INTERNAL_ERROR', message: 'retry fail', request_id: 'req_retry_1' }, 500);
        if (grainCalls === 4) return lateRetry.promise;
        return grainPage([]);
      }
      throw new Error(`Unexpected URL: ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ZoneBWarehousePanel project={project} />);

    // 1) 500 error surfaces explicit grain error with request_id and local retry button
    const errNode = await screen.findByTestId('grain-load-error');
    expect(errNode).toHaveTextContent('人工粒度加载失败');
    expect(errNode).toHaveTextContent('req_grain_500');
    const retryBtn = screen.getByRole('button', { name: '重试加载粒度' });
    expect(treeCalls).toBe(1);
    expect(detailCalls).toBe(1);
    expect(grainCalls).toBe(1);

    // 2) Clicking retry reloads ONLY grain status, NOT tree or detail
    fireEvent.click(retryBtn);
    const badge = await screen.findByText('已确认人工粒度 ·');
    expect(badge.querySelector('code')).toHaveTextContent('order_no, client_os');
    expect(screen.queryByTestId('grain-load-error')).toBeNull();
    expect(treeCalls).toBe(1);
    expect(detailCalls).toBe(1);
    expect(grainCalls).toBe(2);

    // 3) Switching to refunds -> error -> start retry -> switch back to orders while retry in-flight -> late response ignored
    fireEvent.click(screen.getByRole('button', { name: refunds.table_fqn }));
    await screen.findByTestId('grain-load-error');
    expect(grainCalls).toBe(3);
    fireEvent.click(screen.getByRole('button', { name: '重试加载粒度' }));
    await waitFor(() => expect(grainCalls).toBe(4));

    fireEvent.click(screen.getByRole('button', { name: orders.table_fqn }));
    await waitFor(() => expect(grainCalls).toBe(5));
    expect(screen.getByText('人工粒度状态待核对')).toBeVisible();
    expect(screen.queryByTestId('grain-load-error')).toBeNull();
    expect(screen.queryByRole('button', { name: '重试加载粒度' })).toBeNull();

    // Resolving late retry from refunds must NOT overwrite orders absent badge
    await act(async () => lateRetry.resolve(grainPage([{ ...refunds, state: 'CONFIRMED', columns: ['order_no'], declaration_id: 'd_ref', version: 1 }])));
    expect(screen.getByText('人工粒度状态待核对')).toBeVisible();
    expect(screen.queryByText(/已确认人工粒度/)).toBeNull();
  });
});

describe('B4: ZoneBLineagePanel truncated graph notice & expand to 500 nodes', () => {
  it('shows truncated notice and reloads with max_nodes=500 on expand click', async () => {
    const baseGraph = {
      project_id: 'proj_dw',
      batch_id: 'dtb_batch_2',
      root_table_fqn: 'hive.air_dw.orders',
      root_column: null,
      direction: 'both' as const,
      hops: 2,
      lineage_collected: true,
      has_cycle: false,
      cycles: [],
      nodes: [
        {
          node_id: 'hive.air_dw.orders',
          display_name: 'hive.air_dw.orders',
          table_fqn: 'hive.air_dw.orders',
          raw_ref: 'hive.air_dw.orders',
          column_name: null,
          table_layer: 'DWD',
          query_policy: 'queryable',
          hop_distance: 0,
          jump_status: 'resolved',
          jump_allowed: true,
          jump_warning: null,
        },
      ],
      edges: [],
      tasks: [],
      b3_statements: [],
      diagnostics: [],
      b2_lineage_json: '',
      b3_etl_sql: '',
      join_proof_disclaimer: '仅表示离线调度依赖',
      personal_key_required: false,
    };

    let expandAttempt = 0;
    const fetchMock = vi.fn(async (url: string) => {
      const parsed = new URL(url, 'https://local.test');
      const expanded = parsed.searchParams.get('max_nodes') === '500';
      if (expanded) {
        expandAttempt += 1;
        if (expandAttempt === 1) {
          return jsonResponse({ code: 'UPSTREAM_ERROR', message: '暂时失败', request_id: 'req-exp' }, 503);
        }
      }
      return okResponse('lineage', { ...baseGraph, truncated: true });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(
      <ZoneBLineagePanel
        projectId="proj_dw"
        tableFqn="hive.air_dw.orders"
        batchId="dtb_batch_2"
        columns={[]}
        selectedColumn={null}
        onSelectColumn={vi.fn()}
        controls={{ direction: 'both', hops: 2 }}
        onControls={vi.fn()}
        onInvalidate={vi.fn()}
        onJumpToTable={vi.fn()}
        onDenied={vi.fn()}
        onGraphReady={vi.fn()}
      />,
    );

    const notice = await screen.findByTestId('lineage-truncated-notice');
    expect(notice).toHaveTextContent('已按节点上限截断显示');
    fireEvent.click(screen.getByRole('button', { name: '扩大上限至 500 节点' }));

    // Expansion fails -> retry button MUST preserve max_nodes=500 (B4)
    fireEvent.click(await screen.findByRole('button', { name: '重试' }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(fetchMock.mock.calls[1][0]).toContain('max_nodes=500');
    expect(fetchMock.mock.calls[2][0]).toContain('max_nodes=500');

    // Still truncated at max_nodes=500 -> notice stays visible without expand button
    const noticeAfter = await screen.findByTestId('lineage-truncated-notice');
    expect(noticeAfter).toHaveTextContent('已按节点上限截断显示');
    expect(screen.queryByRole('button', { name: '扩大上限至 500 节点' })).toBeNull();
  });
});

describe('FE-P2-17, B5 & N3: ZoneBGrainPanel dirty draft protection across paging, filtering, reset, and return', () => {
  it('preserves grain and revoke drafts across page 2 navigation and filtering, and confirms reset', async () => {
    const fetchMock = vi.fn(async (url: string) => {
      const parsed = new URL(url, 'https://local.test');
      const page = Number(parsed.searchParams.get('page') ?? '1');
      const tbl = parsed.searchParams.get('table_name') ?? '';
      if (tbl === 'other_only') return grainPage([], 1, 0);
      if (page === 2) return grainPage([refunds], 2, 101);
      return grainPage([orders, confirmedSecondary], 1, 101);
    });
    vi.stubGlobal('fetch', fetchMock);

    const router = createMemoryRouter(
      [
        {
          path: '/p/:projectId/knowledge/warehouse',
          element: (
            <UnsavedChanges>
              <ZoneBGrainPanel project={project} />
            </UnsavedChanges>
          ),
        },
      ],
      { initialEntries: ['/p/proj_dw/knowledge/warehouse'] },
    );
    render(<RouterProvider router={router} />);

    const input = await screen.findByLabelText('粒度列');
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);

    // Edit both grain draft and revoke reason draft
    fireEvent.change(input, { target: { value: 'order_no, client_os' } });
    fireEvent.click(screen.getByRole('button', { name: '撤销声明' }));
    fireEvent.change(screen.getByLabelText('撤销理由'), { target: { value: '业务主键调整' } });
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(false);

    // Navigate to page 2 and back to page 1: both drafts survive pagination
    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    await screen.findByText(refunds.table_fqn);
    fireEvent.click(screen.getByRole('button', { name: '上一页' }));
    expect(await screen.findByLabelText('粒度列')).toHaveValue('order_no, client_os');
    expect(screen.getByLabelText('撤销理由')).toHaveValue('业务主键调整');

    // Filter hides rows, then clearing table_name filter restores both drafts
    fireEvent.change(screen.getByLabelText('表名'), { target: { value: 'other_only' } });
    await screen.findByText(/暂无匹配表/);
    fireEvent.change(screen.getByLabelText('表名'), { target: { value: '' } });
    expect(await screen.findByLabelText('粒度列')).toHaveValue('order_no, client_os');
    expect(screen.getByLabelText('撤销理由')).toHaveValue('业务主键调整');

    // Canceling reset preserves both drafts
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
    fireEvent.click(screen.getByRole('button', { name: '清除筛选' }));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('粒度列')).toHaveValue('order_no, client_os');
    expect(screen.getByLabelText('撤销理由')).toHaveValue('业务主键调整');

    // Confirming reset clears both drafts and releases beforeunload protection
    confirmSpy.mockReturnValue(true);
    fireEvent.click(screen.getByRole('button', { name: '清除筛选' }));
    expect(confirmSpy).toHaveBeenCalledTimes(2);
    expect(await screen.findByLabelText('粒度列')).toHaveValue('');
    expect(screen.queryByLabelText('撤销理由')).toBeNull();
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);
  });

  it('guards single-table "查看全部表" and parent "返回数仓目录" when drafts are dirty', async () => {
    const tableDetail = {
      ...orders,
      catalog_name: 'hive',
      query_policy: 'queryable',
      project_id: 'proj_dw',
      grain_candidates: [],
      b1_sha256: 'abc',
      columns: [{ column_name: 'order_no', data_type: 'string' }],
    };
    const tree = {
      project_id: 'proj_dw',
      batch_id: orders.batch_id,
      total_tables: 1,
      catalogs: [{ catalog_name: 'hive', databases: [{ database_name: 'air_dw', tables: [tableDetail] }] }],
    };
    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith('/catalog-tree')) return okResponse('tree', tree);
      if (url.includes('/tables/hive.air_dw.orders?')) return okResponse('detail', tableDetail);
      return grainPage([orders]);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ZoneBWarehousePanel project={project} />);
    await screen.findByText('查看本表粒度');
    fireEvent.click(screen.getByRole('button', { name: '查看本表粒度' }));

    const input = await screen.findByLabelText('粒度列');
    fireEvent.change(input, { target: { value: 'order_no' } });

    // Cancel returning to catalog -> stays in grain view with draft intact
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
    fireEvent.click(screen.getByRole('button', { name: '返回数仓目录' }));
    expect(confirmSpy).toHaveBeenCalledWith('当前有未提交的粒度草稿，确认放弃并返回数仓目录吗？');
    expect(screen.getByLabelText('粒度列')).toHaveValue('order_no');
    expect(screen.getByRole('button', { name: '查看全部表' })).toBeVisible();

    // Cancel "查看全部表" -> keeps single-table view and draft
    fireEvent.click(screen.getByRole('button', { name: '查看全部表' }));
    expect(confirmSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByLabelText('粒度列')).toHaveValue('order_no');
    expect(screen.getByRole('button', { name: '查看全部表' })).toBeVisible();

    // Confirm returning to catalog -> closes grain view and returns to catalog
    confirmSpy.mockReturnValue(true);
    fireEvent.click(screen.getByRole('button', { name: '返回数仓目录' }));
    expect(confirmSpy).toHaveBeenCalledTimes(3);
    expect(await screen.findByRole('button', { name: '查看本表粒度' })).toBeVisible();
  });
});
