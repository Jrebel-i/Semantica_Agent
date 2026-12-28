import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { deferredResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { catalogWarehouse } from '../test/projectFixtures';
import { ZoneBWarehousePanel } from './ZoneBWarehousePanel';

const project = catalogWarehouse();
const orders = {
  table_fqn: 'hive.air_dw.orders', database_name: 'air_dw', table_name: 'orders',
  batch_id: 'dtb_batch_2', scope_hash: 'scope', schema_core_hash: 'core',
  state: 'UNCONFIRMED', columns: [], raw_grain_candidates: [], inferred_grain_candidates: [['order_no']],
};
const refunds = { ...orders, table_fqn: 'hive.air_dw.refunds', table_name: 'refunds' };
const confirmed = { ...orders, state: 'CONFIRMED', columns: ['order_no', 'client_os'], declaration_id: 'decl-3', version: 3 };
const nearMatch = { ...confirmed, table_fqn: 'hive.air_dw.orders_old', table_name: 'orders_old' };

function pageAt(page: number, total_pages: number, ...items: unknown[]) {
  return okResponse('grain', { items, page, page_size: 200, total: total_pages * 200, total_pages });
}

function page(...items: unknown[]) {
  return okResponse('grain', { items, page: 1, page_size: 200, total: items.length, total_pages: 1 });
}

function warehouse(grain: ReturnType<typeof vi.fn>, native: string[] = []) {
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    const project_id = url.split('/')[4];
    if (url.includes('/grain-declarations')) return grain(url, init);
    const tables = [orders, refunds].map(row => ({ ...row, catalog_name: 'hive', query_policy: 'queryable' }));
    if (url.endsWith('/catalog-tree')) return okResponse('tree', {
      project_id, batch_id: orders.batch_id, total_tables: 2,
      catalogs: [{ catalog_name: 'hive', databases: [{ database_name: 'air_dw', tables }] }],
    });
    return okResponse('detail', {
      ...tables.find(table => url.includes(`/tables/${table.table_fqn}?`)), project_id,
      grain_candidates: native, b1_sha256: 'abc',
      columns: confirmed.columns.map(column_name => ({ column_name, data_type: 'string' })),
    });
  });
  vi.stubGlobal('fetch', fetch);
  return render(<ZoneBWarehousePanel project={project} />);
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('shows confirmed columns only for the exact table name', async () => {
  const grain = vi.fn().mockResolvedValue(page({ ...nearMatch, state: 'INVALID' }, confirmed));
  warehouse(grain);
  const badge = await screen.findByText('已确认人工粒度 ·');
  expect(badge.querySelector('code')).toHaveTextContent('order_no, client_os');
  const url = new URL(grain.mock.calls[0][0], 'https://local.test');
  expect(url.pathname).toBe('/api/v1/knowledge/proj_dw/zone-b/grain-declarations');
  expect(url.searchParams.get('database')).toBe('air_dw');
  expect(url.searchParams.get('table_name')).toBe('orders');
});

it.each([
  ['UNCONFIRMED', '人工粒度待确认'],
  ['REVOKED', '人工粒度已撤销'],
  ['INVALID', '人工粒度已损坏'],
])('displays %s on the table detail', async (state, label) => {
  warehouse(vi.fn().mockResolvedValue(page({ ...orders, state })));
  expect(await screen.findByText(label)).toBeVisible();
});

it('skips declaration requests for native B1 grain', async () => {
  const grain = vi.fn();
  warehouse(grain, ['order_no']);
  expect(await screen.findByText(/B1 原生粒度/)).toHaveTextContent('order_no');
  expect(grain).not.toHaveBeenCalled();
});

it.each([
  ['403', () => jsonResponse({ code: 'ACCESS_DENIED', message: '无权访问粒度' }, 403)],
  ['500', () => jsonResponse({ code: 'FAILED', message: '读取失败' }, 500)],
  ['substring only', () => page(nearMatch)],
  ['different catalog', () => page({ ...confirmed, table_fqn: 'doris.air_dw.orders' })],
  ['stale batch', () => page({ ...confirmed, batch_id: 'old' })],
  ['stale schema_core_hash', () => page({ ...confirmed, schema_core_hash: 'changed' })],
  ['empty columns', () => page({ ...confirmed, columns: [] })],
  ['blank column', () => page({ ...confirmed, columns: [' '] })],
] as const)('keeps the warehouse open without an error banner on %s', async (_, response) => {
  const pending = deferredResponse();
  const grain = vi.fn().mockReturnValue(pending.promise);
  warehouse(grain);
  await screen.findByText('人工粒度状态待核对');
  await waitFor(() => expect(grain).toHaveBeenCalledTimes(1));
  await act(async () => pending.resolve(response()));
  expect(screen.getByText('人工粒度状态待核对')).toBeVisible();
  expect(screen.getByRole('heading', { name: orders.table_fqn })).toBeVisible();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByTestId('state-forbidden')).toBeNull();
});

