import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import type { DistillationProposalSummary } from '../lib/distillationApi';
import { ReviewProposalQueue, type ReviewProposalQueueProps } from './ReviewProposalQueue';

const empty = { keyword: '', source: '', layer: '', status: '' };
const proposal: DistillationProposalSummary = {
  proposal_id: 'proposal-8172', project_id: 'air', title: '机票退款口径', summary: '',
  source: 'correction', status: 'pending_review', current_revision: 1, linked_draft_id: null,
  file_paths: ['ontology/air.ontology.yaml', 'semantic_models/air_order.semantic_model.yaml',
    'mappings/air_order.mapping.yaml', 'knowledge/air/order.md'], file_count: 4,
  created_by_username: '张三', created_by_user_id: 'user-1', created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-02T10:20:00', approved_at: null, approved_by_username: null, approved_revision: null,
  rejected_at: null, rejected_by_username: null, rejected_revision: null, rejected_reason: null,
  affected_metrics: [], base_commits: {}, manifest_sha256: 'abc123', manifest_version: 'v1', evidence_sha256: 'def456',
  blocking_count: 0, unresolved_ambiguities_count: 0, open_conflicts_count: 0, unresolved_pending_count: 0,
};

function setup(overrides: Partial<ReviewProposalQueueProps> = {}) {
  const props: ReviewProposalQueueProps = {
    activeTab: 'pending', onTabChange: vi.fn(), pendingCount: 1, allCount: 3, cluesCount: null,
    items: [proposal], selectedId: null, onSelect: vi.fn(), filters: empty, onFiltersChange: vi.fn(),
    page: 1, total: 1, onPageChange: vi.fn(), loading: false, warehouse: true, ...overrides,
  };
  const view = render(<ReviewProposalQueue {...props} />);
  return { ...props, update: (next: Partial<ReviewProposalQueueProps>) => view.rerender(<ReviewProposalQueue {...props} {...next} />) };
}

it('切换审批与线索，未知数量留空，线索独立挂载', () => {
  const { update, onTabChange } = setup({ cluesSlot: <div>原始问题列表</div> });
  const tabs = within(screen.getByRole('tablist'));
  expect(tabs.getByRole('tab', { selected: true })).toHaveTextContent('待审批 1');
  expect(screen.queryByText('原始问题列表')).toBeNull();
  fireEvent.click(tabs.getByRole('tab', { name: '全部提案 3' }));
  update({ activeTab: 'all' });
  fireEvent.click(tabs.getByRole('tab', { name: '线索' }));
  update({ activeTab: 'clues', cluesCount: 0 });
  expect(tabs.getByRole('tab', { selected: true })).toHaveTextContent('线索 0');
  expect(screen.getByText('尚未成稿的原始问题与待归属线索，独立于提案审批')).toBeVisible();
  expect(screen.getByText('原始问题列表')).toBeVisible();
  expect(screen.queryByText(proposal.title)).toBeNull();
  expect(screen.queryByLabelText('提案关键词')).toBeNull();
  fireEvent.click(tabs.getByRole('tab', { name: /待审批/ }));
  expect(vi.mocked(onTabChange).mock.calls).toEqual([['all'], ['clues'], ['pending']]);
});

it('卡片显示单一审批状态、来源、分层文件数、责任链及编辑标记', () => {
  const id = proposal.proposal_id;
  const { update } = setup({ dirtyIds: new Set([id]), selectedBatchIds: new Set([id]) });
  const card = screen.getByTestId(`distill-item-${id}`);
  expect(screen.getByTestId(`distill-status-${id}`)).toHaveTextContent('待审批');
  for (const label of [proposal.title, '用户纠错', '本体 1', '语义模型 1', '映射 1', '知识专题 1',
    '张三提出 · 等待审批', '01-02 10:20', '已改未存', '已选批量']) {
    expect(within(card).getByText(label)).toBeVisible();
  }
  expect(card).not.toHaveTextContent(/proposal-8172|abc123|def456|P[0-3]|线索/);
  expect(screen.getByTestId(`distill-blocking-badge-${id}`)).toHaveClass('sr-only');
  update({ activeTab: 'all', items: [{ ...proposal, status: 'approved', approved_by_username: '王五',
    commit_status: 'evidence_only', blocking_count: 2 }] });
  expect(screen.getByTestId(`distill-status-${id}`)).toHaveTextContent('已批准');
  expect(screen.getByText('张三提出 · 王五批准')).toBeVisible();
  expect(screen.getByText('仅证据')).toBeVisible();
  expect(screen.queryByText('本体 1')).toBeNull();
  expect(screen.getByText('2 项阻塞')).not.toHaveClass('sr-only');
});

