import { useEffect, useRef, useState } from 'react';
import type { DistillationProposalDetail, ProposalFileSnapshot } from '../lib/distillationApi';
import { labelOf } from '../lib/reviewLabels';
import { fileKey, filesConfirmed, requiresFileReview } from './LayeredCandidateReader';
import { UnifiedDiffView } from './UnifiedDiffView';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';

export type DeliveryModeOption = 'approve_publish' | 'approve_commit' | 'approve_handoff';

export interface PreviewBlockerItem {
  kind: 'blocked' | 'conflict' | 'disclosure';
  code?: string;
  message: string;
}

export interface InlinePreviewState {
  status: 'idle' | 'loading' | 'ready' | 'blocked' | 'expired' | 'error';
  blockers: PreviewBlockerItem[];
  errorMessage?: string;
  requestId?: string | null;
  revision?: number;
  deliveryMode?: DeliveryModeOption;
}

export interface InlineFinalCheckProps {
  detail: DistillationProposalDetail;
  primaryMode: DeliveryModeOption;
  primaryLabel: string;
  allowedModes?: Array<{ mode: DeliveryModeOption; label: string }>;
  selectedMode: DeliveryModeOption;
  onChangeMode?: (mode: DeliveryModeOption) => void;
  preview: InlinePreviewState;
  onRetryPreview: () => void;
  checkedFileKeys: ReadonlySet<string>;
  onToggleFile: (fileKey: string, checked: boolean) => void;
  onCancel: () => void;
  onConfirm: () => void;
  onAddToBatch?: () => void;
  allowBatch?: boolean;
  submitting?: boolean;
  disabled?: boolean;
  evidenceOnly?: boolean;
}

const layers = { ontology: '本体', semantic: '语义模型', mapping: '映射', knowledge: '知识专题' };
const operations = { create: '新增', update: '修改', delete: '删除' };

function isElementVisible(el: HTMLElement): boolean {
  if (typeof el.checkVisibility === 'function' && !el.checkVisibility({ visibilityProperty: true })) {
    return false;
  }
  let cur: HTMLElement | null = el;
  while (cur) {
    if (cur.hidden || cur.hasAttribute('inert') || cur.getAttribute('aria-hidden') === 'true') {
      return false;
    }
    const style = window.getComputedStyle(cur);
    if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
      return false;
    }
    cur = cur.parentElement;
  }
  return true;
}

function PreviewStatus({ preview, stale, onRetryPreview, submitting }: {
  preview: InlinePreviewState;
  stale: boolean;
  onRetryPreview: () => void;
  submitting?: boolean;
}) {
  const { status, blockers, errorMessage, requestId } = preview;
  if (stale && status === 'ready') {
    return <Notice tone="warning">
      <div className="flex flex-wrap items-center gap-2">
        <span>校验结果与当前修订或交付方式不匹配，请重新校验后再批准</span>
        <button type="button" className="wb-btn wb-btn-border" disabled={submitting} onClick={onRetryPreview}>
          重新校验
        </button>
      </div>
    </Notice>;
  }
  if (status === 'blocked' || (status === 'ready' && blockers.length)) {
    return <Notice tone="warning">
      {blockers.length ? <ul className="list-disc pl-4">
        {blockers.map(({ code, message }, i) => <li key={i}>{code && <code>{code} · </code>}<span>{message}</span></li>)}
      </ul> : '校验未通过，请返回核对修订。'}
    </Notice>;
  }
  if (status === 'error' || status === 'expired') {
    const expired = status === 'expired';
    return <Notice tone={expired ? 'warning' : 'danger'}>
      <div className="flex flex-wrap items-center gap-2">
        <span>{expired ? '校验预览已过期（超过有效期），请重新校验后再批准' : errorMessage || '校验失败'}</span>
        {!expired && requestId && <small>请求 ID · {requestId}</small>}
        <button type="button" className="wb-btn wb-btn-border" disabled={submitting} onClick={onRetryPreview}>
          {expired ? '重新校验' : '重试校验'}
        </button>
      </div>
    </Notice>;
  }
  if (status === 'ready') return <StatusBadge tone="green">✓ 基准与摘要校验通过</StatusBadge>;
  return <StatusBadge tone="neutral">{status === 'loading' ? '正在校验基准与摘要…' : '等待校验'}</StatusBadge>;
}

function missingReason(file: ProposalFileSnapshot, duplicatePath: boolean) {
  if (duplicatePath) return '存在重复文件路径，无法核对确认，请返回修正修订。';
  if (!file.content_sha256?.trim()) return '缺少内容指纹 (SHA-256)，暂不可核对确认。';
  if (file.operation === 'delete') return file.diff_text?.trim() ? '' : '缺少删除差异正文，暂不可核对确认。';
  return file.yaml_content?.trim() ? '' : '缺少完整候选正文，暂不可核对确认。';
}

