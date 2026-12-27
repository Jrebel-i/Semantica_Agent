import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import type { DistillationProposalDetail } from '../lib/distillationApi';
import { InlineFinalCheck, type InlineFinalCheckProps, type InlinePreviewState } from './InlineFinalCheck';

const files = [
  { file_path: 'ontology/air.ontology.yaml', layer: 'ontology', operation: 'update', yaml_content: 'display_name: 净售票额', diff_text: '- display_name: 旧净售票额\n+ display_name: 净售票额' },
  { file_path: 'mappings/air_order.mapping.yaml', layer: 'mapping', operation: 'create', yaml_content: 'binding: sales.net_ticket_amt', diff_text: '+ binding: sales.net_ticket_amt' },
  { file_path: 'semantic_models/air_order.semantic_model.yaml', layer: 'semantic', operation: 'delete', yaml_content: '', diff_text: '- metric: air__net_sales_amt' },
].map((file, i) => ({ ...file, content_sha256: String(i + 1).repeat(64), base_commit: null, structured_doc: {}, template_version: 1 }));
const detail = { title: '净售票额', current_revision: 2, files } as DistillationProposalDetail;
const keys = files.map(file => JSON.stringify([file.file_path, file.content_sha256]));
const confirm = () => screen.getByTestId('btn-inline-confirm-approve');
const shortcut = (target: Element | Document = document) => fireEvent.keyDown(target, { key: 'Enter', ctrlKey: true });

function setup(overrides: Partial<InlineFinalCheckProps> = {}) {
  const props: InlineFinalCheckProps = {
    detail, primaryMode: 'approve_publish', primaryLabel: '批准并发布', selectedMode: 'approve_publish',
    preview: { status: 'ready', blockers: [] }, checkedFileKeys: new Set(keys),
    onToggleFile: vi.fn(), onConfirm: vi.fn(), onCancel: vi.fn(), onRetryPreview: vi.fn(), ...overrides,
  };
  const { rerender } = render(<InlineFinalCheck {...props} />);
  return { props, update: (changes: Partial<InlineFinalCheckProps>) => rerender(<InlineFinalCheck {...props} {...changes} />) };
}

it('原位展示所有完整正文与删除差异，切换视图只影响一个文件', () => {
  setup();
  expect(screen.getByRole('region', { name: '核对最终变更' })).toHaveAttribute('data-testid', 'inline-final-check');
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.getByText('核对最终变更 · 净售票额（第 2 版）')).toBeVisible();
  expect(screen.getByText('✓ 基准与摘要校验通过')).toBeVisible();
  expect(screen.queryByText(/批量预览|可合并提交组|独立证据修订/)).toBeNull();
  for (const file of files.slice(0, 2)) expect(screen.getByText(file.yaml_content)).toBeVisible();
  expect(screen.getByText('metric: air__net_sales_amt')).toBeVisible();
  expect(screen.getAllByText('变更差异')).toHaveLength(2);
  fireEvent.click(screen.getAllByText('变更差异')[0]);
  expect(screen.getByText('display_name: 旧净售票额')).toBeVisible();
  expect(screen.getByText(files[1].yaml_content)).toBeVisible();
  fireEvent.click(screen.getAllByText('完整正文')[0]);
  expect(screen.queryByText('display_name: 旧净售票额')).toBeNull();
  expect(screen.getByText(files[0].yaml_content)).toBeVisible();
  expect(screen.getByText(files[0].content_sha256)).not.toBeVisible();
  fireEvent.click(screen.getAllByText(/内容指纹/)[0]);
  expect(screen.getByText(files[0].content_sha256)).toBeVisible();
});

it('逐文件按路径和指纹核对，全部完成才允许批准或加入批量审校', () => {
  const { props, update } = setup({ checkedFileKeys: new Set(), allowBatch: true, onAddToBatch: vi.fn() });
  const batch = screen.getByRole('button', { name: '加入批量审校' });
  for (const [i, file] of files.entries()) {
    expect(confirm()).toBeDisabled();
    expect(batch).toBeDisabled();
    fireEvent.click(screen.getByLabelText(`已核对 ${file.file_path}`));
    expect(props.onToggleFile).toHaveBeenLastCalledWith(keys[i], true);
    update({ checkedFileKeys: new Set(keys.slice(0, i + 1)) });
    expect(screen.getByText(`已核对 ${i + 1} / 3 个文件`)).toBeVisible();
  }
  expect(confirm()).toHaveAttribute('data-review-confirm');
  fireEvent.click(confirm());
  fireEvent.click(batch);
  expect(props.onConfirm).toHaveBeenCalledTimes(1);
  expect(props.onAddToBatch).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getAllByRole('checkbox')[0]);
  expect(props.onToggleFile).toHaveBeenLastCalledWith(keys[0], false);
  update({ checkedFileKeys: new Set([...keys, '旧版本']) });
  expect(confirm()).toBeDisabled();
  expect(batch).toBeDisabled();
});

it.each([
  [{ ...files[0], content_sha256: '' }, '缺少内容指纹'],
  [{ ...files[1], yaml_content: '' }, '缺少完整'],
  [{ ...files[2], diff_text: '' }, '缺少删除差异'],
] as const)('缺失必要数据时即使传入已核对记录也不能批准 %s', (file, warning) => {
  setup({ detail: { ...detail, files: [file] }, checkedFileKeys: new Set([JSON.stringify([file.file_path, file.content_sha256])]) });
  expect(screen.getByRole('alert')).toHaveTextContent(warning);
  expect(screen.getByRole('checkbox')).toBeDisabled();
  expect(confirm()).toBeDisabled();
});