it.each([
  [['c_zone/knowledge/air/a.md', 'knowledge/air/b.md'], '知识专题 2'],
  [['other/knowledge/a.md', 'knowledge_old/b.md'], null],
])('按层级目录识别专题 %j', (paths, label) => {
  setup({ items: [{ ...proposal, file_paths: paths, file_count: paths.length }] });
  if (label) expect(screen.getByText(label)).toBeVisible();
  else expect(screen.queryByText(/知识专题/)).toBeNull();
});

it('按回车提交关键词，清空时保留其他筛选，展开后可选择专题和重置', async () => {
  const user = userEvent.setup();
  const filters = { ...empty, source: 'manual' };
  const { onFiltersChange, update } = setup({ activeTab: 'all', filters });
  const input = screen.getByLabelText('提案关键词');
  await user.type(input, ' 退款 ');
  expect(onFiltersChange).not.toHaveBeenCalled();
  await user.keyboard('{Enter}');
  expect(onFiltersChange).toHaveBeenLastCalledWith({ ...filters, keyword: '退款' });
  update({ filters: { ...filters, keyword: '退款' } });
  await user.click(screen.getByRole('button', { name: '清空搜索' }));
  expect(onFiltersChange).toHaveBeenLastCalledWith(filters);
  expect(input).toHaveValue('');
  update({ filters });
  expect(screen.queryByLabelText('提案来源')).toBeNull();
  await user.click(screen.getByRole('button', { name: /筛选.*1/ }));
  for (const [name, key, value] of [['提案层级', 'layer', 'knowledge'], ['提案来源', 'source', 'coldstart'], ['提案状态', 'status', 'approved']]) {
    await user.selectOptions(screen.getByLabelText(name), value);
    expect(onFiltersChange).toHaveBeenLastCalledWith({ ...filters, [key]: value });
  }
  await user.click(screen.getByText('重置筛选'));
  expect(onFiltersChange).toHaveBeenLastCalledWith(empty);
});

it('纯知识项目隐藏数仓层级和来源，待审批不提供状态筛选', () => {
  setup({ warehouse: false });
  fireEvent.click(screen.getByText('筛选'));
  expect(screen.getByRole('option', { name: '知识专题' })).toHaveValue('knowledge');
  expect(screen.queryByRole('option', { name: /映射|B-C 对齐|冷启动/ })).toBeNull();
  expect(screen.queryByLabelText('提案状态')).toBeNull();
});

it('注册与释放焦点引用，回传选中标识和页码', () => {
  const itemButtonRefs = new Map<string, HTMLButtonElement>();
  const { onSelect, onPageChange, update } = setup({ itemButtonRefs, total: 3, pageSize: 2 });
  const card = screen.getByTestId(`distill-item-${proposal.proposal_id}`);
  expect(itemButtonRefs.get(proposal.proposal_id)).toBe(card);
  expect(card).toHaveAttribute('aria-pressed', 'false');
  fireEvent.click(card);
  expect(onSelect).toHaveBeenCalledWith(proposal.proposal_id);
  expect(screen.getByText('上一页')).toBeDisabled();
  fireEvent.click(screen.getByText('下一页'));
  expect(onPageChange).toHaveBeenCalledWith(2);
  update({ page: 2, selectedId: proposal.proposal_id });
  expect(card).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByText('下一页')).toBeDisabled();
  fireEvent.click(screen.getByText('上一页'));
  expect(onPageChange).toHaveBeenLastCalledWith(1);
  update({ activeTab: 'clues' });
  expect(itemButtonRefs.size).toBe(0);
});

it('区分空队列、筛选无结果、加载与错误', () => {
  const { update, onFiltersChange } = setup({ items: [], total: 0 });
  expect(screen.getByText('暂无待审提案')).toBeVisible();
  expect(screen.queryByText('下一页')).toBeNull();
  update({ filters: { ...empty, keyword: '退款' } });
  fireEvent.click(screen.getByText('清空筛选'));
  expect(onFiltersChange).toHaveBeenCalledWith(empty);
  update({ loading: true });
  expect(screen.getByRole('status')).toHaveTextContent('加载');
  update({ error: <p>读取失败</p> });
  expect(screen.getByText('读取失败')).toBeVisible();
  expect(screen.queryByText('暂无待审提案')).toBeNull();
});
