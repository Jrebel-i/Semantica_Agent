import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { Button } from './ui/Button';
import { useEffect, useId, useState } from 'react';
import { isEvidenceOnly as evidenceOnlyRevision } from '../lib/reviewFileChecks';
import { labelOf } from '../lib/reviewLabels';
import { BusinessValue } from './EvidenceExcerptCard';
import { SemanticChangeCard } from './SemanticChangeCard';
import { object, records } from './semanticBrowser';
import { ReviewAuditDetails } from './ReviewAuditDetails';
import { StatusBadge } from './ui/StatusBadge';
import { UnifiedDiffView } from './UnifiedDiffView';
import type { DistillationProposalDetail, ProposalFileSnapshot } from '../lib/distillationApi';

export const fieldOverrideKey = (ref: string, fieldKey: string) => JSON.stringify([ref, fieldKey]);

export interface ActiveFieldEdit {
  filePath: string;
  ref: string;
  fieldKey: string;
  label: string;
  sha: string;
  beforeValue: unknown;
  savedAfterValue: unknown;
  currentText: string;
  isStructuredJson: boolean;
  targetValid: boolean;
}

export interface FileDraftOverlay {
  dirty: boolean;
  effectiveContent: string;
  liveDiffText?: string;
  fieldOverrides?: Record<string, string>;
  parseError?: string;
}

type FieldTarget = Omit<ActiveFieldEdit, 'currentText' | 'isStructuredJson' | 'targetValid'>;
export interface ProposalChangesViewProps {
  detail: DistillationProposalDetail;
  files: ProposalFileSnapshot[];
  evidenceOnly?: boolean;
  readOnly?: boolean;
  busy?: boolean;
  draftOverlays?: Record<string, FileDraftOverlay>;
  activeFieldEdit?: ActiveFieldEdit | null;
  onStartFieldEdit?: (params: FieldTarget) => void;
  onChangeFieldEditText?: (text: string) => void;
  onApplyFieldEdit?: () => void;
  onCancelFieldEdit?: () => void;
  onUndoFieldEdit?: (filePath: string, ref: string, fieldKey: string) => void;
  onChangeFileSource?: (filePath: string, rawContent: string) => void;
  onUndoFileEdit?: (filePath: string) => void;
  focusFileIndex?: number | null;
}

const layers = { ontology: '本体', semantic: '语义模型', mapping: '映射', knowledge: '知识专题' };
const order = Object.keys(layers);
const operations = { create: '新增', update: '修改', delete: '删除' };
const modes = ['业务差异', '源码差异', '完整正文'] as const;
type Mode = typeof modes[number];
type FileProps = {
  view: ProposalChangesViewProps;
  file: ProposalFileSnapshot;
  overlay?: FileDraftOverlay;
  duplicatePath: boolean;
  isEvidenceOnly: boolean;
};

function FileLabels({ file, evidenceOnly }: { file: ProposalFileSnapshot; evidenceOnly?: boolean }) {
  return <>
    <StatusBadge tone="neutral">{labelOf(layers, file.layer, '其他')}</StatusBadge>
    <StatusBadge tone={evidenceOnly ? 'neutral' : file.operation === 'delete' ? 'danger' : file.operation === 'create' ? 'green' : 'amber'}>
      {evidenceOnly ? '原文件（无变更）' : labelOf(operations, file.operation, '变更')}
    </StatusBadge>
  </>;
}

function scrollToFile(id: string) {
  document.getElementById(id)?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
}

