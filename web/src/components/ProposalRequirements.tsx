import { useId } from 'react';
import { labelOf, PENDING_STATUS_META, SOURCE_CHANNEL_LABELS, SOURCE_KIND_LABELS, VERDICT_OPTIONS } from '../lib/reviewLabels';
import type { ConflictRecord, PendingItemRecord } from './DistillationReviewTabs';
import { ReviewMarkdownView } from './ReviewMarkdownView';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';

type Verdict = typeof VERDICT_OPTIONS[number]['value'];
const VALID_VERDICTS = new Set<string>(VERDICT_OPTIONS.map(option => option.value));

function asValidVerdict(value?: string | null): Verdict | undefined {
  const trimmed = value?.trim();
  return trimmed && VALID_VERDICTS.has(trimmed) ? (trimmed as Verdict) : undefined;
}

interface PersonalSource {
  source_id: string;
  source_channel?: string;
  source_kind?: string;
  reporter?: string;
  claim?: string;
  summary?: string;
  savedVerdict?: string | null;
  savedRevision?: number | null;
}

export interface ProposalRequirementsProps {
  proposalId: string;
  currentRevision: number;
  personalSources: PersonalSource[];
  verdictDrafts: Record<string, Verdict>;
  onChangeVerdict: (sourceId: string, verdict: Verdict) => void;
  onSaveVerdicts: () => void;
  onResetVerdicts: () => void;
  verdictNote: string;
  onChangeVerdictNote: (val: string) => void;
  conflicts: ConflictRecord[];
  onQuickResolveConflict?: (conflictId: string, side: 'side_a' | 'side_b', rationale: string) => void;
  onChangeConflict?: (conflictId: string, patch: Pick<ConflictRecord, 'status' | 'resolution_rationale'>) => void;
  pendingItems: PendingItemRecord[];
  onChangePendingItem?: (itemId: string, patch: Pick<PendingItemRecord, 'status' | 'resolution_note'>) => void;
  ambiguities: Array<{ item_id?: string; old_field?: string; candidates?: string[]; selected_candidate?: string }>;
  clarificationDraft: Record<string, string>;
  onChangeClarification?: (itemId: string, val: string) => void;
  onSaveBlockingDraft?: () => void;
  hasBlockingDraftChanges?: boolean;
  requiresDisclosure?: boolean;
  disclosed?: boolean;
  onChangeDisclosed?: (checked: boolean) => void;
  readOnly?: boolean;
  busy?: boolean;
  verdictsDisabled?: boolean;
  staleVerdictNotice?: string;
}

const field = 'min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[13px]';
const card = 'min-w-0 space-y-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3';

