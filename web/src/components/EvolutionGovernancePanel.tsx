import { useState, type ReactNode } from 'react';
import type { components } from '../api/schema.generated';
import type { ApiResult } from '../lib/apiClient';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField, TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';
import { useUnsavedChanges } from './UnsavedChanges';
import type { ProjectItem } from '../lib/projectsApi';
import { getAutoAlignment, getDomains, getPolicy, putDomain, putPolicy, triggerAutoAlignment,
  useGovernanceRequest, type PolicyInput, type Unauthorized } from '../lib/governanceApi';

type Props = { project: ProjectItem; canAlign: boolean; onUnauthorized?: Unauthorized; onDenied?: (result: ApiResult<unknown>) => void };
type Schema = components['schemas'];
const group = 'min-w-0 space-y-3 border-t border-[var(--line)] pt-3';

type Recovery = Pick<ReturnType<typeof useGovernanceRequest>, 'busy' | 'ready' | 'error' | 'uncertain' | 'refresh' | 'confirm'>;
export function RequestFeedback({ request, children }: { request: Recovery; children?: ReactNode }) {
  const { error, uncertain, ready, busy, refresh, confirm } = request;
  return <>
    {error && <Notice tone="danger">{error}</Notice>}
    {uncertain && <Notice tone="warning" role="alert">
      <p>写入结果不确定。{uncertain} 请核对回读结果后再决定是否重试，避免重复提交。</p>
      {busy && <p role="status">正在回读…</p>}
      {ready && !busy && <>{children}<Button onClick={confirm}>已核对回读结果</Button></>}
    </Notice>}
    {error && !busy && <Button onClick={refresh}>重新读取</Button>}
  </>;
}

export function EvolutionGovernancePanel(props: Props) {
  const { project } = props;
  return <section key={`${project.project_id}:${project.status}:${project.type}:${props.canAlign}`}
    aria-label="治理策略" className="grid items-start gap-4 text-sm [overflow-wrap:anywhere] lg:grid-cols-2">
    <PolicyCard {...props} />
    <DomainOwners {...props} />
  </section>;
}

function policyForm(data: Schema['PolicyData']) {
  return { tiered: data.approval_mode === 'tiered_auto', tier0: data.tier0_auto_enabled,
    contributions: data.allow_mcp_knowledge_contributions === true,
    budget: String(data.daily_llm_call_budget), enabled: data.auto_alignment_enabled,
    actor: data.auto_alignment_actor_user_id ?? '', cap: String(data.auto_alignment_daily_cap) };
}
type PolicyForm = ReturnType<typeof policyForm>;
type PolicyField = keyof PolicyForm;
type PolicyDraft = { baseVersion: number; base: PolicyForm; patch: Partial<PolicyForm> };
const fieldLabels: Record<PolicyField, string> = {
  tiered: '审批模式', tier0: '允许 L0 自动审批', budget: '每日 LLM 调用预算',
  contributions: '外部 MCP 知识贡献', enabled: '启用自动对齐', actor: '执行人用户 ID', cap: '每日自动对齐上限',
};
function formatPolicyValue(field: PolicyField, form: PolicyForm) {
  if (field === 'tiered') return form.tiered ? '分级自动' : '全人工';
  if (field === 'tier0' || field === 'enabled' || field === 'contributions') return form[field] ? '开' : '关';
  return form[field] || '无';
}

