import { useContext, useEffect, useId, useRef, useState } from 'react';
import { Search } from 'lucide-react';
import type { getEvolutionInbox, InboxPage, InboxRow } from '../lib/distillationApi';
import { PRIORITY_META } from '../lib/reviewLabels';
import { StatusBadge } from './ui/StatusBadge';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { ReviewSummary, STAGES, reviewActions as actions, reviewChannels as channels } from './ReviewOverview';
import { PageControls } from './ui/PageControls';

export type QueueFilter = NonNullable<Parameters<typeof getEvolutionInbox>[1]> & { preset?: string };
const commitActions = {
  failed: '重新提交审批版本', conflict: '重新审校', needs_reconcile: '对账恢复提交',
};

const presets: Record<string, QueueFilter> = {
  每日优先处理: { view: 'actionable' },
  本周业务纠错: { source: 'correction' },
  待转正指标: { pendingMetric: true },
};
export function rowKey(row: InboxRow) {
  return (
    row.work_key || (row.case_id ? `case:${row.case_id}` : row.proposal_id ? `proposal:${row.proposal_id}` : `${row.work_kind}:${row.work_id}`)
  );
}

export function includesCase(row: InboxRow, id: string) {
  return row.case_id === id || !!row.case_ids?.includes(id);
}

type Props = {
  buttons: Map<string, HTMLButtonElement>;
  data: InboxPage;
  filter: QueueFilter;
  change: (filter: QueueFilter, paging?: boolean) => void;
  select: (row: InboxRow) => void;
  current?: string;
  busy: boolean;
  warehouse: boolean;
  sources?: Record<string, string>;
  expired: boolean;
  refresh: () => void;
  dirtyIds?: ReadonlySet<string>;
  selectedBatchIds?: ReadonlySet<string>;
};

function Filters({ filter, warehouse, change }: Pick<Props, 'filter' | 'warehouse' | 'change'>) {
  const [keyword, setKeyword] = useState(filter.keyword ?? '');
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const id = useId();
  useEffect(() => {
    setKeyword(filter.keyword ?? '');
  }, [filter.keyword]);
  const update = (patch: QueueFilter) =>
    change({
      ...filter,
      preset: undefined,
      pendingMetric: undefined,
      updatedSince: undefined,
      ...patch,
      page: 1,
    });
  const active = filter.preset
    ? 1
    : [
        filter.view && filter.view !== 'actionable',
        filter.source,
        filter.priority,
        filter.next_action,
        filter.pendingMetric,
        filter.updatedSince,
        filter.stage,
        filter.keyword,
      ].filter(Boolean).length;
  function close() {
    setOpen(false);
    trigger.current?.focus();
  }
  function applyPreset(preset: string) {
    const start = new Date();
    start.setHours(0, 0, 0, 0);
    start.setDate(start.getDate() - ((start.getDay() + 6) % 7));
    setKeyword('');
    change({ ...presets[preset], preset, page: 1, updatedSince: preset === '本周业务纠错' ? start.getTime() : undefined });
  }
  return (
    <div
      className="relative flex gap-1.5"
      onKeyDown={(event) => {
        if (open && event.key === 'Escape') {
          event.preventDefault();
          close();
        }
      }}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false);
      }}
    >
      <form
        className="flex min-w-0 flex-1 rounded-lg border border-[var(--line)] bg-[var(--sheet)]"
        onSubmit={(event) => {
          event.preventDefault();
          update({ keyword: keyword.trim() });
          setOpen(false);
        }}
      >
        <input
          type="search"
          aria-label="事项关键词"
          placeholder="搜索事项"
          className="min-w-0 flex-1 bg-transparent pl-2 text-xs"
          value={keyword}
          onChange={(event) => setKeyword(event.target.value)}
        />
        <button type="submit" aria-label="搜索" className="min-h-9 px-1.5">
          <Search size={15} />
        </button>
      </form>
      <select
        aria-label="事项来源"
        className="w-28 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-1 text-xs"
        value={filter.source ?? ''}
        onChange={(event) => update({ source: event.target.value || undefined })}
      >
        <option value="">全部来源</option>
        {Object.entries(channels).map(([key, label]) =>
          warehouse || !['b_zone_alignment', 'coldstart'].includes(key) ? (
            <option key={key} value={key}>
              {label}
            </option>
          ) : null
        )}
      </select>
      <Button ref={trigger} aria-expanded={open} aria-controls={id} size="sm" onClick={() => setOpen(!open)}>
        筛选{active > 0 && <StatusBadge tone="green">{active}</StatusBadge>}
      </Button>
      {open && (
        <div
          id={id}
          role="group"
          aria-label="筛选条件"
          className="absolute inset-x-0 top-full z-20 mt-1 grid grid-cols-2 gap-2 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-3 shadow-lg [&>div]:min-w-0"
        >
          <SelectField id="inbox-preset" label="个人筛选预设" value={filter.preset ?? ''} onChange={(e) => applyPreset(e.target.value)}>
            <option value="">全部事项</option>
            {Object.keys(presets).map((key) => (
              <option key={key}>{key}</option>
            ))}
          </SelectField>
          <SelectField
            id="inbox-view"
            label="处理范围"
            value={filter.view ?? 'all'}
            onChange={(e) => update({ view: e.target.value as QueueFilter['view'] })}
          >
            <option value="all">全部处理范围</option>
            <option value="actionable">只看我能处理的</option>
            <option value="waiting_others">等待他人</option>
            <option value="waiting_system">等待系统</option>
          </SelectField>
          <SelectField id="inbox-stage" label="处理阶段" value={filter.stage ?? ''}
            onChange={(e) => change({ ...filter, stage: (e.target.value || undefined) as QueueFilter['stage'], page: 1 })}>
            <option value="">全部阶段</option>
            {Object.entries(STAGES).map(([value, stage]) => <option key={value} value={value}>{stage.title}</option>)}
          </SelectField>
          <SelectField
            id="inbox-priority"
            label="优先级"
            value={filter.priority ?? ''}
            onChange={(e) => update({ priority: (e.target.value || undefined) as InboxRow['priority'] })}
          >
            <option value="">全部优先级</option>
            {Object.keys(PRIORITY_META).map((p) => (
              <option key={p}>{p}</option>
            ))}
          </SelectField>
          <SelectField
            id="inbox-action"
            label="下一步"
            value={filter.next_action ?? ''}
            onChange={(e) => update({ next_action: (e.target.value || undefined) as InboxRow['next_action'] })}
          >
            <option value="">全部下一步</option>
            {Object.entries(actions).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </SelectField>
          <Button
            size="sm"
            onClick={() => {
              setKeyword('');
              change({ view: 'actionable', page: 1 });
              close();
            }}
          >
            重置筛选
          </Button>
          <Button size="sm" onClick={close}>
            完成
          </Button>
        </div>
      )}
    </div>
  );
}

