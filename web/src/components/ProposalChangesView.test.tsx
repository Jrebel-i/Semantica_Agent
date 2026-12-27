import { useState } from 'react';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import type { DistillationProposalDetail, ProposalFileSnapshot } from '../lib/distillationApi';
import { ProposalChangesView, type ActiveFieldEdit, type FileDraftOverlay } from './ProposalChangesView';

const anchor = { file_path: 'ontology/air.ontology.yaml', ref: 'concept:air__order', file_sha256: 'sha1' };
const row = { field: 'description', label: '业务描述', before: '旧定义', after: '订单定义', editor_target: { ...anchor, field: 'description' } };
const diff = { ...anchor, display_name: '机票订单', kind: 'concept', change: 'modified', field_diffs: [row] };
const file: ProposalFileSnapshot = {
  file_path: anchor.file_path, layer: 'ontology', operation: 'update', content_sha256: 'sha1', base_commit: 'commit1',
  template_version: 1, yaml_content: 'name: air', diff_text: '+  description: 订单定义',
  structured_doc: { ontology: [{ description: '订单定义', annotations: { semantica: { ref: anchor.ref } } }] },
};
const model = { ...file, layer: 'semantic', file_path: 'semantic_models/air_order.semantic_model.yaml', operation: 'create', diff_text: '+name: air_order' };
const mapping = { ...file, layer: 'mapping', file_path: 'mappings/air_order.mapping.yaml', operation: 'delete' };
const detail = { project_id: 'dw', proposal_id: 'a', current_revision: 1, files: [file], semantic_diff_status: 'ready',
  semantic_diffs: [diff] } as unknown as DistillationProposalDetail;

it('按层级排列锚点和卡片，点击锚点或按原文件索引定位', () => {
  const files = [mapping, file, model];
  const { rerender } = render(<ProposalChangesView detail={detail} files={files} />);
  const nav = within(screen.getByRole('navigation', { name: '本次变更文件' }));
  const buttons = nav.getAllByRole('button');
  expect(buttons.map(b => b.textContent)).toEqual(['本体修改air.ontology.yaml', '语义模型新增air_order.semantic_model.yaml', '映射删除air_order.mapping.yaml']);
  const cards = screen.getAllByRole('region');
  expect(cards.map(c => c.getAttribute('aria-label'))).toEqual([file.file_path, model.file_path, mapping.file_path]);
  cards[2].scrollIntoView = vi.fn();
  fireEvent.click(buttons[2]);
  expect(cards[2].scrollIntoView).toHaveBeenCalledWith(expect.objectContaining({ behavior: 'smooth' }));
  rerender(<ProposalChangesView detail={detail} files={files} focusFileIndex={0} />);
  expect(cards[2].scrollIntoView).toHaveBeenCalledTimes(2);
});

const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

it('默认显示匹配的业务差异，每次只展示当前文件的所选视图', () => {
  render(<ProposalChangesView detail={detail} files={[file, model]} />);
  const card = within(screen.getByRole('region', { name: file.file_path }));
  expect(card.getByText('机票订单')).toBeVisible();
  expect(card.getByText('旧定义')).toBeVisible();
  expect(card.queryByText('description: 订单定义')).toBeNull();
  expect(card.queryByText(file.yaml_content)).toBeNull();
  expect(card.getByText('commit1')).not.toBeVisible();
  fireEvent.click(card.getByText('源码差异'));
  expect(card.queryByText('机票订单')).toBeNull();
  expect(card.getByText('description: 订单定义')).toBeVisible();
  fireEvent.click(card.getByText('完整正文'));
  expect(card.queryByText('description: 订单定义')).toBeNull();
  expect(card.getByText(file.yaml_content)).toBeVisible();
  fireEvent.click(card.getByText('业务差异'));
  expect(card.getByText('机票订单')).toBeVisible();
  expect(screen.getByText('name: air_order')).toBeVisible();
});