function FileCheck({ file, checked, warning, disabled, onToggle }: {
  file: ProposalFileSnapshot;
  checked: boolean;
  warning: string;
  disabled: boolean;
  onToggle: (checked: boolean) => void;
}) {
  const [diff, setDiff] = useState(false);
  const deleted = file.operation === 'delete';
  return <div className="min-w-0 space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 text-xs">
    <header className="flex flex-wrap items-center gap-2">
      <StatusBadge tone="neutral">{labelOf(layers, file.layer, '层级未标明')}</StatusBadge>
      <StatusBadge tone={deleted ? 'danger' : 'green'}>{labelOf(operations, file.operation)}</StatusBadge>
      <h4 className="min-w-0 flex-auto font-mono text-sm font-semibold">{file.file_path}</h4>
      {!deleted && <div className="flex rounded-lg bg-[var(--rail)] p-0.5">
        {['完整正文', '变更差异'].map((label, i) => <button key={label} type="button" aria-pressed={diff === (i === 1)}
          className="rounded-md px-2 py-1 aria-pressed:bg-[var(--sheet)] aria-pressed:font-semibold aria-pressed:text-[var(--accent)] aria-pressed:shadow-sm"
          onClick={() => setDiff(i === 1)}>{label}</button>)}
      </div>}
    </header>
    {deleted || diff ? <UnifiedDiffView diffText={file.diff_text ?? ''} /> : (
      <pre tabIndex={0} className="max-h-96 overflow-auto whitespace-pre-wrap rounded-lg border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[13px] leading-6">{file.yaml_content}</pre>
    )}
    {warning && <Notice tone="danger">{warning}</Notice>}
    <label className={`flex items-center gap-2 rounded-lg px-3 py-2 font-medium ${checked ? 'bg-[var(--tint)] text-[var(--accent)]' : 'bg-[var(--paper)]'}`}>
      <input type="checkbox" className="size-4 shrink-0" checked={checked} disabled={disabled || !!warning}
        onChange={event => onToggle(event.target.checked)} />
      <span>已核对 {file.file_path}</span>
    </label>
    <details className="text-[var(--sub)]">
      <summary className="cursor-pointer">内容指纹 (SHA-256)</summary>
      <code>{file.content_sha256 || '未提供'}</code>
    </details>
  </div>;
}

function useConfirmShortcut(panelRef: React.RefObject<HTMLElement | null>) {
  const confirm = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      const button = confirm.current;
      const panel = panelRef.current;
      if (!button || !panel || button.disabled || event.defaultPrevented || event.repeat || event.isComposing || event.keyCode === 229 ||
          event.altKey || event.shiftKey || event.metaKey || !event.ctrlKey || event.key !== 'Enter') return;
      const targetNode = event.target instanceof Node ? event.target : null;
      const activeEl = document.activeElement;
      const insidePanel = (targetNode != null && panel.contains(targetNode)) || (activeEl != null && panel.contains(activeEl));
      if (!insidePanel) return;
      const inputSelector = 'input,textarea,select,[contenteditable]:not([contenteditable="false"]),[role="textbox"]';
      if ((event.target instanceof Element && event.target.closest(inputSelector)) || activeEl?.closest(inputSelector)) return;
      const dialogs = document.querySelectorAll('[role="dialog"],[role="alertdialog"],dialog[open]');
      for (const dialog of dialogs) {
        if (dialog instanceof HTMLElement && isElementVisible(dialog) && !dialog.contains(panel)) return;
      }
      if (!isElementVisible(panel) || !isElementVisible(button)) return;
      event.preventDefault();
      button.click();
    }
    document.addEventListener('keydown', shortcut);
    return () => document.removeEventListener('keydown', shortcut);
  }, [panelRef]);
  return confirm;
}