export function EvolutionInboxQueue(props: Props) {
  const { data, filter, change, select, current, busy, expired, refresh, buttons } = props;
  const summary = useContext(ReviewSummary);
  const actionable = summary ? summary.counts?.actionable_total : data.actionable_total;
  return (
    <aside aria-label="演进事项" className="min-h-80 min-w-0 space-y-2 text-sm">
      <Filters filter={filter} change={change} warehouse={props.warehouse} />
      <div className="flex justify-between gap-1 text-xs tabular-nums text-[var(--sub)]">
        <span>待我处理 {actionable ?? '未知'}</span>
        <span>匹配 {data.matched_total ?? '未知'}</span>
        <span>快照 {data.snapshot_total ?? '未知'}</span>
      </div>
      {expired && (
        <Notice
          role="alert"
          tone="warning"
          action={
            <Button size="sm" onClick={refresh}>
              刷新列表
            </Button>
          }
        >
          五分钟快照已过期，草稿已保留。
        </Notice>
      )}
      {data.truncated && <Notice tone="warning">已截断至前 {data.snapshot_total} 条，请缩小筛选条件</Notice>}
      <PageControls
        prefix="inbox"
        page={data.page}
        totalPages={data.total_pages}
        busy={busy || expired}
        setPage={(update) => change({ ...filter, page: update(data.page) }, true)}
      />
      {!data.items.length && <EmptyState title="暂无匹配事项" />}
      {data.items.map((row) => {
        const key = rowKey(row);
        const problem = row.delivery_problem;
        return (
          <button
            type="button"
            key={key}
            ref={(node) => {
              if (node) buttons.set(key, node);
              else buttons.delete(key);
            }}
            data-testid={`distill-item-${row.proposal_id ?? row.case_id ?? row.work_id}`}
            aria-pressed={current === key}
            onClick={() => select(row)}
            disabled={busy}
            className="block w-full space-y-1.5 rounded-lg border border-[var(--line)] bg-[var(--sheet)] p-2.5 text-left [overflow-wrap:anywhere] hover:border-[var(--control-border)] motion-safe:transition-colors aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold"
          >
            <span className="block">{row.title}</span>
            <span className="flex flex-wrap items-center gap-1 text-xs text-[var(--sub)]">
              {row.source_channels.map((source) => (
                <StatusBadge key={source} tone="neutral">
                  {channels[source] ?? props.sources?.[source] ?? source}
                </StatusBadge>
              ))}
              {row.stage && <StatusBadge tone={STAGES[row.stage].tone}>{STAGES[row.stage].title}</StatusBadge>}
              <StatusBadge tone={PRIORITY_META[row.priority].tone}>
                {row.priority} · {PRIORITY_META[row.priority].label}
              </StatusBadge>
              {problem ? (
                <StatusBadge tone="danger">
                  {problem === 'build_failed' ? '构建失败' : '提交异常'} ·{' '}
                  {row.next_action === 'recover_commit' && problem !== 'build_failed' ? commitActions[problem] : actions[row.next_action]}
                </StatusBadge>
              ) : (
                actions[row.next_action]
              )}
              {row.case_ids && row.case_ids.length > 1 && <StatusBadge tone="info">合并 {row.case_ids.length} 项</StatusBadge>}
              {row.work_kind === 'alignment' && (row.alignment_side === 'c_live' ? '线上版本' : '已提交版本')}
              {row.proposal_id && props.dirtyIds?.has(row.proposal_id) && <StatusBadge tone="amber">已改未存</StatusBadge>}
              {row.proposal_id && props.selectedBatchIds?.has(row.proposal_id) && <StatusBadge tone="green">已选批量</StatusBadge>}
            </span>
          </button>
        );
      })}
    </aside>
  );
}
