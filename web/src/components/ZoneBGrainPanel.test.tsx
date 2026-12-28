import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { deferredResponse, jsonResponse, okResponse } from '../test/httpFixtures';
import { catalogWarehouse } from '../test/projectFixtures';
import { isValidGrainPage, isValidGrainResult } from '../lib/warehouseApi';
import { parseGrainColumns, validateGrainColumns, ZoneBGrainPanel } from './ZoneBGrainPanel';
import { ZoneBWarehousePanel } from './ZoneBWarehousePanel';

const project = catalogWarehouse();
const orders = {
  table_fqn: 'hive.air_dw.orders', database_name: 'air_dw', table_name: 'orders',
  batch_id: 'dtb_batch_2', scope_hash: 'scope', schema_core_hash: 'core',
  state: 'UNCONFIRMED', columns: [], raw_grain_candidates: [], inferred_grain_candidates: [['order_no']],
};
function page(items: unknown[], current = 1, total = items.length) {
  return okResponse('list-id', { items, page: current, total, page_size: 50, total_pages: Math.ceil(total / 50) });
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('parseGrainColumns & validateGrainColumns', () => {
  it.each([
    ['', null, false, '列名不能为空或重复'],
    ['   ', null, false, '列名不能为空或重复'],
    ['order_no, ', null, false, '列名不能为空或重复'],
    ['order_no, order_no', null, false, '列名不能为空或重复'],
    ['order_no, client_os', null, true, null],
    ['order_no, missing_col', new Set(['order_no', 'client_os']), false, '未知物理列：missing_col'],
    ['order_no, client_os', new Set(['order_no', 'client_os']), true, null],
  ])('validates %j against %o', (raw, available, ok, error) => {
    const res = validateGrainColumns(parseGrainColumns(raw), available);
    expect(res).toEqual({ ok, error });
  });
});

describe('isValidGrainPage & isValidGrainResult', () => {
  it.each([
    ['valid page', { items: [orders], page: 1, page_size: 50, total: 1, total_pages: 1 }, true],
    ['missing raw_grain_candidates', { items: [{ ...orders, raw_grain_candidates: undefined }], page: 1, page_size: 50, total: 1, total_pages: 1 }, false],
    ['non-scalar version object', { items: [{ ...orders, state: 'CONFIRMED', version: { bad: 1 } }], page: 1, page_size: 50, total: 1, total_pages: 1 }, false],
    ['non-scalar declaration_id object', { items: [{ ...orders, state: 'CONFIRMED', declaration_id: {} }], page: 1, page_size: 50, total: 1, total_pages: 1 }, false],
  ])('page validation: %s', (_label, payload, expected) => {
    expect(isValidGrainPage(payload)).toBe(expected);
  });

  it.each([
    ['valid result', { table_fqn: orders.table_fqn, state: 'CONFIRMED', version: 1, declaration_id: 'd1' }, true],
    ['null item', null, false],
    ['missing table_fqn', { state: 'CONFIRMED' }, false],
    ['non-scalar error_code', { table_fqn: orders.table_fqn, error_code: { bad: true } }, false],
  ])('result validation: %s', (_label, payload, expected) => {
    expect(isValidGrainResult(payload)).toBe(expected);
  });
});

it('opens grain management on demand and protects native grain', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(okResponse('tree', { project_id: 'proj_dw', total_tables: 0 }))
    .mockResolvedValueOnce(page([{ ...orders, raw_grain_candidates: ['order_no'] }]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBWarehousePanel project={project} />);
  await screen.findByTestId('zone-b-catalog-empty');
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole('button', { name: '粒度管理' }));
  await screen.findByText('B1 原生粒度（只读不可覆盖）');
  expect(fetch.mock.calls[1][0]).toBe('/api/v1/knowledge/proj_dw/zone-b/grain-declarations?page=1&page_size=50');
  expect(screen.queryByRole('button', { name: /确认/ })).toBeNull();
});

