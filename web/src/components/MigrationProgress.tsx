import {operationText} from './operationLabels';
import { ModelRecord } from './MigrationModels';
import { Notice } from './ui/Notice';
import { PageControls } from './ui/PageControls';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import type { Run } from './useMigration';

const labels:Record<string,string>={
  topic:'专题段落',process:'背景与流程',concept:'本体概念',rule:'业务规则',scenario:'业务场景',
  metric_candidate:'公式候选',metric:'正式指标候选',unassigned:'待归属本体',
  pending_metrics:'待绑定，不能取数',reference:'仅引用',skip:'确认跳过 · 无需生成资产',
  reuse:'复用既有定义',conflict:'待审冲突',review_blocker:'审校受阻',
};
export function destinationLabel(destination?: string | null) {
  return destination && Object.hasOwn(labels, destination) ? labels[destination] : '待核对';
}

export function routeSummary(coverage: Run['coverage']) {
  return Object.entries(coverage.destinations ?? {})
    .filter(([, count]) => count > 0)
    .map(([key, count]) => destinationLabel(key) + ' ' + count + ' 条')
    .join(' · ');
}

function StatementSummary({ coverage }: { coverage: Run['coverage'] }) {
  const summary = routeSummary(coverage);
  const routes = coverage.destinations ?? {};
  if (!coverage.required_statements && !summary && !coverage.quarantined_count) return null;
  return <section aria-label="陈述去向" className="space-y-1 border-y border-[var(--line)] py-3">
    <p><strong>陈述去向</strong>　必要陈述 {coverage.required_statements ?? '未知'} 条 · 已确认去向 {coverage.routed_statements ?? '未知'} 条</p>
    {summary && <p>{summary}</p>}
    {!!coverage.quarantined_count && <p className="text-[var(--warning)]">
      已隔离 {coverage.quarantined_count} 处 · {coverage.quarantined_statements ?? '未知'} 条陈述。请筛选「已隔离」核对原文，含隔离来源的提案需人工审校。
    </p>}
    {!!routes.pending_metrics && <p>待绑定指标保留在本体中。请核对原文公式、来源表、字段与粒度，再补齐语义模型中的指标绑定。</p>}
    {!!routes.unassigned && <p>请在关联提案中确认本体归属后再发布。</p>}
    {!!routes.topic && <p>请对照原文核实补充专题的段落、适用范围和例外，确认可向项目读者披露。</p>}
    {!!routes.metric && <p>请在语义模型中核对指标表达式和筛选条件。取数资格以发布后的绑定验证为准。</p>}
    <p className="text-xs text-[var(--sub)]">同一口径在不同出处分别计数。{routes.concept>0 && '独立映射按概念与字段的绑定记录，详见逐条证据。'}</p>
  </section>;
}

const phases: Record<string, string> = {
  queued: '排队或分析中', pausing: '正在暂停', paused: '已暂停', cancelled: '已取消', merged: '已归并',
  discovered: '已发现', blocked: '待核对', failed: '失败', evidence: '待补证', conflict: '待裁决',
  dependency: '依赖受阻', technical: '技术故障', budget: '预算不足', authorization: '授权受限', stale: '基准已过期',
  kept: '沿用现状', superseded: '已重新分析', reused: '复用已有知识', pending_review: '待人工审校',
  approved: '已批准待提交', committed: '已提交待发布', published: '已生效', rejected: '未采纳', commit_failed: '提交失败',
};
export function phase(run: Run) {
  const state = run.review_kind ?? run.outcome ?? run.blocker_kind ?? run.phase;
  return phases[state] ?? phases[run.phase] ?? run.phase;
}

export function outcomeSummary(outcomes: Record<string, number>) {
  return Object.entries(outcomes).filter(([, n]) => n > 0)
    .map(([state, count]) => (phases[state] ?? '状态待核对') + ' ' + count).join(' · ');
}

function rate(value: number | null, denominator: number) {
  return denominator > 0 && value != null ? `${(value * 100).toFixed(1)}%` : '未知';
}

export function RunProgress({ run }: { run: Run }) {
  const c = run.coverage;
  const failed = c.by_status.FAILED ?? 0;
  return <Panel variant="subtle" className="min-w-0 space-y-2 text-[13px] tabular-nums [overflow-wrap:anywhere]">
    <div aria-live="polite" className="flex flex-wrap items-center gap-2">
      <StatusBadge tone={c.denominator ? 'info' : 'neutral'}>
        {c.denominator ? `已发现的适用出处 ${c.denominator} 处` : '无适用证据'}
      </StatusBadge>
      <strong>核实率 {rate(c.verification_rate, c.denominator)} · 归并率 {rate(c.merge_rate, c.denominator)}</strong>
    </div>
    <p>核实 {c.verified ?? '未知'} · 归并 {c.merged ?? '未知'} · 未读 {c.by_status.PENDING ?? 0} · 冲突 {c.by_status.CONFLICTED ?? 0}</p>
    <p className="text-[var(--sub)]">已用 {run.usage.batches ?? '未知'} 批 · 输入 {run.usage.input_tokens ?? '未知'}/{run.usage.input_limit ?? '未知'} · 输出 {run.usage.output_tokens ?? '未知'}/{run.usage.output_limit ?? '未知'} tokens</p>
    <ModelRecord receipt={run.verification_receipt}/>
    <StatementSummary coverage={c} />
    <p className="text-xs text-[var(--sub)]">发布 {run.release_id} · 执行 {run.synthesis_run_id} · 执行版本 {run.version}</p>
    <p className={failed || run.uncertain_batches ? 'font-medium text-[var(--warning)]' : undefined}>
      失败出处 {failed} · 不确定批次 {run.uncertain_batches ?? '未知'}
    </p>
    {!['kept', 'superseded'].includes(run.phase) && (run.blocker || c.blocked) && <Notice tone="warning">
      {run.blocker && <p>{run.blocker_kind === 'technical' && '技术阻断 · '}{operationText(run.blocker)}</p>}
      {run.blocker && (run.blocker_kind === 'technical' || run.blocker_kind === 'budget') && <p>请联系平台管理员核对推理模型、核对模型和各自预算。</p>}
      {c.blocked && <p>整份修订暂不能批准，请逐条核对依据。</p>}
    </Notice>}
    {run.available_actions?.includes('resume') && <p>长文可从检查点继续，未读和失败出处仍需核实。重试不确定批次前请核对请求，避免重复计费。</p>}
  </Panel>;
}

export function Pager({ page, pages, change }: { page: number; pages: number; change: (n: number) => void }) {
  return <PageControls prefix="migration" page={page} totalPages={pages} setPage={update => change(update(page))} />;
}
