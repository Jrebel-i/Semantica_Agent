import { Panel } from './ui/Panel';
import { Button } from './ui/Button';
import { EvidenceExcerptCard } from './EvidenceExcerptCard';
import { ReviewMarkdownView } from './ReviewMarkdownView';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';

interface DeliveryStep {
  stage: 'approved' | 'committed' | 'building' | 'effective' | 'failed';
  releaseVersion?: string | null;
  summaryText: string;
  waitingLabel?: string;
  eligibilityNotice?: string;
  needsReconcile?: boolean;
  onReconcile?: () => void;
  onCommit?: () => void;
  canCommit?: boolean;
}

export interface ProposalHeaderCardProps {
  title: string;
  statusLabel: string;
  statusTone: 'green' | 'amber' | 'danger' | 'neutral';
  statusHint?: string;
  sourceLabel: string;
  extraSources?: string[];
  proposerText: string;
  reviewerText: string;
  revisionText: string;
  updatedAtText?: string;
  isHistorical?: boolean;
  currentRevision?: number;
  inspectedRevision?: number;
  onReturnToCurrent?: () => void;
  rejectedInfo?: { reviewer: string; at?: string; reason?: string } | null;
  canReopen?: boolean;
  onReopenAndEdit?: () => void;
  deliveryStep?: DeliveryStep | null;
  summaryText?: string;
  keyEvidence?: Record<string, unknown> | null;
  totalEvidenceCount?: number;
  onJumpToMoreEvidence?: () => void;
  risks?: string[];
  busy?: boolean;
}

const stages = ['approved', 'committed', 'building', 'effective'] as const;
const labels = ['已批准', '已提交', '构建发布', '已生效'];

function DeliveryProgress({ step, disabled }: { step: DeliveryStep; disabled: boolean }) {
  const failed = step.stage === 'failed';
  const current = stages.findIndex(stage => stage === step.stage);
  return <section className="space-y-3 border-t border-[var(--line-soft)] pt-4">
    <ol aria-label="发布进度" className="grid grid-cols-4 gap-1 text-center text-xs">
      {stages.map((stage, index) => {
        const error = failed && index === 3;
        const color = error ? 'border-[var(--danger)] text-[var(--danger)]'
          : index <= current ? 'border-[var(--accent)] text-[var(--accent)]' : 'border-[var(--line)] text-[var(--sub)]';
        return <li key={stage} aria-current={error || index === current ? 'step' : undefined}
          className={`border-t-4 pt-1.5 aria-[current=step]:font-semibold ${color}`}>
          {error ? '发布异常' : labels[index]}
        </li>;
      })}
    </ol>
    <div className="flex flex-wrap items-center gap-2">
      {step.summaryText !== step.waitingLabel && step.summaryText !== step.releaseVersion && (
        <span className={failed ? 'text-[var(--danger)]' : ''}>{step.summaryText}</span>
      )}
      {step.releaseVersion && <span>发布版本 {step.releaseVersion}</span>}
      {step.waitingLabel && <StatusBadge tone={failed ? 'danger' : 'amber'}>{step.waitingLabel}</StatusBadge>}
    </div>
    {step.eligibilityNotice?.trim() && <Notice>{step.eligibilityNotice}</Notice>}
    {step.needsReconcile && <Button disabled={disabled || !step.onReconcile}
      onClick={step.onReconcile}>核验 Git 并恢复补记</Button>}
    {step.canCommit && <Button variant="primary" disabled={disabled || !step.onCommit}
      onClick={step.onCommit}>提交到 Git</Button>}
  </section>;
}

function KeyEvidence({ item }: { item: Record<string, unknown> }) {
  const text = (value: unknown) => typeof value === 'string' ? value : undefined;
  return <EvidenceExcerptCard compact title={text(item.title)} sourceType={text(item.source_type)}
    excerpt={text(item.excerpt) ?? (item.excerpt != null ? JSON.stringify(item.excerpt) : undefined)}
    docId={text(item.doc_id)} versionId={text(item.version_id)} targetRef={text(item.target_ref)}
    startLine={typeof item.start_line === 'number' ? item.start_line : undefined}
    endLine={typeof item.end_line === 'number' ? item.end_line : undefined}
    scope={text(item.scope)} effectiveFrom={text(item.effective_from)} effectiveTo={text(item.effective_to)} />;
}

