import {
  Plus,
  RefreshCw,
  Search,
} from 'lucide-react';
import { CreateRecordDialog, RecordSelect, SystemRecordDetail, SystemRecordList, useSystemRecords } from './SystemRecords';
import { useOperationAccess } from './useOperationAccess';
import { useUnsavedChanges } from './UnsavedChanges';
import { operationFailure, operationText } from './operationLabels';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import {
  fetchJobDetail,
  fetchJobs,
  recoverJobs,
  submitJob,
  type JobDetailItem,
  type JobState,
  type JobItem,
  type RecoverySummary,
  type SubmitJobInput,
} from '../lib/jobsApi';
import { RequestStateView, type SubmissionError } from './RequestStateView';

interface SystemJobsPanelProps {
  projectId: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const STATE_LABELS: Record<JobState, string> = {
  pending_dispatch: '待投递',
  queued: '已入队',
  running: '执行中',
  succeeded: '已完成',
  failed: '失败',
  needs_reconcile: '待核对（不自动重发）',
};

function stateBadgeClass(state: JobState): string {
  switch (state) {
    case 'succeeded':
      return 'bg-[var(--tint)] text-[var(--accent)]';
    case 'needs_reconcile':
      return 'bg-amber-500/15 text-amber-800 dark:text-amber-200';
    case 'failed':
      return 'bg-red-500/15 text-red-800 dark:text-red-200';
    default:
      return 'bg-[var(--rail)] text-[var(--muted)]';
  }
}

export function SystemJobsPanel(props:SystemJobsPanelProps) {
  return <JobScope key={props.projectId} {...props}/>;
}
function JobScope({ projectId, onUnauthorized }: SystemJobsPanelProps) {
  const [stateFilter, setStateFilter] = useState<JobState | ''>('');
  const [lookupJobId, setLookupJobId] = useState('');
  const [recovering, setRecovering] = useState(false);
  const [recoveryNotice, setRecoveryNotice] = useState<{
    summary: RecoverySummary;
    requestId: string | null;
  } | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [formKind, setFormKind] = useState('system.noop');
  const [formDedupeKey, setFormDedupeKey] = useState('');
  const [formIdempotent, setFormIdempotent] = useState(true);
  const [formDispatchMode, setFormDispatchMode] =
    useState<SubmitJobInput['dispatch_mode']>('deferred_outbox');
  const [formSubmitting, setFormSubmitting] = useState(false);
  const [formError, setFormError] = useState<SubmissionError | null>(null);

  const {deny,denied}=useOperationAccess(onUnauthorized);
  const [recoveryError,setRecoveryError]=useState('');
  const pendingChecks=useRef(new Map<string,string|null>()).current;
  useUnsavedChanges(!denied && !!(formDedupeKey || formKind!=='system.noop' || !formIdempotent || formDispatchMode!=='deferred_outbox'));
  const actionGuard=useRef(new RequestGenerationGuard()).current;
  useEffect(() => () => actionGuard.abort(), [actionGuard, projectId]);

  const readPage = useCallback((page: number, signal: AbortSignal) =>
    fetchJobs({ projectId, state: stateFilter, page, pageSize: 5, signal }), [projectId, stateFilter]);
  const records = useSystemRecords<JobItem, JobDetailItem>({
    projectId, deny, label: '任务', idOf: job => job.job_id, readPage,
    readDetail: (id, signal) => fetchJobDetail(id, { projectId, signal }),
  });
  const { loadPage, openDetail, selectedId, focus } = records;

  const handleLookupSubmit = (event: FormEvent) => {
    event.preventDefault();
    const cleaned = lookupJobId.trim();
    if (cleaned) {
      void openDetail(cleaned);
    }
  };

  const handleRecover = async () => {
    if (recovering || formSubmitting) return;
    setRecovering(true);
    setRecoveryNotice(null);
    setRecoveryError('');
    const {signal}=actionGuard.next();
    // Recovery is global, independent of the visible project's filters.
    for(let page=1;;page++) {
      const check=await fetchJobs({page,pageSize:50,signal});
      if(signal.aborted || deny(check)) return;
      if(!check.ok || check.data?.page!==page || !Array.isArray(check.data.items) || !Number.isInteger(check.data.total_pages)) {
        setRecovering(false);
        return setRecoveryError('未能核对任务状态，已停止恢复。'+operationFailure(check));
      }
      if(check.data.items.some(job=>job.state==='pending_dispatch' ||
        (job.state==='running' && job.lease_until_utc && Date.parse(job.lease_until_utc)<=Date.now()))) break;
      if(page>=check.data.total_pages){
        setRecovering(false);
        return setRecoveryError('全平台没有待恢复的任务。');
      }
    }
    const res = await recoverJobs({ executeInline: true, signal });
    if(signal.aborted || deny(res)) return;
    setRecovering(false);
    if(!res.ok || !res.data) return setRecoveryError(operationFailure(res));
    setRecoveryNotice({ summary: res.data, requestId: res.requestId });
    void loadPage(1);
    if (selectedId) void openDetail(selectedId);
  };

  const handleCreateSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if(formSubmitting || recovering) return;
    setFormSubmitting(true);
    setFormError(null);
    const {signal}=actionGuard.next();
    const scope=projectId ?? 'platform';
    const dedupeKey=formDedupeKey.trim();
    const inputVersion='v1';
    const identity=JSON.stringify([scope,formKind,dedupeKey,inputVersion]);
    const matches=(job:JobItem)=>job.project_id===scope && job.kind===formKind &&
      job.dedupe_key===dedupeKey && job.input_version===inputVersion;
    if(pendingChecks.has(identity)){
      // A lost receipt has no id. Find the original key before attempting another write.
      let id=pendingChecks.get(identity);
      if(!id){
        for(let page=1;;page++){
          const check=await fetchJobs({projectId:scope,page,pageSize:50,signal});
          if(signal.aborted || deny(check)) return;
          if(!check.ok || check.data?.page!==page || !Array.isArray(check.data.items) || !Number.isInteger(check.data.total_pages)){
            setFormSubmitting(false);
            return setFormError({code:'JOB_STATUS_UNKNOWN',message:'无法确认上次提交结果，请重新核对。',requestId:check.requestId,fieldErrors:[]});
          }
          id=check.data.items.find(matches)?.job_id;
          if(id || page>=check.data.total_pages) break;
        }
      }
      if(id){
        const check=await fetchJobDetail(id,{projectId:scope,signal});
        if(signal.aborted || deny(check)) return;
        const job=check.data;
        if(!check.ok || job?.job_id!==id || !matches(job) ||
          job.state!=='failed' || !job.idempotent || job.business_effect_count!==0){
          setFormSubmitting(false);
          return setFormError({code:'JOB_STATUS_UNKNOWN',message:'原任务未确认可重试，请按编号核对 '+operationText(id),requestId:check.requestId,fieldErrors:[]});
        }
      }
    }
    const res = await submitJob(
      {
        project_id: scope,
        kind: formKind,
        dedupe_key: dedupeKey,
        input_version: inputVersion,
        idempotent: formIdempotent,
        max_attempts: 3,
        payload: { source: 'workbench' },
        dispatch_mode: formDispatchMode,
      },
      { signal },
    );
    if(signal.aborted || deny(res)) return;
    setFormSubmitting(false);
    const conflict=res.data as {existing_job_id?:unknown}|null;
    const unreadableSuccess=!res.ok && res.httpStatus>=200 && res.httpStatus<300;
    if(res.httpStatus===409 || !res.httpStatus || res.httpStatus>=500 || unreadableSuccess || res.ok){
      const id=typeof conflict?.existing_job_id==='string'?conflict.existing_job_id:undefined;
      pendingChecks.set(identity,id ?? null);
    }
    if (res.ok && res.data?.job_id && matches(res.data)) {
      pendingChecks.delete(identity);
      setCreateOpen(false);
      setFormDedupeKey('');
      setFormError(null);
      void loadPage(1);
      void openDetail(res.data.job_id);
      return;
    }

    setFormError({
      code: operationText(res.code),
      message: res.httpStatus===409 ? '任务已存在，请先核对原任务状态。' : '创建未确认，请核对任务类型和业务幂等键。',
      requestId: res.requestId,
      fieldErrors: [],
    });
  };

