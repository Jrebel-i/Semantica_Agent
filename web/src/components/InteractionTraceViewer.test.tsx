import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { RECHECK_ACCESS_EVENT } from '../lib/apiClient';
import { ReviewWorkspace, useReview } from './ReviewBatch';
import { InteractionTraceBrowser, InteractionTraceViewer } from './InteractionTraceViewer';

const row = { expires_at: new Date(Date.now() + 30 * 86400000).toISOString(), source: 'external', turn_id: 'local-1', version: 1, trace_id: 't1', complete: false, completed_at: '2026-12-01T10:00:00Z' };
const web = { ...row, source: 'web', trace_id: 't2', turn_id: 'web-2', complete: true };
const page = { items: [row, web], total_pages: 2 };
const detail = { ...row, question: '订单口径', answer: '按支付时间', references_json: ['b_zone/orders', 'metric:gmv'], sql_attempts: [
  { attempt_seq: 7, sql: 'SELECT 1', status: 'executed', verified_status: 'validated', query_exec_id: 'exec-9', version: 'sql-v3' },
  { attempt_seq: 8, sql: 'SELECT 2', status: 'draft', verified_status: null },
  { attempt_seq: 9, sql: 'SELECT 3', status: 'unknown' },
] };
function reply(data: unknown, status = 200) {
  return new Response(JSON.stringify({ code: status === 200 ? 'OK' : `ERR_${status}`, message: 'test', request_id: 'req-123', data }), { status });
}
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

it('键盘打开后聚焦标题，收起后焦点返回入口', async () => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', vi.fn(async () => reply(page)));
  render(<InteractionTraceViewer standalone={false} projectId="first" />);
  await user.tab();
  expect(screen.getByRole('button', { name: '查看交互记录' })).toHaveFocus();
  await user.keyboard('{Enter}');
  expect(screen.getByRole('heading', { name: '交互记录' })).toHaveFocus();
  await user.tab();
  expect(screen.getByRole('button', { name: '收起交互记录' })).toHaveFocus();
  await user.keyboard('{Enter}');
  expect(screen.getByRole('button', { name: '查看交互记录' })).toHaveFocus();
  expect(screen.queryByRole('region', { name: '交互记录' })).toBeNull();
});

it('切换轮次后忽略迟到的旧详情，列表只更新当前轮次的完整性、时间和次数', async () => {
  const user = userEvent.setup();
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  vi.stubGlobal('fetch', vi.fn(async (path: string) => path.endsWith('/t1') ? pending :
    reply(path.endsWith('/t2') ? { ...detail, ...web, complete: false, completed_at: null, answer: '新答案' } : page)));
  render(<InteractionTraceBrowser projectId="first" />);
  const first = await screen.findByRole('button', { name: /local-1/ });
  const second = screen.getByRole('button', { name: /web-2/ });
  await user.click(first);
  await user.click(second);
  expect(await screen.findByText('新答案')).toBeVisible();
  await act(async () => finish(reply(detail)));
  expect(screen.queryByText(detail.answer)).toBeNull();
  expect(first).toHaveTextContent('次数未知');
  expect(second).toHaveTextContent(/不完整.*SQL 3 次.*进行中/);
  expect(second).not.toHaveTextContent(/新答案|SELECT/);
});

function DenySibling() {
  const { deny } = useReview();
  return <button onClick={() => deny({ code: 'FORBIDDEN', requestId: 'req-403', message: '私密信息' })}>撤权</button>;
}

it.each(['workspace', 'event'])('%s 撤权同时清空已打开的轮次和正文，保留诊断并允许重新核验', async mode => {
  const user = userEvent.setup();
  vi.stubGlobal('fetch', vi.fn(async (path: string) => reply(path.endsWith('/t1') ? detail : page)));
  render(<ReviewWorkspace projectId="first" canAlign canReadBuilds onUnauthorized={undefined}>
    <DenySibling/><InteractionTraceViewer initiallyOpen projectId="first" />
  </ReviewWorkspace>);
  await user.click(await screen.findByRole('button', { name: /local-1/ }));
  expect(await screen.findByText(detail.answer)).toBeVisible();
  if (mode === 'workspace') await user.click(screen.getByText('撤权'));
  else act(() => { window.dispatchEvent(new CustomEvent(RECHECK_ACCESS_EVENT, {
    detail: { status: 403, code: 'FORBIDDEN', requestId: 'req-403', message: '私密信息' },
  })); });
  expect(screen.getByRole('alert')).toHaveTextContent(/无权.*FORBIDDEN.*req-403/);
  expect(screen.queryByText(/私密信息|local-1|按支付时间|SELECT 1/)).toBeNull();
  await user.click(screen.getByRole('button', { name: '重新核验权限' }));
  expect(await screen.findByRole('button', { name: /local-1/ })).toHaveAttribute('aria-pressed', 'false');
  expect(screen.queryByText(detail.answer)).toBeNull();
});

