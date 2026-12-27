import { useRef, useState } from 'react';
import { Check } from 'lucide-react';
import { StatusBadge } from './ui/StatusBadge';
import { labelOf } from '../lib/reviewLabels';
import type { DistillationProposalDetail as Detail } from '../lib/distillationApi';
import { AccessibleModal } from './AccessibleModal';

export const fileKey = (file:Detail['files'][number]) => JSON.stringify([file.file_path,file.content_sha256]);
export function requiresFileReview(detail:Detail) {
  return detail.files.length>0 && !detail.evidence_only && !detail.impact_summary?.evidence_only && detail.commit_status!=='evidence_only';
}
export function filesConfirmed(detail:Detail,confirmed?:string[]) {
  if(!requiresFileReview(detail)) return true;
  const keys=new Set(confirmed);
  return keys.size===detail.files.length && confirmed?.length===keys.size &&
    new Set(detail.files.map(f=>f.file_path)).size===keys.size &&
    detail.files.every(f=>!!f.content_sha256 && !!(f.operation==='delete'?f.diff_text:f.yaml_content) && keys.has(fileKey(f)));
}
type Snapshot = Detail['files'][number];
const layers = { ontology: '本体', mapping: '映射', semantic: '语义模型', knowledge: '知识专题' };
const operations = { create: '新增', update: '修订', delete: '删除' };
const contentOf = (file: Snapshot) => file.operation === 'delete' ? file.diff_text : file.yaml_content;

function FileBadges({ file }: { file: Snapshot }) {
  return <>
    <StatusBadge tone="neutral">{labelOf(layers, file.layer, '层级未标明')}</StatusBadge>
    <StatusBadge tone={file.operation === 'delete' ? 'danger' : 'green'}>{labelOf(operations, file.operation)}</StatusBadge>
  </>;
}