it('业务差异不可用时明确提示并回退源码，空列表显示空态', () => {
  const { rerender } = render(<ProposalChangesView detail={{ ...detail, semantic_diff_status: 'unavailable' }} files={[file]} />);
  expect(screen.getByRole('alert')).toHaveTextContent('业务差异暂不可用，请核对源码差异或完整正文');
  expect(screen.getByText('description: 订单定义')).toBeVisible();
  expect(screen.getByText('业务差异')).toBeDisabled();
  rerender(<ProposalChangesView detail={detail} files={[]} />);
  expect(screen.getByText('当前修订未包含文件变更')).toBeVisible();
});

const target = { filePath: file.file_path, ref: anchor.ref, fieldKey: row.field, label: row.label,
  sha: file.content_sha256, beforeValue: row.before, savedAfterValue: row.after };
const active = { ...target, targetValid: true, currentText: row.after, isStructuredJson: false };

it('原位预览、恢复、应用与撤销字段修改，另一文件仍可编辑', () => {
  const start = vi.fn(), undo = vi.fn();
  function Review() {
    const [edit, setEdit] = useState<ActiveFieldEdit | null>(null);
    const [drafts, setDrafts] = useState<Record<string, FileDraftOverlay>>({});
    return <ProposalChangesView detail={detail} files={[file, model]} activeFieldEdit={edit} draftOverlays={drafts}
      onStartFieldEdit={params => { start(params); setEdit({ ...active, ...params }); }}
      onChangeFieldEditText={currentText => edit && setEdit({ ...edit, currentText })}
      onApplyFieldEdit={() => {
        if (!edit) return;
        setDrafts({ [edit.filePath]: { dirty: true, effectiveContent: `description: ${edit.currentText}`,
          fieldOverrides: { [`${edit.ref}::${edit.fieldKey}`]: edit.currentText } } });
        setEdit(null);
      }}
      onUndoFieldEdit={(...args) => { undo(...args); setDrafts({}); }} onChangeFileSource={vi.fn()} />;
  }
  render(<Review />);
  click('编辑 业务描述');
  expect(start).toHaveBeenCalledWith(target);
  const editor = screen.getByRole('textbox', { name: '编辑 业务描述' });
  expect(editor).toHaveFocus();
  expect(screen.getByRole('button', { name: '直接编辑源码' })).toBeEnabled();
  fireEvent.change(editor, { target: { value: '临时定义' } });
  expect(screen.getByText('临时定义', { selector: 'span' })).toBeVisible();
  expect(screen.getByText('旧定义')).toBeVisible();
  click('恢复原稿');
  expect(editor).toHaveValue('订单定义');
  fireEvent.change(editor, { target: { value: '新定义' } });
  click('应用到草稿');
  expect(screen.queryByRole('textbox')).toBeNull();
  expect(screen.getByText('我的修改（未保存）')).toBeVisible();
  expect(screen.getByText('新定义')).toBeVisible();
  expect(screen.getByText('已修改（未保存）')).toBeVisible();
  expect(within(screen.getByRole('navigation')).getByText('已修改')).toBeVisible();
  const card = within(screen.getByRole('region', { name: file.file_path }));
  fireEvent.click(card.getByText('完整正文'));
  expect(card.getByText('description: 新定义')).toBeVisible();
  fireEvent.click(card.getByText('业务差异'));
  click('撤销字段修改');
  expect(undo).toHaveBeenCalledWith(file.file_path, anchor.ref, row.field);
  expect(screen.getByText(row.after)).toBeVisible();
  expect(screen.queryByText('已修改（未保存）')).toBeNull();
});

it('结构化字段校验 JSON，无法定位时只能取消', () => {
  const cancel = vi.fn();
  const props = { detail, files: [file], onApplyFieldEdit: vi.fn(), onCancelFieldEdit: cancel, onChangeFieldEditText: vi.fn() };
  const json = { ...active, isStructuredJson: true, currentText: '[' };
  const { rerender } = render(<ProposalChangesView {...props} activeFieldEdit={json} />);
  expect(screen.getByText('请用合法 JSON 格式编辑')).toBeVisible();
  expect(screen.getByText('应用到草稿')).toBeDisabled();
  rerender(<ProposalChangesView {...props} activeFieldEdit={{ ...json, currentText: '[]' }} />);
  expect(screen.getByText('应用到草稿')).toBeEnabled();
  rerender(<ProposalChangesView {...props} activeFieldEdit={{ ...active, targetValid: false }} />);
  expect(screen.getByRole('alert')).toHaveTextContent('摘要不匹配或字段无法唯一定位，请切换源码视图核对');
  expect(screen.queryByRole('textbox')).toBeNull();
  click('取消');
  expect(cancel).toHaveBeenCalledOnce();
});