const confirmed = { ...orders, state: 'CONFIRMED', columns: ['order_no'], version: 3, declaration_id: 'decl-3' };
const revokedRow = { ...orders, state: 'REVOKED', columns: [], version: 3, declaration_id: 'decl-3' };
const damaged = { ...orders, state: 'INVALID', columns: [], version: 3, declaration_id: 'decl-bad' };
const other = { ...orders, table_fqn: 'hive.air_dw.refunds', table_name: 'refunds', schema_core_hash: 'other' };
const identity = { table_fqn: orders.table_fqn, batch_id: 'dtb_batch_2', scope_hash: 'scope', schema_core_hash: 'core' };
const button = (name: string) => screen.getByRole('button', { name });
function change(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

it('recovers a damaged confirmed declaration via real backend INVALID -> reject -> manual revoke -> filter switch -> INVALID readback -> reconfirm', async () => {
  const pendingConfirm = deferredResponse();
  const reconfirmed = {
    ...orders,
    state: 'CONFIRMED',
    columns: ['order_no', 'client_os'],
    version: 4,
    declaration_id: 'decl-4',
  };
  const fetch = vi.fn()
    .mockResolvedValueOnce(page([damaged]))
    .mockResolvedValueOnce(okResponse('reject-bad', { items: [{ table_fqn: orders.table_fqn, error_code: 'GRAIN_DECLARATION_INVALID' }] }))
    .mockResolvedValueOnce(page([damaged]))
    .mockResolvedValueOnce(okResponse('revoke-bad', { items: [{ table_fqn: orders.table_fqn, state: 'REVOKED', declaration_id: 'decl-bad', version: 3 }] }))
    // Real backend grain.py:292-302 still reports state=INVALID with same decl-bad because grain_columns_json stays corrupt.
    .mockResolvedValueOnce(page([damaged]))
    // Reload after filter switch also returns the same INVALID decl-bad; revoked state must persist.
    .mockResolvedValueOnce(page([damaged]))
    .mockReturnValueOnce(pendingConfirm.promise)
    .mockResolvedValueOnce(page([reconfirmed]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBGrainPanel project={project} />);
  await screen.findByText(/声明已损坏，SQL 资格已关闭/);
  expect(screen.getByText(/仅作静态推断建议，未确认不生效，且不能替代 JOIN 唯一性证明/)).toBeTruthy();

  const submit = button('重新确认');
  for (const input of ['', '  ', 'order_no, ', 'order_no, order_no']) {
    change('粒度列', input);
    expect(submit).toBeDisabled();
  }
  fireEvent.click(button('采用建议 order_no'));
  expect(screen.getByLabelText('粒度列')).toHaveValue('order_no');
  fireEvent.click(submit);

  // Real backend rejects direct confirm on damaged CONFIRMED declaration.
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('GRAIN_DECLARATION_INVALID');
  expect(alert).toHaveTextContent('请先人工撤销后再重新确认');

  // Maintainer explicitly revokes the damaged declaration with a reason.
  fireEvent.click(await screen.findByRole('button', { name: '撤销损坏声明' }));
  expect(screen.getByLabelText('撤销理由')).toHaveFocus();
  change('撤销理由', '声明校验损坏，人工撤销重建');
  fireEvent.click(button('确认撤销'));

  // After real INVALID readback with the same decl-bad, revoke button is replaced by reconfirm guidance.
  await screen.findByText(/损坏声明（decl-bad）已人工撤销，请直接填写新粒度列并点击「重新确认」完成恢复/);
  expect(screen.queryByRole('button', { name: '撤销损坏声明' })).toBeNull();
  expect(JSON.parse(fetch.mock.calls[3][1].body)).toEqual({
    action: 'revoke',
    expected_batch_id: 'dtb_batch_2',
    items: [{ ...identity, declaration_id: 'decl-bad', reason: '声明校验损坏，人工撤销重建' }],
  });

  // Changing filter must NOT resurrect the already-revoked button for the same decl-bad.
  change('库名', 'air_dw');
  await screen.findByText(/损坏声明（decl-bad）已人工撤销，请直接填写新粒度列并点击「重新确认」完成恢复/);
  expect(screen.queryByRole('button', { name: '撤销损坏声明' })).toBeNull();

  // Now reconfirming succeeds (version 4 with both submitted columns) and double-click is guarded by sync ref lock.
  change('粒度列', 'order_no, client_os ');
  const reconfirmBtn = button('重新确认');
  act(() => { reconfirmBtn.click(); reconfirmBtn.click(); });
  expect(fetch).toHaveBeenCalledTimes(7);
  expect(JSON.parse(fetch.mock.calls[6][1].body)).toEqual({
    action: 'confirm',
    expected_batch_id: 'dtb_batch_2',
    items: [{ ...identity, columns: ['order_no', 'client_os'] }],
  });
  pendingConfirm.resolve(okResponse('write-id', { items: [reconfirmed] }));
  const confirmedLine = await screen.findByText(/已确认人工粒度证明.*版本 4.*decl-4/);
  expect(confirmedLine).toHaveTextContent('order_no, client_os');
});

it('disables returning to catalog while a grain write is in flight and restores focus and scrollTop after return', async () => {
  const pendingWrite = deferredResponse();
  const table = {
    ...orders, catalog_name: 'hive', query_policy: 'queryable', project_id: 'proj_dw', b1_sha256: 'abc',
    columns: [{ column_name: 'order_no', data_type: 'string', nullable: false, is_partition: false }],
  };
  const tree = {
    project_id: 'proj_dw', batch_id: orders.batch_id, total_tables: 1,
    catalogs: [{ catalog_name: 'hive', databases: [{ database_name: 'air_dw', tables: [table] }] }],
  };
  const fetch = vi.fn()
    .mockResolvedValueOnce(okResponse('tree', tree))
    .mockResolvedValueOnce(okResponse('detail', table))
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(page([orders]))
    .mockReturnValueOnce(pendingWrite.promise)
    .mockResolvedValueOnce(page([confirmed]))
    .mockResolvedValueOnce(page([confirmed]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBWarehousePanel project={project} />);
  await screen.findByText('查看本表粒度');
  const treePanel = screen.getByTestId('zone-b-catalog-tree');
  const scrollBox = treePanel.querySelector('.overflow-y-auto') as HTMLDivElement;
  expect(scrollBox).toBeTruthy();
  scrollBox.scrollTop = 180;

  fireEvent.click(button('粒度管理'));
  await screen.findByText(orders.table_fqn);

  fireEvent.click(button('采用建议 order_no'));
  fireEvent.click(button('确认粒度'));

  const backDisabled = button('提交中，请稍候…');
  expect(backDisabled).toBeDisabled();
  fireEvent.click(backDisabled);
  expect(screen.getByText('正在提交粒度声明…')).toBeTruthy();

  pendingWrite.resolve(okResponse('write-ok', { items: [confirmed] }));
  await screen.findByText(/已成功处理 1 表.*write-ok/);
  const backEnabled = await screen.findByRole('button', { name: '返回数仓目录' });
  expect(backEnabled).not.toBeDisabled();
  fireEvent.click(backEnabled);
  await screen.findByText('查看本表粒度');
  const restoredScrollBox = screen.getByTestId('zone-b-catalog-tree').querySelector('.overflow-y-auto') as HTMLDivElement;
  expect(restoredScrollBox.scrollTop).toBe(180);
  expect(button('粒度管理')).toHaveFocus();
});

it.each([true, false])('submits only the previewed group or its checked subset (whole=%s)', async whole => {
  const third = { ...orders, table_fqn: 'hive.air_dw.items', inferred_grain_candidates: [['order_no', 'item_id']] };
  const raw = { ...orders, table_fqn: 'hive.air_dw.native', raw_grain_candidates: ['order_no'] };
  const fetch = vi.fn().mockResolvedValueOnce(page([orders, other, third, raw, { ...confirmed, table_fqn: 'hive.air_dw.done' }]))
    .mockResolvedValueOnce(okResponse('partial-id', { items: [
      ...(whole ? [confirmed] : []), { table_fqn: other.table_fqn, error_code: 'GRAIN_SNAPSHOT_CHANGED' },
    ] })).mockImplementation(async () => page([confirmed, other]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBGrainPanel project={project} />);
  fireEvent.click(await screen.findByText('按相同候选粒度分组预览'));
  const group = within(screen.getByRole('group', { name: '候选列 order_no' }));
  expect(group.getAllByRole('checkbox')).toHaveLength(2);
  if (!whole) fireEvent.click(group.getByLabelText(other.table_fqn));
  fireEvent.click(group.getByRole('button', { name: whole ? '整组确认（2）' : '确认勾选（1）' }));
  const items = JSON.parse(fetch.mock.calls[1][1].body).items;
  expect(items).toEqual([...(whole ? [{ ...identity, columns: ['order_no'] }] : []),
    { ...identity, table_fqn: other.table_fqn, schema_core_hash: 'other', columns: ['order_no'] }]);
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('partial-id');
  expect(alert).toHaveTextContent('hive.air_dw.refunds · GRAIN_SNAPSHOT_CHANGED');
  expect(screen.queryByText(/已成功处理/)).toBeNull();
  fireEvent.click(button('刷新列表'));
  await screen.findByText(/已确认人工粒度证明/);
  expect(screen.getByRole('alert')).toHaveTextContent('partial-id');
});

function failure(status: number, code?: string) {
  return jsonResponse({ code: code ?? (status === 409 ? 'GRAIN_BATCH_UNAVAILABLE' : 'ACCESS_DENIED'),
    message: code === 'PROJECT_ARCHIVED' ? '归档项目不可管理粒度' : '无法读取声明', request_id: 'failed-id' }, status);
}

it.each([401, 403, 409])('shows HTTP %i with request id, clears denied data and retries via GET', async status => {
  const unauthorized = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(page([orders])).mockResolvedValueOnce(failure(status))
    .mockResolvedValueOnce(page([other]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBGrainPanel project={project} onUnauthorized={unauthorized} />);
  fireEvent.click(await screen.findByText('采用建议 order_no'));
  fireEvent.click(button('确认粒度'));
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent(`HTTP ${status}`);
  expect(alert).toHaveTextContent('failed-id');
  if (status === 409) expect(alert).toHaveTextContent('GRAIN_BATCH_UNAVAILABLE');
  expect(screen.queryByText(orders.table_fqn)).toBeNull();
  expect(unauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
  fireEvent.click(button('重试加载'));
  await screen.findByText(other.table_fqn);
  expect(fetch.mock.calls[2][1].method).toBe('GET');
});

it('handles archived projects without doomed GET and handles live 409 PROJECT_ARCHIVED without useless retry', async () => {
  const archivedFetch = vi.fn();
  vi.stubGlobal('fetch', archivedFetch);
  const { unmount } = render(<ZoneBGrainPanel project={{ ...project, status: 'archived' }} />);
  screen.getByText(/项目已归档，当前仅支持在数仓目录只读查看快照/);
  expect(archivedFetch).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: /确认|撤销|分组|建议|重试/ })).toBeNull();
  unmount();

  const liveArchiveFetch = vi.fn()
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(failure(409, 'PROJECT_ARCHIVED'));
  vi.stubGlobal('fetch', liveArchiveFetch);
  render(<ZoneBGrainPanel project={project} />);
  fireEvent.click(await screen.findByText('采用建议 order_no'));
  fireEvent.click(button('确认粒度'));
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('PROJECT_ARCHIVED');
  expect(alert).toHaveTextContent('failed-id');
  expect(screen.queryByRole('button', { name: '重试加载' })).toBeNull();
  expect(screen.queryByRole('button', { name: /确认/ })).toBeNull();
});

it('aborts older searches, resets pagination and ignores a late unauthorized response after switching projects', async () => {
  const late = deferredResponse();
  const oldProject = deferredResponse();
  const unauthorized = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(page([orders], 1, 51)).mockReturnValueOnce(late.promise)
    .mockResolvedValueOnce(page([other])).mockResolvedValueOnce(page([other])).mockReturnValueOnce(oldProject.promise)
    .mockResolvedValueOnce(page([confirmed]));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(<ZoneBGrainPanel project={project} onUnauthorized={unauthorized} />);
  await screen.findByText(orders.table_fqn);
  fireEvent.click(button('下一页'));
  expect(fetch.mock.calls[1][0]).toContain('page=2');
  change('库名', 'air_dw');
  await screen.findByText(other.table_fqn);
  expect(fetch.mock.calls[1][1].signal.aborted).toBe(true);
  await act(async () => late.resolve(page([orders], 2, 51)));
  expect(screen.queryByText(orders.table_fqn)).toBeNull();
  change('表名', 'a&b');
  await screen.findByText(other.table_fqn);
  change('粒度状态', 'INVALID');
  const params = new URL(fetch.mock.calls[4][0], 'https://local.test').searchParams;
  expect(Object.fromEntries(params)).toEqual({ database: 'air_dw', table_name: 'a&b', state: 'INVALID', page: '1', page_size: '50' });
  rerender(<ZoneBGrainPanel project={catalogWarehouse('next/id')} onUnauthorized={unauthorized} />);
  expect(fetch.mock.calls[4][1].signal.aborted).toBe(true);
  expect(fetch.mock.calls[5][0]).toContain('/next%2Fid/zone-b/grain-declarations?page=1');
  await act(async () => oldProject.resolve(failure(401)));
  await screen.findByText(/已确认人工粒度证明/);
  expect(unauthorized).not.toHaveBeenCalled();
  expect(screen.getByLabelText('库名')).toHaveValue('');
});

it('keeps individual conflicts and missing receipts visible after reloading', async () => {
  const codes = ['GRAIN_B1_CONFLICT', 'GRAIN_COLUMNS_INVALID', 'GRAIN_DUPLICATE_TABLE', 'GRAIN_REVOKE_INVALID'];
  const tables = [...codes, 'missing'].map((_, i) => ({ ...orders, table_fqn: `hive.air_dw.t${i}` }));
  const fetch = vi.fn().mockResolvedValueOnce(page(tables)).mockResolvedValueOnce(okResponse('mixed', {
    items: codes.map((error_code, i) => ({ table_fqn: tables[i].table_fqn, error_code })),
  })).mockResolvedValueOnce(page([]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBGrainPanel project={project} />);
  fireEvent.click(await screen.findByText('按相同候选粒度分组预览'));
  fireEvent.click(button('整组确认（5）'));
  await screen.findByText(/暂无匹配表/);
  const alert = screen.getByRole('alert');
  codes.forEach((code, i) => expect(alert).toHaveTextContent(`hive.air_dw.t${i} · ${code}`));
  expect(alert).toHaveTextContent('hive.air_dw.t4 · 未收到有效回执');
});

it('clears typed column draft when server reports GRAIN_SNAPSHOT_CHANGED while keeping alert', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(okResponse('stale-id', { items: [{ table_fqn: orders.table_fqn, error_code: 'GRAIN_SNAPSHOT_CHANGED' }] }))
    .mockResolvedValueOnce(page([orders]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBGrainPanel project={project} />);
  await screen.findByText(orders.table_fqn);
  change('粒度列', 'order_no, stale_col');
  expect(screen.getByLabelText('粒度列')).toHaveValue('order_no, stale_col');
  fireEvent.click(button('确认粒度'));
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('GRAIN_SNAPSHOT_CHANGED');
  expect(alert).toHaveTextContent('stale-id');
  expect(await screen.findByLabelText('粒度列')).toHaveValue('');
});

it('rejects malformed grain GET and POST payloads and unknown write outcomes without allowing duplicate submit', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(okResponse('bad-get', {
      items: [{ ...orders, state: 'CONFIRMED', version: { nested: true } }],
      page: 1, page_size: 50, total: 1, total_pages: 1,
    }))
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(okResponse('bad-post', { items: [null] }))
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(new Response('not-json', { status: 200, headers: { 'Content-Type': 'text/plain', 'X-Request-Id': 'bad-envelope' } }))
    .mockResolvedValueOnce(page([orders]))
    .mockRejectedValueOnce(new TypeError('Failed to fetch'));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBGrainPanel project={project} />);
  const getAlert = await screen.findByRole('alert');
  expect(getAlert).toHaveTextContent('bad-get');
  expect(getAlert).toHaveTextContent('粒度声明响应不完整');

  // 1) HTTP 200 with malformed items: [null]
  fireEvent.click(button('重试加载'));
  fireEvent.click(await screen.findByText('采用建议 order_no'));
  fireEvent.click(button('确认粒度'));
  const postAlert = await screen.findByRole('alert');
  expect(postAlert).toHaveTextContent('bad-post');
  expect(postAlert).toHaveTextContent('写入结果未知，请重新加载核对');
  expect(screen.queryByRole('button', { name: '确认粒度' })).toBeNull();

  // 2) HTTP 200 with non-JSON / invalid envelope (INVALID_RESPONSE)
  fireEvent.click(button('重试加载'));
  fireEvent.click(await screen.findByText('采用建议 order_no'));
  fireEvent.click(button('确认粒度'));
  const envelopeAlert = await screen.findByRole('alert');
  expect(envelopeAlert).toHaveTextContent('INVALID_RESPONSE');
  expect(envelopeAlert).toHaveTextContent('写入结果未知，请重新加载核对');
  expect(screen.queryByRole('button', { name: '确认粒度' })).toBeNull();

  // 3) Network error during POST (NETWORK_ERROR)
  fireEvent.click(button('重试加载'));
  fireEvent.click(await screen.findByText('采用建议 order_no'));
  fireEvent.click(button('确认粒度'));
  const netAlert = await screen.findByRole('alert');
  expect(netAlert).toHaveTextContent('NETWORK_ERROR');
  expect(netAlert).toHaveTextContent('写入结果未知，请重新加载核对');
  expect(screen.queryByRole('button', { name: '确认粒度' })).toBeNull();
});

it('exits single-table grain view on 403 without remounting or firing a full-table GET', async () => {
  const table = {
    ...orders, catalog_name: 'hive', query_policy: 'queryable', project_id: 'proj_dw', b1_sha256: 'abc',
    columns: [{ column_name: 'order_no', data_type: 'string', nullable: false, is_partition: false }],
  };
  const tree = { project_id: 'proj_dw', batch_id: orders.batch_id, total_tables: 1,
    catalogs: [{ catalog_name: 'hive', databases: [{ database_name: 'air_dw', tables: [table] }] }] };
  const fetch = vi.fn()
    .mockResolvedValueOnce(okResponse('tree', tree))
    .mockResolvedValueOnce(okResponse('detail', table))
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(jsonResponse({ code: 'ACCESS_DENIED', message: '无权访问粒度', request_id: 'deny-single' }, 403));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBWarehousePanel project={project} />);
  fireEvent.click(await screen.findByText('查看本表粒度'));
  await screen.findByTestId('state-forbidden');
  expect(screen.getByText(/deny-single/)).toBeTruthy();
  expect(screen.queryByText(orders.table_fqn)).toBeNull();
  // Catalog, detail, badge and explicit single-table GET. Zero fallback full-table GET.
  expect(fetch).toHaveBeenCalledTimes(4);
});

it('invokes onDenied and clears warehouse data on non-JSON 403 write response', async () => {
  const table = {
    ...orders, catalog_name: 'hive', query_policy: 'queryable', project_id: 'proj_dw', b1_sha256: 'abc',
    columns: [{ column_name: 'order_no', data_type: 'string', nullable: false, is_partition: false }],
  };
  const tree = { project_id: 'proj_dw', batch_id: orders.batch_id, total_tables: 1,
    catalogs: [{ catalog_name: 'hive', databases: [{ database_name: 'air_dw', tables: [table] }] }] };
  const fetch = vi.fn()
    .mockResolvedValueOnce(okResponse('tree', tree))
    .mockResolvedValueOnce(okResponse('detail', table))
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(new Response('<html>403 Forbidden</html>', { status: 403, headers: { 'Content-Type': 'text/html', 'X-Request-Id': 'gw-403' } }));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBWarehousePanel project={project} />);
  fireEvent.click(await screen.findByText('查看本表粒度'));
  fireEvent.click(await screen.findByText('采用建议 order_no'));
  fireEvent.click(button('确认粒度'));
  await screen.findByTestId('state-forbidden');
  expect(screen.getByText(/gw-403/)).toBeTruthy();
  expect(screen.queryByText(orders.table_fqn)).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(5);
});

