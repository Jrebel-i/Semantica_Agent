import { useEffect, useRef, useState } from 'react';
import type { components } from '../api/schema.generated';
import type { ApiResult } from '../lib/apiClient';
import { getFunnel, getVerifications, useGovernanceRequest, verifyCase, type Unauthorized, type VerifyInput } from '../lib/governanceApi';
import { RequestFeedback } from './EvolutionGovernancePanel';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField, TextareaField, TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { Toolbar } from './ui/Toolbar';
import { StatusBadge } from './ui/StatusBadge';

type Schema = components['schemas'];
type Props = { projectId: string; onUnauthorized?: Unauthorized; onDenied?: (result: ApiResult<unknown>) => void; revision?: number };
const stages = [
  ['total_turns', '问数轮次'], ['retrieval_hit', '检索命中'], ['clarification_triggered', '澄清触发'],
  ['sql_validated', 'SQL 校验'], ['sql_executed', 'SQL 执行'], ['corrections_submitted', '纠错提交'],
  ['cases_clustered', '事项聚类'], ['proposals_drafted', '提案成稿'], ['proposals_published', '提案发布'],
  ['verified_resolved', '已验证解决'],
] as const;
const card = 'space-y-3 text-[14px] [overflow-wrap:anywhere]';

export function EvolutionFunnelPanel(props: Props) {
  return <Funnel key={props.projectId} {...props} />;
}
function Funnel({ projectId, onUnauthorized, onDenied, revision }: Props) {
  const [days, setDays] = useState(30);
  const request = useGovernanceRequest(signal => getFunnel(projectId, days, signal), onUnauthorized, { revision: `${days}:${revision}`, onDenied });
  const { busy } = request;
  const data = request.ready && request.data?.days === days ? request.data : undefined;
  const budget = data?.daily_budget;
  const peak = data ? Math.max(1, ...stages.map(([key]) => data[key])) : 1;
  return <Panel className={card} aria-label="问数与演进漏斗" title="问数与演进漏斗"
    description="各环节按所选时间窗分别计数，条长按最大值缩放。"
    actions={<Toolbar role="group" aria-label="统计时间窗">
      {[1, 7, 30, 90].map(n => <Button key={n} size="sm" aria-pressed={days === n}
        variant={days === n ? 'primary' : 'secondary'} onClick={() => setDays(n)}>{n} 天</Button>)}
    </Toolbar>}>
    {busy && <p role="status">正在加载漏斗…</p>}
    <RequestFeedback request={request} />
    {data && budget && <div className="grid gap-6 md:grid-cols-[3fr_2fr]">
      <ol className="space-y-2 tabular-nums">
        {stages.map(([key, label]) => <li key={key} className={`flex items-center gap-3 ${key === 'corrections_submitted' ? 'border-t border-[var(--line)] pt-3' : ''}`}>
          <span className="w-24">{label}</span>
          <div aria-hidden className="h-2 flex-1 overflow-hidden rounded-full bg-[var(--tint2)]">
            <div className="h-full rounded-full bg-[var(--accent)]" style={{ width: `${100 * data[key] / peak}%` }} />
          </div><strong className="min-w-10 text-right">{data[key]}</strong>
        </li>)}
      </ol>
      <Panel variant="subtle" title="发布后跟踪" className="space-y-3 tabular-nums">
        <p className="flex flex-wrap justify-between">待复验 <StatusBadge tone={data.published_unverified_count ? 'amber' : 'neutral'}>{data.published_unverified_count}</StatusBadge></p>
        <p className="flex flex-wrap justify-between">复发 / 回退 <StatusBadge tone={data.regressed_count ? 'danger' : 'neutral'}>{data.regressed_count}</StatusBadge></p>
        <p className="flex flex-wrap justify-between">复发率 <strong>{data.recurrence_rate.toLocaleString('zh-CN', { style: 'percent', maximumFractionDigits: 2 })}</strong></p>
        <h4 className="border-t border-[var(--line)] pt-3 font-semibold">当日 LLM 预算 · 上限 {budget.limit}</h4>
        <progress aria-label="当日 LLM 预算占用" className="w-full accent-[var(--accent)]" max={budget.limit || 1} value={Math.min(budget.limit, budget.used + budget.inflight)} />
        <p>已用 {budget.used} · 在途 {budget.inflight} · 剩余 {budget.remaining}</p>
      </Panel>
    </div>}
  </Panel>;
}

