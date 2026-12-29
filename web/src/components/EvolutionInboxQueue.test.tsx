import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { InboxPage } from '../lib/distillationApi';
import { EvolutionInboxQueue } from './EvolutionInboxQueue';

const data: InboxPage = {
  matched_total: 65, snapshot_total: 43, total: 43, page: 2, page_size: 20, total_pages: 3, snapshot_id: 'frozen', outstanding_total: 5, actionable_total: 3,
  by_source: { correction: 3, gaps: 4 }, non_additive: true, truncated: false,
  items: [{ work_key: 'merged:c', case_ids: ['c','d'], case_id: 'c', proposal_id: 'a', generation: 3, priority: 'P1', next_action: 'review_proposal',
    requires_action: true, signal_count: 6, title: '订单定义', target_ref: null, source_channels: ['correction','gaps'],
    status: 'OPEN', has_conflict: false, updated_at: '2026-12-14T10:00:00Z', unique_reporters: 2 }],
};
function setup(expired = false) {
  const props = { data, filter: { page: 2, source: 'correction' }, expired, warehouse: false, busy: false,
    current: 'merged:c', buttons: new Map<string, HTMLButtonElement>(), sources: { correction: '纠错', gaps: '缺口' },
    change: vi.fn(), select: vi.fn(), refresh: vi.fn() };
  render(<EvolutionInboxQueue {...props}/>);
  return props;
}
afterEach(cleanup);

it('筛选浮层可用 Escape 关闭并还原焦点', () => {
  const { change } = setup();
  const toggle = screen.getByRole('button', {name:/筛选.*1/});
  fireEvent.click(toggle);
  fireEvent.change(screen.getByLabelText('处理范围'), { target: { value: 'waiting_system' } });
  expect(change).toHaveBeenLastCalledWith({
    source: 'correction', page: 1, view: 'waiting_system', preset: undefined, pendingMetric: undefined, updatedSince: undefined,
  });
  fireEvent.change(screen.getByLabelText('下一步'), { target: { value: 'triage' } });
  expect(change).toHaveBeenLastCalledWith({
    source: 'correction', page: 1, next_action: 'triage', preset: undefined, pendingMetric: undefined, updatedSince: undefined,
  });
  const stages = screen.getByLabelText('处理阶段') as HTMLSelectElement;
  expect(Array.from(stages.options, option => option.value)).toEqual(['', 'conflict', 'evidence', 'approval', 'delivery', 'waiting', 'published']);
  fireEvent.change(stages, {target:{value:'published'}});
  expect(change).toHaveBeenLastCalledWith({source:'correction', page:1, stage:'published'});
  fireEvent.keyDown(screen.getByLabelText('下一步'),{key:'Escape'});
  expect(toggle).toHaveFocus();
});

it('重置预设与派生条件，回到第一页', () => {
  const { change } = setup();
  fireEvent.click(screen.getByRole('button',{name:/筛选/}));
  fireEvent.click(screen.getByRole('button',{name:'重置筛选'}));
  expect(change).toHaveBeenLastCalledWith({ view: 'actionable', page: 1 });
});

it('来源不可相加，卡片保留定位和选中状态，翻页复用快照', () => {
  const { buttons, select, change } = setup();
  expect(screen.getByTestId('distill-item-a')).toHaveTextContent('合并 2 项');
  const card = screen.getByTestId('distill-item-a');
  expect(buttons.get('merged:c')).toBe(card);
  expect(card).toHaveAttribute('aria-pressed', 'true');
  expect(card).toHaveTextContent(/P1.*中优先.*核对提案/);
  fireEvent.click(card);
  expect(select).toHaveBeenCalledWith(data.items[0]);
  fireEvent.click(screen.getByText('上一页'));
  fireEvent.click(screen.getByText('下一页'));
  expect(change.mock.calls).toEqual([[{ source: 'correction', page: 1 }, true], [{ source: 'correction', page: 3 }, true]]);
});

it.each([['failed','重新提交'], ['conflict','重新审校'], ['needs_reconcile','对账恢复'], ['build_failed','重试发布构建']] as const)(
  '清楚区分总数、快照上限及交付恢复动作 %s', (problem, hint) => {
    render(<EvolutionInboxQueue data={{...data, truncated:true, matched_total:912, snapshot_total:500,
      items:[{...data.items[0], stage:'delivery', next_action:problem === 'build_failed' ? 'recover_build' : 'recover_commit', delivery_problem:problem}]}} filter={{}} buttons={new Map()}
      warehouse busy={false} expired={false} change={vi.fn()} select={vi.fn()} refresh={vi.fn()} />);
    expect(screen.getByText('待我处理 3')).toBeVisible();
    expect(screen.getByText('匹配 912')).toBeVisible();
    expect(screen.getByText('快照 500')).toBeVisible();
    expect(screen.getByText('已截断至前 500 条，请缩小筛选条件')).toBeVisible();
    expect(screen.getByTestId('distill-item-a')).toHaveTextContent(hint);
  }
);

it('等待系统的事项只显示服务端授权的下一步', () => {
  render(<EvolutionInboxQueue data={{...data, items:[{...data.items[0], delivery_problem:'build_failed', next_action:'wait_system'}]}}
    filter={{}} buttons={new Map()} warehouse busy={false} expired={false} change={vi.fn()} select={vi.fn()} refresh={vi.fn()} />);
  expect(screen.getByTestId('distill-item-a')).toHaveTextContent('构建失败 · 等待系统');
  expect(screen.getByTestId('distill-item-a')).not.toHaveTextContent('重试发布构建');
});

it('快照过期时禁用翻页并提供刷新入口', () => {
  const { refresh } = setup(true);
  expect(screen.getByRole('alert')).toHaveTextContent('五分钟快照已过期，草稿已保留。');
  expect(screen.getByText('上一页')).toBeDisabled();
  expect(screen.getByText('下一页')).toBeDisabled();
  fireEvent.click(screen.getByText('刷新列表'));
  expect(refresh).toHaveBeenCalledOnce();
});