function PolicyCard({ project, canAlign, onUnauthorized, onDenied }: Props) {
  const id = project.project_id;
  const warehouse = project.type === 'warehouse';
  const request = useGovernanceRequest(signal => getPolicy(id, signal), onUnauthorized, { onDenied });
  const { data: policy, busy, locked } = request;
  const [saved, setSaved] = useState('');
  const [draft, setDraft] = useState<PolicyDraft>();
  const base = policy ? policyForm(policy) : undefined;
  const patchKeys = draft ? (Object.keys(draft.patch) as PolicyField[]) : [];
  const hasDraft = patchKeys.length > 0;
  useUnsavedChanges(hasDraft);
  const form = base ? { ...base, ...draft?.patch } : undefined;
  // Auto-alignment toggle and actor form a coupled write unit; conflict checks must cover all affected fields.
  const affectedFields = new Set<PolicyField>(patchKeys);
  if (affectedFields.has('enabled') || affectedFields.has('actor')) {
    affectedFields.add('enabled');
    affectedFields.add('actor');
  }
  const conflicts = base && draft
    ? [...affectedFields].filter(key => base[key] !== draft.base[key]) : [];
  const mergedServerFields = base && draft
    ? (Object.keys(base) as PolicyField[]).filter(key => !affectedFields.has(key) && base[key] !== draft.base[key]) : [];
  const serverChanged = !!policy && !!draft && (
    policy.policy_version !== draft.baseVersion || conflicts.length > 0 || mergedServerFields.length > 0
  );

  function change(update: Partial<PolicyForm>) {
    if (!policy || !base) return;
    setDraft(previous => {
      const origin = previous ?? { baseVersion: policy.policy_version, base, patch: {} };
      const nextPatch: Partial<PolicyForm> = { ...origin.patch, ...update };
      if (update.enabled === false) delete nextPatch.actor;
      for (const key of Object.keys(nextPatch) as PolicyField[]) {
        if (nextPatch[key] === base[key]) delete nextPatch[key];
      }
      return Object.keys(nextPatch).length ? { ...origin, patch: nextPatch } : undefined;
    });
    setSaved('');
  }
  function confirmConflictOverride() {
    if (!policy || !base || !draft) return;
    const nextPatch: Partial<PolicyForm> = { ...draft.patch };
    // Preserve intent to update actor even if another maintainer disabled auto-alignment.
    if ('actor' in nextPatch && !('enabled' in nextPatch) && !base.enabled) {
      nextPatch.enabled = draft.base.enabled;
    }
    setDraft({ baseVersion: policy.policy_version, base, patch: nextPatch });
  }
  const readOnly = project.status !== 'active';
  async function save() {
    if (readOnly || !policy || !form || locked || conflicts.length > 0) return;
    const patch = draft?.patch ?? {};
    const input: PolicyInput = {};
    if ('tiered' in patch) input.approval_mode = form.tiered ? 'tiered_auto' : 'manual_all';
    if ('tier0' in patch) input.tier0_auto_enabled = form.tier0;
    if ('contributions' in patch) input.allow_mcp_knowledge_contributions = form.contributions;
    if ('budget' in patch) input.daily_llm_call_budget = Number(form.budget);
    if ('enabled' in patch) {
      input.auto_alignment_enabled = form.enabled;
      input.auto_alignment_actor_user_id = form.enabled ? form.actor.trim() || null : null;
    } else if ('actor' in patch && form.enabled) {
      input.auto_alignment_actor_user_id = form.actor.trim() || null;
    }
    if ('cap' in patch) input.auto_alignment_daily_cap = Number(form.cap);
    if (!Object.keys(input).length) {
      setSaved('当前没有未保存的策略修改');
      return;
    }
    setSaved('');
    const data = await request.write(signal => putPolicy(id, input, signal), value => value);
    if (data) { setDraft(undefined); setSaved('治理策略已保存'); }
  }
  return <Panel title="审批与调用预算" className="space-y-4"
    badge={policy && <StatusBadge tone="neutral">v{policy.policy_version}</StatusBadge>}
    actions={<Button size="sm" disabled={busy} onClick={() => { setSaved(''); void request.refresh(); }}>刷新策略</Button>}>
    {readOnly && <Notice tone="warning">项目只读，无法修改治理设置。</Notice>}
    <RequestFeedback request={request}>
      {policy && <p>服务端策略 v{policy.policy_version} · {policy.approval_mode === 'tiered_auto' ? '分级自动' : '全人工'} · L0 {policy.tier0_auto_enabled ? '开' : '关'} · 预算 {policy.daily_llm_call_budget} · 外部 MCP 知识贡献 {policy.allow_mcp_knowledge_contributions === true ? '开' : '关'} · 自动对齐 {policy.auto_alignment_enabled ? '开' : '关'} · 执行人 {policy.auto_alignment_actor_user_id ?? '无'} · 上限 {policy.auto_alignment_daily_cap}</p>}
    </RequestFeedback>
    {serverChanged && base && draft && (conflicts.length > 0 ? (
      <Notice role="alert" tone="warning">
        <p>服务端策略已变化（当前 v{policy.policy_version}），与你正在编辑的字段存在冲突：{conflicts.map(key => `${fieldLabels[key]}（服务端最新：${formatPolicyValue(key, base)}）`).join('、')}。请确认是否保留草稿覆盖，或放弃草稿采用服务端版本。</p>
        <Toolbar className="mt-2">
          <Button onClick={confirmConflictOverride}>确认按草稿覆盖冲突字段</Button>
          <Button onClick={() => setDraft(undefined)}>放弃策略草稿</Button>
        </Toolbar>
      </Notice>
    ) : (
      <p role="status">服务端策略已更新至 v{policy.policy_version}，未修改项已同步最新值；保存时仅提交你修改的字段。</p>
    ))}
    {!policy && busy && <p role="status">正在读取策略…</p>}
    {form && <form onSubmit={e => { e.preventDefault(); void save(); }}>
      <fieldset disabled={readOnly || locked} className="grid min-w-0 gap-4">
        <h3 className="font-semibold">审批影响范围</h3>
        <SelectField id="approval-mode" label="审批模式" value={form.tiered ? 'tiered_auto' : 'manual_all'} onChange={e => change({ tiered: e.target.value === 'tiered_auto' })}>
          <option value="manual_all">全人工</option><option value="tiered_auto">分级自动（仅 L0）</option>
        </SelectField>
        <label><input type="checkbox" checked={form.tier0} onChange={e => change({ tier0: e.target.checked })} /> 允许 L0 自动审批</label>
        {form.tiered && form.tier0 && <Notice role="alert" tone="warning">请再次确认，L0 补证范围仅限零歧义纯证据补证。当前服务端仍要求人工审批此类补证，仅允许既有概念描述的空白调整自动通过。高风险口径和用户纠错绝不自动批准。</Notice>}
        <section className={group}>
          <h3 className="font-semibold">外部 MCP 贡献授权</h3>
          <label className="block"><input type="checkbox" checked={form.contributions} onChange={e => change({ contributions: e.target.checked })} /> 允许外部 MCP 主动提交知识纠错与补充（需配合用户 SA 显式授权，提交内容强制人工审校）</label>
          <p className="text-[13px] text-[var(--sub)]">此开关独立于 CLI 演化线索授权。关闭后停止接收新的主动贡献，有权用户仍可查询本人历史回执。</p>
        </section>
        {warehouse && <section className={group}>
          <h3 className="font-semibold">受控 B 漂移自动对齐</h3>
          <label><input type="checkbox" checked={form.enabled} onChange={e => change({ enabled: e.target.checked })} /> 启用自动对齐</label>
          <p className="text-[13px] text-[var(--sub)]">取消勾选并保存将关闭自动对齐并清空执行人，即使执行人已撤权也可停用。</p>
          <TextField id="alignment-actor" label="执行人用户 ID" disabled={!form.enabled} required={form.enabled} pattern=".*\S.*" maxLength={64}
            value={form.actor} onValue={actor => change({ actor })} hint="需具备审校和知识资产权限" />
        </section>}
        <section className={group}>
          <h3 className="font-semibold">每日预算与上限</h3>
          <div className="grid gap-3 sm:grid-cols-2">
            <TextField id="llm-budget" label="每日 LLM 调用预算" type="number" required min={0} max={1000000} value={form.budget} onValue={budget => change({ budget })} />
            {warehouse && <TextField id="alignment-cap" label="每日自动对齐上限" type="number" required min={0} max={10000} value={form.cap} onValue={cap => change({ cap })} />}
          </div>
          <p className="text-[13px] text-[var(--sub)]">预算时区由服务端管理，默认 Asia/Shanghai。{warehouse && '静态扫描不消耗 LLM 预算，模型补证计入当日预算。'}</p>
        </section>
        <Toolbar>
          <Button type="submit" disabled={conflicts.length > 0} variant="primary">保存治理策略</Button>
          {hasDraft && <Button onClick={() => setDraft(undefined)}>放弃策略草稿</Button>}
        </Toolbar>
      </fieldset>
      {saved && <Notice tone="success" className="mt-3">{saved}</Notice>}
    </form>}
    {warehouse && hasDraft && <p>请先保存策略，再按已保存的执行人和额度触发任务。</p>}
    {warehouse && (canAlign ? <Alignment id={id} onUnauthorized={onUnauthorized}
      disabled={readOnly || hasDraft || locked || !policy?.auto_alignment_enabled} /> : <p>查看或触发任务需要知识资产权限。</p>)}
  </Panel>;
}