export function InlineFinalCheck({
  detail, primaryMode, primaryLabel, allowedModes, selectedMode, onChangeMode, preview, onRetryPreview,
  checkedFileKeys, onToggleFile, onCancel, onConfirm, onAddToBatch, allowBatch, submitting, disabled, evidenceOnly,
}: InlineFinalCheckProps) {
  const panelRef = useRef<HTMLElement>(null);
  const confirm = useConfirmShortcut(panelRef);
  const locked = !!disabled || !!submitting;
  const actualEvidenceOnly = Boolean(detail.evidence_only || detail.impact_summary?.evidence_only) || detail.commit_status === 'evidence_only';
  const evidenceMismatch = evidenceOnly !== undefined && evidenceOnly !== actualEvidenceOnly;

  const effectiveAllowedModes = allowedModes
    ? (actualEvidenceOnly ? allowedModes.filter(option => option.mode === 'approve_publish') : allowedModes)
    : undefined;
  const selected = effectiveAllowedModes?.find(option => option.mode === selectedMode);
  const selectedLabel = selected?.label ?? (selectedMode === primaryMode ? primaryLabel : undefined);
  const modeAllowed = actualEvidenceOnly
    ? selectedMode === 'approve_publish' && (effectiveAllowedModes ? !!selected : primaryMode === 'approve_publish')
    : (effectiveAllowedModes ? !!selected : selectedMode === primaryMode);

  const pathCounts = new Map<string, number>();
  for (const file of detail.files) {
    pathCounts.set(file.file_path, (pathCounts.get(file.file_path) ?? 0) + 1);
  }
  const showFileReview = !actualEvidenceOnly || evidenceMismatch;
  const rows = showFileReview ? detail.files.map((file, index) => {
    const key = fileKey(file);
    const duplicate = (pathCounts.get(file.file_path) ?? 0) > 1;
    const warning = missingReason(file, duplicate);
    return { file, key, renderKey: `${key}:${index}`, warning, checked: !warning && checkedFileKeys.has(key) };
  }) : [];
  const count = rows.filter(row => row.checked).length;
  const complete = !evidenceMismatch && requiresFileReview(detail) && rows.length > 0 && count === rows.length &&
    rows.every(row => !row.warning) && filesConfirmed(detail, [...checkedFileKeys]);

  const previewStale = preview.status === 'ready' && (
    preview.revision !== detail.current_revision ||
    preview.deliveryMode !== selectedMode
  );
  const ready = preview.status === 'ready' && !preview.blockers.length && !previewStale;
  const canConfirm = !locked && !evidenceMismatch && modeAllowed && ready && (actualEvidenceOnly || complete);
  const canBatch = !locked && !evidenceMismatch && (actualEvidenceOnly || complete);

  return <section ref={panelRef} tabIndex={-1} aria-label="核对最终变更" data-testid="inline-final-check"
    className="min-w-0 space-y-4 rounded-2xl border-2 border-[var(--accent)] bg-[var(--tint2)] p-4 text-sm text-[var(--ink)] [overflow-wrap:anywhere] focus:outline-none">
    <header className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">核对最终变更 · {detail.title}（第 {detail.current_revision} 版）</h3>
      <div aria-live="polite"><PreviewStatus preview={preview} stale={previewStale} onRetryPreview={onRetryPreview} submitting={submitting} /></div>
    </header>
    {evidenceMismatch && <Notice tone="danger">修订类型与仅证据标记不一致，已禁止跳过文件核对，请刷新修订后再批准。</Notice>}
    {!showFileReview ? <Notice>本次为仅证据修订，不会改写 Git 文件内容，批准后直接触发构建发布</Notice> : <>
      <div className="space-y-1 text-xs text-[var(--sub)]">
        <p aria-live="polite">已核对 {count} / {rows.length} 个文件</p>
        <progress className="block h-1.5 w-full accent-[var(--accent)]" aria-label="文件核对进度" value={count} max={rows.length || 1} />
      </div>
      {!rows.length && <Notice tone="warning">当前修订暂无可核对文件。</Notice>}
      <div key={JSON.stringify([detail.proposal_id, detail.current_revision])} className="space-y-3">
        {rows.map(({ file, key, renderKey, checked, warning }) => <FileCheck key={renderKey} file={file} checked={checked}
          warning={warning} disabled={locked} onToggle={value => onToggleFile(key, value)} />)}
      </div>
    </>}
    {!modeAllowed && <Notice tone="warning">{actualEvidenceOnly ? '仅证据修订只支持「批准并发布」，请核对构建权限。' : '当前交付方式不可用，请核对权限。'}</Notice>}
    <footer className="flex flex-wrap items-center gap-2 border-t border-[var(--line)] pt-3">
      <button type="button" className="wb-btn wb-btn-border" disabled={submitting} onClick={onCancel}>返回继续修改</button>
      {allowBatch && onAddToBatch && <button type="button" className="wb-btn text-[var(--sub)]"
        disabled={!canBatch} onClick={onAddToBatch}>加入批量审校</button>}
      <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
        {effectiveAllowedModes && (effectiveAllowedModes.length > 1 || (!modeAllowed && effectiveAllowedModes.length === 1)) && <label className="text-xs text-[var(--sub)]">切换交付方式
          <select className="wb-btn" value={modeAllowed ? selectedMode : ''} disabled={locked || !onChangeMode}
            onChange={event => { if (event.target.value) onChangeMode?.(event.target.value as DeliveryModeOption); }}>
            {!modeAllowed && <option value="">请选择可用方式</option>}
            {effectiveAllowedModes.map(({ mode, label }) => <option key={mode} value={mode}>{label}</option>)}
          </select>
        </label>}
        <button type="button" className="wb-btn wb-btn-primary" ref={confirm} data-review-confirm
          data-testid="btn-inline-confirm-approve" aria-keyshortcuts="Control+Enter" disabled={!canConfirm}
          onClick={onConfirm}>确认{selectedLabel ?? '批准'}</button>
      </div>
    </footer>
  </section>;
}