it('独立浏览器收到撤权信号后取消详情请求，不回显异常诊断或迟到正文', async () => {
  const user = userEvent.setup();
  let finish!: (response: Response) => void;
  let signal: AbortSignal | null | undefined;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  vi.stubGlobal('fetch', vi.fn(async (path: string, init: RequestInit) => {
    if (!path.endsWith('/t1')) return reply(page);
    signal = init.signal;
    return pending;
  }));
  render(<InteractionTraceBrowser projectId="first" />);
  await user.click(await screen.findByRole('button', { name: /local-1/ }));
  act(() => { window.dispatchEvent(new CustomEvent(RECHECK_ACCESS_EVENT, {
    detail: { code: 'IAM_PERMISSION_DENIED', requestId: 'private data', message: detail.question },
  })); });
  expect(signal?.aborted).toBe(true);
  await act(async () => finish(reply(detail)));
  expect(screen.getByRole('alert')).toHaveTextContent(/访问权限已失效.*IAM_PERMISSION_DENIED.*未知/);
  expect(screen.queryByText(/local-1|private data|订单口径|按支付时间/)).toBeNull();
});

it.each(['timer', 'visibility', 'expired'])('%s 到期即移除已选轮次正文和 SQL', async mode => {
  vi.useFakeTimers();
  const expiry = Date.now() + (mode === 'expired' ? 0 : 30 * 86400000);
  vi.stubGlobal('fetch', vi.fn(async (path: string) => reply(path.endsWith('/t1') ?
    { ...detail, expires_at: new Date(expiry).toISOString() } : page)));
  await act(async () => { render(<InteractionTraceBrowser projectId="first" />); });
  const turn = screen.getByRole('button', { name: /local-1/ });
  await act(async () => { fireEvent.click(turn); });
  if (mode === 'timer') {
    act(() => { vi.advanceTimersByTime(expiry - Date.now() - 1); });
    expect(screen.getByText(detail.answer)).toBeVisible();
    act(() => { vi.advanceTimersByTime(1); });
  } else if (mode === 'visibility') {
    expect(screen.getByText(detail.answer)).toBeVisible();
    vi.setSystemTime(expiry);
    fireEvent(document, new Event('visibilitychange'));
  }
  expect(screen.queryByText(/按支付时间|SELECT 1/)).toBeNull();
  expect(turn).toHaveAttribute('aria-pressed', 'false');
  expect(screen.getByText('该交互记录已超过 30 天留存期并已清理')).toBeVisible();
});

it('直接显示轮次列表，键盘选择后并排核对原文、引用和每次 SQL 的两种状态', async () => {
  const user = userEvent.setup();
  const fetch = vi.fn(async (path: string) => reply(path.endsWith('/t1') ? detail : page));
  vi.stubGlobal('fetch', fetch);
  render(<InteractionTraceViewer projectId="first" />);
  const turn = await screen.findByRole('button', { name: /local-1/ });
  expect(fetch).toHaveBeenCalledTimes(1);
  turn.focus();
  await user.keyboard('{Enter}');
  expect(await screen.findByText(detail.answer)).toBeVisible();
  expect(turn).toHaveAttribute('aria-pressed', 'true');
  expect(turn).toHaveTextContent('SQL 3 次');
  for (const ref of detail.references_json) expect(screen.getByText(ref)).toBeVisible();
  const table = within(screen.getByRole('table'));
  expect(table.getByRole('columnheader', { name: /客户端/ })).toBeVisible();
  expect(table.getByRole('columnheader', { name: /服务端/ })).toBeVisible();
  expect(table.getByRole('row', { name: /SELECT 1/ })).toHaveTextContent(/7.*已执行.*校验通过.*exec-9.*sql-v3/);
  expect(table.getAllByText('未核验')).toHaveLength(2);
  await user.selectOptions(screen.getByLabelText('来源'), 'web');
  expect(screen.queryByText(detail.answer)).toBeNull();
  expect(turn).not.toBeInTheDocument();
  await user.selectOptions(screen.getByLabelText('完整性'), 'false');
  expect(screen.queryByRole('button', { name: /web-2/ })).toBeNull();
  await user.click(screen.getByText('下一页'));
  expect(fetch.mock.calls.at(-1)?.[0]).toContain('page=2');
});

