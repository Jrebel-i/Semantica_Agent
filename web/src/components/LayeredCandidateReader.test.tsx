import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import type { DistillationProposalDetail as Detail } from '../lib/distillationApi';
import { LayeredCandidateReader, requiresFileReview, filesConfirmed } from './LayeredCandidateReader';

const files = [
  { file_path: 'ontology/air.ontology.yaml', layer: 'ontology', operation: 'update', yaml_content: 'display_name: 净售票额', diff_text: '- display_name: 旧净售票额\n+ display_name: 净售票额' },
  { file_path: 'mappings/air_order.mapping.yaml', layer: 'mapping', operation: 'create', yaml_content: 'binding: sales.net_ticket_amt', diff_text: '+ binding: sales.net_ticket_amt' },
  { file_path: 'semantic_models/air_order.semantic_model.yaml', layer: 'semantic', operation: 'delete', yaml_content: '', diff_text: '- metric: air__net_sales_amt' },
].map((file, index) => ({ ...file, content_sha256: String(index + 1).repeat(64), base_commit: null, structured_doc: {}, template_version: 1 }));

it('仅有顶层 evidence_only 标志时，原文件无需逐项确认', () => {
  const detail = {files, evidence_only:true} as Detail;
  expect(requiresFileReview(detail)).toBe(false);
  expect(filesConfirmed(detail, [])).toBe(true);
});

function openReader(snapshots = files, opts: { canPublish?: boolean; allowBatch?: boolean } = {}) {
  const { canPublish = true, allowBatch = true } = opts;
  const detail = { title: '净售票额', current_revision: 2, files: snapshots } as Detail;
  const confirm = vi.fn();
  const handoff = vi.fn();
  render(<LayeredCandidateReader detail={detail} confirm={confirm} handoff={handoff} close={vi.fn()} disabled={false} canPublish={canPublish} allowBatch={allowBatch} />);
  const dialog = within(screen.getByRole('dialog', { name: '核对完整候选' }));
  return { user: userEvent.setup(), dialog, confirm, handoff, button: (name: string | RegExp) => dialog.getByRole('button', { name }) };
}

it('批准前同屏展示全部文件完整正文与各自复选框，支持单文件差异切换、指纹折叠与目录导航', async () => {
  const { user, dialog, button } = openReader();
  const checks = dialog.getAllByRole('checkbox');
  expect(checks).toHaveLength(files.length);
  files.forEach((file, i) => expect(dialog.getByLabelText('已核对 ' + file.file_path)).toBe(checks[i]));

  // S11: all files' full candidate content is displayed before confirmation.
  expect(dialog.getByText(files[0].yaml_content)).toBeVisible();
  expect(dialog.getByText(files[1].yaml_content)).toBeVisible();
  expect(dialog.getByText(files[2].diff_text)).toBeVisible();

  // SHA-256 fingerprints are collapsed by default and expand on demand.
  expect(dialog.getByText(files[0].content_sha256)).not.toBeVisible();
  await user.click(dialog.getAllByText('技术指纹 (SHA-256)')[0]);
  expect(dialog.getByText(files[0].content_sha256)).toBeVisible();

  // Per-file 变更差异 / 完整源码 toggle.
  await user.click(dialog.getAllByRole('button', { name: '变更差异' })[0]);
  expect(dialog.getByText('- display_name: 旧净售票额')).toBeVisible();
  expect(dialog.getByText('+ display_name: 净售票额')).toBeVisible();
  await user.click(dialog.getAllByRole('button', { name: '完整源码' })[0]);
  expect(dialog.getByText(files[0].yaml_content)).toBeVisible();

  // Left outline navigation highlights active file without auto-checking.
  expect(button('上一文件')).toBeDisabled();
  await user.click(button('下一文件'));
  expect(button(/air_order\.mapping\.yaml/)).toHaveAttribute('aria-current', 'true');
  expect(checks[1]).not.toBeChecked();
  await user.click(button('下一文件'));
  expect(button('下一文件')).toBeDisabled();
  await user.click(button('上一文件'));
  expect(button(/air_order\.mapping\.yaml/)).toHaveAttribute('aria-current', 'true');
});

it('定位下一未核对仅跳转不误勾选，全部核对后才启用批准动作', async () => {
  const { user, dialog, button, confirm } = openReader();
  const checks = dialog.getAllByRole('checkbox');
  const approve = button('批准并发布');
  const locateNext = button('定位下一未核对');

  await user.click(checks[0]);
  await user.click(locateNext);
  expect(button(/air_order\.mapping\.yaml/)).toHaveAttribute('aria-current', 'true');
  // Rapid double-click on 定位下一未核对 must NOT auto-check any file.
  await user.dblClick(locateNext);
  expect(checks[1]).not.toBeChecked();
  expect(checks[2]).not.toBeChecked();
  expect(approve).toBeDisabled();

  await user.click(checks[1]);
  expect(dialog.getByText(/已核对 2 \/ 3 个文件/)).toBeVisible();
  expect(approve).toBeDisabled();
  expect(button('仅批准，等待提交')).toBeDisabled();
  expect(button('加入批量预览')).toBeDisabled();

  await user.click(checks[2]);
  expect(approve).toBeEnabled();
  expect(button('仅批准，等待提交')).toBeEnabled();
  expect(button('加入批量预览')).toBeEnabled();
  await user.click(approve);
  expect(confirm).toHaveBeenCalledWith(true, files.map(f => JSON.stringify([f.file_path, f.content_sha256])));

  await user.click(checks[1]);
  expect(approve).toBeDisabled();
});

it('缺少指纹、非删除正文或删除差异时禁用核对并说明原因', () => {
  const { dialog, button } = openReader([
    { ...files[0], content_sha256: '' },
    { ...files[1], yaml_content: '' },
    { ...files[2], diff_text: '' },
  ]);
  dialog.getAllByRole('checkbox').forEach(check => expect(check).toBeDisabled());
  expect(dialog.getByText(/缺少内容指纹/)).toBeVisible();
  expect(dialog.getByText(/缺少完整候选正文/)).toBeVisible();
  expect(dialog.getByText(/缺少删除差异正文/)).toBeVisible();
  expect(button('批准并发布')).toBeDisabled();
});

it('空文件列表与 allowBatch=false / canPublish=false 边界保护', async () => {
  const empty = openReader([]);
  expect(empty.dialog.getByText('当前修订暂无可核对文件。')).toBeVisible();
  expect(empty.button('批准并发布')).toBeDisabled();
  expect(empty.button('仅批准，等待提交')).toBeDisabled();
  expect(empty.button('加入批量预览')).toBeDisabled();
});

it('缺少发布权限或禁止批量时仅开放合规动作', async () => {
  const { user, dialog, button } = openReader([files[0]], { canPublish: false, allowBatch: false });
  await user.click(dialog.getByRole('checkbox'));
  expect(button('批准并发布')).toBeDisabled();
  expect(button('加入批量预览')).toBeDisabled();
  expect(dialog.getByText('发布需要知识资产与构建权限。')).toBeVisible();
  expect(button('仅批准，等待提交')).toBeEnabled();
});