export function ProposalHeaderCard(props: ProposalHeaderCardProps) {
  const { rejectedInfo, deliveryStep, keyEvidence, totalEvidenceCount = 0, extraSources = [], busy, isHistorical } = props;
  const risks = props.risks?.filter(risk => risk.trim()) ?? [];
  const cleanExtraSources = extraSources.map(s => s.trim()).filter(Boolean);
  const disabled = !!busy || !!isHistorical;
  return <Panel aria-label="提案概览" className="space-y-4 text-sm [overflow-wrap:anywhere]">
    {isHistorical && <div data-testid="historical-revision-banner">
      <Notice tone="warning">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <strong>正在查看历史修订{props.inspectedRevision != null && ` · 第 ${props.inspectedRevision} 版`}
            {props.currentRevision != null && `，当前为第 ${props.currentRevision} 版`}（只读）</strong>
          <Button data-testid="btn-return-current-revision"
            disabled={busy || !props.onReturnToCurrent} onClick={props.onReturnToCurrent}>返回当前修订</Button>
        </div>
      </Notice>
    </div>}
    <header className="space-y-2">
      <div className="flex flex-wrap items-start gap-2">
        <h2 className="min-w-0 flex-[1_1_14rem] text-lg font-semibold leading-snug text-[var(--ink)]">{props.title}</h2>
        <StatusBadge dot tone={props.statusTone}>{props.statusLabel}</StatusBadge>
      </div>
      <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-[13px] text-[var(--sub)]">
        <span className="font-medium tabular-nums text-[var(--ink)]">{props.revisionText}{props.updatedAtText && ` · 更新于 ${props.updatedAtText}`}</span>
        <span className="inline-flex min-w-0 flex-wrap items-baseline gap-1">
          <span>来源 · {props.sourceLabel}</span>
          {cleanExtraSources.length > 0 && <details className="inline">
            <summary className="cursor-pointer text-[var(--accent)]">（另有 {cleanExtraSources.length} 个来源）</summary>
            <span className="ml-1 text-[var(--ink)]">{cleanExtraSources.join('、')}</span>
          </details>}
        </span>
        <span>提出者 · {props.proposerText}</span>
        <span>审批人 · {props.reviewerText}</span>
      </div>
      {props.statusHint && <p className="text-[var(--sub)]">{props.statusHint}</p>}
    </header>
    {rejectedInfo && <Notice tone="danger">
      <strong className="text-[var(--danger)]">驳回人 · {rejectedInfo.reviewer}{rejectedInfo.at && ` · ${rejectedInfo.at}`}</strong>
      <p className="whitespace-pre-wrap">驳回理由 · {rejectedInfo.reason?.trim() || '未填写'}</p>
      <Button variant="primary" className="mt-2" disabled={disabled || !props.canReopen || !props.onReopenAndEdit}
        onClick={props.onReopenAndEdit}>重开并直接修改</Button>
    </Notice>}
    {deliveryStep && <DeliveryProgress step={deliveryStep} disabled={disabled} />}
    {(props.summaryText?.trim() || keyEvidence) && <div className="space-y-2 rounded-lg border-l-4 border-[var(--accent)] bg-[var(--tint2)] p-3">
      {props.summaryText?.trim() && <><h3 className="font-semibold">变更原因</h3><ReviewMarkdownView compact text={props.summaryText} /></>}
      {keyEvidence && <><h3 className="font-semibold">关键原始依据</h3><KeyEvidence item={keyEvidence} /></>}
    </div>}
    {totalEvidenceCount > 1 && <Button variant="ghost" className="text-[var(--accent)]"
      disabled={busy || !props.onJumpToMoreEvidence} onClick={props.onJumpToMoreEvidence}>查看全部 {totalEvidenceCount} 条依据</Button>}
    {risks.length > 0 && <Notice tone="warning">
      <strong className="text-[var(--warning)]">风险提醒</strong>
      <ul className="list-disc pl-5">{risks.map((risk, index) => <li key={index}>{risk}</li>)}</ul>
    </Notice>}
  </Panel>;
}
