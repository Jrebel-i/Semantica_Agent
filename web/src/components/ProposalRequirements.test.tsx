import { useState } from 'react';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { ConflictRecord, PendingItemRecord } from './DistillationReviewTabs';
import { ProposalRequirements } from './ProposalRequirements';

afterEach(cleanup);
function defaults() {
  return {
    proposalId: 'p1', currentRevision: 3, personalSources: [], verdictDrafts: {}, verdictNote: '',
    onChangeVerdict: vi.fn(), onSaveVerdicts: vi.fn(), onResetVerdicts: vi.fn(), onChangeVerdictNote: vi.fn(),
    conflicts: [] as ConflictRecord[], pendingItems: [] as PendingItemRecord[], ambiguities: [], clarificationDraft: {},
  };
}

it('普通提案和已全部解决且无未保存草稿的提案不占用主栏空间（含已澄清歧义）', () => {
  const props = defaults();
  const { container, rerender } = render(<ProposalRequirements {...props} />);
  expect(container.firstChild).toBeNull();
  rerender(<ProposalRequirements {...props}
    conflicts={[{ status: 'resolved', resolution_rationale: '已核对' }]}
    pendingItems={[{ status: 'RESOLVED', resolution_note: '已核对' }, { status: 'QUARANTINED', required: false }]}
    ambiguities={[{ item_id: 'amb_1', old_field: 'amt', candidates: ['total', 'amount'], selected_candidate: 'total' }]} />);
  expect(container.firstChild).toBeNull();
});

it('只统计当前修订且校验枚举有效性，旧结果或非法结论不计入已保存', () => {
  const props = { ...defaults(), personalSources: [
    { source_id: 'raw-123', source_kind: 'mcp_correction', reporter: '李华', savedRevision: 3, savedVerdict: 'accepted' },
    { source_id: 'raw-456', claim: '仅统计支付订单', savedRevision: 2, savedVerdict: null },
    { source_id: 'raw-789', summary: '订单制度', savedRevision: 3, savedVerdict: 'unknown_enum' },
  ] };
  const { rerender } = render(<ProposalRequirements {...props} />);
  const save = screen.getByRole('button', { name: '保存核验结果' });
  expect(save).toBeDisabled();
  expect(screen.getByText('已保存 1 / 3')).toBeInTheDocument();
  const source = (id: string) => within(screen.getByTestId(`verify-source-${id}`));
  expect(source('raw-123').getByLabelText('采纳')).toBeChecked();
  expect(source('raw-456').getByText('修订已变更，请重新核验')).toBeInTheDocument();
  expect(source('raw-789').getByText('历史核验结论无效，请重新选择')).toBeInTheDocument();
  fireEvent.click(source('raw-456').getByLabelText('部分采纳'));
  expect(props.onChangeVerdict).toHaveBeenCalledWith('raw-456', 'partially_accepted');
  rerender(<ProposalRequirements {...props} verdictDrafts={{ 'raw-456': 'partially_accepted' }} />);
  expect(save).toBeDisabled();
  fireEvent.click(source('raw-789').getByLabelText('无关'));
  rerender(<ProposalRequirements {...props} verdictDrafts={{ 'raw-456': 'partially_accepted', 'raw-789': 'unrelated' }} />);
  expect(save).toBeEnabled();
  fireEvent.click(save);
  expect(props.onSaveVerdicts).toHaveBeenCalledOnce();
});

it('全部已保存时，重复结论和无关来源不算新选择', () => {
  const props = { ...defaults(), personalSources: [{ source_id: 'a', savedRevision: 3, savedVerdict: 'accepted' }] };
  const { rerender } = render(<ProposalRequirements {...props} verdictDrafts={{ a: 'accepted', b: 'rejected' }} />);
  expect(screen.getByText('保存核验结果')).toBeDisabled();
  rerender(<ProposalRequirements {...props} verdictDrafts={{ a: 'rejected' }} />);
  expect(screen.getByText('保存核验结果')).toBeEnabled();
});

