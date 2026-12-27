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

function PreviewStatus({ preview, onRetryPreview, submitting }: Pick<InlineFinalCheckProps, 'preview' | 'onRetryPreview' | 'submitting'>) {
  const { status, blockers, errorMessage, requestId } = preview;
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

function missingReason(file: ProposalFileSnapshot) {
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
  return <article className="min-w-0 space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 text-xs">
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
  </article>;
}

function useConfirmShortcut() {
  const confirm = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      const button = confirm.current;
      if (!button || button.disabled || event.defaultPrevented || event.repeat || event.isComposing || event.keyCode === 229 ||
          event.altKey || event.shiftKey || event.metaKey || !event.ctrlKey || event.key !== 'Enter') return;
      const panel = button.closest('section');
      if (document.querySelectorAll('[data-review-confirm]').length > 1 &&
          !(event.target instanceof Node && panel?.contains(event.target))) return;
      const input = 'input,textarea,select,[contenteditable],[role="textbox"]';
      if ((event.target instanceof Element && event.target.closest(input)) || document.activeElement?.closest(input) ||
          document.querySelector('[role="dialog"],dialog[open]') || button.closest('[hidden],[inert],[aria-hidden="true"]') ||
          button.checkVisibility?.({ visibilityProperty: true }) === false) return;
      event.preventDefault();
      button.click();
    }
    document.addEventListener('keydown', shortcut);
    return () => document.removeEventListener('keydown', shortcut);
  }, []);
  return confirm;
}

export function InlineFinalCheck({
  detail, primaryMode, primaryLabel, allowedModes, selectedMode, onChangeMode, preview, onRetryPreview,
  checkedFileKeys, onToggleFile, onCancel, onConfirm, onAddToBatch, allowBatch, submitting, disabled, evidenceOnly,
}: InlineFinalCheckProps) {
  const confirm = useConfirmShortcut();
  const locked = !!disabled || !!submitting;
  const selected = allowedModes?.find(option => option.mode === selectedMode);
  const selectedLabel = selected?.label ?? (selectedMode === primaryMode ? primaryLabel : undefined);
  const modeAllowed = allowedModes ? !!selected : selectedMode === primaryMode;
  const rows = evidenceOnly ? [] : detail.files.map(file => {
    const key = fileKey(file);
    const warning = missingReason(file);
    return { file, key, warning, checked: !warning && checkedFileKeys.has(key) };
  });
  const count = rows.filter(row => row.checked).length;
  const complete = requiresFileReview(detail) && count === rows.length && filesConfirmed(detail, [...checkedFileKeys]);
  const ready = preview.status === 'ready' && !preview.blockers.length;
  const canConfirm = !locked && modeAllowed && ready && (evidenceOnly || complete);

  return <section aria-label="核对最终变更" data-testid="inline-final-check"
    className="min-w-0 space-y-4 rounded-2xl border-2 border-[var(--accent)] bg-[var(--tint2)] p-4 text-sm text-[var(--ink)] [overflow-wrap:anywhere]">
    <header className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">核对最终变更 · {detail.title}（第 {detail.current_revision} 版）</h3>
      <div aria-live="polite"><PreviewStatus preview={preview} onRetryPreview={onRetryPreview} submitting={submitting} /></div>
    </header>
    {evidenceOnly ? <Notice>本次为仅证据修订，不会改写 Git 文件内容，批准后直接触发构建发布</Notice> : <>
      <div className="space-y-1 text-xs text-[var(--sub)]">
        <p aria-live="polite">已核对 {count} / {rows.length} 个文件</p>
        <progress className="block h-1.5 w-full accent-[var(--accent)]" aria-label="文件核对进度" value={count} max={rows.length || 1} />
      </div>
      {!rows.length && <Notice tone="warning">当前修订暂无可核对文件。</Notice>}
      <div key={JSON.stringify([detail.proposal_id, detail.current_revision])} className="space-y-3">
        {rows.map(({ file, key, checked, warning }) => <FileCheck key={key} file={file} checked={checked}
          warning={warning} disabled={locked} onToggle={value => onToggleFile(key, value)} />)}
      </div>
    </>}
    {!modeAllowed && <Notice tone="warning">当前交付方式不可用，请核对权限。</Notice>}
    <footer className="flex flex-wrap items-center gap-2 border-t border-[var(--line)] pt-3">
      <button type="button" className="wb-btn wb-btn-border" disabled={submitting} onClick={onCancel}>返回继续修改</button>
      {allowBatch && onAddToBatch && <button type="button" className="wb-btn text-[var(--sub)]"
        disabled={locked || rows.length < 2 || !complete} onClick={onAddToBatch}>加入批量审校</button>}
      <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
        {allowedModes && allowedModes.length > 1 && <label className="text-xs text-[var(--sub)]">切换交付方式
          <select className="wb-btn" value={selectedMode} disabled={locked || !onChangeMode}
            onChange={event => onChangeMode?.(event.target.value as DeliveryModeOption)}>
            {allowedModes.map(({ mode, label }) => <option key={mode} value={mode}>{label}</option>)}
          </select>
        </label>}
        <button type="button" className="wb-btn wb-btn-primary" ref={confirm} data-review-confirm
          data-testid="btn-inline-confirm-approve" aria-keyshortcuts="Control+Enter" disabled={!canConfirm}
          onClick={onConfirm}>确认{selectedLabel ?? '批准'}</button>
      </div>
    </footer>
  </section>;
}