function PersonalVerification(props: ProposalRequirementsProps) {
  const group = useId();
  const rows = props.personalSources.map(source => {
    const rawSaved = source.savedRevision === props.currentRevision ? source.savedVerdict?.trim() : undefined;
    const saved = asValidVerdict(rawSaved);
    const invalidSaved = Boolean(rawSaved && !saved);
    const draft = Object.hasOwn(props.verdictDrafts, source.source_id) ? asValidVerdict(props.verdictDrafts[source.source_id]) : undefined;
    return { source, saved, invalidSaved, choice: draft ?? saved, changed: !!draft && draft !== saved };
  });
  const canSave = rows.every(row => row.choice) && rows.some(row => row.changed);
  return <section className="space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">个人核验</h3>
      <span className="text-[var(--accent)]">已保存 {rows.filter(row => row.saved).length} / {rows.length}</span>
    </div>
    {props.staleVerdictNotice && <Notice tone="warning">{props.staleVerdictNotice}</Notice>}
    {rows.map(({ source, saved, invalidSaved, choice, changed }, index) => {
      const id = source.source_id;
      const kind = labelOf(SOURCE_KIND_LABELS, source.source_kind, labelOf(SOURCE_CHANNEL_LABELS, source.source_channel, '个人来源'));
      const stale = source.savedRevision != null && source.savedRevision !== props.currentRevision;
      return <fieldset className={card} key={id} data-testid={`verify-source-${id}`} data-source-id={id}>
        <legend className="px-1 font-medium">{kind} #{index + 1}{source.reporter && ` · ${source.reporter}`}</legend>
        {source.claim && <ReviewMarkdownView compact text={source.claim} />}
        {source.summary && source.summary !== source.claim && <ReviewMarkdownView compact text={source.summary} />}
        {!source.claim && !source.summary && <small className="text-[var(--sub)]">来源编号 · {id}</small>}
        {saved && <StatusBadge tone="green">已保存 · {VERDICT_OPTIONS.find(option => option.value === saved)?.label}</StatusBadge>}
        {invalidSaved && <p className="text-[var(--warning)]">历史核验结论无效，请重新选择</p>}
        {stale && <p className="text-[var(--warning)]">修订已变更，请重新核验</p>}
        {changed && <StatusBadge tone="amber">待保存</StatusBadge>}
        <div className="grid grid-cols-2 gap-2">
          {VERDICT_OPTIONS.map(({ value, label }) => <label className="wb-verdict-pill" key={value}>
            <input type="radio" name={`${group}-${props.proposalId}-${id}`} value={value} checked={choice === value}
              onChange={() => props.onChangeVerdict(id, value)} />{label}
          </label>)}
        </div>
      </fieldset>;
    })}
    <textarea className={`${field} w-full`} aria-label="核验说明" placeholder="核验说明（选填）" rows={2}
      value={props.verdictNote} onChange={event => props.onChangeVerdictNote(event.target.value)} />
    <div className="flex flex-wrap gap-2">
      <button type="button" className="wb-btn wb-btn-primary" disabled={!canSave} onClick={props.onSaveVerdicts}>保存核验结果</button>
      <button type="button" className="wb-btn wb-btn-border" onClick={props.onResetVerdicts}>重置核验</button>
    </div>
  </section>;
}

function ConflictCard({ conflict, index, onChangeConflict, onQuickResolveConflict }: {
  conflict: ConflictRecord;
  index: number;
} & Pick<ProposalRequirementsProps, 'onChangeConflict' | 'onQuickResolveConflict'>) {
  const id = conflict.conflict_id ?? `cnf_${index}`;
  const rationale = conflict.resolution_rationale ?? '';
  const resolved = conflict.status === 'resolved' && rationale.trim() !== '';
  return <div className={card} data-testid={`conflict-card-${id}`}>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h4 className="font-medium">{conflict.target_ref || `冲突 ${index + 1}`}</h4>
      <span data-testid={`conflict-status-${id}`}>
        <StatusBadge tone={resolved ? 'green' : 'danger'}>{resolved ? '已裁决' : '未裁决'}</StatusBadge>
      </span>
    </div>
    <div className="grid gap-2 min-[721px]:grid-cols-2">
      {(['side_a', 'side_b'] as const).map(key => {
        const side = conflict[key];
        const label = key === 'side_a' ? '来源 A' : '来源 B';
        return <div key={key} className="flex min-w-0 flex-col gap-2 rounded-lg bg-[var(--rail)] p-3">
          <div><strong>{label}</strong> · {side?.source_ref || side?.doc_id || '未注明'}
            {side?.version_id && `@${side.version_id}`}{side?.lines && ` (${side.lines})`}</div>
          <ReviewMarkdownView compact text={side?.claim || '未提供口径'} />
          <p className="grow text-xs text-[var(--sub)]">适用范围 · {side?.scope || conflict.scope || '未注明'}
            {' '}有效期 · {side?.effective_window || conflict.effective_window || '未注明'}</p>
          {onQuickResolveConflict && <button type="button" className="wb-btn wb-btn-border" disabled={!side?.claim?.trim()}
            onClick={() => onQuickResolveConflict(id, key, rationale.trim() || side?.claim || '')}>采用{label} 口径</button>}
        </div>;
      })}
    </div>
    <div className="flex flex-wrap gap-2">
      <input className={`${field} grow`} aria-label={`冲突 ${index + 1} 的裁决理由`} placeholder="填写裁决理由"
        data-testid={`input-conflict-rationale-${id}`} value={rationale} disabled={!onChangeConflict}
        onChange={event => onChangeConflict?.(id, { resolution_rationale: event.target.value })} />
      <select className={field} aria-label={`冲突 ${index + 1} 的裁决状态`} data-testid={`select-conflict-status-${id}`}
        value={conflict.status ?? 'open'} disabled={!onChangeConflict} onChange={event => onChangeConflict?.(id, { status: event.target.value })}>
        <option value="open">未裁决</option><option value="resolved">已裁决</option>
      </select>
    </div>
    {conflict.status === 'resolved' && !rationale.trim() && <p className="text-[var(--warning)]">请补充裁决理由</p>}
  </div>;
}