  if(denied) return <RequestStateView state={denied}/>;
  const isReadingDetail = selectedId !== null;

  return (
    <section data-testid="system-jobs-panel" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-[16px] font-semibold">持久化后台任务与故障恢复</h2>
          <p className="mt-0.5 text-[13px] text-[var(--muted)]">
            列表范围 · {projectId ?? '全部项目'}。恢复扫描作用于全平台，补投待发送任务、核对超时租约，未知外部结果不自动重发。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid="btn-recover-jobs"
            disabled={recovering || formSubmitting}
            onClick={() => void handleRecover()}
            className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 text-[13px] font-medium hover:bg-[var(--hover)]"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${recovering ? 'animate-spin' : ''}`} />
            <span>扫描并恢复中断任务</span>
          </button>

          <button
            type="button"
            data-testid="btn-open-submit-job"
            onClick={() => {
              setFormError(null);
              setCreateOpen(true);
            }}
            className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-2 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)]"
          >
            <Plus className="h-4 w-4" />
            <span>提交任务</span>
          </button>
        </div>
      </div>

      {recoveryError && <p role="alert">{recoveryError}</p>}
      {recoveryNotice && (
        <div
          role="status"
          data-testid="recovery-summary-banner"
          className="rounded-xl border border-[var(--line)] bg-[var(--tint2)] px-4 py-2.5 text-[13px]"
        >
          <span>
            恢复扫描完成：补投待发送 {recoveryNotice.summary.dispatched_pending} 项，重投超时租约{' '}
            {recoveryNotice.summary.requeued_expired} 项，标记待核对{' '}
            {recoveryNotice.summary.marked_needs_reconcile} 项，标记失败 {recoveryNotice.summary.marked_failed ?? '未知'} 项，内联执行{' '}
            {recoveryNotice.summary.executed_inline} 项。
          </span>
          {recoveryNotice.requestId && (
            <span className="ml-2 font-mono text-[12px] text-[var(--muted)]">
              request_id={recoveryNotice.requestId}
            </span>
          )}
        </div>
      )}

      <div className="grid gap-5 min-[721px]:grid-cols-2">
        <div className={`min-w-0 space-y-3 ${isReadingDetail ? 'hidden min-[721px]:block' : 'block'}`}>
          <div className="flex flex-wrap items-center gap-2">
            <form onSubmit={handleLookupSubmit} className="flex min-w-0 flex-1 items-center gap-2">
              <div className="relative min-w-0 flex-1">
                <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--muted)]" />
                <input
                  type="search"
                  ref={focus.filter}
                  aria-label="按任务编号查询"
                  value={lookupJobId}
                  onChange={(e) => setLookupJobId(e.target.value)}
                  placeholder="输入 job_id 查进度…"
                  className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] py-1.5 pl-8 pr-3 text-[13px]"
                />
              </div>
              <button
                type="submit"
                className="rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)]"
              >
                查编号
              </button>
            </form>

            <select
              aria-label="任务状态筛选"
              disabled={recovering}
              value={stateFilter}
              onChange={(e) => setStateFilter(e.target.value as JobState | '')}
              className="rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[13px]"
            >
              <option value="">全部状态</option>
              <option value="pending_dispatch">待投递</option>
              <option value="queued">已入队</option>
              <option value="running">执行中</option>
              <option value="succeeded">已完成</option>
              <option value="needs_reconcile">待核对</option>
              <option value="failed">失败</option>
            </select>
          </div>

          <SystemRecordList records={records} name="jobs" empty={{
            kind: 'empty',
            title: '暂无符合条件的后台任务',
            description: '可点击右上角「提交任务」创建待投递或即时验证任务。',
          }}>
            {job => <>
              <div className="flex items-center justify-between gap-2">
                <span className="truncate font-mono text-[13px] font-semibold">
                  {operationText(job.job_id)}
                </span>
                <span
                  className={`shrink-0 rounded-md px-2 py-0.5 text-[11px] font-medium ${stateBadgeClass(
                    job.state,
                  )}`}
                >
                  {STATE_LABELS[job.state]}
                </span>
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-2 text-[12px] text-[var(--muted)]">
                <span>{operationText(job.project_id)} · {operationText(job.kind)}</span>
                <span>·</span>
                <span className="font-mono">dedupe={operationText(job.dedupe_key)}</span>
                <span>·</span>
                <span>
                  attempt {job.attempt}/{job.max_attempts}
                </span>
                <span>·</span>
                <span>副作用 {job.business_effect_count}</span>
              </div>
            </>}
          </SystemRecordList>
        </div>

        <SystemRecordDetail records={records} backLabel="返回任务列表"
          empty="选择左侧任务或按任务编号检索，查看尝试次数、租约截止时间与唯一业务副作用数。">
          {job => (
            <article
              data-testid="job-detail-card"
              className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
            >
              <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--line)] pb-3">
                <div className="min-w-0">
                  <h3 className="break-all font-mono text-[16px] font-semibold">
                    {operationText(job.job_id)}
                  </h3>
                  <div className="mt-1 text-[12px] text-[var(--muted)]">
                    {operationText(job.kind)} · project={operationText(job.project_id)} · dedupe=
                    {operationText(job.dedupe_key)}
                  </div>
                </div>
                <span
                  className={`rounded-md px-2.5 py-0.5 text-[12px] font-medium ${stateBadgeClass(
                    job.state,
                  )}`}
                >
                  {STATE_LABELS[job.state]}
                </span>
              </div>

              <dl className="mt-4 grid grid-cols-1 gap-3 text-[13px] sm:grid-cols-2">
                <div>
                  <dt className="text-[var(--muted)]">尝试次数</dt>
                  <dd className="mt-0.5 font-mono">
                    {job.attempt} / {job.max_attempts}
                  </dd>
                </div>
                <div>
                  <dt className="text-[var(--muted)]">持久化业务副作用数</dt>
                  <dd className="mt-0.5 font-mono font-semibold">
                    {job.business_effect_count}
                  </dd>
                </div>
                <div>
                  <dt className="text-[var(--muted)]">幂等属性</dt>
                  <dd className="mt-0.5">
                    {job.idempotent ? '可幂等重试' : '不可自动重试（未知转待核对）'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[var(--muted)]">租约到期时间</dt>
                  <dd className="mt-0.5 font-mono">
                    {job.lease_until_utc ?? '无活跃租约'}
                  </dd>
                </div>
              </dl>

              {job.error_code && (
                <div className="mt-4 rounded-xl border border-amber-600/35 bg-amber-500/10 p-3 text-[12px]">
                  <div className="font-mono font-semibold">{operationText(job.error_code)}</div>
                  <p className="mt-0.5 text-[var(--muted)]">请按任务编号核对运行事件。</p>
                </div>
              )}

              {job.result && (
                <div className="mt-4">
                  <p className="text-[12px] text-[var(--muted)]">已记录执行结果，详情请在所属业务页面核对。</p>
                </div>
              )}
            </article>
          )}
        </SystemRecordDetail>
      </div>

      <CreateRecordDialog
        kind="job" projectId={projectId} open={createOpen} submitting={formSubmitting}
        error={formError} submit={handleCreateSubmit} cancel={() => setCreateOpen(false)}
      >
        <RecordSelect label="任务类型 (kind)" value={formKind}
          onChange={(e) => setFormKind(e.target.value)}>
          <option value="system.noop">system.noop · 幂等冒烟任务</option>
          <option value="system.health_audit">system.health_audit · 巡检任务</option>
        </RecordSelect>

        <label className="block text-[13px]">
          <span className="font-medium">业务幂等键 (dedupe_key)</span>
          <input
            type="text"
            value={formDedupeKey}
            onChange={(e) => setFormDedupeKey(e.target.value)}
            placeholder="例如：build-2026-12-14-01"
            className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
          />
        </label>

        <RecordSelect label="投递模式" value={formDispatchMode}
          onChange={(e) => setFormDispatchMode(e.target.value as SubmitJobInput['dispatch_mode'])}>
          <option value="deferred_outbox">仅持久化待投递（模拟投递前中断）</option>
          <option value="inline_smoke">立即执行冒烟（单机联调）</option>
        </RecordSelect>

        <label className="flex items-center gap-2 text-[13px]">
          <input
            type="checkbox"
            checked={formIdempotent}
            onChange={(e) => setFormIdempotent(e.target.checked)}
          />
          <span>允许在租约超时后自动重试（非幂等任务超时将转待核对）</span>
        </label>
      </CreateRecordDialog>
    </section>
  );
}