it.each([undefined, { ...row.editor_target, ref: 'concept:other' }, { ...row.editor_target, file_sha256: 'old' }])(
  '拒绝缺失或不一致的字段锚点 %j', editor_target => {
    const semantic_diffs = [{ ...diff, field_diffs: [{ ...row, editor_target }] }];
    render(<ProposalChangesView detail={{ ...detail, semantic_diffs }} files={[file]} onStartFieldEdit={vi.fn()} />);
    expect(screen.getByRole('button', { name: '编辑 业务描述' })).toBeDisabled();
  },
);

it('源码修改实时显示差异，解析错误保留输入，切到正文后可撤销单文件', () => {
  const change = vi.fn(), undo = vi.fn();
  function Review() {
    const [drafts, setDrafts] = useState<Record<string, FileDraftOverlay>>({});
    return <ProposalChangesView detail={detail} files={[file]} draftOverlays={drafts}
      onChangeFileSource={(path, effectiveContent) => {
        change(path, effectiveContent);
        setDrafts({ [path]: { dirty: true, effectiveContent, liveDiffText: `+${effectiveContent}`, parseError: '缺少右括号' } });
      }} onUndoFileEdit={path => { undo(path); setDrafts({}); }} />;
  }
  render(<Review />);
  click('源码差异');
  click('直接编辑源码');
  const editor = screen.getByTestId('textarea-distill-yaml');
  expect(editor).toHaveValue(file.yaml_content);
  fireEvent.change(editor, { target: { value: 'name: [' } });
  expect(change).toHaveBeenCalledWith(file.file_path, 'name: [');
  expect(screen.getByRole('alert')).toHaveTextContent('缺少右括号');
  expect(screen.getByText('含未保存修改实时差异')).toBeVisible();
  expect(screen.getByText('name: [', { selector: 'code' })).toBeVisible();
  expect(editor).toHaveValue('name: [');
  click('完整正文');
  expect(screen.queryByText('含未保存修改实时差异')).toBeNull();
  click('收起源码编辑');
  expect(screen.getByText('name: [')).toBeVisible();
  click('直接编辑源码');
  expect(screen.getByRole('textbox')).toHaveValue('name: [');
  click('撤销此文件修改');
  expect(undo).toHaveBeenCalledWith(file.file_path);
  expect(screen.getByRole('textbox')).toHaveValue(file.yaml_content);
  expect(screen.queryByRole('alert')).toBeNull();
});

it.each(['evidenceOnly', 'delete', 'readOnly'])('%s 保护所有编辑入口，包括已打开的字段', guard => {
  const snapshot = guard === 'delete' ? { ...file, operation: 'delete' } : file;
  render(<ProposalChangesView detail={detail} files={[snapshot]} evidenceOnly={guard === 'evidenceOnly'} readOnly={guard === 'readOnly'}
    activeFieldEdit={active} onStartFieldEdit={vi.fn()} onChangeFileSource={vi.fn()} onUndoFileEdit={vi.fn()} />);
  if (guard === 'evidenceOnly') {
    expect(screen.getByText('仅证据修订 · 文件正文无变更')).toBeVisible();
    expect(within(screen.getByRole('region')).getByText('原文件（无变更）')).toBeVisible();
    expect(screen.getByText(file.yaml_content)).toBeVisible();
  } else {
    if (guard === 'delete') {
      expect(screen.getByText('description: 订单定义')).toBeVisible();
      click('业务差异');
    }
    expect(screen.getByRole('button', { name: '编辑 业务描述' })).toBeDisabled();
    click('源码差异');
    expect(screen.queryByText('直接编辑源码')).toBeNull();
    click('完整正文');
  }
  expect(screen.queryByRole('textbox')).toBeNull();
  expect(screen.queryByText('直接编辑源码')).toBeNull();
  expect(screen.queryByText('撤销此文件修改')).toBeNull();
});