it('falls back silently on network failure and aborts on unmount', async () => {
  const pending = deferredResponse();
  const grain = vi.fn().mockRejectedValueOnce(new TypeError('Failed to fetch')).mockReturnValueOnce(pending.promise);
  const { unmount } = warehouse(grain);
  await waitFor(() => expect(grain).toHaveBeenCalledTimes(1));
  expect(screen.getByText('人工粒度状态待核对')).toBeVisible();
  expect(screen.queryByRole('alert')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: refunds.table_fqn }));
  await waitFor(() => expect(grain).toHaveBeenCalledTimes(2));
  const signal = grain.mock.calls[1][1].signal;
  expect(signal.aborted).toBe(false);
  unmount();
  expect(signal.aborted).toBe(true);
});

it('paginates across total_pages until exact table_fqn is found and aborts mid-pagination on switch', async () => {
  const grain = vi.fn()
    .mockResolvedValueOnce(pageAt(1, 2, nearMatch))
    .mockResolvedValueOnce(pageAt(2, 2, confirmed));
  warehouse(grain);
  const badge = await screen.findByText('已确认人工粒度 ·');
  expect(badge.querySelector('code')).toHaveTextContent('order_no, client_os');
  expect(grain.mock.calls.map(([url]) => Number(new URL(url, 'https://local.test').searchParams.get('page')))).toEqual([1, 2]);

  const page2Pending = deferredResponse();
  grain.mockReset();
  grain
    .mockResolvedValueOnce(pageAt(1, 2, nearMatch))
    .mockReturnValueOnce(page2Pending.promise)
    .mockResolvedValueOnce(page({ ...orders, state: 'REVOKED' }));
  fireEvent.click(screen.getByRole('button', { name: refunds.table_fqn }));
  await waitFor(() => expect(grain).toHaveBeenCalledTimes(2));
  const midSignal = grain.mock.calls[1][1].signal;
  fireEvent.click(screen.getByRole('button', { name: orders.table_fqn }));
  expect(midSignal.aborted).toBe(true);
  expect(await screen.findByText('人工粒度已撤销')).toBeVisible();
  await act(async () => page2Pending.resolve(pageAt(2, 2, { ...refunds, state: 'CONFIRMED', columns: ['order_no'] })));
  expect(screen.getByText('人工粒度已撤销')).toBeVisible();
});

it.each(['table', 'project'])('aborts and ignores a late badge after switching %s', async scope => {
  const pending = deferredResponse();
  const next = scope === 'table' ? refunds : orders;
  const grain = vi.fn().mockReturnValueOnce(pending.promise)
    .mockResolvedValueOnce(page({ ...next, state: 'REVOKED' }));
  const { rerender } = warehouse(grain);
  await screen.findByText('人工粒度状态待核对');
  await waitFor(() => expect(grain).toHaveBeenCalledTimes(1));
  const signal = grain.mock.calls[0][1].signal;
  if (scope === 'table') fireEvent.click(screen.getByRole('button', { name: refunds.table_fqn }));
  else rerender(<ZoneBWarehousePanel project={catalogWarehouse('next')} />);
  expect(signal.aborted).toBe(true);
  await screen.findByText('人工粒度已撤销');
  if (scope === 'project') expect(grain.mock.calls[1][0]).toContain('/knowledge/next/');
  await act(async () => pending.resolve(page(confirmed)));
  expect(screen.getByText('人工粒度已撤销')).toBeVisible();
  expect(screen.queryByText(/已确认人工粒度/)).toBeNull();
});

it('refreshes the badge after confirming grain and returning from single-table management', async () => {
  const refresh = deferredResponse();
  const grain = vi.fn().mockResolvedValueOnce(page(orders)).mockResolvedValueOnce(page(orders))
    .mockResolvedValueOnce(okResponse('write', { items: [confirmed] }))
    .mockResolvedValueOnce(page(confirmed)).mockReturnValueOnce(refresh.promise);
  warehouse(grain);
  await screen.findByText('人工粒度待确认');
  fireEvent.click(screen.getByText('查看本表粒度'));
  fireEvent.change(await screen.findByLabelText('粒度列'), { target: { value: 'order_no, client_os' } });
  fireEvent.click(screen.getByText('确认粒度'));
  await screen.findByText(/已确认人工粒度证明/);
  expect(grain.mock.calls[2][1].method).toBe('POST');
  expect(grain).toHaveBeenCalledTimes(4);
  fireEvent.click(screen.getByText('返回数仓目录'));
  expect(screen.getByText('人工粒度状态待核对')).toBeVisible();
  expect(grain).toHaveBeenCalledTimes(5);
  await act(async () => refresh.resolve(page(confirmed)));
  expect(screen.getByText('已确认人工粒度 ·')).toHaveTextContent('order_no, client_os');
});
