import { useEffect, useId, useState, type ReactNode } from 'react';
import { Search, X } from 'lucide-react';
import { formatShortTime, labelOf, PROPOSAL_STATUS_LABELS, SOURCE_CHANNEL_LABELS } from '../lib/reviewLabels';
import { EmptyState } from './ui/EmptyState';
import { StatusBadge } from './ui/StatusBadge';
import type { DistillationProposalSummary } from '../lib/distillationApi';

export type ReviewQueueTab = 'pending' | 'all' | 'clues';
export interface ReviewQueueFilters {
  keyword: string;
  source: string;
  layer: string;
  status: string;
}
export interface QueueItemPresentation {
  statusLabel: string;
  statusTone: 'green' | 'amber' | 'danger' | 'neutral';
  sourceLabel: string;
  layers: Array<{ layer: string; label: string; count: number }>;
  proposerText: string;
  reviewerText: string;
  updatedAtText?: string;
  evidenceOnly?: boolean;
}
export interface ReviewProposalQueueProps {
  activeTab: ReviewQueueTab;
  onTabChange: (tab: ReviewQueueTab) => void;
  pendingCount: number | null;
  allCount: number | null;
  cluesCount: number | null;
  items: DistillationProposalSummary[];
  selectedId: string | null;
  onSelect: (proposalId: string) => void;
  presentItem?: (item: DistillationProposalSummary) => QueueItemPresentation;
  dirtyIds?: ReadonlySet<string>;
  selectedBatchIds?: ReadonlySet<string>;
  filters: ReviewQueueFilters;
  onFiltersChange: (next: ReviewQueueFilters) => void;
  page: number;
  total: number;
  pageSize?: number;
  onPageChange: (page: number) => void;
  loading: boolean;
  error?: ReactNode;
  warehouse: boolean;
  cluesSlot?: ReactNode;
  itemButtonRefs?: Map<string, HTMLButtonElement>;
  disabled?: boolean;
}

export function ReviewProposalQueue(props: ReviewProposalQueueProps) {
  const { activeTab, onTabChange, pendingCount, allCount, cluesCount, disabled } = props;
  const id = useId();
  const tabs = [['pending', '待审批', pendingCount], ['all', '全部提案', allCount], ['clues', '线索', cluesCount]] as const;
  return <aside aria-label="知识审校队列" className="min-w-0 space-y-3 text-sm text-[var(--ink)]">
    <div role="tablist" aria-label="审校范围" className="wb-segment w-full text-xs">
      {tabs.map(([tab, label, count], index) => <button key={tab} type="button" role="tab" id={`${id}-${tab}`}
        disabled={disabled} aria-selected={activeTab === tab} aria-controls={id} tabIndex={activeTab === tab ? 0 : -1}
        className={`wb-segment-btn px-1 ${activeTab === tab ? 'is-active' : ''}`} onClick={() => onTabChange(tab)}
        onKeyDown={event => {
          const next = { ArrowLeft: (index + 2) % 3, ArrowRight: (index + 1) % 3, Home: 0, End: 2 }[event.key];
          if (next === undefined) return;
          event.preventDefault();
          event.currentTarget.parentElement?.querySelectorAll('button')[next]?.focus();
          onTabChange(tabs[next][0]);
        }}>
        {label}{count !== null && ` ${count}`}
      </button>)}
    </div>
    <div id={id} role="tabpanel" aria-labelledby={`${id}-${activeTab}`} className="space-y-2">
      {activeTab === 'clues' ? <>
        <p className="text-xs leading-relaxed text-[var(--sub)]">尚未成稿的原始问题与待归属线索，独立于提案审批</p>
        {props.cluesSlot}
      </> : <ProposalList {...props} />}
    </div>
  </aside>;
}

