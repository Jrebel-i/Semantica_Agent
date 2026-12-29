import { useEffect, useState } from 'react';
import type { getEvolutionInbox, InboxPage, InboxRow } from '../lib/distillationApi';
import { INBOX_ACTION_LABELS, PRIORITY_META } from '../lib/reviewLabels';
import { StatusBadge } from './ui/StatusBadge';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField, TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { STAGES } from './ReviewOverview';
import { PageControls } from './ui/PageControls';

export type QueueFilter = NonNullable<Parameters<typeof getEvolutionInbox>[1]> & { preset?: string };
const toggle = 'flex-1 aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold';
const presets: Record<string, QueueFilter> = {
  每日优先处理: { view: 'actionable' }, 本周业务纠错: { source: 'correction' }, 待转正指标: { pendingMetric: true },
};
export const rowKey = (row: InboxRow) => row.case_id ? `case:${row.case_id}` : row.proposal_id ? `proposal:${row.proposal_id}` : `${row.work_kind}:${row.work_id}`;
export function EvolutionInboxQueue({ data, filter, change, select, current, busy, warehouse, sources, expired, refresh,buttons }: {
  buttons:Map<string,HTMLButtonElement>;
  data: InboxPage; filter: QueueFilter; change: (filter: QueueFilter, paging?:boolean) => void; select: (row: InboxRow) => void;
  current?: string; busy: boolean; warehouse: boolean; sources: Record<string,string>; expired: boolean; refresh: () => void;
}) {
  const [keyword, setKeyword] = useState(filter.keyword ?? '');
  useEffect(() => { setKeyword(filter.keyword ?? ''); }, [filter.keyword]);
  const update = (patch: QueueFilter) => change({
    ...filter, preset: undefined, pendingMetric: undefined, updatedSince: undefined, ...patch, page: 1,
  });
  const active = [
    filter.preset, filter.view?.startsWith('waiting_'), filter.source, filter.priority,
    filter.next_action, filter.pendingMetric, filter.updatedSince, filter.stage,filter.keyword,
  ].filter(Boolean).length;
  const reset = () => { setKeyword(''); change({ view: 'all', page: 1 }); };
  return <aside aria-label="演进事项" className="min-w-0 space-y-2 text-sm">
    <div className="grid grid-cols-2 gap-2 [&_label]:sr-only [&>div]:min-w-0">
      <SelectField id="inbox-source" label="事项来源" value={filter.source ?? ''} onChange={e => update({source:e.target.value || undefined})}>
        <option value="">全部来源</option>{Object.entries(sources).map(([id,label]) => warehouse || !['b_zone_alignment','coldstart'].includes(id) ? <option key={id} value={id}>{label}</option> : null)}
      </SelectField>
      <SelectField id="inbox-stage" label="处理阶段" value={filter.stage ?? ''} onChange={e=>update({stage:(e.target.value || undefined) as QueueFilter['stage']})}>
        <option value="">全部阶段</option>{Object.entries(STAGES).map(([id,{title}])=><option key={id} value={id}>{title}</option>)}
      </SelectField>
    </div>
    <form className="flex items-end gap-2 [&_label]:sr-only [&>div]:min-w-0 [&>div]:flex-1" onSubmit={e => {e.preventDefault();update({keyword});}}>
      <TextField id="inbox-search" label="事项关键词" placeholder="搜索标题、标识" value={keyword} onValue={setKeyword}/>
      <Button size="sm" type="submit">搜索</Button>
    </form>
    <div role="group" aria-label="快速筛选" className="flex items-center gap-2">
      <Button size="sm" className={toggle} aria-pressed={filter.view === 'actionable'} onClick={() => update({view:'actionable'})}>待我处理</Button>
      <Button size="sm" className={toggle} aria-pressed={(filter.view ?? 'all') === 'all' && !filter.pendingMetric && !filter.updatedSince} onClick={() => update({view:'all'})}>全部</Button>
      <span className="shrink-0 text-xs tabular-nums text-[var(--sub)]">{data.total} 项</span>
    </div>
    <div className="flex flex-wrap items-start justify-between gap-y-2 text-[12px]">
      <details className="open:w-full">
        <summary className="cursor-pointer text-[var(--accent)]">更多筛选 {active > 0 && <StatusBadge tone="green">{active}</StatusBadge>}</summary>
        <div className="mt-2 grid gap-2 [&>div]:min-w-0">
          <SelectField id="inbox-preset" label="个人筛选预设" value={filter.preset ?? ''} onChange={e => {
            const preset = e.target.value;
            const query = presets[preset] ?? {};
            setKeyword(query.keyword ?? '');
            const start = new Date();
            start.setHours(0,0,0,0);
            start.setDate(start.getDate() - (start.getDay()+6)%7);
            change({ ...query, preset, updatedSince:preset==='本周业务纠错'?start.getTime():undefined });
          }}><option value="">全部事项</option>{Object.keys(presets).map(key => <option key={key}>{key}</option>)}</SelectField>
          <SelectField id="inbox-view" label="处理范围" value={filter.view ?? 'all'} onChange={e => update({view:e.target.value as QueueFilter['view']})}>
            <option value="all">全部处理范围</option><option value="actionable">只看我能处理的</option>
            <option value="waiting_others">等待他人</option><option value="waiting_system">等待系统</option>
          </SelectField>
          <SelectField id="inbox-priority" label="优先级" value={filter.priority ?? ''} onChange={e => update({priority:(e.target.value || undefined) as InboxRow['priority']})}>
            <option value="">优先级</option>{['P0','P1','P2','P3'].map(p => <option key={p}>{p}</option>)}
          </SelectField>
          <SelectField id="inbox-action" label="下一步" value={filter.next_action ?? ''} onChange={e => update({next_action:(e.target.value || undefined) as InboxRow['next_action']})}>
            <option value="">全部下一步</option>{Object.entries(INBOX_ACTION_LABELS).map(([id,label]) => <option key={id} value={id}>{label}</option>)}
          </SelectField>
          {active > 0 && <Button size="sm" onClick={reset}>重置筛选</Button>}
        </div>
      </details>
      <details className="text-[var(--muted)] open:w-full">
        <summary className="cursor-pointer">来源数不可相加</summary>
        <p className="my-1">合并的事项会计入多个来源。</p>
        {Object.entries(data.by_source).map(([source, count]) => <p key={source}>{sources[source] ?? source} · {count}</p>)}
      </details>
    </div>
    {expired && <Notice role="alert" tone="warning" action={<Button size="sm" onClick={refresh}>刷新列表</Button>}>五分钟快照已过期，草稿已保留。</Notice>}
    {data.truncated && <Notice tone="warning">快照仅覆盖部分事项，请缩小来源范围。</Notice>}
    <PageControls prefix="inbox" page={data.page} totalPages={data.total_pages} busy={busy || expired}
      setPage={updatePage => change({...filter,page:updatePage(data.page)},true)} />
    {!data.items.length && <EmptyState title="暂无匹配事项"/>}
    {data.items.map(row => <Button key={rowKey(row)} ref={node=>{if(node) buttons.set(rowKey(row),node);else buttons.delete(rowKey(row));}} data-testid={`distill-item-${row.proposal_id ?? row.case_id ?? row.work_id}`}
      aria-pressed={current === rowKey(row)} onClick={() => select(row)} disabled={busy}
      className="block w-full space-y-1.5 whitespace-normal p-3 text-left [overflow-wrap:anywhere] aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold">
      <span className="flex flex-wrap items-center gap-1 text-[13px]">
        {row.stage==='delivery' && row.requires_action && <StatusBadge tone="danger">提交异常</StatusBadge>}
        {row.stage && <StatusBadge tone={STAGES[row.stage].tone}>{STAGES[row.stage].title}</StatusBadge>}
        <StatusBadge tone={PRIORITY_META[row.priority].tone}>{row.priority} · {PRIORITY_META[row.priority].label}</StatusBadge>
        {!row.stage && INBOX_ACTION_LABELS[row.next_action]}
      </span>
      <span className="block text-sm font-medium">{row.title}</span>
      <span className="flex flex-wrap items-center gap-1 text-[12px] font-normal text-[var(--muted)]">
        {row.source_channels.map(id => <StatusBadge key={id} tone="neutral">{sources[id] ?? id}</StatusBadge>)}
        {row.work_kind === 'alignment' ? (row.alignment_side === 'c_live' ? '线上版本' : '已提交版本') :
          row.work_kind === 'migration' ? '核对迁移依据' : row.signal_count > 0 ? `线索 ${row.signal_count} 条` : '变更提案'}
        {row.case_id && row.proposal_id && <StatusBadge tone="info">已关联提案</StatusBadge>}
      </span>
    </Button>)}
  </aside>;
}
