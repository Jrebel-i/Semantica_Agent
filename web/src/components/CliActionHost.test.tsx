import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { jsonResponse, okResponse } from '../test/httpFixtures';
import { ChatSessions } from './ChatSessions';
import { CliActionHost, type CliAction } from './CliActionHost';
import { isBusinessRequest, matchesPurpose } from './CliBusinessPurpose';
import { CliPlans } from './CliPlans';

const identity = { project_id: 'dw', sa_id: 'sa1', sa_name: '本地分析' };
const created_at = new Date().toISOString();
const scope = { release_id: 'r1', dialect: 'Presto' as const, expires_at: Math.floor(Date.now() / 1000) + 900 };
const businessSql = "SELECT SUM(amount) - SUM(refund) FROM dw.sales.orders WHERE dt = '2026-01-01' AND paid = 1";
const businessSqlSha = '12321ace4fc07a9c1a1679705b09e8e4360125b8f1917676aeecdf074346f7f5';
const physicalSql = 'SELECT id FROM dw.sales.orders';
const physicalSqlSha = '40db5947dbb1a8751954d3bb56f92cc3fa077ff961caa9fab6c22c25e289f8ef';
const card = { ...identity, ...scope, created_at, request_id: '1'.repeat(32), metric_name: '净销售额',
  target_refs: ['metric:net'], definition: '成交额扣除退款', formula: 'gross - refunds',
  upstream_formulas: { 'metric:gross': 'SUM(amount)' }, required_filters: ['paid = 1'],
  selected_dimensions: ['城市'], selected_segments: ['活跃客户'], sha256: 'b'.repeat(64), sql_sha256: businessSqlSha };
const plan = { ...identity, created_at, plan_id: 'v1', confirmed: false, physical_request_id: null,
  sql: businessSql,
  plan_summary: { ...scope, version: 'v1', sha256: businessSqlSha, request_type: 'business_metric',
    target_names: ['净销售额'], target_refs: card.target_refs, selected_refs: ['metric:net', 'binding:city', 'segment:active'],
    dependency_digest: 'c'.repeat(64), origin_digest: 'd'.repeat(64), physical_scope: null, mapping_commit: 'c1', batch: 'b1',
    refs: ['dataset:orders'], preview_limit: 20, row_limit: null, filters: ['paid = 1'], time_filters: ["dt = '2026-01-01'"],
    tables: ['dw.sales.orders'], partitions: ['dt'], result_target: '个人结果文件' } };
const physical = { ...scope, ...identity, request_id: 'e'.repeat(64), sql_sha256: physicalSqlSha,
  sql: physicalSql, scope: [{ table: 'dw.sales.orders', columns: ['id'] }] };
const question = { clarification_id: 'q1', revision: 2, question: '统计哪个口径？', selected_option_key: null,
  options: ['含税', '未税'].map(key => ({ key, title: key, description: '订单金额', evidence_ref: `metric:${key}` })) };
const routes = {
  clarification: ['clarifications', [question], /含税/],
  metric_purpose: ['business-requests', { items: [card] }, /确认业务目的/],
  physical_request: ['physical-requests', { items: [physical] }, /独立物理核查（未核验业务口径）/],
  query_plan: ['plans', { items: [plan] }, /仅授权此计划一次/],
} as const;
const actions = Object.keys(routes) as CliAction[];
const ok = (data: unknown) => okResponse('trace', data);
const business = '/api/v1/chat/business-requests';
const query = '?project_id=dw';

function dialog(action: CliAction, projectId = 'dw') {
  return <MemoryRouter><ChatSessions projectId={projectId} writable scope={projectId} shareId={null}
    listEnabled={false} activeEnabled={false} onUnauthorized={undefined}>
    <CliActionHost projectId={projectId} action={action} bound onClose={() => {}} />
  </ChatSessions></MemoryRouter>;
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it('checks business purpose before separately authorizing the returned SQL without executing', async () => {
  const calls: unknown[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    calls.push([url, init.body && JSON.parse(String(init.body))]);
    return ok([{ items: [card] }, plan, { ...plan, confirmed: true }][calls.length - 1]);
  });
  render(dialog('metric_purpose'));
  const first = await screen.findByText('确认业务目的');
  const view = screen.getByRole('dialog', { name: '确认 CLI 业务目的' });
  for (const value of ['净销售额', card.definition, 'Presto 公式', card.formula, 'SUM(amount)', 'paid = 1', '城市', '活跃客户', 'sa1', 'r1', '剩余']) {
    expect(view).toHaveTextContent(value);
  }
  expect(screen.queryByText(plan.sql)).toBeNull();
  fireEvent.click(first);
  const second = await screen.findByText('仅授权此计划一次');
  expect(calls).toEqual([[business + query, undefined], [`${business}/${card.request_id}/confirm${query}`, { sha256: card.sha256 }]]);
  expect(screen.getByRole('dialog', { name: '确认 CLI 取数计划' })).toHaveTextContent(plan.sql);
  expect(screen.getByText('dw.sales.orders · dt')).toBeVisible();
  fireEvent.click(second);
  expect(await screen.findByText(/已授权，请返回原 CLI 会话/)).toBeVisible();
  expect(calls).toHaveLength(3);
  expect(calls[2]).toEqual(['/api/v1/chat/plans/v1/confirm' + query, { version: 'v1', sha256: card.sql_sha256 }]);
});