export function ProposalChangesView(view: ProposalChangesViewProps) {
  const { files, detail, focusFileIndex } = view;
  const isEvidenceOnly = view.evidenceOnly || evidenceOnlyRevision(detail);
  const riskVersion = detail.semantic_diff_facts?.risk_policy_version;
  const prefix = useId();
  const pathCounts = new Map<string, number>();
  for (const f of files) pathCounts.set(f.file_path, (pathCounts.get(f.file_path) ?? 0) + 1);

  const entries = files.map((file, index) => {
    const duplicatePath = (pathCounts.get(file.file_path) ?? 0) > 1;
    return {
      file,
      index,
      duplicatePath,
      id: `${prefix}-${index}`,
      rank: Object.hasOwn(layers, file.layer) ? order.indexOf(file.layer) : order.length,
      overlay: isEvidenceOnly || file.operation === 'delete' || duplicatePath ? undefined : view.draftOverlays?.[file.file_path],
    };
  }).sort((a, b) => a.rank - b.rank || a.index - b.index);

  const focusId = focusFileIndex != null && focusFileIndex >= 0 && focusFileIndex < files.length
    ? `${prefix}-${focusFileIndex}`
    : null;
  useEffect(() => {
    if (focusId) scrollToFile(focusId);
  }, [focusId, detail.proposal_id, detail.current_revision]);

  return <div className="min-w-0 space-y-4 text-sm text-[var(--ink)] [overflow-wrap:anywhere]">
    {isEvidenceOnly && <Notice>仅证据修订 · 文件正文无变更</Notice>}
    {detail.semantic_diff_status === 'empty' && <Notice>未发现业务语义变化</Notice>}
    {(typeof riskVersion === 'number' || (typeof riskVersion === 'string' && riskVersion.trim() !== '')) && (
      <StatusBadge tone="neutral">风险策略 {riskVersion}</StatusBadge>
    )}
    {!files.length ? <EmptyState title="当前修订未包含文件变更" /> : <>
      <nav aria-label="本次变更文件" className="space-y-2">
        <h3 className="font-semibold">本次变更文件 <span className="text-[var(--sub)]">共 {files.length} 个文件</span></h3>
        <div className="flex flex-wrap gap-2">
          {entries.map(({ file, id, overlay }) => <button type="button" key={id} aria-controls={id} title={file.file_path}
            className="flex max-w-full flex-wrap items-center gap-1.5 rounded-full border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 hover:bg-[var(--tint)]"
            onClick={() => scrollToFile(id)}>
            <FileLabels file={file} evidenceOnly={isEvidenceOnly} />
            <span className="min-w-0 font-mono text-xs">{file.file_path.split('/').at(-1)}</span>
            {overlay?.dirty && <StatusBadge tone="green">已修改</StatusBadge>}
          </button>)}
        </div>
      </nav>
      {!isEvidenceOnly && detail.semantic_diff_status === 'unavailable' && <Notice role="alert" tone="warning">业务差异暂不可用，请核对源码差异或完整正文</Notice>}
      {entries.map(({ file, index, duplicatePath, id, overlay }) => <Panel id={id} tabIndex={-1} data-file-path={file.file_path} aria-label={file.file_path}
        key={`${detail.project_id}:${detail.proposal_id}:${detail.current_revision}:${index}:${file.file_path}`}
        className="scroll-mt-4 space-y-4 focus-within:border-[var(--control-border)]">
        <FileCard view={view} file={file} overlay={overlay} duplicatePath={duplicatePath} isEvidenceOnly={isEvidenceOnly} />
      </Panel>)}
    </>}
  </div>;
}

function FileCard(props: FileProps) {
  const { view, file, overlay, duplicatePath, isEvidenceOnly } = props;
  const { detail } = view;
  const [selected, select] = useState<Mode>();
  const diffs = detail.semantic_diff_status === 'ready' && !isEvidenceOnly && !duplicatePath
    ? detail.semantic_diffs?.filter(diff => diff.file_path === file.file_path) ?? [] : [];
  const initial: Mode = diffs.length ? '业务差异' : '源码差异';
  const mode: Mode = isEvidenceOnly ? '完整正文' : selected === '业务差异' && !diffs.length ? '源码差异' : selected ?? initial;
  return <>
    <header className="flex flex-wrap items-center gap-2">
      <FileLabels file={file} evidenceOnly={isEvidenceOnly} />
      <code className="min-w-0 font-mono text-xs">{file.file_path}</code>
      {overlay?.dirty && <StatusBadge tone="green">已修改（未保存）</StatusBadge>}
      {!isEvidenceOnly && <div className="wb-segment ml-auto max-w-full flex-wrap text-xs" role="group" aria-label="文件视图">
        {modes.map(item => <button type="button" key={item} className="wb-segment-btn disabled:opacity-50"
          disabled={item === '业务差异' && !diffs.length} aria-pressed={mode === item} onClick={() => select(item)}>{item}</button>)}
      </div>}
    </header>
    {duplicatePath && <p role="alert" className="wb-note wb-note-amber">存在重复文件路径，已禁止直接编辑，请核对修订内容。</p>}
    {overlay?.parseError && <p role="alert" className="wb-note wb-note-bad">源码解析失败，请核对输入。{overlay.parseError}</p>}
    {mode === '业务差异' ? diffs.map((diff, index) => {
      const fact = records(detail.semantic_diff_facts?.items).find(item => item.file_path === file.file_path && item.ref === diff.ref);
      return <div key={index} className="space-y-3">
        <SemanticChangeCard diff={diff} fact={fact} />
        {records(diff.field_diffs).map((row, i) => <FieldChange key={i} {...props} diff={diff} row={row} />)}
      </div>;
    }) : <SourceView {...props} mode={mode} />}
    <ReviewAuditDetails subtitle="文件基准与内容指纹" showEmpty items={[
      { label: '文件基准', value: file.base_commit }, { label: '内容指纹', value: file.content_sha256 },
    ]} />
  </>;
}

