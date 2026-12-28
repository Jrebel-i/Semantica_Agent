import {
  Plus,
  RefreshCw,
  Search,
} from 'lucide-react';
import { CreateRecordDialog, RecordSelect, SystemRecordDetail, SystemRecordList, useSystemRecords } from './SystemRecords';
import { AccessibleModal } from './AccessibleModal';
import { Button } from './ui/Button';
import { PageHeader } from './ui/PageHeader';
import { Toolbar } from './ui/Toolbar';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { Notice } from './ui/Notice';
import { SelectField, TextField } from './ui/FormControls';
import { SystemIdentifier } from './SystemIdentifier';
import { useOperationAccess } from './useOperationAccess';
import { useUnsavedChanges } from './UnsavedChanges';
import { operationFailure, operationText } from './operationLabels';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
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

function JobStatus({ state }: { state: JobState }) {
  const tone = state === 'succeeded' ? 'green' : state === 'failed' ? 'danger'
    : state === 'needs_reconcile' ? 'amber' : 'info';
  return <StatusBadge dot tone={tone}>{STATE_LABELS[state] ?? '未知'}</StatusBadge>;
}

export function SystemJobsPanel(props:SystemJobsPanelProps) {
  return <JobScope key={props.projectId} {...props}/>;
}
function JobScope({ projectId, onUnauthorized }: SystemJobsPanelProps) {
  const [stateFilter, setStateFilter] = useState<JobState | ''>('');
  const [lookupJobId, setLookupJobId] = useState('');
  const [recovering, setRecovering] = useState(false);
  const [recoverConfirmOpen, setRecoverConfirmOpen] = useState(false);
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
  const { loadPage, openDetail, selectedId, focus, currentPage } = records;
  const visibleJob = useRef(selectedId);
  useLayoutEffect(() => { visibleJob.current = selectedId; }, [selectedId]);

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
    void loadPage(currentPage.current);
    // A global scan can outlive a detail view or span a selection switch.
    // Refresh whichever job is currently visible, and never reopen a dismissed detail.
    const activeJob = visibleJob.current;
    if (activeJob) void openDetail(activeJob);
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
      <PageHeader compact as="h2" title="持久化后台任务与故障恢复" subtitle={`列表范围 · ${projectId ?? '全部项目'}`}
        actions={<Button variant="primary" data-testid="btn-open-submit-job" disabled={recovering}
          leadingIcon={<Plus size={16} />} onClick={() => { setFormError(null); setCreateOpen(true); }}>提交任务</Button>} />
      <Panel variant="subtle" title="全平台恢复" description="扫描所有项目，补投待发送任务并核对超时租约。外部结果未知时不会自动重发。"
        actions={<Button data-testid="btn-recover-jobs" loading={recovering} disabled={formSubmitting}
          leadingIcon={<RefreshCw size={16} />} onClick={() => setRecoverConfirmOpen(true)}>
          {recovering ? '正在扫描并恢复…' : '扫描并恢复中断任务'}
        </Button>}>
      {recoveryError && <Notice tone="danger">{recoveryError}</Notice>}
      {recoveryNotice && (
        <Notice tone="info" data-testid="recovery-summary-banner">
          <span>
            恢复扫描完成：补投待发送 {recoveryNotice.summary.dispatched_pending} 项，重投超时租约{' '}
            {recoveryNotice.summary.requeued_expired} 项，标记待核对{' '}
            {recoveryNotice.summary.marked_needs_reconcile} 项，标记失败 {recoveryNotice.summary.marked_failed ?? '未知'} 项，内联执行{' '}
            {recoveryNotice.summary.executed_inline} 项。
          </span>
          {recoveryNotice.requestId && <dl><SystemIdentifier label="恢复请求号" value={recoveryNotice.requestId} /></dl>}
        </Notice>
      )}
      </Panel>
      <div className={`grid gap-4 ${isReadingDetail ? 'lg:grid-cols-[minmax(0,1fr)_minmax(320px,34%)]' : ''}`}>
        <div className={`min-w-0 space-y-3 ${isReadingDetail ? 'hidden lg:block' : ''}`}>
          <Toolbar>
            <form onSubmit={handleLookupSubmit} className="flex min-w-0 flex-wrap items-end gap-2">
              <TextField type="search" id="job-lookup" ref={focus.filter} label="按任务编号查询" mono
                value={lookupJobId} onValue={setLookupJobId} placeholder="输入 job_id 查进度…" />
              <Button size="sm" type="submit" leadingIcon={<Search size={15} />}>查编号</Button>
            </form>
            <SelectField id="job-state" label="任务状态筛选" disabled={recovering} value={stateFilter}
              onChange={e => setStateFilter(e.target.value as JobState | '')}>
              <option value="">全部状态</option>
              <option value="pending_dispatch">待投递</option>
              <option value="queued">已入队</option>
              <option value="running">执行中</option>
              <option value="succeeded">已完成</option>
              <option value="needs_reconcile">待核对</option>
              <option value="failed">失败</option>
            </SelectField>
          </Toolbar>

          <SystemRecordList records={records} name="jobs" title={job => operationText(job.job_id)}
            columns={['任务编号', '执行状态', '类型', '所属项目', '尝试次数', '业务副作用数']} empty={{
            kind: 'empty',
            title: '暂无符合条件的后台任务',
            description: '可点击右上角「提交任务」创建待投递或即时验证任务。',
          }}>
            {job => <>
              <td><JobStatus state={job.state} /></td>
              <td className="font-mono">{operationText(job.kind)}</td>
              <td className="max-w-[12rem] truncate font-mono">{operationText(job.project_id)}</td>
              <td className="tabular-nums">{job.attempt} / {job.max_attempts}</td>
              <td className="tabular-nums">{job.business_effect_count}</td>
            </>}
          </SystemRecordList>
        </div>

        <SystemRecordDetail records={records} backLabel="返回任务列表"
          empty="选择任务或按编号查询，查看尝试次数、租约和业务副作用。">
          {job => (
            <Panel key={job.job_id} data-testid="job-detail-card" title={operationText(job.kind)}
              className="[overflow-wrap:anywhere]" badge={<JobStatus state={job.state} />}>
              <dl className="space-y-2 border-b border-[var(--line)] pb-3">
                <SystemIdentifier label="任务编号" value={job.job_id} />
                <SystemIdentifier label="项目编号" value={job.project_id} />
                <SystemIdentifier label="业务幂等键" value={job.dedupe_key} />
              </dl>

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
                <Notice tone="warning" className="mt-4" title={operationText(job.error_code)}>请按任务编号核对运行事件。</Notice>
              )}

              {job.result && (
                <div className="mt-4">
                  <p className="text-[12px] text-[var(--muted)]">已记录执行结果，详情请在所属业务页面核对。</p>
                </div>
              )}
            </Panel>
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

        <TextField id="job-dedupe" label="业务幂等键 (dedupe_key)" mono value={formDedupeKey}
          onValue={setFormDedupeKey} placeholder="例如：build-2026-12-14-01" />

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

      <AccessibleModal
        open={recoverConfirmOpen}
        testId="recover-jobs-confirm-modal"
        title="确认执行全平台任务恢复扫描"
        description="将扫描所有项目的后台任务队列，补投待发送任务并核对超时租约。外部结果未知的任务不会自动重发。"
        onClose={() => { if (!recovering) setRecoverConfirmOpen(false); }}
        footer={<>
          <Button data-initial-focus data-testid="btn-cancel-recover-jobs" disabled={recovering}
            onClick={() => setRecoverConfirmOpen(false)}>取消</Button>
          <Button variant="primary" data-testid="btn-confirm-recover-jobs" disabled={recovering || formSubmitting}
            onClick={() => {
              setRecoverConfirmOpen(false);
              void handleRecover();
            }}>确认扫描并恢复</Button>
        </>}
      >
        <Notice tone="info">全平台恢复会影响所有活跃项目下的待投递或超时任务，确认立即执行扫描吗？</Notice>
      </AccessibleModal>
    </section>
  );
}
