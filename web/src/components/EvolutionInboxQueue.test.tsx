import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { InboxPage } from '../lib/distillationApi';
import { EvolutionInboxQueue } from './EvolutionInboxQueue';

const data: InboxPage = {
  total: 43, page: 2, page_size: 20, total_pages: 3, snapshot_id: 'frozen', outstanding_total: 5, actionable_total: 3,
  by_source: { correction: 3, gaps: 4 }, non_additive: true, truncated: false,
  items: [{ case_id: 'c', proposal_id: 'a', generation: 3, priority: 'P1', next_action: 'review_proposal',
    requires_action: true, signal_count: 6, title: '订单定义', target_ref: null, source_channels: ['correction','gaps'],
    status: 'OPEN', has_conflict: false, updated_at: '2026-12-14T10:00:00Z', unique_reporters: 2 }],
};
function setup(expired = false) {
  const props = { data, filter: { page: 2, source: 'correction' }, expired, warehouse: false, busy: false,
    current: 'case:c', buttons: new Map<string, HTMLButtonElement>(), sources: { correction: '纠错', gaps: '缺口' },
    change: vi.fn(), select: vi.fn(), refresh: vi.fn() };
  render(<EvolutionInboxQueue {...props}/>);
  return props;
}
afterEach(cleanup);

it('快速切换清除预设派生条件并回到首页，折叠时仍挂载全部筛选', () => {
  const { change } = setup();
  for (const [name, view] of [['待我处理','actionable'], ['全部','all']]) {
    fireEvent.click(screen.getByRole('button', { name }));
    expect(change).toHaveBeenLastCalledWith({
      source: 'correction', page: 1, view, preset: undefined, pendingMetric: undefined, updatedSince: undefined,
    });
  }
  const summary = screen.getByText(/更多筛选/);
  expect(summary).toHaveTextContent('1');
  expect(screen.getByLabelText('处理范围')).not.toBeVisible();
  fireEvent.click(summary);
  expect(screen.getAllByRole('combobox')).toHaveLength(6);
  fireEvent.change(screen.getByLabelText('处理范围'), { target: { value: 'waiting_system' } });
  expect(change).toHaveBeenLastCalledWith({
    source: 'correction', page: 1, view: 'waiting_system', preset: undefined, pendingMetric: undefined, updatedSince: undefined,
  });
  fireEvent.change(screen.getByLabelText('下一步'), { target: { value: 'triage' } });
  expect(change).toHaveBeenLastCalledWith({
    source: 'correction', page: 1, next_action: 'triage', preset: undefined, pendingMetric: undefined, updatedSince: undefined,
  });
});

it('B2: 选择待转正指标或本周业务纠错后点击全部会清除派生过滤条件，并提供重置按钮', () => {
  const change = vi.fn();
  render(<EvolutionInboxQueue data={data} filter={{ preset: '待转正指标', pendingMetric: true, updatedSince: 123 }}
    expired={false} warehouse={false} busy={false} buttons={new Map()} sources={{ correction: '纠错' }}
    change={change} select={vi.fn()} refresh={vi.fn()} />);
  expect(screen.getByRole('button', { name: '全部' })).toHaveAttribute('aria-pressed', 'false');
  fireEvent.click(screen.getByRole('button', { name: '全部' }));
  expect(change).toHaveBeenLastCalledWith({
    preset: undefined, pendingMetric: undefined, updatedSince: undefined, view: 'all', page: 1,
  });
  fireEvent.click(screen.getByRole('button', { name: '重置筛选' }));
  expect(change).toHaveBeenLastCalledWith({ view: 'all', page: 1 });
});

it('来源不可相加，卡片保留定位和选中状态，翻页复用快照', () => {
  const { buttons, select, change } = setup();
  fireEvent.click(screen.getByText(/不可相加/));
  expect(screen.getByText('纠错 · 3')).toBeVisible();
  const card = screen.getByTestId('distill-item-a');
  expect(buttons.get('case:c')).toBe(card);
  expect(card).toHaveAttribute('aria-pressed', 'true');
  expect(card).toHaveTextContent(/P1.*中优先.*核对提案/);
  fireEvent.click(card);
  expect(select).toHaveBeenCalledWith(data.items[0]);
  fireEvent.click(screen.getByText('上一页'));
  fireEvent.click(screen.getByText('下一页'));
  expect(change.mock.calls).toEqual([[{ source: 'correction', page: 1 }, true], [{ source: 'correction', page: 3 }, true]]);
});

it('快照过期时禁用翻页并提供刷新入口', () => {
  const { refresh } = setup(true);
  expect(screen.getByRole('alert')).toHaveTextContent('五分钟快照已过期，草稿已保留。');
  expect(screen.getByText('上一页')).toBeDisabled();
  expect(screen.getByText('下一页')).toBeDisabled();
  fireEvent.click(screen.getByText('刷新列表'));
  expect(refresh).toHaveBeenCalledOnce();
});
