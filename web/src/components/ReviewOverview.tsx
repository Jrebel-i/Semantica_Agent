import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import { ArrowUpRight, CircleCheck, FileQuestion, FolderCheck, GitPullRequestArrow, MessageSquareWarning, RotateCw } from 'lucide-react';
import { getInboxSummary, type InboxPage, type InboxRow } from '../lib/distillationApi';
import { INBOX_ACTION_LABELS, SOURCE_CHANNEL_LABELS } from '../lib/reviewLabels';
import { Button } from './ui/Button';
import type { QueueFilter } from './EvolutionInboxQueue';

export type Stage = NonNullable<InboxRow['stage']>;
type Summary = Pick<InboxPage, 'actionable_total' | 'by_stage' | 'by_source'>;
type State = { scope: string; counts?: Summary; unavailable?: boolean; requestId?: string | null; forbidden?: boolean };

const refreshEvent = 'semantica:review-summary-refresh';

export function dispatchReviewSummaryRefresh(projectId: string) {
  window.dispatchEvent(new CustomEvent(refreshEvent, { detail: { projectId } }));
}

export function useReviewSummary(projectId: string | undefined, sessionId: string) {
  const scope = JSON.stringify([projectId, sessionId]);
  const [state, setState] = useState<State>();
  const [version, setVersion] = useState(0);
  const refresh = useCallback(() => setVersion((v) => v + 1), []);
  useEffect(() => {
    if (!projectId) return;
    const controller = new AbortController();
    const { signal } = controller;
    void getInboxSummary(projectId, signal).then(({ ok, data, requestId, kind }) => {
      if (signal.aborted) return;
      if (!ok || !data?.by_stage || !data.by_source || !Number.isSafeInteger(data.actionable_total) || data.actionable_total < 0) {
        setState({ scope, unavailable: true, requestId, forbidden: kind === 'forbidden' });
        return;
      }
      const { actionable_total, by_stage, by_source } = data;
      setState({ scope, counts: { actionable_total, by_stage, by_source } });
    });
    const refreshVisible = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    const onRefresh = (event: Event) => {
      if (event instanceof CustomEvent && event.detail?.projectId === projectId) refresh();
    };
    window.addEventListener(refreshEvent, onRefresh);
    const timer = window.setInterval(refreshVisible, 120_000);
    document.addEventListener('visibilitychange', refreshVisible);
    return () => {
      controller.abort();
      window.removeEventListener(refreshEvent, onRefresh);
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', refreshVisible);
    };
  }, [projectId, scope, refresh, version]);
  return { ...(state?.scope === scope ? state : undefined), refresh };
}

export const ReviewSummary = createContext<ReturnType<typeof useReviewSummary> | undefined>(undefined);

export const STAGES = {
  conflict: {
    title: '待裁决',
    hint: '口径存在分歧',
    icon: MessageSquareWarning,
    tone: 'danger',
    color: 'bg-[var(--rose)] text-[var(--danger)]',
  },
  evidence: { title: '待补证', hint: '缺少依据或映射', icon: FileQuestion, tone: 'amber', color: 'bg-[var(--warm)] text-[var(--warning)]' },
  approval: { title: '待审批', hint: '核对知识变更', icon: FolderCheck, tone: 'green', color: 'bg-[var(--tint)] text-[var(--accent)]' },
  delivery: {
    title: '待发布',
    hint: '跟踪提交与发布',
    icon: GitPullRequestArrow,
    tone: 'info',
    color: 'bg-[var(--info-bg)] text-[var(--info)]',
  },
  waiting: { title: '等待处理', hint: '后台处理中或已分派', icon: RotateCw, tone: 'neutral', color: 'bg-[var(--rail)] text-[var(--sub)]' },
  published: { title: '已生效', hint: '查看发布或复验', icon: CircleCheck, tone: 'green', color: 'bg-[var(--tint)] text-[var(--accent)]' },
} as const;

export const reviewChannels: Record<string, string> = {
  migration: '业务文档迁移',
  manual: '手工提案',
  b_zone_alignment: 'B-C 对齐',
  conversation: '完整交互',
  coldstart: '冷启动SQL',
  correction: '用户纠错',
  gaps: '知识缺口',
  mcp_supplement: 'MCP 补充',
};
export const reviewActions = INBOX_ACTION_LABELS;
const scopes = { actionable: '只看我能处理的', all: '全部处理范围', waiting_others: '等待他人', waiting_system: '等待系统' };

