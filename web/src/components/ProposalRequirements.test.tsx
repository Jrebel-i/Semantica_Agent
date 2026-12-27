import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ProposalRequirements } from './ProposalRequirements';

afterEach(cleanup);
function defaults() {
  return {
    proposalId: 'p1', currentRevision: 3, personalSources: [], verdictDrafts: {}, verdictNote: '',
    onChangeVerdict: vi.fn(), onSaveVerdicts: vi.fn(), onResetVerdicts: vi.fn(), onChangeVerdictNote: vi.fn(),
    conflicts: [], pendingItems: [], ambiguities: [], clarificationDraft: {},
  };
}

it('普通提案和仅有已解决事项的提案不占用主栏空间', () => {
  const props = defaults();
  const { container, rerender } = render(<ProposalRequirements {...props} />);
  expect(container.firstChild).toBeNull();
  rerender(<ProposalRequirements {...props} conflicts={[{ status: 'resolved', resolution_rationale: '已核对' }]}
    pendingItems={[{ status: 'RESOLVED' }, { status: 'QUARANTINED', required: false }]} />);
  expect(container.firstChild).toBeNull();
});

it('只统计当前修订，旧结果不预选，补齐全部来源后才可保存', () => {
  const props = { ...defaults(), personalSources: [
    { source_id: 'raw-123', source_kind: 'mcp_correction', reporter: '李华', savedRevision: 3, savedVerdict: 'accepted' },
    { source_id: 'raw-456', claim: '仅统计支付订单', savedRevision: 2, savedVerdict: null },
    { source_id: 'raw-789', summary: '订单制度', savedRevision: 2, savedVerdict: 'rejected' },
  ] };
  const { rerender } = render(<ProposalRequirements {...props} />);
  const save = screen.getByRole('button', { name: '保存核验结果' });
  expect(save).toBeDisabled();
  expect(screen.getByText('已保存 1 / 3')).toBeInTheDocument();
  expect(screen.getByText(/结构化纠错.*李华/)).toBeInTheDocument();
  const source = (id: string) => within(screen.getByTestId(`verify-source-${id}`));
  expect(source('raw-123').getByLabelText('采纳')).toBeChecked();
  expect(source('raw-456').getByText('修订已变更，请重新核验')).toBeInTheDocument();
  expect(source('raw-789').getByLabelText('不采纳')).not.toBeChecked();
  expect(source('raw-456').getAllByRole('radio')).toHaveLength(4);
  fireEvent.click(source('raw-456').getByLabelText('部分采纳'));
  expect(props.onChangeVerdict).toHaveBeenCalledWith('raw-456', 'partially_accepted');
  rerender(<ProposalRequirements {...props} verdictDrafts={{ 'raw-456': 'partially_accepted' }} />);
  expect(save).toBeDisabled();
  expect(source('raw-456').getByText('待保存')).toBeInTheDocument();
  fireEvent.click(source('raw-789').getByLabelText('无关'));
  expect(props.onChangeVerdict).toHaveBeenCalledWith('raw-789', 'unrelated');
  rerender(<ProposalRequirements {...props} verdictDrafts={{ 'raw-456': 'partially_accepted', 'raw-789': 'unrelated' }} />);
  expect(screen.getByText('已保存 1 / 3')).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('核验说明'), { target: { value: '已核对制度' } });
  expect(props.onChangeVerdictNote).toHaveBeenCalledWith('已核对制度');
  fireEvent.click(save);
  expect(props.onSaveVerdicts).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByText('重置核验'));
  expect(props.onResetVerdicts).toHaveBeenCalledOnce();
});

it('全部已保存时，重复结论和无关来源不算新选择', () => {
  const props = { ...defaults(), personalSources: [{ source_id: 'a', savedRevision: 3, savedVerdict: 'accepted' }] };
  const { rerender } = render(<ProposalRequirements {...props} verdictDrafts={{ a: 'accepted', b: 'rejected' }} />);
  expect(screen.getByText('保存核验结果')).toBeDisabled();
  rerender(<ProposalRequirements {...props} verdictDrafts={{ a: 'rejected' }} />);
  expect(screen.getByText('保存核验结果')).toBeEnabled();
});

