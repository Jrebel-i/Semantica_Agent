import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import { ArrowUpRight, CircleCheck, FileQuestion, FolderCheck, GitPullRequestArrow, MessageSquareWarning, RotateCw } from 'lucide-react';
import { getInboxSummary, type InboxPage, type InboxRow } from '../lib/distillationApi';
import { SOURCE_CHANNEL_LABELS } from '../lib/reviewLabels';
import { Button } from './ui/Button';
import type { QueueFilter } from './EvolutionInboxQueue';

export type Stage = NonNullable<InboxRow['stage']>;
type Summary = Pick<InboxPage, 'actionable_total' | 'by_stage' | 'by_source'>;
type State = { scope: string; counts?: Summary; unavailable?: boolean };

export function useReviewSummary(projectId: string | undefined, sessionId: string) {
  const scope = JSON.stringify([projectId, sessionId]);
  const [state, setState] = useState<State>();
  const [version, setVersion] = useState(0);
  const refresh = useCallback(() => setVersion(v => v + 1), []);
  useEffect(() => {
    if (!projectId) return;
    const controller = new AbortController();
    const { signal } = controller;
    void getInboxSummary(projectId, signal).then(({ok, data}) => {
      if (signal.aborted) return;
      if (!ok || !data?.by_stage || !data.by_source || !Number.isSafeInteger(data.actionable_total)) {
        setState({ scope, unavailable: true });
        return;
      }
      const { actionable_total, by_stage, by_source } = data;
      setState({ scope, counts: { actionable_total, by_stage, by_source } });
    });
    const refreshVisible = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    const timer = window.setInterval(refreshVisible, 120_000);
    document.addEventListener('visibilitychange', refreshVisible);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', refreshVisible);
    };
  }, [projectId, scope, refresh, version]);
  return { ...(state?.scope === scope ? state : undefined), refresh };
}

export const ReviewSummary = createContext<ReturnType<typeof useReviewSummary> | undefined>(undefined);

export const STAGES = {
  conflict: { title: '待裁决', hint: '口径存在分歧', icon: MessageSquareWarning, tone: 'danger', color: 'bg-[var(--rose)] text-[var(--danger)]' },
  evidence: { title: '待补证', hint: '缺少依据或映射', icon: FileQuestion, tone: 'amber', color: 'bg-[var(--warm)] text-[var(--warning)]' },
  approval: { title: '待审批', hint: '核对知识变更', icon: FolderCheck, tone: 'green', color: 'bg-[var(--tint)] text-[var(--accent)]' },
  delivery: { title: '待发布', hint: '跟踪提交与发布', icon: GitPullRequestArrow, tone: 'info', color: 'bg-[var(--info-bg)] text-[var(--info)]' },
  waiting: { title: '等待处理', hint: '后台处理中或已分派', icon: RotateCw, tone: 'neutral', color: 'bg-[var(--rail)] text-[var(--sub)]' },
  published: { title: '已生效', hint: '查看发布或复验', icon: CircleCheck, tone: 'green', color: 'bg-[var(--tint)] text-[var(--accent)]' },
} as const;

type Props = {
  active?: QueueFilter;
  disabled: boolean;
  change: (next: QueueFilter) => void;
};

export function ReviewOverview({active, disabled, change}: Props) {
  const state = useContext(ReviewSummary);
  if (!state) return null;
  if (state.unavailable) return <div role="status" className="flex items-center gap-3 text-sm text-[var(--sub)]">
    暂时无法读取待办统计
    <Button size="sm" onClick={state.refresh}>重新读取</Button>
  </div>;
  return <div className="grid grid-cols-2 gap-2 lg:grid-cols-4 lg:gap-3" role="group" aria-label="按处理阶段查看">
    {(['conflict','evidence','approval','delivery'] as const).map(stage => {
      const { title, hint, icon: Icon, color } = STAGES[stage];
      const count = state.counts ? state.counts.by_stage?.[stage] ?? 0 : '…';
      return <button key={stage} type="button" disabled={disabled} aria-pressed={active?.stage === stage}
        onClick={() => change(active?.stage === stage ? {view:'actionable'} : {stage})}
        className="group flex min-w-0 items-center gap-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] px-3 py-3 text-left transition-colors hover:border-[var(--control-border)] aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint2)] sm:px-4">
        <span className={'hidden size-9 shrink-0 items-center justify-center rounded-[10px] sm:flex ' + color}><Icon aria-hidden size={18}/></span>
        <span className="min-w-0 grow">
          <span className="flex flex-wrap items-center justify-between gap-x-2 font-medium">
            <span className="text-sm">{title}</span><span className="text-xl font-semibold tabular-nums">{count}</span>
          </span>
          <span className="block text-xs text-[var(--muted)]">{hint}</span>
        </span>
      </button>;
    })}
  </div>;
}

export function ReviewSources({change, disabled, warehouse}: Omit<Props, 'active'> & {warehouse:boolean}) {
  const state = useContext(ReviewSummary);
  if (!state?.counts) return null;
  const { by_source, actionable_total } = state.counts;
  return <section aria-label="按来源处理" className="space-y-4 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4 sm:p-5">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="text-base font-semibold">知识来源</h3>
      <Button size="sm" disabled={disabled} onClick={() => change({view:'actionable'})}
        trailingIcon={<ArrowUpRight aria-hidden size={15}/>}>待我处理 {actionable_total}</Button>
    </div>
    <div className="grid gap-x-5 sm:grid-cols-2">
      {Object.entries({...SOURCE_CHANNEL_LABELS, mcp_supplement:'用户主动补充'}).map(([id, title]) =>
        !warehouse && (id === 'b_zone_alignment' || id === 'coldstart') ? null :
        <button key={id} type="button" disabled={disabled} onClick={() => change({source:id})}
          className="group flex min-h-12 items-center justify-between gap-2 border-t border-[var(--line-soft)] px-1 text-left hover:text-[var(--accent)]">
          {title}
          <span className="inline-flex items-center gap-2 text-sm tabular-nums text-[var(--sub)]">{by_source[id] ?? 0}
            <ArrowUpRight aria-hidden size={14} className="text-[var(--muted)] group-hover:text-[var(--accent)]"/>
          </span>
        </button>)}
    </div>
    <p className="text-xs leading-5 text-[var(--muted)]">选择来源查看相关事项。合并的事项可关联多个来源，处理一次即可。</p>
  </section>;
}