it('嵌入时按需打开，区分缺失记录和未生成 SQL，翻页撤权后清空轮次', async () => {
  const user = userEvent.setup();
  const onUnauthorized = vi.fn();
  const fetch = vi.fn(async (path: string) => {
    if (path.includes('page=2')) return reply(null, 403);
    return reply(path.endsWith('/t1') ? { ...detail, answer: null, sql_attempts: null } : page);
  });
  vi.stubGlobal('fetch', fetch);
  render(<InteractionTraceViewer standalone={false} projectId="first" onUnauthorized={onUnauthorized} />);
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: '查看交互记录' }));
  await user.click(await screen.findByRole('button', { name: /local-1/ }));
  expect(await screen.findByText('记录缺失')).toBeVisible();
  expect(screen.getByText('缺失')).toBeVisible();
  expect(screen.queryByText('未生成 SQL')).toBeNull();
  await user.click(screen.getByText('下一页'));
  expect(await screen.findByRole('alert')).toHaveTextContent(/ERR_403.*req-123/);
  expect(screen.queryByText(detail.question)).toBeNull();
  expect(screen.queryByText(/local-1/)).toBeNull();
  expect(onUnauthorized).toHaveBeenCalledTimes(1);
});

it.each([401, 403, 404, 500])('详情返回 %i 时立即清除旧正文，显示错误编号并支持重试', async status => {
  const user = userEvent.setup();
  const onUnauthorized = vi.fn();
  let failed = false;
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path.endsWith('/t1')) return reply(detail);
    if (!path.endsWith('/t2')) return reply(page);
    if (failed) return reply({ ...web, references_json: [], sql_attempts: [] });
    failed = true;
    return reply(null, status);
  }));
  render(<InteractionTraceBrowser projectId="first" onUnauthorized={onUnauthorized} />);
  await user.click(await screen.findByRole('button', { name: /local-1/ }));
  expect(await screen.findByText(detail.answer)).toBeVisible();
  await user.click(screen.getByRole('button', { name: /web-2/ }));
  const banner = await screen.findByRole('alert');
  expect(banner).toHaveTextContent(`ERR_${status}`);
  expect(banner).toHaveTextContent('req-123');
  expect(screen.queryByText(detail.answer)).toBeNull();
  expect(screen.queryByText('SELECT 1')).toBeNull();
  const revoked = status === 401 || status === 403;
  expect(onUnauthorized).toHaveBeenCalledTimes(revoked ? 1 : 0);
  if (revoked) expect(screen.queryByText(/local-1/)).toBeNull();
  await user.click(within(banner).getByRole('button', { name: /重试/ }));
  if (revoked) await user.click(await screen.findByRole('button', { name: /web-2/ }));
  expect(await screen.findByText('未生成 SQL')).toBeVisible();
});

it('切项目即清空列表和正文，忽略旧项目迟到的详情', async () => {
  const user = userEvent.setup();
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  vi.stubGlobal('fetch', vi.fn(async (path: string) => path.includes('/second/') ? reply({ items: [], total_pages: 0 })
    : path.endsWith('/t2') ? pending : reply(path.endsWith('/t1') ? detail : page)));
  const view = render(<InteractionTraceBrowser projectId="first" />);
  await user.click(await screen.findByRole('button', { name: /local-1/ }));
  expect(await screen.findByText(detail.answer)).toBeVisible();
  view.rerender(<InteractionTraceBrowser projectId="second" />);
  expect(screen.queryByText(detail.answer)).toBeNull();
  expect(screen.queryByText(/local-1/)).toBeNull();
  view.rerender(<InteractionTraceBrowser projectId="first" />);
  await user.click(await screen.findByRole('button', { name: /web-2/ }));
  view.rerender(<InteractionTraceBrowser projectId="second" />);
  await act(async () => finish(reply({ ...detail, ...web })));
  expect(await screen.findByText('暂无交互记录。')).toBeVisible();
  expect(screen.queryByText(detail.question)).toBeNull();
});
