import { useState } from 'react';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { DistillationProposalDetail, ProposalFileSnapshot } from '../lib/distillationApi';
import { fieldOverrideKey, ProposalChangesView, type ActiveFieldEdit, type FileDraftOverlay } from './ProposalChangesView';

const anchor = { file_path: 'ontology/air.ontology.yaml', ref: 'concept:air__order', file_sha256: 'sha1' };
const row = { field: 'description', label: '业务描述', before: '旧定义', after: '订单定义', editor_target: { ...anchor, field: 'description' } };
const diff = { ...anchor, display_name: '机票订单', kind: 'concept', change: 'modified', field_diffs: [row] };
const file: ProposalFileSnapshot = {
  file_path: anchor.file_path, layer: 'ontology', operation: 'update', content_sha256: 'sha1', base_commit: 'commit1',
  template_version: 1, yaml_content: 'name: air', diff_text: '+  description: 订单定义',
  structured_doc: { ontology: [{ description: '订单定义', annotations: { semantica: { ref: anchor.ref } } }] },
};
const file2: ProposalFileSnapshot = {
  ...file, file_path: 'ontology/hotel.ontology.yaml', content_sha256: 'sha2', diff_text: '+name: hotel',
};
const model: ProposalFileSnapshot = { ...file, layer: 'semantic', file_path: 'semantic_models/air_order.semantic_model.yaml', operation: 'create', diff_text: '+name: air_order' };
const mapping: ProposalFileSnapshot = { ...file, layer: 'mapping', file_path: 'mappings/air_order.mapping.yaml', operation: 'delete' };
const topic: ProposalFileSnapshot = { ...file, layer: 'knowledge', file_path: 'knowledge/air/guide.md', operation: 'create', yaml_content: '# 专题', diff_text: '+# 专题' };
const unknownLayer: ProposalFileSnapshot = { ...file, layer: 'custom_ext', file_path: 'misc/extra.yaml', operation: 'update', diff_text: '+k: v' };

const detail = {
  project_id: 'dw', proposal_id: 'a', current_revision: 1, files: [file], semantic_diff_status: 'ready',
  semantic_diffs: [diff], impact_summary: {}, commit_status: null,
} as unknown as DistillationProposalDetail;

const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