it('cancels an in-flight write on project change and ignores its late 401', async () => {
  const pending = deferredResponse();
  const unauthorized = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(page([orders])).mockReturnValueOnce(pending.promise)
    .mockResolvedValueOnce(page([other]));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(<ZoneBGrainPanel project={project} onUnauthorized={unauthorized} />);
  fireEvent.click(await screen.findByText('采用建议 order_no'));
  fireEvent.click(button('确认粒度'));
  rerender(<ZoneBGrainPanel project={catalogWarehouse('second')} onUnauthorized={unauthorized} />);
  expect(fetch.mock.calls[1][1].signal.aborted).toBe(true);
  await act(async () => pending.resolve(failure(401)));
  await screen.findByText(other.table_fqn);
  expect(unauthorized).not.toHaveBeenCalled();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('checks exact table, batch and known columns before displaying a single declaration', async () => {
  const table = {
    ...orders, catalog_name: 'hive', query_policy: 'queryable', project_id: 'proj_dw', b1_sha256: 'abc',
    columns: [{ column_name: 'order_no', data_type: 'string', nullable: false, is_partition: false }],
  };
  const tree = { project_id: 'proj_dw', batch_id: orders.batch_id, total_tables: 1,
    catalogs: [{ catalog_name: 'hive', databases: [{ database_name: 'air_dw', tables: [table] }] }] };
  const fetch = vi.fn().mockResolvedValueOnce(okResponse('tree', tree)).mockResolvedValueOnce(okResponse('detail', table))
    .mockResolvedValueOnce(page([orders]))
    .mockResolvedValueOnce(page([{ ...orders, table_fqn: 'other.air_dw.orders' }, { ...orders, batch_id: 'changed' }]))
    .mockResolvedValueOnce(page([other, orders]))
    .mockResolvedValueOnce(page([]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBWarehousePanel project={project} />);
  fireEvent.click(await screen.findByText('查看本表粒度'));
  expect(fetch.mock.calls[3][0]).toContain('database=air_dw&table_name=orders');
  await screen.findByText(/当前表与目录快照不匹配/);
  expect(screen.queryByText('确认粒度')).toBeNull();
  fireEvent.click(button('重试加载'));
  await screen.findByText('确认粒度');
  expect(screen.queryByText(other.table_fqn)).toBeNull();
  change('粒度列', 'missing_col');
  expect(screen.getByText('未知物理列：missing_col')).toBeTruthy();
  expect(button('确认粒度')).toBeDisabled();
  const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
  try {
    fireEvent.click(button('返回数仓目录'));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(button('查看本表粒度')).toHaveFocus();
  } finally {
    confirmSpy.mockRestore();
  }
});

it('preserves revoke reason on item failure, supports Escape cancel, and submits valid revoke', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(page([confirmed]))
    .mockResolvedValueOnce(okResponse('rev-fail', { items: [{ table_fqn: orders.table_fqn, error_code: 'GRAIN_REVOKE_INVALID' }] }))
    .mockResolvedValueOnce(page([confirmed]))
    .mockResolvedValueOnce(okResponse('rev', { items: [revokedRow] }))
    .mockResolvedValueOnce(page([revokedRow]));
  vi.stubGlobal('fetch', fetch);
  render(<ZoneBGrainPanel project={project} />);
  fireEvent.click(await screen.findByText('撤销声明'));
  screen.getByText('撤销后将即时阻断依赖该粒度证明的已发布指标取数，重新确认不会复活旧发布');
  const input = screen.getByLabelText('撤销理由');
  expect(input).toHaveFocus();
  fireEvent.keyDown(input, { key: 'Escape' });
  expect(button('撤销声明')).toHaveFocus();

  fireEvent.click(button('撤销声明'));
  change('撤销理由', '  ');
  expect(button('确认撤销')).toBeDisabled();
  change('撤销理由', ' 重新核对业务键 ');
  fireEvent.click(button('确认撤销'));

  // Failure keeps the reason draft so maintainer does not lose typed rationale.
  await screen.findByRole('alert');
  expect(await screen.findByLabelText('撤销理由')).toHaveValue(' 重新核对业务键 ');

  const revoke = button('确认撤销');
  act(() => { revoke.click(); revoke.click(); });
  await screen.findByText('确认粒度');
  expect(fetch).toHaveBeenCalledTimes(5);
  expect(JSON.parse(fetch.mock.calls[3][1].body)).toEqual({
    action: 'revoke',
    expected_batch_id: 'dtb_batch_2',
    items: [{ ...identity, declaration_id: 'decl-3', reason: '重新核对业务键' }],
  });
});