const statuses = { ...PROPOSAL_STATUS_LABELS, pending_review: '待审批' };
const layers = [
  { layer: 'ontology', label: '本体', directory: 'ontology' },
  { layer: 'semantic', label: '语义模型', directory: 'semantic_models' },
  { layer: 'mappings', label: '映射', directory: 'mappings' },
  { layer: 'knowledge', label: '知识专题', directory: 'knowledge' },
];

function defaultPresentation(item: DistillationProposalSummary): QueueItemPresentation {
  const { status, approved_by_username: approver, rejected_by_username: rejecter } = item;
  const statusLabel = labelOf(statuses, status);
  let reviewerText = statusLabel;
  let statusTone: QueueItemPresentation['statusTone'] = 'neutral';
  if (status === 'pending_review') {
    reviewerText = '等待审批';
    statusTone = 'amber';
  } else if (status === 'approved') {
    reviewerText = approver ? `${approver}批准` : '已批准';
    statusTone = 'green';
  } else if (status === 'rejected') {
    reviewerText = rejecter ? `${rejecter}驳回` : '已驳回';
    statusTone = 'danger';
  }
  const paths = item.file_paths.map(path => path.replace(/^c_zone\//, ''));
  return {
    statusLabel, statusTone, reviewerText,
    sourceLabel: labelOf(SOURCE_CHANNEL_LABELS, item.source, '未知来源'),
    proposerText: item.created_by_username ? `${item.created_by_username}提出` : '提出者未知',
    updatedAtText: formatShortTime(item.updated_at),
    evidenceOnly: item.commit_status === 'evidence_only' || (item.file_count === 0 && !!item.evidence_sha256),
    layers: layers.flatMap(({ layer, label, directory }) => {
      const count = paths.filter(path => path.startsWith(`${directory}/`)).length;
      return count ? [{ layer, label, count }] : [];
    }),
  };
}

const field = 'min-w-0 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1.5 text-xs';

function ProposalList(props: ReviewProposalQueueProps) {
  const { filters, onFiltersChange, warehouse, activeTab, loading, disabled, error, items,
    page, pageSize = 20, total, onPageChange, presentItem = defaultPresentation } = props;
  const [keyword, setKeyword] = useState(filters.keyword);
  const [expanded, setExpanded] = useState(false);
  useEffect(() => setKeyword(filters.keyword), [filters.keyword, activeTab]);
  const count = [filters.source, filters.layer, activeTab === 'all' && filters.status].filter(Boolean).length;
  const filtered = count > 0 || !!filters.keyword;
  function reset() {
    setKeyword('');
    onFiltersChange({ keyword: '', source: '', layer: '', status: '' });
  }
  function search(value: string) {
    setKeyword(value);
    onFiltersChange({ ...filters, keyword: value });
  }
  return <>
    <form className="flex gap-1" onSubmit={event => { event.preventDefault(); search(keyword.trim()); }}>
      <div className={`${field} flex flex-1 items-center gap-1 py-0 pr-0`}>
        <input className="min-w-0 flex-1 bg-transparent py-2" aria-label="提案关键词" placeholder="搜索提案"
          maxLength={200} disabled={disabled} value={keyword} onChange={event => setKeyword(event.target.value)} />
        {(keyword || filters.keyword) && <button type="button" disabled={disabled} className="wb-icon-btn"
          aria-label="清空搜索" onClick={() => search('')}><X size={14} /></button>}
        <button type="submit" disabled={disabled} className="wb-icon-btn" aria-label="搜索提案"><Search size={16} /></button>
      </div>
      <button type="button" disabled={disabled} className="wb-btn wb-btn-border px-2" aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}>筛选{count > 0 && <span className="wb-chip px-1.5">{count}</span>}</button>
    </form>
    {expanded && <fieldset disabled={disabled} className="grid min-w-0 grid-cols-2 gap-1.5">
      <select className={field} aria-label="提案来源" value={filters.source}
        onChange={event => onFiltersChange({ ...filters, source: event.target.value })}>
        <option value="">全部来源</option>
        {Object.entries(SOURCE_CHANNEL_LABELS).map(([value, label]) =>
          warehouse || !['b_zone_alignment', 'coldstart'].includes(value)
            ? <option key={value} value={value}>{label}</option> : null)}
      </select>
      <select className={field} aria-label="提案层级" value={filters.layer}
        onChange={event => onFiltersChange({ ...filters, layer: event.target.value })}>
        <option value="">全部层级</option>
        {layers.map(({ layer, label }) => warehouse || layer !== 'mappings'
          ? <option key={layer} value={layer}>{label}</option> : null)}
      </select>
      {activeTab === 'all' && <select className={field} aria-label="提案状态" value={filters.status}
        onChange={event => onFiltersChange({ ...filters, status: event.target.value })}>
        <option value="">全部状态</option>
        {Object.entries(statuses).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select>}
      <button type="button" className="wb-btn text-xs text-[var(--accent)]" onClick={reset}>重置筛选</button>
    </fieldset>}
    {error}
    {loading ? <p role="status" className="wb-empty">正在加载提案…</p> : items.length ? items.map(item => {
      const id = item.proposal_id;
      const view = presentItem(item);
      const blockers = item.blocking_count ?? item.unresolved_ambiguities_count;
      return <button key={id} type="button" data-testid={`distill-item-${id}`} disabled={disabled}
        aria-pressed={props.selectedId === id} onClick={() => props.onSelect(id)}
        ref={node => {
          if (node) props.itemButtonRefs?.set(id, node);
          else props.itemButtonRefs?.delete(id);
        }}
        className="block w-full space-y-1.5 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 text-left hover:bg-[var(--tint2)] aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)]">
        <span className="flex items-start justify-between gap-2">
          <span className="min-w-0 font-semibold">{item.title}</span>
          <span data-testid={`distill-status-${id}`}><StatusBadge tone={view.statusTone}>{view.statusLabel}</StatusBadge></span>
        </span>
        <span className="flex flex-wrap items-center gap-1 text-xs text-[var(--sub)]">
          <span>{view.sourceLabel}</span>
          {view.evidenceOnly ? <span className="wb-chip wb-chip-gray">仅证据</span> : view.layers.map(layer =>
            <span key={layer.layer} className="wb-chip wb-chip-gray px-1.5">{layer.label} {layer.count}</span>)}
          {props.dirtyIds?.has(id) && <span className="wb-chip wb-chip-amber">已改未存</span>}
          {props.selectedBatchIds?.has(id) && <span className="wb-chip">已选批量</span>}
          <span data-testid={`distill-blocking-badge-${id}`} className={blockers === 0 ? 'sr-only' : 'wb-chip wb-chip-amber'}>
            {blockers == null ? '阻塞数未知' : `${blockers} 项阻塞`}
          </span>
        </span>
        <span className="flex items-center justify-between gap-2 text-xs text-[var(--muted)]">
          <span className="truncate">{[view.proposerText, view.reviewerText].filter(Boolean).join(' · ')}</span>
          {view.updatedAtText && <span className="shrink-0">{view.updatedAtText}</span>}
        </span>
      </button>;
    }) : !error && <EmptyState title={filtered ? '暂无匹配的提案' : activeTab === 'pending' ? '暂无待审提案' : '暂无提案'}
      action={filtered && <button type="button" className="wb-btn wb-btn-border" disabled={disabled} onClick={reset}>清空筛选</button>} />}
    {(total > pageSize || page > 1) && <div className="flex items-center justify-between text-xs text-[var(--sub)]">
      <button type="button" className="wb-btn wb-btn-border" disabled={disabled || loading || page <= 1}
        onClick={() => onPageChange(page - 1)}>上一页</button>
      第 {page} 页 · 共 {total} 项
      <button type="button" className="wb-btn wb-btn-border" disabled={disabled || loading || page * pageSize >= total}
        onClick={() => onPageChange(page + 1)}>下一页</button>
    </div>}
  </>;
}
