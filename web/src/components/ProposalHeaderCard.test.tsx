import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ProposalHeaderCard } from './ProposalHeaderCard';

afterEach(cleanup);
const base = {
  title: '订单金额口径', statusLabel: '待审校', statusTone: 'amber', sourceLabel: '用户纠错',
  proposerText: '张明', reviewerText: '李华', revisionText: '第 3 版',
} as const;

it('普通提案只展示标题、主状态和元信息，不创建风险或变更说明空壳，且不占用 article 地标', () => {
  render(<ProposalHeaderCard {...base} risks={[]} updatedAtText="今天 09:00" />);
  expect(screen.queryByRole('article')).toBeNull();
  expect(screen.getByRole('heading', { name: base.title })).toBeInTheDocument();
  for (const text of ['待审校', '用户纠错', '张明', '李华', '第 3 版', '今天 09:00']) {
    expect(screen.getByText(text, { exact: false })).toBeInTheDocument();
  }
  expect(screen.queryByText(/风险提醒|变更原因|关键原始依据/)).toBeNull();
  expect(screen.queryByRole('status')).toBeNull();
});

it('展示驳回人、时间和理由，只有允许操作时才能重开', () => {
  const onReopenAndEdit = vi.fn();
  const props = { ...base, statusLabel: '已驳回', rejectedInfo: { reviewer: '李华', at: '昨天', reason: '缺少依据' }, onReopenAndEdit };
  const { rerender } = render(<ProposalHeaderCard {...props} />);
  expect(screen.getByRole('alert')).toHaveTextContent(/李华.*昨天.*缺少依据/);
  const reopen = screen.getByRole('button', { name: '重开并直接修改' });
  expect(reopen).toBeDisabled();
  rerender(<ProposalHeaderCard {...props} canReopen />);
  fireEvent.click(reopen);
  expect(onReopenAndEdit).toHaveBeenCalledOnce();
  rerender(<ProposalHeaderCard {...props} canReopen busy />);
  expect(reopen).toBeDisabled();
});

it('回溯修订显示两个版本号，允许返回，禁止提交历史版本', () => {
  const onReturnToCurrent = vi.fn();
  render(<ProposalHeaderCard {...base} isHistorical currentRevision={4} inspectedRevision={3}
    onReturnToCurrent={onReturnToCurrent} deliveryStep={{ stage: 'approved', summaryText: '等待提交', canCommit: true, onCommit: vi.fn() }} />);
  expect(screen.getByTestId('historical-revision-banner')).toHaveTextContent(/第 3 版.*第 4 版/);
  expect(screen.getByText('提交到 Git')).toBeDisabled();
  fireEvent.click(screen.getByTestId('btn-return-current-revision'));
  expect(onReturnToCurrent).toHaveBeenCalledOnce();
});

it.each([['approved', '已批准'], ['committed', '已提交'], ['building', '构建发布'], ['effective', '已生效'], ['failed', '发布异常']] as const)(
  '按真实阶段 %s 标明四步进度', (stage, label) => {
    render(<ProposalHeaderCard {...base} deliveryStep={{ stage, summaryText: '发布说明', eligibilityNotice: ' ' }} />);
    const progress = within(screen.getByRole('list', { name: '发布进度' }));
    expect(progress.getAllByRole('listitem')).toHaveLength(4);
    expect(progress.getByRole('listitem', { current: 'step' })).toHaveTextContent(label);
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
    if (stage === 'failed') expect(progress.queryByText('已生效')).toBeNull();
  },
);

it('按需显示取数提示、发布版本和提交或补记操作', () => {
  const onCommit = vi.fn(), onReconcile = vi.fn();
  const step = { summaryText: '发布说明', onCommit, onReconcile };
  const { rerender } = render(<ProposalHeaderCard {...base} deliveryStep={{ ...step, stage: 'approved', canCommit: true }} />);
  fireEvent.click(screen.getByRole('button', { name: '提交到 Git' }));
  expect(onCommit).toHaveBeenCalledOnce();
  rerender(<ProposalHeaderCard {...base} deliveryStep={{ ...step, stage: 'failed', needsReconcile: true }} />);
  expect(screen.queryByText('提交到 Git')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: /补记/ }));
  expect(onReconcile).toHaveBeenCalledOnce();
  rerender(<ProposalHeaderCard {...base} deliveryStep={{ ...step, stage: 'effective', releaseVersion: 'v24', eligibilityNotice: '仅供解释，不可取数' }} />);
  expect(screen.getByText(/v24/)).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent('仅供解释，不可取数');
});

it('展示变更原因、关键摘录、可展开的多来源明细及风险列表', () => {
  const onJumpToMoreEvidence = vi.fn();
  render(<ProposalHeaderCard {...base} summaryText="修正公式" extraSources={['制度', '手工变更']}
    keyEvidence={{ source_type: 'zone_a', excerpt: '**订单制度**', doc_id: '订单文档' }}
    totalEvidenceCount={3} onJumpToMoreEvidence={onJumpToMoreEvidence} risks={['公式变更', '影响下游指标']} />);
  for (const text of ['另有 2 个来源', '修正公式', '知识文档', '订单制度']) expect(screen.getByText(text, { exact: false })).toBeInTheDocument();
  fireEvent.click(screen.getByText(/另有 2 个来源/));
  expect(screen.getByText('制度、手工变更')).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: '查看全部 3 条依据' }));
  expect(onJumpToMoreEvidence).toHaveBeenCalledOnce();
  expect(within(screen.getByRole('status')).getAllByRole('listitem').map(li => li.textContent)).toEqual(['公式变更', '影响下游指标']);
});