type Props = {
  active?: QueueFilter;
  matched?: number;
  disabled: boolean;
  change: (next: QueueFilter) => void;
};

export function ReviewOverview({ active, matched, disabled, change }: Props) {
  const state = useContext(ReviewSummary);
  if (!state) return null;
  const counts = state.counts;
  const current = active?.stage;
  const pill =
    'inline-flex min-h-9 items-center gap-2 rounded-lg border border-transparent px-3 text-sm tabular-nums hover:bg-[var(--tint2)] motion-safe:transition-colors aria-pressed:border-[var(--accent)] aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold';
  return (
    <div role="group" aria-label="按处理阶段查看" className="flex items-center gap-2 border-y border-[var(--line)] py-2">
      <span role="status" aria-atomic="true" className={state.unavailable ? 'text-sm' : 'sr-only'}>
        {state.unavailable ? (
          <>待办统计未知{state.requestId && <span> request_id {state.requestId}</span>}</>
        ) : counts ? (
          <>
            待我处理 {counts.actionable_total} 项。
            {current ? `${STAGES[current].title} ${counts.by_stage?.[current] ?? 0} 项` : active ? '全部阶段' : '历史提案查询'}
            {active?.view && `，${scopes[active.view]}`}
            {active?.source && `，来源 ${reviewChannels[active.source] ?? active.source}`}
            {active?.next_action && `，下一步 ${reviewActions[active.next_action]}`}
            {active?.preset && `，预设 ${active.preset}`}
            {active?.priority && `，优先级 ${active.priority}`}
            {active?.keyword && `，关键词 ${active.keyword}`}
            {matched != null && `，匹配 ${matched} 项`}
          </>
        ) : (
          '正在读取待办统计'
        )}
      </span>
      {state.unavailable && (
        <Button size="sm" onClick={state.refresh}>
          重试
        </Button>
      )}
      <button
        type="button"
        disabled={disabled}
        className={`${pill} text-[var(--accent)]`}
        aria-pressed={!current && active?.view === 'actionable'}
        onClick={() => change({ view: 'actionable' })}
      >
        待我处理 <span className="text-base font-semibold">{counts?.actionable_total ?? '—'}</span>
      </button>
      <span className="h-5 border-l border-[var(--line)]" />
      {(['conflict', 'evidence', 'approval', 'delivery'] as const).map((stage) => (
        <button
          key={stage}
          type="button"
          disabled={disabled}
          aria-pressed={current === stage}
          className={pill}
          title={STAGES[stage].hint}
          onClick={() => change({ ...active, stage: current === stage ? undefined : stage, page: 1 })}
        >
          {STAGES[stage].title} <span>{counts ? (counts.by_stage?.[stage] ?? 0) : '—'}</span>
        </button>
      ))}
    </div>
  );
}

export function ReviewSources({ change, disabled, warehouse }: Omit<Props, 'active'> & { warehouse: boolean }) {
  const state = useContext(ReviewSummary);
  if (!state?.counts) return null;
  const { by_source } = state.counts;
  return (
    <section aria-label="按来源处理" className="space-y-4 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-base font-semibold">知识来源</h3>
      </div>
      <div className="grid gap-x-5 grid-cols-2">
        {Object.entries({ ...SOURCE_CHANNEL_LABELS, mcp_supplement: '用户主动补充' }).map(([id, title]) =>
          !warehouse && (id === 'b_zone_alignment' || id === 'coldstart') ? null : (
            <button
              key={id}
              type="button"
              disabled={disabled}
              onClick={() => change({ source: id })}
              className="group flex min-h-12 items-center justify-between gap-2 border-t border-[var(--line-soft)] px-1 text-left hover:text-[var(--accent)]"
            >
              {title}
              <span className="inline-flex items-center gap-2 text-sm tabular-nums text-[var(--sub)]">
                {by_source[id] ?? 0}
                <ArrowUpRight aria-hidden size={14} className="text-[var(--muted)] group-hover:text-[var(--accent)]" />
              </span>
            </button>
          )
        )}
      </div>
      <p className="text-xs leading-5 text-[var(--muted)]">选择来源查看相关事项。合并的事项可关联多个来源，处理一次即可。</p>
    </section>
  );
}