it('cancels only the purpose, without physical fallback or execution', async () => {
  const fetch = vi.fn(async (_url: string, init: RequestInit) => ok(init.body ? null : { items: [card] }));
  vi.stubGlobal('fetch', fetch);
  render(dialog('metric_purpose'));
  fireEvent.click(await screen.findByText('取消请求'));
  await screen.findByText('已取消请求，未提交查询。');
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenLastCalledWith(`${business}/${card.request_id}/cancel${query}`,
    expect.objectContaining({ method: 'POST', body: JSON.stringify({ sha256: card.sha256 }) }));
  expect(screen.queryByText(/物理核查|授权此计划/)).toBeNull();
});

it.each([409, 410, 422])('reports the trace and permits a fresh read after %i', async status => {
  vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => init.body
    ? jsonResponse({ code: 'QUERY_PLAN_STALE', request_id: 'trace-conflict', message: '冲突' }, status) : ok({ items: [card] }));
  render(dialog('metric_purpose'));
  fireEvent.click(await screen.findByText('确认业务目的'));
  expect(await screen.findByRole('alert')).toHaveTextContent('request_id=trace-conflict');
  fireEvent.click(screen.getByText('重新加载'));
  expect(await screen.findByText('确认业务目的')).toBeEnabled();
});

it('blocks expired cards and a click racing the expiry timer', async () => {
  const fetch = vi.fn(async () => ok({ items: [card] }));
  vi.stubGlobal('fetch', fetch);
  render(dialog('metric_purpose'));
  const submit = await screen.findByText('确认业务目的');
  vi.spyOn(Date, 'now').mockReturnValue(card.expires_at * 1000);
  fireEvent.click(submit);
  expect(screen.getByRole('alert')).toHaveTextContent('已过期');
  expect(screen.getByText(/request_id=/)).toHaveTextContent(card.request_id);
  expect(fetch).toHaveBeenCalledTimes(1);
});

it.each([{ project_id: 'other' }, { target_refs: [] }, { selected_segments: [null] }, { sha256: '' },
  { upstream_formulas: { nested: {} } }, { dialect: 'unknown' }])('rejects malformed purpose data %#', async patch => {
  vi.stubGlobal('fetch', async () => ok({ items: [{ ...card, ...patch }] }));
  render(dialog('metric_purpose'));
  expect(await screen.findByRole('alert')).toHaveTextContent('request_id=trace');
  expect(screen.queryByText('确认业务目的')).toBeNull();
});

it.each([
  { confirmed: true },
  { sa_id: 'other' },
  { sql: 'SELECT 1' },
  { plan_summary: { ...plan.plan_summary, sha256: card.sha256 } },
  { plan_summary: { ...plan.plan_summary, expires_at: 1 } },
  { plan_summary: { ...plan.plan_summary, selected_refs: ['metric:net', 'metric:extra'] } },
  { plan_summary: { ...plan.plan_summary, selected_refs: ['metric:net', 'concept:other'] } },
])(
  'refuses a mismatched, expired, extra-metric or already authorized purpose receipt %#', async patch => {
    vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => ok(init.body ? { ...plan, ...patch } : { items: [card] }));
    render(dialog('metric_purpose'));
    fireEvent.click(await screen.findByText('确认业务目的'));
    expect(await screen.findByRole('alert')).toHaveTextContent('request_id=trace');
    expect(screen.queryByRole('dialog', { name: '确认 CLI 取数计划' })).toBeNull();
  });

it('rejects a reopened query plan list when SQL does not match its sha256 digest', async () => {
  vi.stubGlobal('fetch', async () => ok({ items: [{ ...plan, sql: 'SELECT 999' }] }));
  render(dialog('query_plan'));
  expect(await screen.findByRole('alert')).toHaveTextContent('计划信息异常');
  expect(screen.queryByText('SELECT 999')).toBeNull();
});