it('B1：受控编辑最后一条冲突（先选已裁决再逐字填理由）不卸载输入框，保存成功后才隐藏', () => {
  const onSave = vi.fn();
  function ControlledConflict() {
    const [conflicts, setConflicts] = useState<ConflictRecord[]>([
      { conflict_id: 'tax', status: 'open', side_a: { source_ref: '财务', claim: '**含税**' }, side_b: { doc_id: '运营', claim: '不含税' } },
    ]);
    const [dirty, setDirty] = useState(false);
    return <ProposalRequirements {...defaults()} conflicts={conflicts} hasBlockingDraftChanges={dirty}
      onChangeConflict={(id, patch) => {
        setDirty(true);
        setConflicts(prev => prev.map(c => c.conflict_id === id ? { ...c, ...patch } : c));
      }}
      onSaveBlockingDraft={() => { onSave(); setDirty(false); }} />;
  }
  const { container } = render(<ControlledConflict />);
  expect(screen.getByTestId('distill-conflicts-section')).toBeVisible();
  expect(screen.getByTestId('conflict-status-tax')).toHaveTextContent('未裁决');
  expect(screen.queryByRole('article')).toBeNull();

  // Select resolved FIRST -> rationale warning shown, save disabled, input STILL mounted!
  fireEvent.change(screen.getByTestId('select-conflict-status-tax'), { target: { value: 'resolved' } });
  expect(screen.getByText('请补充裁决理由')).toBeVisible();
  expect(screen.getByRole('button', { name: '保存裁决草稿' })).toBeDisabled();

  // Type first char -> MUST NOT unmount input or button!
  const rationaleInput = screen.getByTestId('input-conflict-rationale-tax');
  fireEvent.change(rationaleInput, { target: { value: '按' } });
  expect(screen.getByTestId('input-conflict-rationale-tax')).toHaveValue('按');
  fireEvent.change(rationaleInput, { target: { value: '按财务制度执行' } });
  expect(screen.getByTestId('conflict-status-tax')).toHaveTextContent('已裁决');

  // Save enabled -> clicking saves & hides section cleanly!
  const saveBtn = screen.getByRole('button', { name: '保存裁决草稿' });
  expect(saveBtn).toBeEnabled();
  fireEvent.click(saveBtn);
  expect(onSave).toHaveBeenCalledOnce();
  expect(container.firstChild).toBeNull();
});

it('B2：必要待核验项先选已解决时保留备注输入框，补齐备注前禁止保存，补齐后可保存', () => {
  const onSave = vi.fn();
  function ControlledPending() {
    const [items, setItems] = useState<PendingItemRecord[]>([
      { item_id: 'p1', status: 'UNRESOLVED', required: true, description: '核对退票规则' },
    ]);
    const [dirty, setDirty] = useState(false);
    return <ProposalRequirements {...defaults()} pendingItems={items} hasBlockingDraftChanges={dirty}
      onChangePendingItem={(id, patch) => {
        setDirty(true);
        setItems(prev => prev.map(item => item.item_id === id ? { ...item, ...patch } : item));
      }}
      onSaveBlockingDraft={() => { onSave(); setDirty(false); }} />;
  }
  const { container } = render(<ControlledPending />);
  expect(screen.getByTestId('distill-pending-items-section')).toBeVisible();
  fireEvent.change(screen.getByTestId('select-pending-status-p1'), { target: { value: 'RESOLVED' } });
  expect(screen.getByText('请补充核对备注后再保存')).toBeVisible();
  expect(screen.getByTestId('input-pending-note-p1')).toBeVisible();
  expect(screen.getByRole('button', { name: '保存裁决草稿' })).toBeDisabled();

  fireEvent.change(screen.getByTestId('input-pending-note-p1'), { target: { value: '已与财务确认' } });
  const saveBtn = screen.getByRole('button', { name: '保存裁决草稿' });
  expect(saveBtn).toBeEnabled();
  fireEvent.click(saveBtn);
  expect(onSave).toHaveBeenCalledOnce();
  expect(container.firstChild).toBeNull();
});

it('保留双边快捷裁决、歧义容器标识及专题披露只读/忙碌禁用', () => {
  const onQuickResolveConflict = vi.fn(), onChangeClarification = vi.fn(), onChangeDisclosed = vi.fn();
  const { rerender } = render(<ProposalRequirements {...defaults()}
    onQuickResolveConflict={onQuickResolveConflict}
    onChangeClarification={onChangeClarification}
    onChangeDisclosed={onChangeDisclosed}
    conflicts={[{ conflict_id: 'c1', status: 'open', side_a: { source_ref: '财务', claim: '含税' }, side_b: { doc_id: '运营', claim: '不含税' } }]}
    ambiguities={[{ item_id: 'amb_amt', old_field: 'amt', candidates: ['total', 'amount'] }]}
    requiresDisclosure />);
  expect(screen.getByTestId('distill-ambiguity-box')).toBeVisible();
  fireEvent.click(screen.getByText('采用来源 A 口径'));
  expect(onQuickResolveConflict).toHaveBeenCalledWith('c1', 'side_a', '含税');
  fireEvent.change(screen.getByTestId('clarify-select-amb_amt'), { target: { value: 'amount' } });
  expect(onChangeClarification).toHaveBeenCalledWith('amb_amt', 'amount');
  fireEvent.click(screen.getByRole('checkbox', { name: /披露/ }));
  expect(onChangeDisclosed).toHaveBeenCalledWith(true);

  for (const mode of [{ busy: true }, { readOnly: true }]) {
    rerender(<ProposalRequirements {...defaults()} {...mode} requiresDisclosure disclosed
      personalSources={[{ source_id: 'a' }]} verdictDrafts={{ a: 'accepted' }}
      ambiguities={[{ item_id: 'x', candidates: ['a', 'b'] }]} onChangeClarification={vi.fn()} />);
    for (const role of ['checkbox', 'button', 'radio', 'textbox', 'combobox']) {
      for (const control of screen.getAllByRole(role)) expect(control).toBeDisabled();
    }
  }
});