type Row = Record<string, unknown>;
const inputClass = 'wb-field resize-y py-3 leading-relaxed';

function FieldChange({ view, file, overlay, duplicatePath, isEvidenceOnly, diff, row }: FileProps & { diff: Row; row: Row }) {
  const { activeFieldEdit: active, busy, onStartFieldEdit, onUndoFieldEdit } = view;
  const path = file.file_path;
  const ref = typeof diff.ref === 'string' ? diff.ref : '';
  const field = typeof row.field === 'string' ? row.field : '';
  const label = String(row.label ?? field);
  const sha = typeof diff.file_sha256 === 'string' ? diff.file_sha256 : '';
  const anchor = object(row.editor_target);
  const anchored = !duplicatePath && !!ref.trim() && !!field.trim() && !!sha.trim() && sha === file.content_sha256
    && anchor.ref === ref && anchor.file_path === path && anchor.field === field && anchor.file_sha256 === sha;
  const writable = !view.readOnly && !isEvidenceOnly && !duplicatePath && file.operation !== 'delete';
  const edit = writable && active?.filePath === path && active.ref === ref && active.fieldKey === field ? active : null;
  const valid = edit?.targetValid && anchored && edit.sha === sha;
  const override = overlay?.fieldOverrides?.[fieldOverrideKey(ref, field)];
  const modified = override !== undefined;
  const after = valid ? edit.currentText : modified ? override : row.after;
  return <section className="space-y-2 border-t border-[var(--line)] pt-3">
    <div className="flex flex-wrap items-center gap-2">
      <h5 className="mr-auto font-semibold">{label}</h5>
      {modified && writable && !edit && <Button disabled={busy || !onUndoFieldEdit}
        onClick={() => onUndoFieldEdit?.(path, ref, field)}>撤销字段修改</Button>}
      {!edit && <Button aria-label={`编辑 ${label}`}
        disabled={busy || !writable || !anchored || !onStartFieldEdit}
        onClick={() => onStartFieldEdit?.({ filePath: path, ref, fieldKey: field, label, sha, beforeValue: row.before, savedAfterValue: row.after })}>编辑</Button>}
    </div>
    <div className="grid min-w-0 gap-3 grid-cols-2">
      <div className="min-w-0 space-y-2 rounded-lg bg-[var(--diff-del-bg)] p-3 text-[var(--diff-del-fg)]">
        <p className="text-xs font-semibold">变更前</p>
        <BusinessValue field={field} value={valid ? edit.beforeValue : row.before} />
      </div>
      <div className={`min-w-0 space-y-2 rounded-lg bg-[var(--diff-add-bg)] p-3 text-[var(--diff-add-fg)] ${modified || valid ? 'ring-1 ring-inset ring-[var(--accent)]' : ''}`}>
        <p className="text-xs font-semibold" aria-live="polite">{valid ? '我的修改（实时预览）' : modified ? '我的修改（未保存）' : '变更后'}</p>
        <BusinessValue field={field} value={after} />
      </div>
    </div>
    {edit && <FieldEditor view={view} edit={edit} valid={!!valid} />}
  </section>;
}

