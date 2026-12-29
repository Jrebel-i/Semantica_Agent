import { projectFixture } from '../test/projectFixtures';
import type { ProjectItem } from '../lib/projectsApi';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { jsonResponse, okResponse } from '../test/httpFixtures';
import type { components } from '../api/schema.generated';
import { ZoneBWarehousePanel } from './ZoneBWarehousePanel';

const WAREHOUSE_PROJECT = projectFixture({
  project_id: 'proj_dw', name: '数仓甲', type: 'warehouse',
  b_table_count: 3, default_dialect: 'Doris', dtb_pull_configured: true,
}, '2026-12-14T10:00:00Z');

const KNOWLEDGE_PROJECT: ProjectItem = {
  ...WAREHOUSE_PROJECT,
  project_id: 'proj_kb',
  name: '纯知识乙',
  type: 'knowledge_only',
  b_table_count: 0,
  dtb_pull_configured: false,
};

const treePayload = {
  project_id: 'proj_dw',
  batch_id: 'dtb_batch_2',
  snapshot_at_utc: '2026-12-14T10:15:00Z',
  total_tables: 2,
  queryable_count: 1,
  lineage_only_count: 1,
  personal_key_required: false,
  catalogs: [
    {
      catalog_name: 'hive',
      database_count: 1,
      table_count: 1,
      databases: [
        {
          database_name: 'air_dw',
          table_count: 1,
          tables: [
            {
              table_fqn: 'hive.air_dw.orders',
              catalog_name: 'hive',
              database_name: 'air_dw',
              table_name: 'orders',
              table_layer: 'DWD',
              table_comment: 'Hive 订单表',
              query_policy: 'queryable',
              column_count: 2,
              partition_count: 1,
              unknown_seq_count: 1,
              grain_status: '已确认',
              declared_coverage: true,
              live_risk_codes: ['b1_missing_column'],
              diagnostic_count: 1,
              b1_sha256: 'abc123',
            },
          ],
        },
      ],
    },
    {
      catalog_name: 'doris',
      database_count: 1,
      table_count: 1,
      databases: [
        {
          database_name: 'air_dw',
          table_count: 1,
          tables: [
            {
              table_fqn: 'doris.air_dw.orders',
              declared_coverage: null,
              live_risk_codes: null,
              catalog_name: 'doris',
              database_name: 'air_dw',
              table_name: 'orders',
              table_layer: 'ADS',
              table_comment: 'Doris 仅血缘订单表',
              query_policy: 'lineage_only',
              column_count: 1,
              partition_count: 0,
              unknown_seq_count: 0,
              diagnostic_count: 1,
              b1_sha256: 'def456',
            },
          ],
        },
      ],
    },
  ],
};