it('rejects a standalone CliPlans list when SQL does not match its sha256 digest', async () => {
  vi.stubGlobal('fetch', async (url: string) => ok({ items: url.includes('physical-requests') ? [] : [{ ...plan, sql: 'SELECT 999' }] }));
  render(<MemoryRouter><ChatSessions projectId="dw" writable scope="dw" shareId={null}
    listEnabled={false} activeEnabled={false} onUnauthorized={undefined}>
    <CliPlans projectId="dw" bound />
  </ChatSessions></MemoryRouter>);
  fireEvent.click(screen.getByRole('button', { name: '确认 CLI 取数' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('计划信息异常');
  expect(screen.queryByText('SELECT 999')).toBeNull();
});

it('disables back navigation synchronously while hashing and aborts if plan expires during hashing', async () => {
  const fetch = vi.fn(async (_url: string, init: RequestInit) => ok(init.body ? plan : { items: [card] }));
  vi.stubGlobal('fetch', fetch);
  render(dialog('metric_purpose'));
  fireEvent.click(await screen.findByText('确认业务目的'));
  const confirm = await screen.findByRole('button', { name: '仅授权此计划一次' });
  const back = screen.getByRole('button', { name: '返回计划列表' });
  const nowSpy = vi.spyOn(Date, 'now').mockReturnValue((scope.expires_at - 1) * 1000);
  const digest = vi.spyOn(globalThis.crypto.subtle, 'digest').mockImplementation(async () => {
    nowSpy.mockReturnValue((scope.expires_at + 1) * 1000);
    return new Uint8Array(businessSqlSha.match(/../g)!.map(b => parseInt(b, 16))).buffer;
  });
  const timers = vi.spyOn(window, 'setTimeout');
  fireEvent.click(confirm);
  expect(back).toBeDisabled();
  expect(await screen.findByText(/计划已过期/)).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(timers.mock.calls.filter(([, delay]) => (delay ?? 0) < 0)).toEqual([]);
  digest.mockRestore();
});

it.each([
  ['valid card', card, 'dw', true],
  ['wrong project', card, 'other', false],
  ['empty target_refs', { ...card, target_refs: [] }, 'dw', false],
  ['non-metric ref', { ...card, target_refs: ['concept:net'] }, 'dw', false],
  ['invalid sha256', { ...card, sha256: 'short' }, 'dw', false],
] as const)('isBusinessRequest table case: %s', (_label, input, projectId, expected) => {
  expect(isBusinessRequest(input, projectId)).toBe(expected);
});

it.each([
  ['valid plan', plan, true],
  ['already confirmed', { ...plan, confirmed: true }, false],
  ['expired receipt', { ...plan, plan_summary: { ...plan.plan_summary, expires_at: 1 } }, false],
  ['extra metric ref', { ...plan, plan_summary: { ...plan.plan_summary, selected_refs: ['metric:net', 'metric:other'] } }, false],
  ['disallowed ref kind', { ...plan, plan_summary: { ...plan.plan_summary, selected_refs: ['metric:net', 'dataset:orders'] } }, false],
  ['mismatched dialect', { ...plan, plan_summary: { ...plan.plan_summary, dialect: 'Doris' as const } }, false],
] as const)('matchesPurpose table case: %s', (_label, input, expected) => {
  const now = (scope.expires_at - 10) * 1000;
  expect(matchesPurpose(input, card, now)).toBe(expected);
});

it('restores focus to the plan row after returning from step 2 detail and reloading', async () => {
  const other = { ...plan, plan_id: 'v2', plan_summary: { ...plan.plan_summary, version: 'v2' } };
  let finish!: (response: Response) => void;
  let calls = 0;
  vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
    calls++;
    if (calls === 1) return ok({ items: [card] });
    if (init.method === 'POST') return ok(plan);
    return new Promise<Response>(resolve => { finish = resolve; });
  });
  render(dialog('metric_purpose'));
  fireEvent.click(await screen.findByText('确认业务目的'));
  const back = await screen.findByRole('button', { name: '返回计划列表' });
  fireEvent.click(back);
  await act(async () => finish(ok({ items: [plan, other] })));
  await screen.findByRole('button', { name: /v2/ });
  const row = screen.getByRole('button', { name: /v1/ });
  expect(row).toHaveFocus();
});

it.each(actions)('ignores a late %s list after switching projects', async action => {
  let finish!: (response: Response) => void;
  let signal!: AbortSignal;
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url.endsWith(query)) {
      signal = init.signal!;
      return new Promise<Response>(resolve => { finish = resolve; });
    }
    return ok(action === 'clarification' ? [] : { items: [] });
  });
  const { rerender } = render(dialog(action));
  rerender(dialog(action, 'other'));
  expect(signal.aborted).toBe(true);
  await act(async () => finish(ok(routes[action][1])));
  expect(screen.getByRole('dialog')).toHaveTextContent('当前项目 · other');
  expect(screen.queryByText(/本地分析|统计哪个口径|净销售额/)).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
});

it.each(actions)('locks %s synchronously and discards a late write on project change', async action => {
  const [path, list, button] = routes[action];
  let finish!: (response: Response) => void;
  const posts: AbortSignal[] = [];
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    if (init.method === 'POST') {
      posts.push(init.signal!);
      return new Promise<Response>(resolve => { finish = resolve; });
    }
    return ok(url.endsWith(query) ? list : action === 'clarification' ? [] : { items: [] });
  });
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(dialog(action));
  if (action === 'query_plan') fireEvent.click(await screen.findByText(/待确认/));
  const submit = await screen.findByRole('button', { name: button });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe(`/api/v1/chat/${path}${query}`);
  await act(async () => { submit.click(); submit.click(); });
  await waitFor(() => expect(posts).toHaveLength(1));
  rerender(dialog(action, 'other'));
  expect(posts[0].aborted).toBe(true);
  await act(async () => finish(jsonResponse({ code: 'CONFLICT', request_id: 'old-trace' }, 409)));
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.getByRole('dialog')).toHaveTextContent('当前项目 · other');
});
