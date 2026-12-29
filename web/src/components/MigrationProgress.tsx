import { ModelRecord } from './MigrationModels';
import { Notice } from './ui/Notice';
import { PageControls } from './ui/PageControls';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import type { Run } from './useMigration';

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
  return <Panel variant="subtle" className="space-y-2 [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center gap-2">
      <StatusBadge tone={c.denominator ? 'info' : 'neutral'}>
        {c.denominator ? `已发现的适用出处 ${c.denominator} 处` : '无适用证据'}
      </StatusBadge>
      <strong>核实率 {rate(c.verification_rate, c.denominator)} · 归并率 {rate(c.merge_rate, c.denominator)}</strong>
    </div>
    <p>核实 {c.verified ?? '未知'} · 归并 {c.merged ?? '未知'} · 未读 {c.by_status.PENDING ?? 0} · 冲突 {c.by_status.CONFLICTED ?? 0}</p>
    {c.required_statements > 0 && <p>必要陈述 {c.required_statements} 条 · 已确认去向 {c.routed_statements} 条</p>}
    <p>已用 {run.usage.batches} 批 · 输入 {run.usage.input_tokens}/{run.usage.input_limit} · 输出 {run.usage.output_tokens}/{run.usage.output_limit} tokens</p>
    <p className="text-xs text-[var(--sub)]">发布 {run.release_id} · 执行版本 {run.version}</p>
    <ModelRecord />
    <p className={failed || run.uncertain_batches ? 'font-medium text-[var(--warning)]' : undefined}>
      失败出处 {failed} · 不确定批次 {run.uncertain_batches ?? '未知'}
    </p>
    {!['kept', 'superseded'].includes(run.phase) && (run.blocker || c.blocked) && <Notice tone="warning">
      {run.blocker && <p>{run.blocker_kind === 'technical' && '技术阻断 · '}{run.blocker}</p>}
      {run.blocker && (run.blocker_kind === 'technical' || run.blocker_kind === 'budget') && <p>请联系平台管理员核对推理模型、核对模型和各自预算。</p>}
      {c.blocked && <p>整份修订暂不能批准，请逐条核对依据。</p>}
    </Notice>}
    {run.available_actions?.includes('resume') && <p>长文可从检查点继续，未读和失败出处仍需核实。重试不确定批次前请核对请求，避免重复计费。</p>}
  </Panel>;
}

export function Pager({ page, pages, change }: { page: number; pages: number; change: (n: number) => void }) {
  return <PageControls prefix="migration" page={page} totalPages={pages} setPage={update => change(update(page))} />;
}