const labels = { COMMITTED: '已提交', PUBLISHED_UNVERIFIED: '已发布待复验', VERIFIED_RESOLVED: '已验证解决', REGRESSED: '复发回退' };
export type VerificationDraft = VerifyInput & {
  proposalId?: string | null;
  pending?: string;
  submitted?: VerifyInput & { beforeIds: string[] };
};
export type VerificationSyncSource = 'direct' | 'confirmed' | 'external_change';
const sensitive = (text: string) => /\b(?:sk-[a-z0-9_-]+|bearer\s+\S+|eyJ[a-z0-9_-]+)/i.test(text);
type VerificationProps = Props & { onDenied?: (result: ApiResult<unknown>) => void; caseId: string; proposalId?: string | null; status: string; readOnly: boolean; currentUserId?: string;
  draft?: VerificationDraft; changeDraft: (value?: VerificationDraft) => void; onVerified: (record: Schema['Verification'], source?: VerificationSyncSource) => void };
export function CaseVerificationCard(props: VerificationProps) {
  const { projectId, caseId, proposalId, status, readOnly } = props;
  if (!caseId || !['PUBLISHED_UNVERIFIED', 'COMMITTED', 'VERIFIED_RESOLVED'].includes(status)) return null;
  return <Verification key={JSON.stringify([projectId, caseId, proposalId ?? null, status, readOnly])} {...props} />;
}
function Verification({ projectId, caseId, proposalId, status, readOnly, currentUserId, onUnauthorized, onDenied, onVerified, draft, changeDraft }: VerificationProps) {
  const activeDraft = draft && (draft.proposalId ?? null) === (proposalId ?? null) ? draft : undefined;
  const request = useGovernanceRequest(signal => getVerifications(projectId, caseId, signal), onUnauthorized, { pending: activeDraft?.pending, onDenied });
  const { busy, ready, error, uncertain } = request;
  const records = request.data?.items ?? [];
  const form: VerificationDraft = activeDraft ?? { release_id: records[0]?.release_id ?? '', basis: '', outcome: 'VERIFIED_RESOLVED', proposalId: proposalId ?? null };
  const { release_id: releaseId, basis, outcome } = form;
  const blocked = sensitive(basis) || !basis.trim() || !releaseId.trim();
  const reconciled = useRef<string | null>(null);
  const actions = useRef({ changeDraft, onVerified, confirm: request.confirm });
  actions.current = { changeDraft, onVerified, confirm: request.confirm };
  // An interrupted or uncertain write must verify submitter attribution before confirming own submission.
  useEffect(() => {
    if (busy || !activeDraft) return;
    if (ready && activeDraft.pending && activeDraft.submitted) {
      const { beforeIds, outcome: sentOutcome, release_id: sentRelease, basis: sentBasis } = activeDraft.submitted;
      const ownPersisted = currentUserId ? records.find(item =>
        !beforeIds.includes(item.verification_id) &&
        item.verified_by_user_id === currentUserId &&
        item.status === sentOutcome &&
        item.release_id === sentRelease &&
        (item.basis ?? '') === sentBasis &&
        (proposalId == null || item.proposal_id === proposalId)
      ) : undefined;
      if (ownPersisted && reconciled.current !== ownPersisted.verification_id) {
        reconciled.current = ownPersisted.verification_id;
        actions.current.confirm();
        actions.current.changeDraft();
        actions.current.onVerified(ownPersisted, 'confirmed');
        return;
      }
      const externalRegressed = records.find(item =>
        !beforeIds.includes(item.verification_id) && item.status === 'REGRESSED'
      );
      if (externalRegressed && reconciled.current !== externalRegressed.verification_id) {
        reconciled.current = externalRegressed.verification_id;
        actions.current.confirm();
        actions.current.changeDraft();
        actions.current.onVerified(externalRegressed, 'external_change');
        return;
      }
    }
    if (activeDraft.pending && activeDraft.pending !== uncertain) {
      actions.current.changeDraft({
        ...activeDraft,
        pending: uncertain || undefined,
        submitted: uncertain ? activeDraft.submitted : undefined,
      });
    }
  }, [busy, ready, activeDraft, records, uncertain, proposalId, currentUserId]);
  async function submit() {
    if (readOnly || request.locked || blocked) return;
    const input: VerifyInput = { outcome, basis: basis.trim(), release_id: releaseId.trim() };
    const beforeIds = records.map(item => item.verification_id);
    changeDraft({
      ...form,
      proposalId: proposalId ?? null,
      pending: '上次提交中断（request_id 未返回）。',
      submitted: { beforeIds, ...input },
    });
    const result = await request.write(signal => verifyCase(projectId, caseId, input, signal, proposalId),
      value => ({ items: [value, ...records.filter(item => item.verification_id !== value.verification_id)] }));
    if (!result) return;
    changeDraft();
    onVerified(result, 'direct');
  }
  return <Panel aria-label="发布后复验" title="发布后复验" className={card}
    badge={<StatusBadge tone={status === 'VERIFIED_RESOLVED' ? 'green' : 'amber'}>{labels[status as keyof typeof labels]}</StatusBadge>}>
    <h3 className="font-medium">复验历史</h3>
    {!busy && !error && !records.length && <EmptyState title="暂无复验记录"/>}
    <ol className="max-h-48 space-y-2 overflow-auto text-[13px]">
      {records.map(item => <li key={item.verification_id} className="border-l-2 border-[var(--accent)] pl-2">
        <strong>{labels[item.status]}</strong> · {item.release_id} · {item.verified_by_user_id ?? '系统'}
        <p>{new Date(item.verified_at ?? item.created_at).toLocaleString('zh-CN')} · 复发 {item.recurrence_count} 次</p>
        <p className="whitespace-pre-wrap">{item.basis && sensitive(item.basis) ? '已隐藏疑似凭据' : item.basis}</p>
      </li>)}
    </ol>
    <form onSubmit={e => { e.preventDefault(); void submit(); }}>
      <fieldset className="grid min-w-0 gap-2 disabled:opacity-70" disabled={readOnly || request.locked}>
        <SelectField id="verification-outcome" label="复验结论" value={outcome} onChange={e => changeDraft({ ...form, proposalId: proposalId ?? null, outcome: e.target.value === 'REGRESSED' ? 'REGRESSED' : 'VERIFIED_RESOLVED' })}>
          <option value="VERIFIED_RESOLVED">复验通过</option><option value="REGRESSED">复发回退</option>
        </SelectField>
        {outcome === 'REGRESSED' && <Notice role="alert" tone="warning">将自动重新打开事项并升至 P1。</Notice>}
        <TextField id="verification-release" label="发布版本 ID" required maxLength={32} value={releaseId}
          onValue={release_id => changeDraft({ ...form, proposalId: proposalId ?? null, release_id })} />
        <TextareaField id="verification-basis" label="复验依据" required maxLength={4000} value={basis}
          hint="请先脱敏，勿粘贴密钥、令牌、个人信息或查询结果行。"
          error={sensitive(basis) && '检测到疑似凭据，请移除后再提交。'}
          onValue={basis => changeDraft({ ...form, proposalId: proposalId ?? null, basis })} />
        <Toolbar>
          <Button type="submit" disabled={blocked} variant="primary">提交复验</Button>
          {activeDraft && <Button onClick={() => changeDraft()}>放弃复验草稿</Button>}
        </Toolbar>
      </fieldset>
    </form>
    <RequestFeedback request={request} />
  </Panel>;
}