function CandidateFileCard({ file, checked, active, onFocus, onToggle, sectionRef }: {
  file: Snapshot;
  checked: boolean;
  active: boolean;
  onFocus: () => void;
  onToggle: (value: boolean) => void;
  sectionRef: (node: HTMLElement | null) => void;
}) {
  const [diff, setDiff] = useState(false);
  const deleted = file.operation === 'delete';
  const showDiff = deleted || diff;
  const content = contentOf(file);
  const missingReason = !file.content_sha256
    ? '缺少内容指纹 (SHA-256)，暂不可核对确认。'
    : !content
      ? deleted ? '缺少删除差异正文，暂不可核对确认。' : '缺少完整候选正文，暂不可核对确认。'
      : '';

  return (
    <section
      ref={sectionRef}
      onClick={onFocus}
      className={`space-y-2.5 rounded-xl border p-3.5 text-xs transition-colors [overflow-wrap:anywhere] ${
        active ? 'border-[var(--accent)] bg-[var(--sheet)]' : 'border-[var(--line)] bg-[var(--sheet)]'
      }`}
    >
      <header className="flex flex-wrap items-center gap-2">
        <h3 className="min-w-0 flex-1 font-mono text-sm font-semibold text-[var(--ink)]">{file.file_path}</h3>
        <FileBadges file={file} />
        {!deleted && (
          <div className="flex rounded-lg bg-[var(--rail)] p-0.5">
            {(['完整源码', '变更差异'] as const).map((label, i) => (
              <button
                key={label}
                type="button"
                aria-pressed={diff === (i === 1)}
                className="rounded-md px-2 py-1 text-xs aria-pressed:bg-[var(--sheet)] aria-pressed:font-semibold aria-pressed:text-[var(--accent)] aria-pressed:shadow-sm"
                onClick={() => setDiff(i === 1)}
              >
                {label}
              </button>
            ))}
          </div>
        )}
      </header>

      <pre
        key={String(showDiff)}
        tabIndex={0}
        className="max-h-64 min-h-20 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-[var(--line)] bg-[var(--paper)] p-3 font-mono text-[13px] leading-6"
      >
        {showDiff
          ? (file.diff_text || '').split('\n').map((line, i) => {
              const color = line.startsWith('+')
                ? 'bg-[var(--diff-add-bg)] text-[var(--diff-add-fg)]'
                : line.startsWith('-')
                  ? 'bg-[var(--diff-del-bg)] text-[var(--diff-del-fg)]'
                  : '';
              return <span key={i} className={`block min-h-6 w-max min-w-full ${color}`}>{line}</span>;
            })
          : file.yaml_content}
      </pre>

      <details className="text-[var(--sub)]">
        <summary className="cursor-pointer">技术指纹 (SHA-256)</summary>
        <code className="mt-1 block break-all font-mono text-[11px]">{file.content_sha256 || '未提供'}</code>
      </details>

      {missingReason && <p role="alert" className="rounded-lg bg-[var(--warm)] px-2.5 py-1.5 text-[var(--warning)]">{missingReason}</p>}

      <label className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 text-xs font-medium ${
        checked
          ? 'border-[var(--accent)] bg-[var(--tint)] text-[var(--accent)]'
          : 'border-[var(--line)] bg-[var(--paper)] text-[var(--ink)]'
      } ${missingReason ? 'cursor-not-allowed opacity-60' : ''}`}>
        <input
          type="checkbox"
          className="size-4 shrink-0"
          checked={checked}
          disabled={Boolean(missingReason)}
          onChange={e => onToggle(e.target.checked)}
        />
        <span>已核对 {file.file_path}</span>
      </label>
    </section>
  );
}

export function LayeredCandidateReader({detail,close,confirm,disabled,canPublish,handoff,allowBatch}:{
  handoff:(keys:string[])=>void; allowBatch:boolean;
  detail:Detail; close:()=>void; confirm:(publish:boolean,keys:string[])=>void; disabled:boolean; canPublish:boolean;
}) {
  const [checked,setChecked]=useState(new Set<string>());
  const keys=detail.files.map(fileKey);
  const complete=requiresFileReview(detail) && filesConfirmed(detail,[...checked]);
  const [index, setIndex] = useState(0);
  const cardRefs = useRef<Array<HTMLElement | null>>([]);

  function mark(key: string, value: boolean) {
    const next = new Set(checked);
    if (value) next.add(key);
    else next.delete(key);
    setChecked(next);
  }

  function jumpTo(targetIndex: number) {
    if (targetIndex < 0 || targetIndex >= detail.files.length) return;
    setIndex(targetIndex);
    cardRefs.current[targetIndex]?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
  }

  function jumpNextUnchecked() {
    for (let step = 1; step <= keys.length; step++) {
      const next = (index + step) % keys.length;
      if (!checked.has(keys[next])) return jumpTo(next);
    }
  }

  return <AccessibleModal open title="核对完整候选" onClose={close} maxWidthClass="max-w-5xl">
    <p className="text-sm text-[var(--sub)] [overflow-wrap:anywhere]" aria-live="polite">
      {detail.title} · 第 {detail.current_revision} 次修订 · 已核对 {checked.size} / {detail.files.length} 个文件（请逐一审阅完整正文后勾选确认）
    </p>
    <progress className="my-3 block h-1.5 w-full" aria-label="文件核对进度" value={checked.size} max={keys.length || 1} />
    <div className="grid h-[58dvh] min-h-96 grid-rows-[auto_minmax(0,1fr)] gap-3 text-xs md:grid-cols-[260px_minmax(0,1fr)] md:grid-rows-1">
      <aside aria-label="文件核对清单" className="flex max-h-32 flex-col gap-2 overflow-auto p-1 md:max-h-none">
        <ul className="space-y-1">
          {detail.files.map((file, i) => {
            const isChecked = checked.has(keys[i]);
            const isActive = index === i;
            return (
              <li key={`${keys[i]}:${i}`}>
                <button
                  type="button"
                  aria-current={isActive ? 'true' : undefined}
                  onClick={() => jumpTo(i)}
                  className={`flex w-full flex-wrap items-center gap-1.5 rounded-lg border px-2.5 py-2 text-left transition-colors ${
                    isActive
                      ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--ink)]'
                      : 'border-transparent hover:bg-[var(--tint2)]'
                  }`}
                >
                  <FileBadges file={file} />
                  {isChecked && (
                    <span className="ml-auto inline-flex items-center gap-0.5 text-[11px] font-medium text-[var(--accent)]">
                      <Check size={13} aria-hidden="true" />已核对
                    </span>
                  )}
                  <span className="w-full font-mono text-[11px] text-[var(--ink)] [overflow-wrap:anywhere]">{file.file_path}</span>
                </button>
              </li>
            );
          })}
        </ul>
        {detail.files.length > 1 && (
          <div className="mt-auto flex flex-wrap gap-1 border-t border-[var(--line-soft)] pt-2">
            <button type="button" className="wb-btn px-2 py-1 text-xs" disabled={index <= 0} onClick={() => jumpTo(index - 1)}>上一文件</button>
            <button type="button" className="wb-btn px-2 py-1 text-xs" disabled={index >= keys.length - 1} onClick={() => jumpTo(index + 1)}>下一文件</button>
            <button type="button" className="wb-btn wb-btn-border w-full text-xs" disabled={complete} onClick={jumpNextUnchecked}>定位下一未核对</button>
          </div>
        )}
      </aside>
      <div className="min-w-0 space-y-3 overflow-auto md:border-l md:border-[var(--line)] md:pl-4">
        {detail.files.length === 0 ? (
          <p className="wb-empty">当前修订暂无可核对文件。</p>
        ) : (
          detail.files.map((file, i) => (
            <CandidateFileCard
              key={`${keys[i]}:${i}`}
              file={file}
              checked={checked.has(keys[i])}
              active={index === i}
              onFocus={() => setIndex(i)}
              onToggle={value => {
                setIndex(i);
                mark(keys[i], value);
              }}
              sectionRef={node => { cardRefs.current[i] = node; }}
            />
          ))
        )}
      </div>
    </div>
    <div className="sticky bottom-0 mt-3 flex flex-wrap items-center gap-2 border-t border-[var(--line)] bg-[var(--sheet)] py-3 pb-[max(12px,env(safe-area-inset-bottom))]">
      <button className="wb-btn wb-btn-primary" data-review-confirm disabled={disabled || !complete || !canPublish} onClick={()=>confirm(true,keys)}>批准并发布</button>
      <button className="wb-btn wb-btn-border" disabled={!complete || disabled} onClick={()=>handoff(keys)}>仅批准，等待提交</button>
      <button className="wb-btn wb-btn-border" disabled={!complete || !allowBatch} onClick={()=>confirm(false,keys)}>加入批量预览</button>
      {!canPublish && <small className="text-[var(--sub)]">发布需要知识资产与构建权限。</small>}
    </div>
  </AccessibleModal>;
}