it('拒绝空文件列表、重复路径与单文件加入批量审校', () => {
  const { update } = setup({ detail: { ...detail, files: [] }, checkedFileKeys: new Set(), allowBatch: true, onAddToBatch: vi.fn() });
  expect(confirm()).toBeDisabled();
  const duplicate = { ...files[1], file_path: files[0].file_path };
  update({ detail: { ...detail, files: [files[0], duplicate] }, checkedFileKeys: new Set([keys[0], JSON.stringify([duplicate.file_path, duplicate.content_sha256])]) });
  expect(confirm()).toBeDisabled();
  update({ detail: { ...detail, files: [files[0]] }, checkedFileKeys: new Set([keys[0]]) });
  expect(confirm()).toBeEnabled();
  expect(screen.getByText('加入批量审校')).toBeDisabled();
});

it.each<[InlinePreviewState, string, string?]>([
  [{ status: 'idle', blockers: [] }, '等待校验'],
  [{ status: 'loading', blockers: [] }, '正在校验基准与摘要…'],
  [{ status: 'blocked', blockers: [{ kind: 'conflict', message: '基准已变化' }] }, '基准已变化'],
  [{ status: 'expired', blockers: [] }, '校验预览已过期（超过有效期），请重新校验后再批准', '重新校验'],
  [{ status: 'error', blockers: [], errorMessage: '网络异常', requestId: 'req-42' }, '网络异常', '重试校验'],
])('校验未通过时禁止确认并提示原因 %s', (preview, message, retry) => {
  const { props } = setup({ preview });
  expect(confirm()).toBeDisabled();
  shortcut();
  expect(props.onConfirm).not.toHaveBeenCalled();
  expect(screen.getByText(message)).toBeVisible();
  expect(screen.queryByText(/批量预览|可合并提交组|独立证据修订/)).toBeNull();
  if (preview.requestId) expect(screen.getByText(/req-42/)).toBeVisible();
  if (retry) {
    fireEvent.click(screen.getByRole('button', { name: retry }));
    expect(props.onRetryPreview).toHaveBeenCalledTimes(1);
  }
});

it('仅证据修订不勾选文件，校验通过后直接批准', () => {
  const { props, update } = setup({ evidenceOnly: true, checkedFileKeys: new Set(), preview: { status: 'loading', blockers: [] } });
  expect(screen.queryByRole('checkbox')).toBeNull();
  expect(screen.getByText(/本次为仅证据修订，不会改写 Git 文件内容，批准后直接触发构建发布/)).toBeVisible();
  expect(confirm()).toBeDisabled();
  update({ preview: { status: 'ready', blockers: [] } });
  fireEvent.click(confirm());
  expect(props.onConfirm).toHaveBeenCalledOnce();
});

it('只提供获准的交付方式，跟随选择更新确认文案并可返回修改', () => {
  const allowedModes = [
    { mode: 'approve_publish', label: '批准并发布' }, { mode: 'approve_handoff', label: '批准并移交' },
  ] satisfies InlineFinalCheckProps['allowedModes'];
  const { props, update } = setup({ allowedModes, onChangeMode: vi.fn() });
  expect(screen.queryByText('批准并提交')).toBeNull();
  expect(screen.queryByText('加入批量审校')).toBeNull();
  fireEvent.change(screen.getByRole('combobox', { name: '切换交付方式' }), { target: { value: 'approve_handoff' } });
  expect(props.onChangeMode).toHaveBeenCalledWith('approve_handoff');
  update({ selectedMode: 'approve_handoff' });
  expect(confirm()).toHaveAccessibleName('确认批准并移交');
  update({ allowedModes: allowedModes.slice(1) });
  expect(screen.queryByRole('combobox')).toBeNull();
  expect(confirm()).toBeDisabled();
  fireEvent.click(screen.getByText('返回继续修改'));
  expect(props.onCancel).toHaveBeenCalledOnce();
});

it('同路径同指纹进入下一修订时重新展示完整正文', () => {
  const { update } = setup();
  fireEvent.click(screen.getAllByText('变更差异')[0]);
  update({ detail: { ...detail, current_revision: 3 } });
  expect(screen.getAllByText('完整正文')[0]).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByText(files[0].yaml_content)).toBeVisible();
});

it('多个核对区同时存在时快捷键仅作用于焦点所在区域', () => {
  const first = setup();
  const second = setup();
  shortcut();
  expect(first.props.onConfirm).not.toHaveBeenCalled();
  expect(second.props.onConfirm).not.toHaveBeenCalled();
  shortcut(screen.getAllByText('完整正文')[2]);
  expect(first.props.onConfirm).not.toHaveBeenCalled();
  expect(second.props.onConfirm).toHaveBeenCalledOnce();
});

it('Ctrl+Enter 遵守输入焦点、禁用和提交中限制', () => {
  const { props, update } = setup();
  shortcut(screen.getAllByRole('checkbox')[0]);
  update({ disabled: true });
  shortcut();
  update({ submitting: true });
  shortcut();
  expect(props.onConfirm).not.toHaveBeenCalled();
  update({});
  shortcut();
  expect(props.onConfirm).toHaveBeenCalledOnce();
});