it('并列呈现来源和原文，支持双边快捷裁决与手工理由、状态更新', () => {
  const onChangeConflict = vi.fn(), onQuickResolveConflict = vi.fn();
  render(<ProposalRequirements {...defaults()} onChangeConflict={onChangeConflict} onQuickResolveConflict={onQuickResolveConflict}
    conflicts={[
      { conflict_id: 'done', status: 'resolved', resolution_rationale: '已有制度' },
      { conflict_id: 'tax', status: 'open', side_a: { source_ref: '财务', claim: '**含税**' },
        side_b: { doc_id: '运营', claim: '不含税' }, resolution_rationale: '按适用范围' },
    ]} />);
  expect(screen.queryByTestId('conflict-card-done')).toBeNull();
  const card = within(screen.getByTestId('conflict-card-tax'));
  expect(card.getByText('含税')).toBeInTheDocument();
  expect(card.getByText('不含税')).toBeInTheDocument();
  fireEvent.click(card.getByText('采用来源 A 口径'));
  fireEvent.click(card.getByText('采用来源 B 口径'));
  expect(onQuickResolveConflict.mock.calls).toEqual([['tax', 'side_a', '按适用范围'], ['tax', 'side_b', '按适用范围']]);
  fireEvent.change(card.getByTestId('input-conflict-rationale-tax'), { target: { value: '按财务制度' } });
  fireEvent.change(card.getByTestId('select-conflict-status-tax'), { target: { value: 'resolved' } });
  expect(onChangeConflict.mock.calls).toEqual([['tax', { resolution_rationale: '按财务制度' }], ['tax', { status: 'resolved' }]]);
});

it('缺理由的裁决仍可补充和保存，全部解决后不保留草稿按钮', () => {
  const onSaveBlockingDraft = vi.fn();
  const props = { ...defaults(), onSaveBlockingDraft, hasBlockingDraftChanges: true, onChangeConflict: vi.fn() };
  const { rerender, container } = render(<ProposalRequirements {...props} conflicts={[{ conflict_id: 'x', status: 'resolved' }]} />);
  expect(screen.getByTestId('input-conflict-rationale-x')).toBeEnabled();
  fireEvent.click(screen.getByText('保存裁决草稿'));
  expect(onSaveBlockingDraft).toHaveBeenCalledOnce();
  rerender(<ProposalRequirements {...props} conflicts={[{ conflict_id: 'x', status: 'resolved', resolution_rationale: '按制度' }]} />);
  expect(container.firstChild).toBeNull();
});

it('必要核验显示中文状态与处理建议，歧义优先显示草稿选择', () => {
  const onChangePendingItem = vi.fn(), onChangeClarification = vi.fn();
  render(<ProposalRequirements {...defaults()} onChangePendingItem={onChangePendingItem} onChangeClarification={onChangeClarification}
    pendingItems={[{ item_id: 'p', status: 'BUDGET_EXHAUSTED', description: '补充依据' }, { item_id: 'done', status: 'RESOLVED' }]}
    ambiguities={[{ item_id: 'amb_amt', old_field: 'amt', candidates: ['total', 'amount'], selected_candidate: 'total' }]}
    clarificationDraft={{ amb_amt: 'amount' }} />);
  expect(screen.queryByTestId('pending-item-done')).toBeNull();
  expect(screen.getByTestId('pending-item-p')).toHaveTextContent(/预算耗尽.*缩小检索范围/);
  fireEvent.change(screen.getByTestId('input-pending-note-p'), { target: { value: '人工核对' } });
  fireEvent.change(screen.getByTestId('select-pending-status-p'), { target: { value: 'RESOLVED' } });
  expect(onChangePendingItem.mock.calls).toEqual([['p', { resolution_note: '人工核对' }], ['p', { status: 'RESOLVED' }]]);
  const select = screen.getByTestId('clarify-select-amb_amt');
  expect(select).toHaveValue('amount');
  fireEvent.change(select, { target: { value: 'total' } });
  expect(onChangeClarification).toHaveBeenCalledWith('amb_amt', 'total');
  expect(screen.queryByRole('checkbox')).toBeNull();
});

it('专题披露可单独确认，忙碌或只读时禁用所有编辑控件', () => {
  const props = { ...defaults(), requiresDisclosure: true, onChangeDisclosed: vi.fn() };
  const { rerender } = render(<ProposalRequirements {...props} />);
  fireEvent.click(screen.getByRole('checkbox', { name: /披露/ }));
  expect(props.onChangeDisclosed).toHaveBeenCalledWith(true);
  for (const mode of [{ busy: true }, { readOnly: true }]) {
    rerender(<ProposalRequirements {...props} {...mode} disclosed personalSources={[{ source_id: 'a' }]}
      verdictDrafts={{ a: 'accepted' }} ambiguities={[{ item_id: 'x' }]} onChangeClarification={vi.fn()} />);
    expect(screen.getByRole('checkbox')).toBeChecked();
    for (const role of ['checkbox', 'button', 'radio', 'textbox', 'combobox']) {
      for (const control of screen.getAllByRole(role)) expect(control).toBeDisabled();
    }
  }
});