function PendingItem({ item, index, onChangePendingItem }: {
  item: PendingItemRecord;
  index: number;
  onChangePendingItem: ProposalRequirementsProps['onChangePendingItem'];
}) {
  const id = item.item_id ?? `pnd_${index}`;
  const status = item.status ?? 'UNRESOLVED';
  const meta = Object.hasOwn(PENDING_STATUS_META, status) ? PENDING_STATUS_META[status as keyof typeof PENDING_STATUS_META]
    : { label: '状态待确认', hint: '请核对来源后再处理。', tone: 'neutral' as const };
  const missingNote = item.required !== false && status === 'RESOLVED' && !item.resolution_note?.trim();
  return <div className={card} data-testid={`pending-item-${id}`}>
    <div className="flex flex-wrap justify-between gap-2">
      <strong>{item.target_ref && `[${item.target_ref}] `}{item.description}</strong>
      <StatusBadge tone={meta.tone}>{meta.label}</StatusBadge>
    </div>
    <p className="text-[13px] text-[var(--sub)]">{meta.hint}</p>
    {status !== 'QUARANTINED' && <div className="flex flex-wrap gap-2">
      <input className={`${field} grow`} aria-label={`核验项 ${index + 1} 的备注`} placeholder="核对备注"
        data-testid={`input-pending-note-${id}`} value={item.resolution_note ?? ''} disabled={!onChangePendingItem}
        onChange={event => onChangePendingItem?.(id, { resolution_note: event.target.value })} />
      <select className={field} aria-label={`核验项 ${index + 1} 的状态`} data-testid={`select-pending-status-${id}`}
        value={status} disabled={!onChangePendingItem} onChange={event => onChangePendingItem?.(id, { status: event.target.value })}>
        {!Object.hasOwn(PENDING_STATUS_META, status) && <option value={status}>{meta.label}</option>}
        {Object.entries(PENDING_STATUS_META).filter(([key]) => key !== 'QUARANTINED').map(([key, value]) =>
          <option key={key} value={key}>{value.label}</option>)}
      </select>
    </div>}
    {missingNote && <p className="text-[var(--warning)]">请补充核对备注后再保存</p>}
  </div>;
}

function isAmbiguityUnresolved(
  item: ProposalRequirementsProps['ambiguities'][number],
  clarificationDraft: Record<string, string>,
  index: number,
): boolean {
  const id = item.item_id ?? `amb_${index}`;
  const selected = clarificationDraft[id] ?? item.selected_candidate ?? '';
  const candidates = item.candidates ?? [];
  return !selected || (candidates.length > 0 && !candidates.includes(selected));
}