const detailsByFqn: Record<string, Record<string, unknown>> = {
  'hive.air_dw.orders': {
    project_id: 'proj_dw',
    batch_id: 'dtb_batch_2',
    previous_batch_id: 'dtb_batch_1',
    catalog_name: 'hive',
    database_name: 'air_dw',
    table_name: 'orders',
    table_fqn: 'hive.air_dw.orders',
    table_layer: 'DWD',
    table_comment: 'Hive 订单表',
    output_task_id: '7001',
    query_policy: 'queryable',
    policy_reason: 'Authorized within project whitelist',
    policy_evidence: ['scope:authorized_whitelist', 'layer:DWD'],
    columns: [
      {
        column_name: 'dt',
        data_type: 'STRING',
        seq_no: 10001,
        is_nullable: false,
        is_partition: true,
        partition_status: 'partition',
        comment: '分区日期',
        comment_source: 'column_comment',
        column_comment: '分区日期',
        column_business_comment: '',
      },
      {
        column_name: 'unmapped_col',
        data_type: 'STRING',
        seq_no: null,
        is_nullable: true,
        is_partition: false,
        partition_status: 'unknown',
        comment: '业务注释回退',
        comment_source: 'column_business_comment',
        column_comment: '',
        column_business_comment: '业务注释回退',
      },
    ],
    partition_columns: ['dt'],
    unknown_seq_columns: ['unmapped_col'],
    grain_candidates: ['order_id'],
    declared_coverage: true,
    live_risk_codes: ['b1_missing_column'],
    diagnostics: [
      {
        code: 'PARTITION_UNKNOWN_FROM_SEQ',
        severity: 'warning',
        message: "Column 'unmapped_col' has missing seq_no; marked 'unknown'",
      },
    ],
    cross_table_candidates: [],
    b1_file_path: 'b_zone/hive/air_dw/orders.ossie.yaml',
    b1_ossie_yaml: 'layer: zone_b_b1\ntable_fqn: hive.air_dw.orders\n',
    b1_sha256: 'abc1234567890000',
    schema_core_hash: 'core12345678',
    schema_meta_hash: 'meta12345678',
    personal_key_required: false,
    sampling_requires_personal_key: true,
    created_at_utc: '2026-12-14T10:15:00Z',
  },
  'doris.air_dw.orders': {
    project_id: 'proj_dw',
    batch_id: 'dtb_batch_2',
    previous_batch_id: null,
    catalog_name: 'doris',
    database_name: 'air_dw',
    table_name: 'orders',
    table_fqn: 'doris.air_dw.orders',
    table_layer: 'ADS',
    grain_status: '待复核',
    declared_coverage: null,
    live_risk_codes: null,
    table_comment: 'Doris 仅血缘订单表',
    output_task_id: null,
    query_policy: 'lineage_only',
    policy_reason: 'Explicit policy restricts table to lineage_only',
    policy_evidence: ['policy:explicit_lineage_only'],
    columns: [
      {
        column_name: 'order_cnt',
        data_type: 'BIGINT',
        seq_no: 1,
        is_nullable: true,
        is_partition: false,
        partition_status: 'non_partition',
        comment: '订单量',
        comment_source: 'column_comment',
        column_comment: '订单量',
        column_business_comment: '',
      },
    ],
    partition_columns: [],
    unknown_seq_columns: [],
    grain_candidates: [],
    diagnostics: [],
    cross_table_candidates: [],
    b1_file_path: 'b_zone/doris/air_dw/orders.ossie.yaml',
    b1_ossie_yaml: 'layer: zone_b_b1\ntable_fqn: doris.air_dw.orders\n',
    b1_sha256: 'def4567890000',
    schema_core_hash: 'core87654321',
    schema_meta_hash: 'meta87654321',
    personal_key_required: false,
    sampling_requires_personal_key: true,
    created_at_utc: '2026-12-14T10:15:00Z',
  },
};

function warehouseFetch(sample: (init?: RequestInit) => Promise<Response> = async () => jsonResponse({}, 404)) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.endsWith('/sample')) return sample(init);
    if (url.includes('/zone-b/catalog-tree')) {
      return okResponse('r1', treePayload);
    }
    if (url.includes('/zone-b/tables/')) {
      const rawFqn = decodeURIComponent(url.split('/zone-b/tables/')[1].split('?')[0]);
      const detail = detailsByFqn[rawFqn];
      return detail
        ? okResponse('r2', detail)
        : jsonResponse({ code: 'ZONE_B_TABLE_NOT_FOUND', message: 'missing', request_id: 'r3' }, 404);
    }
    return jsonResponse({ code: 'NOT_FOUND', message: url }, 404);
  });
}

const sampleData = {
  table_fqn: 'hive.air_dw.orders', batch_id: 'dtb_batch_2', release_id: 'release2',
  columns: ['dt', 'unmapped_col'], rows: [['20261214', null]],
  partitions: { dt: '20261214' }, sampled_at: '2026-12-14T10:16:00Z',
};
function success(data: components['schemas']['SampleResult'] = sampleData) {
  return okResponse('sample1', data);
}

