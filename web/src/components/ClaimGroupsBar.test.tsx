import { useState } from 'react';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { DistillationProposalDetail, InboxRow } from '../lib/distillationApi';
import { okResponse } from '../test/httpFixtures';
import { ClaimGroupsBar } from './ClaimGroupsBar';
import { emptySide, type SideDraft } from './ReviewBatch';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
const sources = [
  { source_id: 'raw-123', signal_id: 'a', source_channel: 'correction' },
  { source_id: 'raw-456', signal_id: 'b', source_channel: 'gaps', requires_personal_verification: true },
  { source_id: 'raw-789', signal_id: 'c', source_channel: 'correction' },
  { source_id: 'raw-123', signal_id: 'a', source_channel: 'correction' },
  { source_id: 'skip', source_channel: 'correction', requires_personal_verification: false },
];
const detail: Partial<DistillationProposalDetail> = { status: 'pending_review', revision_sources: sources, evidence_items: [
  { excerpt: '**订单制度**' }, { excerpt: '{"expected_definition":"仅统计支付订单","version":"v1"}' },
] };
function setup({ stale = false, withCase = false } = {}) {
  const resolve = vi.fn(), restoreStale = vi.fn(), discardStale = vi.fn();
  const row = { case_id: 'case', generation: 3, proposal_id: 'a' } as InboxRow;
  vi.stubGlobal('fetch', vi.fn(async () => okResponse('r', { ...row,
    claim_groups: [{ claim: '包含', signal_ids: ['rule','a'], authority_signal_ids: ['rule'], unique_reporters: 1, trigger_count: 1 }],
    signals: [{ signal_id: 'rule', summary: '制度条款' }, { signal_id: 'a', summary: '甲建议' }],
  }, 'ok')));
  const denied = vi.fn();
  function Editor() {
    const [draft, setDraft] = useState(emptySide);
    return <ClaimGroupsBar projectId="dw" row={withCase ? row : undefined} detail={detail as DistillationProposalDetail} disabled={false}
      draft={draft} change={(patch: Partial<SideDraft>) => setDraft(prev => ({ ...prev, ...patch }))}
      reset={() => setDraft(emptySide)} denied={denied} done={vi.fn()} resolve={resolve}
      staleDraft={stale ? { ...emptySide, note: '旧版说明' } : undefined} restoreStale={restoreStale} discardStale={discardStale}/>;
  }
  render(<Editor/>);
  return { resolve, restoreStale, discardStale };
}

it('按来源独立选择核验结论，完成后按结论精确合并来源', () => {
  const { resolve } = setup();
  const submit = screen.getByText('提交全部个人核验');
  expect(screen.getByText('核验进度 0 / 3')).toBeVisible();
  const firstGroup = screen.getByTestId('verify-source-raw-123');
  const secondGroup = screen.getByTestId('verify-source-raw-456');
  const thirdGroup = screen.getByTestId('verify-source-raw-789');
  expect(firstGroup.querySelector('legend')).not.toHaveTextContent('raw-123');
  expect(within(firstGroup).getByText('raw-123')).not.toBeVisible();
  expect(screen.queryByTestId('verify-source-skip')).toBeNull();
  const first = within(firstGroup);
  const second = within(secondGroup);
  const third = within(thirdGroup);
  const names = [first, second, third].map(g => g.getByRole('radio', { name: '采纳' }).getAttribute('name'));
  expect(new Set(names).size).toBe(3);
  for (const name of ['采纳','部分采纳','不采纳','无关']) expect(first.getByRole('radio', { name })).toBeVisible();
  fireEvent.click(first.getByRole('radio', { name: '采纳' }));
  expect(screen.getByText('核验进度 1 / 3')).toBeVisible();
  expect(submit).toBeDisabled();
  expect(screen.getByText('记录拆分建议')).toBeDisabled();
  fireEvent.click(second.getByLabelText('部分采纳'));
  fireEvent.click(third.getByLabelText('采纳'));
  expect(first.getByRole('radio', { name: '采纳' })).toBeChecked();
  expect(second.getByRole('radio', { name: '部分采纳' })).toBeChecked();
  expect(third.getByRole('radio', { name: '采纳' })).toBeChecked();
  expect(screen.getByText('核验进度 3 / 3')).toBeVisible();
  expect(screen.getByRole('progressbar')).toHaveAttribute('value', '3');
  fireEvent.click(submit);
  expect(resolve.mock.calls).toEqual([[[
    { op: 'verify_correction', conclusion: 'accepted', source_refs: ['raw-123','raw-789'] },
    { op: 'verify_correction', conclusion: 'partially_accepted', source_refs: ['raw-456'] },
  ]]]);
  fireEvent.click(screen.getByText('重置裁决'));
  expect(screen.getByText('核验进度 0 / 3')).toBeVisible();
  expect(submit).toBeDisabled();
  expect(screen.getByText('记录拆分建议')).toBeEnabled();
});

it('区分制度和普通意见，核验标题显示业务摘要，结构化证据折叠原文', async () => {
  setup({ withCase: true });
  expect(await screen.findByText('权威制度 · 制度条款')).toBeVisible();
  expect(screen.getByText('普通意见 · 甲建议')).toBeVisible();
  expect(screen.getByText('独立 1 人 · 触发 1 次')).toBeVisible();
  expect(screen.getByRole('group', { name: '纠错 #1 · 包含 · 甲建议' })).toBeVisible();
  expect(screen.getByText('订单制度')).toBeVisible();
  expect(screen.getByText('仅统计支付订单')).toBeVisible();
  expect(screen.getByText(/expected_definition/)).not.toBeVisible();
});

it('建议与补证只记录裁决说明', () => {
  const { resolve } = setup();
  fireEvent.click(screen.getByText('记录拆分建议'));
  fireEvent.click(screen.getByText('记录补证要求'));
  expect(resolve.mock.calls).toEqual([[{ op: 'record_rationale', rationale: '拆分适用范围' }],
    [{ op: 'record_rationale', rationale: '继续补证' }]]);
});

it('旧版草稿禁止写入，仅允许恢复或舍弃', () => {
  const { restoreStale, discardStale } = setup({ stale: true });
  expect(screen.getByLabelText('裁决说明')).toBeDisabled();
  expect(screen.getByText('重置裁决')).toBeDisabled();
  expect(screen.getByText('记录补证要求')).toBeDisabled();
  for (const radio of screen.getAllByRole('radio')) expect(radio).toBeDisabled();
  fireEvent.click(screen.getByText('恢复到当前版本'));
  fireEvent.click(screen.getByText('舍弃旧版右栏草稿'));
  expect(restoreStale).toHaveBeenCalledOnce();
  expect(discardStale).toHaveBeenCalledOnce();
});

it('右栏直接显示核验进度与裁决输入，编辑说明时保留键盘焦点', () => {
  setup();
  expect(screen.getByRole('heading', { name: '立场与证据' })).toBeVisible();
  const note = screen.getByLabelText('裁决说明');
  note.focus();
  fireEvent.change(note, { target: { value: '按支付日核对' } });
  expect(note).toHaveFocus();
  expect(screen.getByRole('progressbar')).toHaveAttribute('value', '0');
  expect(screen.getByText('订单制度')).toBeVisible();
});