describe('ProposalChangesView', () => {
  it('按五层稳定顺序排列锚点和卡片，支持非零/越界/null focusFileIndex 与修订切换重置', () => {
    const files = [unknownLayer, mapping, topic, file, model, file2];
    const { rerender } = render(<ProposalChangesView detail={detail} files={files} focusFileIndex={null} />);
    const nav = within(screen.getByRole('navigation', { name: '本次变更文件' }));
    const buttons = nav.getAllByRole('button');
    expect(buttons.map(b => b.textContent)).toEqual([
      '本体修改air.ontology.yaml',
      '本体修改hotel.ontology.yaml',
      '语义模型新增air_order.semantic_model.yaml',
      '映射删除air_order.mapping.yaml',
      '知识专题新增guide.md',
      '其他修改extra.yaml',
    ]);
    const cards = screen.getAllByRole('region');
    expect(cards.map(c => c.getAttribute('aria-label'))).toEqual([
      file.file_path, file2.file_path, model.file_path, mapping.file_path, topic.file_path, unknownLayer.file_path,
    ]);
    cards[2].scrollIntoView = vi.fn();
    cards[4].scrollIntoView = vi.fn();
    fireEvent.click(buttons[2]);
    expect(cards[2].scrollIntoView).toHaveBeenCalledWith(expect.objectContaining({ behavior: 'smooth' }));

    // Focus original index 2 (topic, rendered at cards[4])
    rerender(<ProposalChangesView detail={detail} files={files} focusFileIndex={2} />);
    expect(cards[4].scrollIntoView).toHaveBeenCalledTimes(1);

    // Out-of-bounds focus index does not crash
    rerender(<ProposalChangesView detail={detail} files={files} focusFileIndex={99} />);
    expect(cards[4].scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it('B1：重复 file_path 独立渲染锚点与视图，且禁止歧义编辑并不串用草稿', () => {
    const dupA = { ...file, yaml_content: 'version: A', diff_text: '+version: A' };
    const dupB = { ...file, yaml_content: 'version: B', diff_text: '+version: B', content_sha256: 'sha2' };
    render(
      <ProposalChangesView
        detail={detail}
        files={[dupA, dupB]}
        draftOverlays={{ [file.file_path]: { dirty: true, effectiveContent: 'mutated' } }}
        onChangeFileSource={vi.fn()}
        onStartFieldEdit={vi.fn()}
      />,
    );
    const cards = screen.getAllByRole('region', { name: file.file_path });
    expect(cards).toHaveLength(2);
    expect(within(cards[0]).getByText(/存在重复文件路径/)).toBeVisible();
    expect(within(cards[1]).getByText(/存在重复文件路径/)).toBeVisible();
    expect(screen.queryByText('已修改（未保存）')).toBeNull();
    expect(screen.queryByRole('button', { name: '直接编辑源码' })).toBeNull();

    // Switching view on card 0 does not affect card 1
    fireEvent.click(within(cards[0]).getByText('完整正文'));
    expect(within(cards[0]).getByText('version: A')).toBeVisible();
    expect(within(cards[1]).getByText('version: B')).toBeVisible();
  });

  it('默认显示匹配的业务差异，每次只展示当前文件的所选视图', () => {
    render(<ProposalChangesView detail={detail} files={[file, model]} />);
    const card = within(screen.getByRole('region', { name: file.file_path }));
    expect(card.queryByRole('article')).toBeNull();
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

  it('空业务差异明确显示无变化，保留源码核对入口', () => {
    render(<ProposalChangesView detail={{ ...detail, semantic_diff_status: 'empty', semantic_diffs: [] }} files={[file]} />);
    expect(screen.getByText('未发现业务语义变化')).toBeVisible();
    expect(screen.queryByText(/业务差异暂不可用/)).toBeNull();
    expect(screen.getByText('源码差异')).toBeEnabled();
  });

  it('风险策略版本在多文件变更中只显示一次，切换到无版本的修订后清除', () => {
    const versioned = { ...detail, semantic_diff_facts: { risk_policy_version: 2 } };
    const { rerender } = render(<ProposalChangesView detail={versioned} files={[file, model]} />);
    expect(screen.getByText('风险策略 2')).toBeVisible();
    rerender(<ProposalChangesView detail={{ ...detail, current_revision: 2 }} files={[file]} />);
    expect(screen.queryByText(/风险策略/)).toBeNull();
  });

  it('N2：业务差异不可用且无源码差异时给出非歧义提示，绝不误称无变化', () => {
    const noDiffFile = { ...file, diff_text: '' };
    const { rerender } = render(
      <ProposalChangesView detail={{ ...detail, semantic_diff_status: 'unavailable' }} files={[noDiffFile]} />,
    );
    expect(screen.getByRole('alert')).toHaveTextContent('业务差异暂不可用，请核对源码差异或完整正文');
    expect(screen.queryByText('未发现业务语义变化')).toBeNull();
    expect(screen.getByText('源码差异暂不可用，请核对完整正文')).toBeVisible();
    expect(screen.getByText('业务差异')).toBeDisabled();
    rerender(<ProposalChangesView detail={detail} files={[]} />);
    expect(screen.getByText('当前修订未包含文件变更')).toBeVisible();
  });

  const target = {
    filePath: file.file_path, ref: anchor.ref, fieldKey: row.field, label: row.label,
    sha: file.content_sha256, beforeValue: row.before, savedAfterValue: row.after,
  };
  const active = { ...target, targetValid: true, currentText: row.after, isStructuredJson: false };

  it('原位预览、恢复、应用与撤销字段修改，另一文件仍可编辑，且组合键不因 :: 碰撞', () => {
    expect(fieldOverrideKey('a::b', 'c')).not.toBe(fieldOverrideKey('a', 'b::c'));
    const start = vi.fn(), undo = vi.fn();
    function Review() {
      const [edit, setEdit] = useState<ActiveFieldEdit | null>(null);
      const [drafts, setDrafts] = useState<Record<string, FileDraftOverlay>>({});
      return <ProposalChangesView detail={detail} files={[file, model]} activeFieldEdit={edit} draftOverlays={drafts}
        onStartFieldEdit={params => { start(params); setEdit({ ...active, ...params }); }}
        onCancelFieldEdit={() => setEdit(null)}
        onChangeFieldEditText={currentText => edit && setEdit({ ...edit, currentText })}
        onApplyFieldEdit={() => {
          if (!edit) return;
          setDrafts({
            [edit.filePath]: {
              dirty: true,
              effectiveContent: `description: ${edit.currentText}`,
              fieldOverrides: { [fieldOverrideKey(edit.ref, edit.fieldKey)]: edit.currentText },
            },
          });
          setEdit(null);
        }}
        onUndoFieldEdit={(...args) => { undo(...args); setDrafts({}); }} onChangeFileSource={vi.fn()} />;
    }
    render(<Review />);
    click('编辑 业务描述');
    expect(start).toHaveBeenCalledWith(target);
    fireEvent.change(screen.getByRole('textbox', { name: '编辑 业务描述' }), { target: { value: '放弃修改' } });
    click('取消');
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.queryByText('我的修改（未保存）')).toBeNull();
    click('编辑 业务描述');
    const editor = screen.getByRole('textbox', { name: '编辑 业务描述' });
    expect(editor).toHaveValue('订单定义');
    expect(editor).toHaveFocus();
    expect(screen.getByRole('button', { name: '直接编辑源码' })).toBeEnabled();
    fireEvent.change(editor, { target: { value: '临时定义' } });
    expect(screen.getByText('临时定义', { selector: 'span' })).toBeVisible();
    click('恢复原稿');
    expect(editor).toHaveValue('订单定义');
    fireEvent.change(editor, { target: { value: '新定义' } });
    click('应用到草稿');
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.getByText('我的修改（未保存）')).toBeVisible();
    expect(screen.getByText('新定义')).toBeVisible();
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

  it('变更前后字段值可独立选择，只有编辑按钮启动字段编辑', () => {
    const start = vi.fn();
    render(<ProposalChangesView detail={detail} files={[file]} onStartFieldEdit={start} />);
    for (const text of [row.before, row.after]) {
      const value = screen.getByText(text);
      expect(value.closest('button, label, .select-none')).toBeNull();
      fireEvent.click(value);
    }
    expect(start).not.toHaveBeenCalled();
    click('编辑 业务描述');
    expect(start).toHaveBeenCalledTimes(1);
    expect(start).toHaveBeenCalledWith(target);
  });

  it('结构化字段保留列表、SQL 和适用范围，引用不匹配时禁止编辑', () => {
    const field = { ...row, before: ['已出票'], after: { sql: 'SUM(pay_amount)', scope: '国内' },
      editor_target: { ...row.editor_target, ref: 'concept:other' } };
    const semantic_diffs = [{ ...diff, field_diffs: [field] }];
    render(<ProposalChangesView detail={{ ...detail, semantic_diffs }} files={[file]} onStartFieldEdit={vi.fn()} />);
    expect(screen.getByText('已出票').closest('li')).toBeVisible();
    expect(screen.getByText('SUM(pay_amount)').closest('code')).toBeVisible();
    expect(screen.getByText('适用范围')).toBeVisible();
    expect(screen.getByText('国内')).toBeVisible();
    expect(screen.getByRole('button', { name: '编辑 业务描述' })).toBeDisabled();
  });

  it.each([undefined, { ...row.editor_target, field: 'name' }, { ...row.editor_target, file_path: file2.file_path }, { ...row.editor_target, file_sha256: 'old' }])(
    '拒绝缺失或不一致的字段锚点 %j', editor_target => {
      const semantic_diffs = [{ ...diff, field_diffs: [{ ...row, editor_target }] }];
      render(<ProposalChangesView detail={{ ...detail, semantic_diffs }} files={[file]} onStartFieldEdit={vi.fn()} />);
      expect(screen.getByRole('button', { name: '编辑 业务描述' })).toBeDisabled();
    },
  );

  it('B2：源码修改在缺失 liveDiffText 时绝不误标实时差异，提供 liveDiffText 时正常展示并可撤销', () => {
    const change = vi.fn(), undo = vi.fn();
    function Review({ provideLiveDiff }: { provideLiveDiff: boolean }) {
      const [drafts, setDrafts] = useState<Record<string, FileDraftOverlay>>({});
      return <ProposalChangesView detail={detail} files={[file]} draftOverlays={drafts}
        onChangeFileSource={(path, effectiveContent) => {
          change(path, effectiveContent);
          setDrafts({
            [path]: {
              dirty: true,
              effectiveContent,
              ...(provideLiveDiff ? { liveDiffText: `+${effectiveContent}` } : {}),
              parseError: '缺少右括号',
            },
          });
        }} onUndoFileEdit={path => { undo(path); setDrafts({}); }} />;
    }
    const { rerender } = render(<Review provideLiveDiff={false} />);
    click('源码差异');
    click('直接编辑源码');
    const editor = screen.getByTestId('textarea-distill-yaml');
    fireEvent.change(editor, { target: { value: 'name: [' } });
    expect(screen.queryByText('含未保存修改实时差异')).toBeNull();
    expect(screen.getByText('暂无法生成实时差异，请核对完整正文')).toBeVisible();
    expect(editor).toHaveValue('name: [');

    rerender(<Review provideLiveDiff />);
    fireEvent.change(editor, { target: { value: 'name: [ok]' } });
    expect(screen.getByText('含未保存修改实时差异')).toBeVisible();
    click('撤销此文件修改');
    expect(undo).toHaveBeenCalledWith(file.file_path);
    expect(screen.getByRole('textbox')).toHaveValue(file.yaml_content);
  });

  it.each(['evidenceOnly', 'topLevel', 'delete', 'readOnly'])('%s 保护所有编辑入口，delete 有业务差异时默认展示业务差异但不可编辑', guard => {
    const snapshot = guard === 'delete' ? { ...file, operation: 'delete' } : file;
    const proposal = guard === 'topLevel' ? { ...detail, evidence_only: true } : detail;
    render(<ProposalChangesView detail={proposal} files={[snapshot]} evidenceOnly={guard === 'evidenceOnly'} readOnly={guard === 'readOnly'}
      activeFieldEdit={active} onStartFieldEdit={vi.fn()} onChangeFileSource={vi.fn()} onUndoFileEdit={vi.fn()} />);
    if (guard === 'evidenceOnly' || guard === 'topLevel') {
      expect(screen.getByText('仅证据修订 · 文件正文无变更')).toBeVisible();
      expect(within(screen.getByRole('region')).getByText('原文件（无变更）')).toBeVisible();
      expect(screen.getByText(file.yaml_content)).toBeVisible();
    } else {
      expect(screen.getByText('机票订单')).toBeVisible();
      expect(screen.getByRole('button', { name: '编辑 业务描述' })).toBeDisabled();
      click('源码差异');
      expect(screen.queryByText('直接编辑源码')).toBeNull();
      click('完整正文');
    }
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.queryByText('直接编辑源码')).toBeNull();
    expect(screen.queryByText('撤销此文件修改')).toBeNull();
  });
});
