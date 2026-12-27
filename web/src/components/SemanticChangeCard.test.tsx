import { useState } from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import type { DistillationProposalDetail } from '../lib/distillationApi';
import { SemanticChangeCard } from './SemanticChangeCard';
import { TargetedFieldEditor, targetedFiles, type FieldDraft } from './TargetedFieldEditor';

const anchor = { file_path: 'ontology/air.ontology.yaml', ref: 'concept:air__order', file_sha256: 'sha1' };
const row = { field: 'description', label: '业务描述', before: '旧定义', after: '订单定义', editor_target: { ...anchor, field: 'description' } };
const diff = { ...anchor, kind: 'concept', change: 'modified', display_name: '机票订单', field_diffs: [row] };
const file = {
  file_path: anchor.file_path, operation: 'update', layer: 'ontology', content_sha256: 'sha1', yaml_content: 'name: air',
  structured_doc: { ontology: [{ description: '订单定义', annotations: { semantica: { ref: anchor.ref } } }] },
};
function proposal(files = [file]) {
  return { files, semantic_diffs: [diff], semantic_diff_facts: { risk_policy_version: 2,
    items: [{ ...anchor, risk_flags: ['removed_required_filters'] }] } } as unknown as DistillationProposalDetail;
}

it.each([
  [{ risk_flags: ['removed_required_filters', 'formula_changed'] }, '高风险 · 移除必要筛选、公式变更'],
  [{ risk_level: 'L3' }, '高风险'],
])('labels business risk for %j', (risk, expected) => {
  render(<SemanticChangeCard diff={{ ...diff, ...risk }} />);
  for (const label of ['概念', '修订', '机票订单', expected]) expect(screen.getByText(label)).toBeVisible();
});

it('distinguishes failed, unverified and inapplicable checks and shows the explanation', () => {
  render(<SemanticChangeCard diff={{ equivalence_checks: {
    formula: { status: 'verified', passed: true, detail: '公式一致' }, unit: false,
    required_filters: { status: 'unverified', note: '待业务确认' }, exceptions: { status: 'not_applicable' },
  } }} />);
  for (const label of ['等价性核验', '计算公式', '通过', '公式一致', '单位', '未通过', '必要筛选', '未核验', '待业务确认', '不适用']) {
    expect(screen.getByText(label)).toBeVisible();
  }
});

it('renders both topic paragraphs and folds the fingerprints', () => {
  const before = 'a'.repeat(64), after = 'b'.repeat(64);
  render(<SemanticChangeCard diff={{ topic_sections: [{
    before_section: { text: '## 原定义', heading_path: ['口径'], content_sha256: before },
    after_section: '**新定义**', before_content_sha256: before, after_content_sha256: after,
  }] }} />);
  expect(screen.getByRole('heading', { name: '原定义' })).toBeVisible();
  expect(screen.getByText('新定义').closest('strong')).toBeVisible();
  expect(screen.getByText(before)).not.toBeVisible();
  expect(screen.getByText(after)).not.toBeVisible();
  fireEvent.click(screen.getByText('段落溯源'));
  expect(screen.getByText(after)).toBeVisible();
});

it('keeps selectable field values separate from the edit control', () => {
  const onEdit = vi.fn();
  render(<SemanticChangeCard diff={diff} onEdit={onEdit} />);
  for (const text of [row.before, row.after]) {
    const value = screen.getByText(text);
    expect(value.closest('button')).toBeNull();
    fireEvent.click(value);
  }
  expect(onEdit).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '编辑 业务描述' }));
  expect(onEdit).toHaveBeenCalledWith(row);
});

it('displays structured values and disables mismatched editor anchors', () => {
  render(<SemanticChangeCard diff={{ ...diff, field_diffs: [{ ...row, before: ['已出票'], after: { sql: 'SUM(pay_amount)', scope: '国内' },
    editor_target: { ...anchor, ref: 'concept:other' } }] }} onEdit={vi.fn()} />);
  expect(screen.getByText('已出票').closest('li')).toBeVisible();
  expect(screen.getByText('SUM(pay_amount)').closest('code')).toBeVisible();
  expect(screen.getByText('适用范围')).toBeVisible();
  expect(screen.getByRole('button', { name: '编辑 业务描述' })).toBeDisabled();
});

function Editor({ detail, save }: { detail: DistillationProposalDetail; save: () => void }) {
  const [draft, change] = useState<FieldDraft>();
  return <TargetedFieldEditor detail={detail} draft={draft} change={change} save={save} busy={false} disabled={false} />;
}

it.each([
  ['empty', '未发现业务语义变化'],
  ['unavailable', '业务差异暂不可用，请核对完整文件。'],
] as const)('keeps the %s review notice', (status, message) => {
  render(<Editor detail={{ ...proposal(), semantic_diffs: [], semantic_diff_status: status }} save={vi.fn()} />);
  expect(screen.getByText(message)).toBeVisible();
  expect(screen.queryByRole('button')).toBeNull();
});

it('loads the located field, cancels without saving and reopens the original value', () => {
  const save = vi.fn();
  render(<Editor detail={proposal()} save={save} />);
  expect(screen.getByText(/移除必要筛选/)).toBeVisible();
  expect(screen.getByText('风险策略 2')).toBeVisible();
  const edit = screen.getByRole('button', { name: '编辑 业务描述' });
  fireEvent.click(edit);
  expect(edit).toBeDisabled();
  fireEvent.change(screen.getByLabelText('目标字段'), { target: { value: '新定义' } });
  expect(screen.getByLabelText('目标字段')).toHaveValue('新定义');
  fireEvent.click(screen.getByRole('button', { name: '取消字段编辑' }));
  expect(screen.queryByLabelText('目标字段')).toBeNull();
  expect(save).not.toHaveBeenCalled();
  fireEvent.click(edit);
  expect(screen.getByLabelText('目标字段')).toHaveValue('订单定义');
  fireEvent.click(screen.getByRole('button', { name: '保存目标字段' }));
  expect(save).toHaveBeenCalledOnce();
});

it.each([
  { reason: 'stale', files: [{ ...file, content_sha256: 'sha2' }] },
  { reason: 'ambiguous', files: [file, file] },
  { reason: 'deleted', files: [{ ...file, operation: 'delete' }] },
])('blocks edits for $reason files', ({ files }) => {
  const detail = proposal(files);
  render(<Editor detail={detail} save={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: '编辑 业务描述' }));
  expect(screen.getByRole('alert')).toHaveTextContent('摘要不匹配或字段无法唯一定位');
  expect(screen.queryByLabelText('目标字段')).toBeNull();
  expect(targetedFiles(detail, { path: anchor.file_path, ref: anchor.ref, key: row.field, sha: 'sha1', text: '新定义' })).toBeUndefined();
});
