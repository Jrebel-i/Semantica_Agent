import { useState } from 'react';
import type { getEvolutionInbox, InboxPage, InboxRow } from '../lib/distillationApi';
import { field } from './ReviewBatch';

export type QueueFilter = NonNullable<Parameters<typeof getEvolutionInbox>[1]> & { preset?: string };
const actions: Record<InboxRow['next_action'], string> = {
  wait_owner: '等待他人',
  wait_system: '等待系统',
  resolve_conflict: '裁决分歧',
  review_proposal: '核对提案',
  triage: '分派事项',
  none: '已验证闭环',
};
const presets: Record<string, QueueFilter> = {
  每日优先处理: { view: 'actionable' }, 本周业务纠错: { source: 'correction' }, 待转正指标: { pendingMetric: true },
};
export const rowKey = (row: InboxRow) => row.case_id ? `case:${row.case_id}` : `proposal:${row.proposal_id}`;
export function EvolutionInboxQueue({ data, filter, change, select, current, busy, warehouse, sources, expired, refresh,buttons }: {
  buttons:Map<string,HTMLButtonElement>;
  data: InboxPage; filter: QueueFilter; change: (filter: QueueFilter, paging?:boolean) => void; select: (row: InboxRow) => void;
  current?: string; busy: boolean; warehouse: boolean; sources: Record<string,string>; expired: boolean; refresh: () => void;
}) {
  const [keyword, setKeyword] = useState(filter.keyword ?? '');
  const update = (patch: QueueFilter) => change({ ...filter, preset: undefined, ...patch, page: 1 });
  return <aside aria-label="演进事项" className="min-w-0 space-y-3 text-sm">
    <p className="font-semibold">待办 {data.outstanding_total} · 筛选后 {data.total}</p>
    <details className="text-xs text-[var(--muted)]"><summary>多来源可能重叠，数量不可相加</summary>
      {Object.entries(data.by_source).map(([source, count]) => <p key={source}>{sources[source] ?? source} · {count}</p>)}
    </details>
    <div className="grid grid-cols-2 gap-1 text-xs [&_select]:px-1">
      <select aria-label="个人筛选预设" className={`${field} col-span-2`} value={filter.preset ?? ''} onChange={e => {
        const preset = e.target.value;
        const query = presets[preset] ?? {};
        setKeyword(query.keyword ?? '');
        const start = new Date();
        start.setHours(0,0,0,0);
        start.setDate(start.getDate() - (start.getDay()+6)%7);
        change({ ...query, preset, updatedSince:preset==='本周业务纠错'?start.getTime():undefined });
      }}><option value="">全部事项</option>{Object.keys(presets).map(key => <option key={key}>{key}</option>)}</select>
      <select aria-label="处理范围" className={`${field} col-span-2`} value={filter.view ?? 'all'} onChange={e => update({view:e.target.value as QueueFilter['view']})}>
        <option value="all">全部处理范围</option><option value="actionable">只看我能处理的</option>
        <option value="waiting_others">等待他人</option><option value="waiting_system">等待系统</option>
      </select>
      <select aria-label="事项来源" className={field} value={filter.source ?? ''} onChange={e => update({source:e.target.value})}>
        <option value="">全部来源</option>{Object.entries(sources).map(([id,label]) => warehouse || !['b_zone_alignment','coldstart'].includes(id) ? <option key={id} value={id}>{label}</option> : null)}
      </select>
      <select aria-label="优先级" className={field} value={filter.priority ?? ''} onChange={e => update({priority:(e.target.value || undefined) as InboxRow['priority']})}>
        <option value="">优先级</option>{['P0','P1','P2','P3'].map(p => <option key={p}>{p}</option>)}
      </select>
      <select aria-label="下一步" className={`${field} col-span-2`} value={filter.next_action ?? ''} onChange={e => update({next_action:(e.target.value || undefined) as InboxRow['next_action']})}>
        <option value="">全部下一步</option>{Object.entries(actions).map(([id,label]) => <option key={id} value={id}>{label}</option>)}
      </select>
      <form className="col-span-2 flex gap-1" onSubmit={e => {e.preventDefault();update({keyword});}}>
        <input className={`${field} flex-1`} placeholder="标题、标识" aria-label="事项关键词" value={keyword} onChange={e => setKeyword(e.target.value)}/><button className={field}>搜索</button>
      </form>
    </div>
    {expired && <p role="alert">五分钟快照已过期，草稿已保留。<button onClick={refresh} className="underline">刷新列表</button></p>}
    {data.truncated && <p>快照仅覆盖部分事项，请缩小来源范围。</p>}
    <div className="flex items-center justify-between text-xs">
      <button disabled={busy || expired || data.page <= 1} onClick={() => change({...filter,page:data.page-1},true)}>上一页</button>
      {data.page} / {Math.max(data.total_pages,1)}
      <button disabled={busy || expired || data.page >= data.total_pages} onClick={() => change({...filter,page:data.page+1},true)}>下一页</button>
    </div>
    {!data.items.length && <p>暂无匹配事项</p>}
    {data.items.map(row => <button key={rowKey(row)} ref={node=>{if(node) buttons.set(rowKey(row),node);else buttons.delete(rowKey(row));}} data-testid={`distill-item-${row.proposal_id ?? row.case_id}`}
      aria-pressed={current === rowKey(row)} onClick={() => select(row)} disabled={busy}
      className="block w-full rounded-lg border-b border-[var(--line)] p-2 text-left hover:bg-[var(--tint2)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold">
      <span className="text-xs text-[var(--accent)]">{row.priority} · {actions[row.next_action]}{row.requires_action && ' · 可处理'}</span>
      <span className="block">{row.title}</span><small>{row.source_channels.map(id => sources[id] ?? id).join(' / ')} · {row.signal_count} 次</small>
    </button>)}
  </aside>;
}