function FieldEditor({ view, edit, valid }: { view: ProposalChangesViewProps; edit: ActiveFieldEdit; valid: boolean }) {
  const { busy, onChangeFieldEditText, onCancelFieldEdit, onApplyFieldEdit } = view;
  const saved = edit.savedAfterValue;
  let invalidJson = false;
  if (edit.isStructuredJson) {
    try { JSON.parse(edit.currentText); } catch { invalidJson = true; }
  }
  return <div className="space-y-2 rounded-lg bg-[var(--paper)] p-3">
    {valid ? <>
      <textarea autoFocus rows={4} className={`${inputClass} ${edit.isStructuredJson ? 'font-mono' : ''}`}
        aria-label={`编辑 ${edit.label}`} aria-invalid={invalidJson} disabled={busy || !onChangeFieldEditText}
        value={edit.currentText} onChange={e => onChangeFieldEditText?.(e.target.value)} />
      {edit.isStructuredJson && <p className="text-xs text-[var(--sub)]">请用合法 JSON 格式编辑</p>}
    </> : <p role="alert" className="wb-note wb-note-amber">摘要不匹配或字段无法唯一定位，请切换源码视图核对</p>}
    <div className="flex flex-wrap justify-end gap-2">
      {valid && <Button variant="ghost" className="mr-auto" disabled={busy || !onChangeFieldEditText}
        onClick={() => onChangeFieldEditText?.(typeof saved === 'string' ? saved : JSON.stringify(saved, null, 2) ?? '')}>恢复原稿</Button>}
      <Button disabled={busy || !onCancelFieldEdit} onClick={onCancelFieldEdit}>取消</Button>
      {valid && <Button variant="primary" disabled={busy || invalidJson || !onApplyFieldEdit} onClick={onApplyFieldEdit}>应用到草稿</Button>}
    </div>
  </div>;
}

function SourceView({ view, file, overlay, duplicatePath, isEvidenceOnly, mode }: FileProps & { mode: Mode }) {
  const [editing, setEditing] = useState(false);
  const { busy, readOnly, detail, onChangeFileSource, onUndoFileEdit } = view;
  const writable = !readOnly && !isEvidenceOnly && !duplicatePath && file.operation !== 'delete';
  const content = overlay?.effectiveContent ?? file.yaml_content;
  const showEditor = writable && editing;
  const hasLiveDiff = Boolean(overlay?.dirty && overlay.liveDiffText !== undefined);
  const missingLiveDiff = Boolean(overlay?.dirty && overlay.liveDiffText === undefined);
  const emptyDiffText = detail.semantic_diff_status === 'unavailable'
    ? '源码差异暂不可用，请核对完整正文'
    : undefined;
  return <>
    {writable && <div className="flex flex-wrap gap-2">
      <Button disabled={busy || !onChangeFileSource} aria-expanded={showEditor}
        onClick={() => setEditing(!editing)}>{editing ? '收起源码编辑' : '直接编辑源码'}</Button>
      {(editing || overlay?.dirty) && <Button disabled={busy || !overlay?.dirty || !onUndoFileEdit}
        onClick={() => onUndoFileEdit?.(file.file_path)}>撤销此文件修改</Button>}
    </div>}
    {showEditor && <textarea autoFocus rows={12} spellCheck={false} data-testid="textarea-distill-yaml" aria-label={`源码 ${file.file_path}`}
      className={`${inputClass} font-mono text-[13px]`} disabled={busy || !onChangeFileSource} value={content}
      onChange={e => onChangeFileSource?.(file.file_path, e.target.value)} />}
    {mode === '源码差异' ? <>
      {hasLiveDiff && <StatusBadge tone="green">含未保存修改实时差异</StatusBadge>}
      {missingLiveDiff && <p role="alert" className="wb-note wb-note-amber">暂无法生成实时差异，请核对完整正文</p>}
      <UnifiedDiffView diffText={hasLiveDiff ? overlay!.liveDiffText! : file.diff_text} emptyText={emptyDiffText} />
    </> : !showEditor && <pre className="max-h-96 overflow-auto rounded-lg bg-[var(--rail)] p-3 font-mono text-[13px]">{content}</pre>}
  </>;
}