describe('ZoneBWarehouseFlow', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each([
    { codes: [], label: '无风险' },
    { codes: ['b1_type_drift', 'grain_proof', 'join_proof', 'other'], label: 'B1 类型漂移、D2 粒度失效、JOIN 证明失效、other' },
  ])('shows uncovered tables and risk codes in both views ($label)', async ({ codes, label }) => {
    const tree = structuredClone(treePayload);
    const alignment = { declared_coverage: false, live_risk_codes: codes };
    Object.assign(tree.catalogs[0].databases[0].tables[0], alignment);
    const fetch = warehouseFetch();
    fetch.mockResolvedValueOnce(okResponse('r1', tree))
      .mockResolvedValueOnce(okResponse('r2', { ...detailsByFqn['hive.air_dw.orders'], ...alignment }));
    vi.stubGlobal('fetch', fetch);
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} />);
    for (const id of ['zone-b-detail-coverage', 'zone-b-table-hive.air_dw.orders']) {
      expect(await screen.findByTestId(id)).toHaveTextContent(`C 区覆盖 · 未沉淀 实时风险 · ${label}`);
    }
  });

  it(
    'browses multi-catalog tables, copies FQN, inspects unknown partitions/coverage/risk/policy, and resets on knowledge_only switch',
    async () => {
      const user = userEvent.setup();
      const writeText = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined);

      const fetchMock = warehouseFetch();
      vi.stubGlobal('fetch', fetchMock);

      const { rerender } = render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} />);

      await waitFor(() => {
        expect(screen.getByTestId('zone-b-detail-fqn')).toHaveTextContent('hive.air_dw.orders');
      });
      const schema = screen.getByRole('tab', { name: /字段结构/, selected: true });
      const fields = screen.getByRole('region', { name: '字段结构' });
      expect(fields).toHaveAttribute('data-sticky', 'true');
      expect(fields).toHaveAttribute('tabindex', '0');
      schema.focus();
      await user.keyboard('{End}');
      expect(screen.getByRole('tab', { name: '个人取样', selected: true })).toHaveFocus();
      await user.keyboard('{Home}');
      expect(schema).toHaveFocus();
      const entry = screen.getByTestId('zone-b-table-hive.air_dw.orders');
      expect(entry).toHaveTextContent(/DWD.*queryable.*粒度.*已确认/);
      expect(entry).toHaveTextContent(/C 区覆盖.*已沉淀.*实时风险.*B1 缺列/);
      expect(screen.getByTestId('zone-b-detail-coverage')).toHaveTextContent(/C 区覆盖.*已沉淀.*实时风险.*B1 缺列/);
      expect(screen.getByText(/B1 原生粒度/)).toHaveTextContent('order_id');
      expect(screen.getByTestId('zone-b-diagnostics')).toHaveTextContent('PARTITION_UNKNOWN_FROM_SEQ');
      expect(screen.getByTestId('zone-b-b1-yaml')).toHaveTextContent('layer: zone_b_b1');

      await user.click(screen.getByTestId('btn-copy-table-fqn'));
      expect(writeText).toHaveBeenCalledWith('hive.air_dw.orders');
      expect(screen.getByTestId('btn-copy-table-fqn')).toHaveTextContent('已复制三段表名');

      // Switch to cross-catalog same-name table `doris.air_dw.orders`
      await user.click(screen.getByTestId('zone-b-table-doris.air_dw.orders'));
      await waitFor(() => {
        expect(screen.getByTestId('zone-b-detail-fqn')).toHaveTextContent('doris.air_dw.orders');
      });
      expect(screen.getByText('粒度状态 · 待复核')).toBeVisible();
      expect(screen.getByTestId('zone-b-detail-policy')).toHaveTextContent('lineage_only');
      expect(screen.getByTestId('zone-b-table-doris.air_dw.orders')).toHaveTextContent(/ADS.*lineage_only.*粒度.*待核对.*C 区覆盖.*未知.*实时风险.*未知/);
      expect(screen.getByTestId('zone-b-detail-coverage')).toHaveTextContent(/C 区覆盖.*未知.*实时风险.*未知/);

      await user.click(screen.getByTestId('tab-zone-b-sample'));
      expect(screen.getByTestId('zone-b-sample-tab')).toHaveTextContent('lineage_only');

      // Switching to knowledge_only clears Zone B table detail immediately
      rerender(<ZoneBWarehousePanel project={KNOWLEDGE_PROJECT} />);
      expect(screen.getByTestId('knowledge-only-restricted')).toBeInTheDocument();
      expect(screen.queryByTestId('zone-b-detail-fqn')).not.toBeInTheDocument();
    },
    15000,
  );

  it('keeps every branch independent when different catalog and database pairs join to the same string', async () => {
    const parts = ['hive', 'prod', 'air', 'orders'];
    const catalogs = [1, 2, 3].map(split => ({
      catalog_name: parts.slice(0, split).join('.'), table_count: 0, database_count: 1,
      databases: [{ database_name: parts.slice(split).join('.'), tables: [], table_count: 0 }],
    }));
    vi.stubGlobal('fetch', async () => okResponse('tree', {
      ...treePayload, total_tables: 0, queryable_count: 0, lineage_only_count: 0, catalogs,
    }));
    const user = userEvent.setup();
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} />);
    await screen.findByText('prod.air.orders');
    const buttons = catalogs.map(cat => screen.getByText(cat.databases[0].database_name).closest('button')!);
    const open = buttons.map(() => true);
    // Toggle one branch at a time to traverse all eight subsets and return to the starting state.
    for (const i of [0, 1, 0, 2, 0, 1, 0, 2]) {
      await user.click(buttons[i]);
      open[i] = !open[i];
      buttons.forEach((button, index) => expect(button).toHaveAttribute('aria-expanded', String(open[index])));
    }
  });

  it('keeps same-name database siblings distinct, rejects stale batches and focuses the detail pane', async () => {
    const catalog = treePayload.catalogs[0];
    const other = structuredClone(catalog.databases[0]);
    const fqn = 'hive.hotel_dw.orders';
    other.database_name = 'hotel_dw';
    Object.assign(other.tables[0], { database_name: 'hotel_dw', table_fqn: fqn });
    const tree = { ...treePayload, catalogs: [
      { ...catalog, databases: [...catalog.databases, other] }, ...treePayload.catalogs.slice(1),
    ] };
    const detail = { ...detailsByFqn['hive.air_dw.orders'], table_fqn: fqn, database_name: 'hotel_dw' };
    const fetch = warehouseFetch().mockResolvedValueOnce(jsonResponse({ code: 'OK', data: tree }));
    vi.stubGlobal('fetch', fetch);
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} />);
    const user = userEvent.setup();
    await screen.findByTestId('zone-b-detail-fqn');
    const row = screen.getByRole('button', { name: fqn });
    fetch.mockResolvedValueOnce(jsonResponse({ code: 'OK', data: { ...detail, batch_id: 'dtb_batch_1' } }));
    row.focus();
    await user.keyboard('{Enter}');
    expect(screen.getByTestId('zone-b-table-detail')).toHaveFocus();
    expect(await screen.findByRole('alert')).toHaveTextContent('批次');
    expect(screen.queryByTestId('zone-b-detail-fqn')).toBeNull();
    fetch.mockResolvedValueOnce(jsonResponse({ code: 'OK', data: detail }));
    await user.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByTestId('zone-b-detail-fqn')).toHaveTextContent(fqn);
    expect(fetch.mock.calls.at(-1)?.[0]).toContain('/tables/hive.hotel_dw.orders?batch_id=dtb_batch_2');
    expect(row).toBeVisible();
    expect(row).toHaveAttribute('aria-pressed', 'true');
  });

  it('selects the complete name for manual copy when the clipboard rejects access', async () => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValueOnce(new Error('denied'));
    vi.stubGlobal('fetch', warehouseFetch());
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} />);
    await user.click(await screen.findByTestId('btn-copy-table-fqn'));
    expect(await screen.findByText(/手动复制/)).toBeVisible();
    expect(window.getSelection()?.toString()).toBe('hive.air_dw.orders');
    expect(screen.queryByText('已复制三段表名')).toBeNull();
  });

  it('rejects samples exceeding the requested limit and never renders excess rows', async () => {
    vi.stubGlobal('fetch', warehouseFetch(async () => success({ ...sampleData, rows: Array(21).fill(sampleData.rows[0]) })));
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} canSample />);
    await userEvent.click(await screen.findByTestId('tab-zone-b-sample'));
    await userEvent.click(screen.getByRole('button', { name: '开始取样' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('行数');
    expect(screen.queryByRole('table')).toBeNull();
  });

  it('samples only on demand and clears personal rows on table change', async () => {
    const user = userEvent.setup();
    const fetchMock = warehouseFetch(async () => success());
    vi.stubGlobal('fetch', fetchMock);
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} canSample />);
    await user.click(await screen.findByTestId('tab-zone-b-sample'));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await user.click(screen.getByRole('button', { name: '开始取样' }));
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders/sample',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ batch_id: 'dtb_batch_2', limit: 5 }) }),
    );
    expect(await screen.findByText('20261214')).toBeVisible();
    expect(screen.getByText('当前登录用户（本人）')).toBeVisible();
    expect(screen.getByText(/实际返回 1 行/)).toBeVisible();
    expect(screen.getByRole('region', { name: '滚动查看取样数据' })).toHaveAttribute('data-sticky', 'true');
    expect(screen.getByText('NULL')).toBeVisible();
    expect(screen.getByText(/dt=20261214/)).toBeVisible();
    expect(screen.getByText(/2026-12-14T10:16:00Z/)).toBeVisible();
    await user.click(screen.getByTestId('zone-b-table-doris.air_dw.orders'));
    expect(screen.queryByText('20261214')).toBeNull();
    expect(await screen.findByTestId('zone-b-sample-tab')).toHaveTextContent('lineage_only');
    expect(screen.queryByRole('button', { name: '开始取样' })).toBeNull();
  });

  it.each([
    [401, '登录已失效'], [403, '无权取样'], [412, '账号与凭据'],
    [409, '刷新目录'], [422, '分区'], [503, '取样失败'],
  ] as const)('clears previous rows and handles HTTP %i without showing raw errors', async (status, notice) => {
    const user = userEvent.setup();
    const onUnauthorized = vi.fn();
    const sample = vi.fn().mockResolvedValueOnce(success()).mockResolvedValueOnce(
      jsonResponse({ code: 'FAILED', message: 'private content', request_id: 'failed' }, status),
    );
    vi.stubGlobal('fetch', warehouseFetch(sample));
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} canSample onUnauthorized={onUnauthorized} />);
    await user.click(await screen.findByTestId('tab-zone-b-sample'));
    const submit = screen.getByRole('button', { name: '开始取样' });
    await user.click(submit);
    expect(await screen.findByText('20261214')).toBeVisible();
    await user.click(submit);
    expect(await screen.findByRole('alert')).toHaveTextContent(notice);
    expect(screen.queryByText('20261214')).toBeNull();
    expect(screen.queryByText('private content')).toBeNull();
    expect(onUnauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
    if (status === 401 || status === 403) expect(submit).toBeDisabled();
  });

  it('aborts late responses on project changes and blocks sampling without both permissions', async () => {
    const user = userEvent.setup();
    const onUnauthorized = vi.fn();
    let finish!: (res: Response) => void;
    const fetchMock = warehouseFetch(() => new Promise(resolve => { finish = resolve; }));
    vi.stubGlobal('fetch', fetchMock);
    const panel = <ZoneBWarehousePanel project={WAREHOUSE_PROJECT} canSample onUnauthorized={onUnauthorized} />;
    const { rerender } = render(panel);
    await user.click(await screen.findByTestId('tab-zone-b-sample'));
    await user.click(screen.getByRole('button', { name: '开始取样' }));
    expect(screen.getByRole('button', { name: '取样中…' })).toBeDisabled();
    const init = fetchMock.mock.calls.at(-1)?.[1];
    expect(init?.cache).toBe('no-store');
    rerender(<ZoneBWarehousePanel project={KNOWLEDGE_PROJECT} />);
    expect(init?.signal?.aborted).toBe(true);
    finish(jsonResponse({ code: 'FAILED', message: 'expired', request_id: 'late' }, 401));
    rerender(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} />);
    await user.click(await screen.findByTestId('tab-zone-b-sample'));
    expect(screen.queryByRole('button', { name: '开始取样' })).toBeNull();
    expect(onUnauthorized).not.toHaveBeenCalled();
  });

  it('requests selected columns and 20 rows, and explains an empty non-partitioned sample', async () => {
    const user = userEvent.setup();
    const fetchMock = warehouseFetch(async () => success({
      ...sampleData, columns: ['dt'], rows: [], partitions: {},
    }));
    vi.stubGlobal('fetch', fetchMock);
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} canSample />);
    await user.click(await screen.findByTestId('tab-zone-b-sample'));
    await user.selectOptions(screen.getByLabelText('取样行数'), '20');
    await user.click(screen.getByText(/选择列/));
    await user.click(screen.getByRole('checkbox', { name: 'dt' }));
    await user.click(screen.getByRole('button', { name: '开始取样' }));
    expect(JSON.parse(String(fetchMock.mock.calls.at(-1)?.[1]?.body))).toEqual({
      batch_id: 'dtb_batch_2', limit: 20, columns: ['dt'],
    });
    expect(await screen.findByText(/无分区/)).toBeVisible();
    expect(screen.getByText(/未返回数据/)).toBeVisible();
  });

  it('discards a mismatched response and clears a completed sample on batch rollover', async () => {
    const user = userEvent.setup();
    const sample = vi.fn().mockResolvedValueOnce(success({ ...sampleData, batch_id: 'other' }))
      .mockResolvedValueOnce(success());
    const requests = warehouseFetch(sample);
    vi.stubGlobal('fetch', requests);
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} canSample />);
    await user.click(await screen.findByTestId('tab-zone-b-sample'));
    const submit = screen.getByRole('button', { name: '开始取样' });
    await user.click(submit);
    expect(await screen.findByRole('alert')).toHaveTextContent('刷新目录');
    expect(screen.queryByText('20261214')).toBeNull();
    await user.click(submit);
    expect(await screen.findByText('20261214')).toBeVisible();
    requests.mockResolvedValueOnce(jsonResponse({
      code: 'OK', data: { ...treePayload, batch_id: 'dtb_batch_3' },
    })).mockResolvedValueOnce(jsonResponse({
      code: 'OK', data: { ...detailsByFqn['hive.air_dw.orders'], batch_id: 'dtb_batch_3' },
    }));
    await user.click(screen.getByTestId('btn-refresh-zone-b'));
    await waitFor(() => expect(screen.queryByText('20261214')).toBeNull());
    expect(await screen.findByRole('button', { name: '开始取样' })).toBeEnabled();
    expect(sample).toHaveBeenCalledTimes(2);
  });

  it('limits explicit selection to 15 columns and releases capacity on deselection', async () => {
    const user = userEvent.setup();
    const requests = warehouseFetch();
    const detail = detailsByFqn['hive.air_dw.orders'];
    requests.mockResolvedValueOnce(jsonResponse({ code: 'OK', data: treePayload }))
      .mockResolvedValueOnce(jsonResponse({ code: 'OK', data: {
        ...detail, columns: Array.from({ length: 16 }, (_, i) => ({
          ...(detail.columns as Record<string, unknown>[])[0], column_name: 'dt_' + i,
        })),
      } }));
    vi.stubGlobal('fetch', requests);
    render(<ZoneBWarehousePanel project={WAREHOUSE_PROJECT} canSample />);
    await user.click(await screen.findByTestId('tab-zone-b-sample'));
    await user.click(screen.getByText(/选择列/));
    const boxes = screen.getAllByRole('checkbox');
    for (const box of boxes.slice(0, 15)) await user.click(box);
    expect(boxes[15]).toBeDisabled();
    await user.click(boxes[0]);
    expect(boxes[15]).toBeEnabled();
  });
});