function Alignment({ id, disabled, onUnauthorized }: { id: string; disabled: boolean; onUnauthorized?: Unauthorized }) {
  const request = useGovernanceRequest(signal => getAutoAlignment(id, signal), onUnauthorized);
  const { data: job, busy, locked, refresh } = request;
  const recover = job && (job.partial || job.failed > 0 || job.state === 'failed');
  return <section className="space-y-2 border-t border-[var(--line)] pt-3">
    <h4 className="font-semibold">最近对齐任务</h4>
    {job === null && <EmptyState title="暂无任务"/>}
    {job && <><p>{job.job_id} · {job.state} · B 版本 {job.b_version}</p>
      <p>已处理 {job.processed} · 剩余 {job.remaining} · 失败 {job.failed}{job.partial && ' · 部分完成'}</p>
      {job.error_code && <Notice tone="danger">{job.error_code}，请刷新任务并核对失败候选（request_id {request.requestId ?? '未返回'}）</Notice>}</>}
    <RequestFeedback request={request} />
    <Toolbar>
      <Button variant={recover ? 'primary' : 'secondary'} disabled={disabled || locked}
        onClick={() => void request.write(signal => triggerAutoAlignment(id, signal), value => value)}>{recover ? '手动触发 / 恢复失败候选' : '手动触发'}</Button>
      <Button disabled={busy} onClick={refresh}>刷新任务</Button>
    </Toolbar>
  </section>;
}

