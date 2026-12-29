import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { InteractionTraceViewer } from './InteractionTraceViewer';

afterEach(() => vi.unstubAllGlobals());

it('按需读取整轮记录，区分客户端报告、服务端核验和缺失正文，切换项目清空详情', async () => {
  const user = userEvent.setup();
  const row = { source: 'external', turn_id: 'local-1', version: 1, trace_id: 't1', complete: false };
  const fetch = vi.fn(async (url: string) => {
    const data = url.endsWith('/traces/t1') ?
      { ...row, question: '订单口径', answer: null, references_json: [], sql_attempts: [
        { sql: 'SELECT', status: 'validation_failed', verified_status: 'validation_failed' },
        { sql: 'SELECT 1', status: 'executed', verified_status: null },
      ] } :
      { items: url.includes('/first/') ? [row] : [], total_pages: 1 };
    return new Response(JSON.stringify({ code: 'OK', message: 'test', request_id: 'r', data }));
  });
  vi.stubGlobal('fetch', fetch);
  const view = render(<InteractionTraceViewer projectId="first" />);
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByText(/交互记录/));
  await user.click(await screen.findByText(/local-1/));
  expect(await screen.findByText('订单口径')).toBeVisible();
  expect(screen.getByText('缺失')).toBeVisible();
  expect(screen.getByText(/第 1 条.*服务端核实校验失败/)).toBeVisible();
  expect(screen.getByText(/第 2 条.*服务端未核实/)).toBeVisible();
  expect(screen.getByText('SELECT 1')).toBeVisible();
  view.rerender(<InteractionTraceViewer projectId="second" />);
  expect(screen.queryByText('SELECT 1')).toBeNull();
  expect(await screen.findByText('暂无交互记录。')).toBeVisible();
});