export function ProposalRequirements(props: ProposalRequirementsProps) {
  const { personalSources, conflicts, pendingItems, ambiguities, clarificationDraft, requiresDisclosure, hasBlockingDraftChanges } = props;
  const openConflicts = conflicts.map((conflict, index) => ({ conflict, index }))
    .filter(({ conflict }) => hasBlockingDraftChanges || conflict.status !== 'resolved' || !conflict.resolution_rationale?.trim());
  const visiblePending = pendingItems.map((item, index) => ({ item, index }))
    .filter(({ item }) => item.required !== false && (hasBlockingDraftChanges || item.status !== 'RESOLVED' || !item.resolution_note?.trim()));
  const visibleAmbiguities = ambiguities.map((item, index) => ({ item, index }))
    .filter(({ item, index }) => hasBlockingDraftChanges || isAmbiguityUnresolved(item, clarificationDraft, index));

  if (!hasBlockingDraftChanges && !personalSources.length && !openConflicts.length && !visiblePending.length && !visibleAmbiguities.length && !requiresDisclosure) {
    return null;
  }

  const invalidResolvedConflict = openConflicts.some(({ conflict }) =>
    conflict.status === 'resolved' && !conflict.resolution_rationale?.trim(),
  );
  const invalidResolvedPending = visiblePending.some(({ item }) =>
    item.required !== false && item.status === 'RESOLVED' && !item.resolution_note?.trim(),
  );
  const showSave = Boolean(hasBlockingDraftChanges && props.onSaveBlockingDraft);
  const saveBlocked = invalidResolvedConflict || invalidResolvedPending;

  return <fieldset disabled={props.readOnly || props.busy} aria-label="核验与裁决"
    className="wb-card min-w-0 space-y-4 p-4 text-sm [overflow-wrap:anywhere]">
    {personalSources.length > 0 && <fieldset className="min-w-0" disabled={props.verdictsDisabled}><PersonalVerification {...props} /></fieldset>}
    {openConflicts.length > 0 && <section data-testid="distill-conflicts-section" className="space-y-2">
      <h3 className="font-semibold">冲突裁决</h3>
      {openConflicts.map(({ conflict, index }) => <ConflictCard key={conflict.conflict_id ?? index} conflict={conflict} index={index}
        onChangeConflict={props.onChangeConflict} onQuickResolveConflict={props.onQuickResolveConflict} />)}
    </section>}
    {visiblePending.length > 0 && <section data-testid="distill-pending-items-section" className="space-y-2">
      <h3 className="font-semibold">待核验必要项</h3>
      {visiblePending.map(({ item, index }) => <PendingItem key={item.item_id ?? index} item={item} index={index} onChangePendingItem={props.onChangePendingItem} />)}
    </section>}
    {visibleAmbiguities.length > 0 && <section data-testid="distill-ambiguity-box" className="space-y-2">
      <h3 className="font-semibold">对齐歧义澄清</h3>
      {visibleAmbiguities.map(({ item, index }) => {
        const id = item.item_id ?? `amb_${index}`;
        return <label key={id} className="flex flex-wrap items-center justify-between gap-2">
          {item.old_field || id}
          <select className={field} data-testid={`clarify-select-${id}`} disabled={!props.onChangeClarification}
            value={props.clarificationDraft[id] ?? item.selected_candidate ?? ''} onChange={event => props.onChangeClarification?.(id, event.target.value)}>
            <option value="">请选择唯一候选字段</option>
            {item.candidates?.map(candidate => <option key={candidate} value={candidate}>{candidate}</option>)}
          </select>
        </label>;
      })}
    </section>}
    {showSave && <div className="flex flex-wrap items-center gap-2">
      <button type="button" className="wb-btn wb-btn-primary" disabled={saveBlocked} onClick={props.onSaveBlockingDraft}>保存裁决草稿</button>
      {saveBlocked && <span className="text-xs text-[var(--warning)]">请先补齐已裁决冲突的理由或已解决核验项的备注</span>}
    </div>}
    {requiresDisclosure && <Notice tone="warning">
      <label className="flex items-center gap-2 font-medium">
        <input type="checkbox" checked={!!props.disclosed} disabled={!props.onChangeDisclosed}
          onChange={event => props.onChangeDisclosed?.(event.target.checked)} />
        已核对专题标题、正文、示例、摘要和引用，确认可向项目知识读者披露。
      </label>
    </Notice>}
  </fieldset>;
}