function DomainOwners({ project, onUnauthorized, onDenied }: Props) {
  const id = project.project_id;
  const request = useGovernanceRequest(signal => getDomains(id, signal), onUnauthorized, { onDenied });
  const domains = request.data?.items;
  const [drafts, setDrafts] = useState(new Map<string, string>());
  const [name, setName] = useState('');
  const [notice, setNotice] = useState('');
  const readOnly = project.status !== 'active';
  useUnsavedChanges(!!name || drafts.size > 0);
  function edit(key: string, value: string) {
    const next = new Map(drafts);
    if (value) next.set(key, value); else next.delete(key);
    setDrafts(next);
  }
  async function assign(rowKey: string, owner: string | null) {
    const key = rowKey || name.trim();
    if (readOnly || request.locked || !domains || !key || owner === '') return;
    setNotice('');
    const data = await request.write(signal => putDomain(id, key, { owner_user_id: owner }, signal),
      value => ({ items: [...domains.filter(row => row.domain_key !== key), value].sort((a,b) => a.domain_key.localeCompare(b.domain_key)) }));
    if (!data) return;
    setNotice(`${key} 已${owner ? '指定负责人' : '解除指派'}`);
    if (!rowKey) setName('');
    edit(rowKey, '');
  }
  return <Panel className="space-y-3" aria-label="业务域负责人" title="业务域负责人">
    <RequestFeedback request={request} />
    {notice && <Notice tone="success">{notice}</Notice>}
    {domains && !domains.length && <EmptyState title="暂无登记业务域"/>}
    {domains && <fieldset disabled={request.locked || readOnly} className="min-w-0 divide-y divide-[var(--line)] disabled:opacity-70">
      {[undefined, ...domains].map(row => {
        const key = row?.domain_key ?? '';
        const owner = drafts.get(key) ?? '';
        return <form key={key} className="space-y-2 py-3" onSubmit={e => {
          e.preventDefault();
          void assign(key, owner.trim());
        }}>
          {row && <p><strong>{key}</strong> · {row.owner_user_id ?? '未指派'} {row.description}</p>}
          <div className="flex flex-wrap items-end gap-2 [&>div]:min-w-0">
            {!key && <TextField id="new-domain" label="新业务域" required value={name} onValue={setName} maxLength={128} />}
            <TextField id={key ? `domain-owner-${encodeURIComponent(key)}` : 'new-domain-owner'} label={`${key || '新业务域'}负责人 ID`} required value={owner} onValue={value => edit(key, value)} placeholder="负责人用户 ID" maxLength={64} />
            <Button size="sm" type="submit">{key ? '指定负责人' : '登记业务域'}</Button>
            {row?.owner_user_id && <Button size="sm" variant="danger" onClick={() => void assign(key, null)}>解除指派</Button>}
          </div>
        </form>;
      })}
    </fieldset>}
  </Panel>;
}
