import { dispatchReviewSummaryRefresh } from './ReviewOverview';
import { useDraftDismissal } from './useDraftDismissal';
import { Link, useSearchParams } from 'react-router-dom';
import { buildWorkbenchPath, sanitizeWorkbenchSearch } from '../lib/routes';
import { Files, Layers, RefreshCw, Send } from 'lucide-react';
import { EmptyState } from './ui/EmptyState';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge } from './ui/StatusBadge';
import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiRequestOptions, type ApiResult } from '../lib/apiClient';
import {
  listBuilds, rollbackRelease, startBuild, startColdstartBuild, type RollbackPreview, type BuildMode, type BuildItem, type BuildPage,
} from '../lib/buildsApi';
import type { ProjectItem } from '../lib/projectsApi';
import { DocumentPolicy, policyLabel } from './DocumentPolicy';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView, type RequestViewState } from './RequestStateView';

import { BuildSources, CopyButton } from './BuildSources';
import { BuildHistoryTable, BuildStage } from './BuildHistoryTable';
import { Button } from './ui/Button';
import { TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { PageControls } from './ui/PageControls';
import { Panel } from './ui/Panel';
import { Toolbar } from './ui/Toolbar';

const rollbackErrors: Partial<Record<string, string>> = {
  BUILD_QUEUE_LOCKED: '项目已有构建任务，请等待任务完成。',
  ROLLBACK_UNAVAILABLE: '目标发布索引不完整，无法回滚。请检查索引或选择其他版本。',
};
const failureReasons: Record<string, string> = {
  BUILD_EMBEDDING_UNAVAILABLE: '向量服务多次未响应，请检查服务后重试。',
  BUILD_VERIFICATION_FAILED: '候选索引校验失败，请核对来源和索引完整性。',
  BUILD_INPUT_CHANGED: '构建期间来源或治理策略已变化，请核对最新来源。',
  BUILD_BASE_CHANGED: '生效基线已变化，请核对线上版本。',
  BUILD_LEASE_LOST: '任务租约已失效，请核对在途任务。',
};
const integrityLabels = { verified: '已通过', pending: '待校验', failed: '校验失败' };

function ReleaseChecks({ release }: { release: BuildItem | RollbackPreview['target'] }) {
  return (
    <>
      <p>A 区 · {policyLabel(release.document_mode, release.online_recall)}</p>
      <p>检索后端 · {release.storage_backend === 'postgresql' ? 'PostgreSQL' : '未记录'}</p>
      <p>复用向量 {release.reused_chunks ?? '未记录'}</p>
      <p>完整性 · {release.integrity ? integrityLabels[release.integrity] : '未记录'}</p>
    </>
  );
}

function BuildDiagram({ job, warehouse, current, unverified }: {
  job: BuildItem; warehouse: boolean; current: boolean; unverified: boolean;
}) {
  const label = !job.release_id ? '候选未发布' : unverified ? '生效状态待核对'
    : current ? '生效发布' : '历史发布';
  const card = 'min-w-0 space-y-1 py-2 text-[var(--sub)]';
  const heading = 'flex items-center gap-2 font-semibold text-[var(--ink)]';
  return (
    <div className="divide-y divide-[var(--line)] tabular-nums">
      <div className={card}>
        <p className={heading}><Files size={16} aria-hidden />来源快照</p>
        <p>A 区文档 · {job.a_version ?? '无快照'}</p>
        {warehouse && <p>B 区 · {job.b_version ? `采用批次 ${job.b_version}` : '无快照'}</p>}
        <p>C 区 · {job.c_commit ? `已提交 ${job.c_commit}` : '无提交'}</p>
      </div>
      <div className={card}>
        <p className={heading}><Layers size={16} aria-hidden />索引构建</p>
        <p>图索引 {job.graph_count} / {job.graph_total}</p>
        <p>向量索引 {job.chunk_count} / {job.chunk_total}</p>
        {job.integrity === 'verified' && <p>新增向量分块 {job.chunk_total - job.reused_chunks}</p>}
      </div>
      <div className={card}>
        <p className={heading}><Send size={16} aria-hidden />{label}</p>
        <p>发布版本 · {job.release_id ?? '尚未发布'}</p>
        <ReleaseChecks release={job} />
      </div>
    </div>
  );
}

function ReleaseComparison({ preview, warehouse }: { preview: RollbackPreview; warehouse: boolean }) {
  return (
    <div className="space-y-3">
      <div className="grid gap-3 grid-cols-2">
        {[preview.current, preview.target].map(release => (
          <section key={release.release_id} className="space-y-1 rounded-xl bg-[var(--rail)] p-3">
            <h3 className="font-semibold text-[var(--accent)]">
              {release === preview.current ? '当前生效' : '回滚目标'} · {release.release_id}
            </h3>
            <ReleaseChecks release={release} />
            <p>A 区文档 · {release.a_version ?? '无快照'}</p>
            {warehouse && <p>B 区快照 · {release.b_version ?? '无快照'}</p>}
            <p>C 区提交 · {release.c_commit || '无提交'}</p>
            {warehouse && <p>Mapping 摘要 · {release.mapping_sha256 ?? '无映射'}</p>}
            <p>图索引 · {release.graph_version}</p>
            <p>向量索引 · {release.vector_version}</p>
          </section>
        ))}
      </div>
      <p>依赖变化 · {preview.dependencies.join('、') || '无'}</p>
      {preview.pending && <p>回滚后仍有待发布的来源变更。</p>}
    </div>
  );
}

interface Props {
  project: ProjectItem;
  canGovernDocuments: boolean;
  canDebug: boolean;
  canReview: boolean;
  canAlign: boolean;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
}

export function BuildPanel(props: Props) {
  return <ProjectBuildPanel key={props.project.project_id} {...props} />;
}

function ProjectBuildPanel({ project, canGovernDocuments, canDebug, canReview, canAlign, onUnauthorized }: Props) {
  const [history, setHistory] = useState<BuildPage | null>(null);
  const [problem, setProblem] = useState<RequestViewState | null>(null);
  const [checking, setChecking] = useState(false);
  const [notice, setNotice] = useState('');
  const [locateError, setLocateError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [rollbackError, setRollbackError] = useState('');
  const [rollbackUnverified, setRollbackUnverified] = useState(false);
  const [preview, setPreview] = useState<RollbackPreview | null>(null);
  const [mode, setMode] = useState<BuildMode>('full');
  const [reason, setReason] = useState<string | null>(null);
  const rollbackTrigger = useRef<HTMLButtonElement | null>(null);
  const currentHeading = useRef<HTMLHeadingElement | null>(null);
  const rollbackCheck = useRef<RollbackPreview | null>(null);
  const initialReason = useRef('');
  const editor = useDraftDismissal(reason !== null && reason !== initialReason.current, submitting, () => setReason(null));
  const poll = useRef<number | undefined>(undefined);
  const [needsFull, setNeedsFull] = useState(false);
  const [validation, setValidation] = useState('');
  const [params] = useSearchParams();
  const rawJobId = params.get('job_id') ?? undefined;
  const sanitizedJobId = new URLSearchParams(sanitizeWorkbenchSearch(params.toString())).get('job_id') || undefined;
  const linkedId = sanitizedJobId && /^[\w.-]{1,64}$/.test(sanitizedJobId) ? sanitizedJobId : undefined;
  const invalidLink = Boolean(rawJobId && !linkedId);
  const handledLink = useRef<string | undefined>(undefined);
  const lastRelease = useRef<string | null | undefined>(undefined);
  const [selected, setSelected] = useState<BuildItem | null>(null);
  const [copyMessage, setCopyMessage] = useState('');
  const [focusId, setFocusId] = useState<string | null>(null);
  const target = useRef<HTMLElement>(null);
  const listGuard = useRef(new RequestGenerationGuard());
  const actionGuard = useRef(new RequestGenerationGuard());
  const [request, setRequest] = useState({ page: 1 });
  const warehouse = project.type === 'warehouse';
  const canColdstart = warehouse && project.status === 'active';
  const unauthorized = useRef(onUnauthorized);
  unauthorized.current = onUnauthorized;

  useEffect(() => {
    const actions = actionGuard.current;
    return () => actions.abort();
  }, []);

  function accessDenied(result: ApiResult<unknown>, governance = false) {
    if (result.kind !== 'forbidden' && result.kind !== 'unauthorized') return false;
    listGuard.current.abort();
    actionGuard.current.abort();
    window.clearTimeout(poll.current);
    rollbackCheck.current = null;
    initialReason.current = '';
    setHistory(null);
    setSelected(null);
    setCopyMessage('');
    setFocusId(null);
    setPreview(null);
    setReason(null);
    setSubmitting(false);
    setChecking(false);
    setNotice('');
    setLocateError('');
    setValidation('');
    setRollbackError('');
    setRollbackUnverified(false);
    if (result.kind === 'unauthorized') unauthorized.current?.(result);
    // Governance has additional grants. A fresh jobs read independently checks builds:manage.
    if (governance && result.kind === 'forbidden' && !result.message?.includes('builds:manage')) {
      setProblem(null);
      setNotice('A 区治理权限不足，已清除草稿并重新核对构建权限。');
      setRequest({ page: request.page });
    } else {
      setProblem({ kind: result.kind, code: result.code, message: '当前身份无权访问构建记录。' });
    }
    return true;
  }

  useEffect(() => {
    const requests = listGuard.current;
    const { generation, signal } = requests.next();
    const linkKey = invalidLink ? `invalid:${rawJobId ?? ''}` : linkedId;
    if (invalidLink && handledLink.current !== linkKey) {
      handledLink.current = linkKey;
      setSelected(null);
      setFocusId(null);
      setLocateError('指定构建任务编号无效，已显示默认构建记录。');
    }
    void listBuilds(project.project_id, request.page, signal, linkedId).then(result => {
      if (!requests.isCurrent(generation)) return;
      setChecking(false);
      if (!result.ok || !result.data) {
        if (accessDenied(result)) return;
        setProblem({
          kind: 'error',
          message: result.message, code: result.code, requestId: result.requestId,
          onRetry: () => setRequest({ page: request.page }),
        });
        return;
      }
      setProblem(null);
      const data = result.data;
      setHistory(data);
      // Consume each focus request on its first read, never on a later poll.
      const hasJob = (id: string) => data.focused_job?.job_id === id || data.items.some(item => item.job_id === id);
      setFocusId(id => id && hasJob(id) ? id : null);
      if (!invalidLink && handledLink.current !== linkedId) {
        handledLink.current = linkedId;
        if (linkedId && hasJob(linkedId)) {
          setLocateError('');
          setFocusId(linkedId);
        } else if (linkedId) {
          setSelected(null);
          setFocusId(null);
          setLocateError('未找到指定构建任务，请核对任务编号。');
        } else {
          setLocateError('');
          setFocusId(null);
        }
      }
      const release = result.data.current?.release_id ?? null;
      if (lastRelease.current !== undefined && lastRelease.current !== release) {
        dispatchReviewSummaryRefresh(project.project_id);
      }
      lastRelease.current = release;
      setRollbackUnverified(false);
      const check = rollbackCheck.current;
      if (check) {
        rollbackCheck.current = null;
        const actual = result.data.current?.release_id;
        setNotice('');
        if (actual !== check.target.release_id) {
          setRollbackError(`回滚目标 ${check.target.release_id} 与实际生效版本 ${actual ?? '未知'} 不符，请重新核对。`);
        } else {
          setNotice(check.pending ? '已回滚，最新来源仍待发布，草稿已保留。' : '已回滚，草稿已保留。');
        }
      }
      if (result.data.active_job_id) {
        poll.current = window.setTimeout(() => {
          if (requests.isCurrent(generation)) setRequest({ page: request.page });
        }, 2000);
      }
    });
    return () => {
      window.clearTimeout(poll.current);
      requests.abort();
    };
  }, [project.project_id, request, linkedId, invalidLink, rawJobId]);

  const focused = history?.focused_job;
  const active = history?.items.find(item => item.job_id === history.active_job_id)
    ?? (focused?.job_id === history?.active_job_id ? focused : null);
  const wantedId = focusId ?? selected?.job_id;
  const job = history?.items.find(item => item.job_id === wantedId)
    ?? (focused?.job_id === wantedId ? focused : null) ?? selected ?? active ?? history?.items[0];

  useEffect(() => {
    if (!focusId || !job || job.job_id !== focusId) return;
    setSelected(job);
    if (!document.querySelector('[aria-modal="true"]')) target.current?.focus();
    setFocusId(null);
  }, [focusId, job]);

  async function copyValue(label: string, value: string) {
    try {
      await navigator.clipboard.writeText(value);
      setCopyMessage(`已复制${label}`);
    } catch {
      setCopyMessage('复制失败，请手动选择完整内容复制。');
    }
  }

  // Wait until post-rollback readback finishes so focus restores cleanly even when the trigger button disappears.
  useEffect(() => {
    if (preview || checking || !rollbackTrigger.current) return;
    const trigger = rollbackTrigger.current;
    rollbackTrigger.current = null;
    if (document.querySelector('[aria-modal="true"]')) return;
    if (trigger.isConnected && !trigger.disabled) trigger.focus();
    else currentHeading.current?.focus();
  }, [preview, checking]);

  const targetUnavailable = preview && (preview.target.integrity !== 'verified' || preview.target.storage_backend !== 'postgresql');
  const policyMismatch = preview && (preview.current.document_mode !== preview.target.document_mode ||
    preview.current.online_recall !== preview.target.online_recall);
  const locked = project.status !== 'active' || !!history?.active_job_id || submitting || checking || !!problem;

  async function rollback(releaseId: string, confirmation?: RollbackPreview) {
    if (locked || !history) return;
    const job = history.items.find(item => item.release_id === releaseId);
    if (!job) return;
    setSubmitting(true);
    setNotice(confirmation ? '' : '正在读取回滚差异…');
    setRollbackError('');
    const { generation, signal } = actionGuard.current.next();
    const result = await rollbackRelease(project.project_id, releaseId, signal,
      confirmation ? { expected_release_id: confirmation.current.release_id } : undefined);
    if (!actionGuard.current.isCurrent(generation)) return;
    setSubmitting(false);
    setNotice('');
    if (accessDenied(result)) return;
    if (!result.ok || !result.data) {
      const uncertain = Boolean(confirmation && (result.httpStatus < 400 || result.httpStatus >= 500));
      const message = rollbackErrors[result.code] ??
        (uncertain
          ? '未能确认回滚结果，请核对当前生效版本。' : result.message);
      if (uncertain || result.code === 'RELEASE_CHANGED') setRollbackUnverified(true);
      setRollbackError(result.ok ? '未收到完整的版本信息，请重新核对。' : `${message}（${result.code}）`);
    } else if (result.data.current?.release_id !== history.current?.release_id ||
      result.data.target?.release_id !== releaseId) {
      setRollbackUnverified(true);
      setRollbackError('版本已变化，请重新对比。');
    } else if (!confirmation) {
      setPreview(result.data);
      return;
    } else {
      rollbackCheck.current = result.data;
      dispatchReviewSummaryRefresh(project.project_id);
      lastRelease.current = releaseId;
      setRollbackUnverified(true);
      setNotice(`回滚目标 ${releaseId} · 待回读生效版本`);
    }
    setPreview(null);
    listGuard.current.abort();
    setChecking(true);
    setRequest({ page: 1 });
  }

  async function coldstart() {
    if (!canColdstart || locked || !history || history.current) return;
    setSubmitting(true);
    setNotice('正在提交 R0 冷启动构建…');
    setRollbackError('');
    const { generation, signal } = actionGuard.current.next();
    const result = await startColdstartBuild(project.project_id, signal);
    if (!actionGuard.current.isCurrent(generation)) return;
    setSubmitting(false);
    if (accessDenied(result)) return;
    if (result.ok && result.data?.job_id) {
      setLocateError('');
      setNotice(`R0 冷启动构建已受理 · ${result.data.job_id}，请核对发布状态。`);
      setFocusId(result.data.job_id);
    } else if (result.httpStatus === 409) {
      const trace = result.requestId ? ` (request_id: ${result.requestId})` : '';
      setNotice(`R0 发布冲突（409）· ${rollbackErrors[result.code] ?? result.message} 请核对构建记录。${trace}`);
    } else {
      const trace = result.requestId ? ` (request_id: ${result.requestId})` : '';
      setNotice(`未能确认 R0 提交结果 · ${result.message || result.code}，请核对构建记录。${trace}`);
    }
    listGuard.current.abort();
    setChecking(true);
    setRequest({ page: 1 });
  }

  async function submit() {
    if (locked || (mode === 'incremental' && !history?.current) || !reason?.trim()) return;
    setSubmitting(true);
    const { generation, signal } = actionGuard.current.next();
    const result = await startBuild(project.project_id, mode, reason.trim(), signal);
    if (!actionGuard.current.isCurrent(generation)) return;
    setSubmitting(false);
    if (accessDenied(result)) return;
    const conflict = result.code === 'BUILD_QUEUE_LOCKED';
    if (conflict) {
      setNotice('项目已有构建任务，已转到构建记录。');
    } else if (result.ok && result.data) {
      setNotice(result.data.status === 'succeeded' ? '来源未变，已复用已发布版本。' : '');
    } else if (result.httpStatus === 0 || result.httpStatus >= 500 || result.httpStatus < 400) {
      setNotice('未能确认提交结果，请先核对构建记录。');
    } else {
      setNeedsFull(result.code === 'FULL_BUILD_REQUIRED');
      setValidation(result.code === 'FULL_BUILD_REQUIRED'
        ? '当前基线与来源或配置不兼容，请改用全量构建。' : result.message);
      return;
    }
    setReason(null);
    setLocateError('');
    listGuard.current.abort();
    setChecking(true);
    setFocusId(conflict || result.ok ? result.data?.job_id ?? null : null);
    setRequest({ page: 1 });
  }

  function openConfirmation(mode: BuildMode, initial = '') {
    setRollbackError('');
    setMode(mode);
    setNeedsFull(false);
    setValidation('');
    initialReason.current = initial;
    setReason(initial);
  }

  if (!history) return <section className="space-y-4">
    <PageHeader title="双轨构建" />
    <RequestStateView state={problem ?? { kind: 'loading', label: '正在读取构建记录…' }} />
  </section>;

  const fullBuild = <Button disabled={locked} variant={history.current ? 'secondary' : 'primary'}
    onClick={() => openConfirmation('full')}>全量构建</Button>;
  const currentUnverified = !!rollbackCheck.current || rollbackUnverified;
  const failure = job?.status === 'failed' ? job : history.page === 1 && history.items[0]?.status === 'failed' ? history.items[0] : null;
  const online = history.current;
  const selectedLive = !!job?.release_id && job.release_id === online?.release_id;
  const retrievalPath = (release: string) => buildWorkbenchPath({ projectId: project.project_id, view: 'retrieval' }) + '?release_id=' + encodeURIComponent(release);
  return (
    <section className="min-w-0 space-y-4 text-[13px] text-[var(--ink)] [overflow-wrap:anywhere] [&_button]:focus-visible:ring-2 [&_a]:focus-visible:ring-2">
      <PageHeader title="双轨构建"
        actions={<Button leadingIcon={<RefreshCw size={16} aria-hidden />} disabled={submitting} loading={checking}
          onClick={() => { setChecking(true); setRequest({ page: history.page }); }}>刷新构建记录</Button>} />
      <Panel className="space-y-3 p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="flex min-w-0 items-center gap-1">
              <h2 ref={currentHeading} tabIndex={-1} className="min-w-0 rounded text-base font-semibold text-[var(--accent)] focus-visible:ring-2 focus-visible:ring-[var(--accent)]">
                {currentUnverified ? '回滚前版本' : '当前生效版本'} · {online?.release_id ?? '尚未发布'}
              </h2>
              {online?.release_id && <CopyButton label="发布号" value={online.release_id} onCopy={copyValue} />}
            </div>
            {!online && <p>暂无生效版本，首次发布请先全量构建。</p>}
            {online && !currentUnverified && <div className="mt-1 flex flex-wrap items-center gap-x-3 text-xs text-[var(--sub)]">
              <span className="tabular-nums">{online.published_at ? `发布于 ${new Date(online.published_at).toLocaleString()}` : '发布时间未记录'}</span>
              {canDebug && online.release_id && online.integrity === 'verified' &&
                <Link className="text-[var(--accent)] underline underline-offset-4" to={retrievalPath(online.release_id)}>核对线上检索</Link>}
            </div>}
          </div>
          <Toolbar>
            {!online && fullBuild}
            <Button variant={online ? 'primary' : 'secondary'} disabled={locked || !online}
              onClick={() => openConfirmation('incremental')}>增量构建</Button>
            {online && fullBuild}
            {canColdstart && !online && <Button disabled={locked}
              onClick={event => { if (event.detail <= 1) void coldstart(); }}>R0 纯 B 区冷启动发布</Button>}
            {online && canGovernDocuments && project.status === 'active' && (
              <DocumentPolicy projectId={project.project_id} locked={locked} accessDenied={result => accessDenied(result, true)}
                onSubmitted={jobId => {
                  setLocateError('');
                  setNotice(jobId ? 'A 区候选已提交，发布成功后切换。' : '未能确认提交结果，请先核对构建记录。');
                  setFocusId(jobId ?? null);
                  listGuard.current.abort();
                  setChecking(true);
                  setRequest({ page: 1 });
                }} />
            )}
          </Toolbar>
        </div>
        {canColdstart && !online && <p className="text-xs text-[var(--sub)]">仅限首次发布。A、C 区为空时，可用 R0 仅发布已确认的 B1/B2/B3 与粒度，跳过空 C 区校验。发布成功后即可使用历史 SQL 发现与冷启动。</p>}
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg bg-[var(--tint2)] px-3 py-2">
          <span className="font-medium">在途任务</span>
          {history.active_job_id ? <Button size="sm" variant="ghost" aria-controls="build-detail" className="min-w-0 max-w-full whitespace-normal text-[var(--accent)]" onClick={() => {
              setLocateError('');
              setFocusId(history.active_job_id);
              if (!active) setRequest({ page: 1 });
            }}>查看进行中的任务 · {history.active_job_id}</Button> : <span className="text-[var(--muted)]">暂无在途任务</span>}
          {active ? <BuildStage job={active} /> : history.active_job_id && <StatusBadge tone="neutral">请查看在途任务</StatusBadge>}
          {active && <p className="ml-auto text-xs tabular-nums text-[var(--sub)]">
            图节点 {active.graph_count}/{active.graph_total} · 分块 {active.chunk_count}/{active.chunk_total}
          </p>}
        </div>
        {!currentUnverified && <>
          <BuildSources history={history} onCopy={copyValue} projectId={project.project_id} {...{ warehouse, canReview, canAlign }} />
          {online && <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-xs text-[var(--sub)]">
            <ReleaseChecks release={online} />
            <span>图节点 {online.graph_count} · 向量分块 {online.chunk_count}</span>
          </div>}
        </>}
      </Panel>
      {failure && <Notice role="note" tone="danger" action={
        <Button disabled={locked || (failure.mode === 'incremental' && !online)}
          onClick={() => openConfirmation(failure.mode === 'incremental' ? 'incremental' : 'full', failure.trigger_reason)}>
          {failure.mode === 'incremental' ? '重试增量构建' : '重试全量构建'}
        </Button>
      }>
        <p className="font-semibold">构建失败 · {failure.job_id} {online && !currentUnverified && `· 原生效发布保持不变，检索仍使用发布 ${online.release_id}。`}</p>
        <p>{failure.failure || '未提供失败原因'}</p>
        {failure.failure && failureReasons[failure.failure] && <p>{failureReasons[failure.failure]}</p>}
        {failure.document_mode && <p>重试沿用当前生效策略。策略变更需重新进入 A 区治理。</p>}
      </Notice>}
      {rollbackError && <Notice tone="danger">{rollbackError}</Notice>}
      {locateError && <Notice role="note" tone="warning">{locateError}</Notice>}
      <div role="status" className="empty:hidden">
        {notice && <Notice role="note">{notice}</Notice>}
        {copyMessage && <p className="text-xs text-[var(--sub)]">{copyMessage}</p>}
      </div>
      {problem && <RequestStateView state={problem} />}
      <Panel variant="section" title={`构建记录 · ${history.total}`} className="space-y-3">
        {!job ? <EmptyState icon={<Layers size={24} />} title="暂无构建记录"
          description="首次发布请点击「全量构建」，通过校验后自动切换为生效版本。" /> : (
          <div className="grid min-w-0 items-start gap-4 grid-cols-[minmax(0,1.2fr)_minmax(300px,1fr)] xl:grid-cols-[minmax(0,1.3fr)_minmax(340px,1fr)]">
            <div className="min-w-0 space-y-2">
              <BuildHistoryTable history={history} selected={job} locked={locked || !!preview}
                currentUnverified={currentUnverified} onSelect={id => { setLocateError(''); setFocusId(id); }}
                onCompare={(release, trigger) => {
                  rollbackTrigger.current = trigger;
                  void rollback(release);
                }} />
              <PageControls prefix="build" page={history.page} totalPages={history.total_pages} total={history.total}
                busy={submitting || checking} setPage={update => {
                  setSelected(null);
                  setFocusId(null);
                  setRequest({ page: update(history.page) });
                }} />
            </div>
            <article id="build-detail" ref={target} tabIndex={-1} aria-label="构建详情"
              className="min-w-0 space-y-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4 focus-visible:ring-2 focus-visible:ring-[var(--accent)]">
              <Toolbar>
                <h3 className="font-semibold">构建详情 · <span>{job.job_id}</span></h3>
                <BuildStage job={job} />
              </Toolbar>
              <p className="text-[var(--sub)]">触发原因 · {job.trigger_reason}</p>
              <BuildDiagram job={job} warehouse={warehouse} current={selectedLive} unverified={currentUnverified} />
              {canDebug && !selectedLive && !currentUnverified && job.release_id && job.status === 'succeeded' && job.integrity === 'verified' && (
                <Link className="mr-4 inline-block text-[var(--accent)] underline underline-offset-4"
                  to={retrievalPath(job.release_id)}>
                  {warehouse ? '按此发布核对维值与检索' : '核对历史发布的检索结果'}
                </Link>
              )}
            </article>
          </div>
        )}
      </Panel>
      {preview && (
        <AccessibleModal open tone="danger" title="核对回滚版本" maxWidthClass="max-w-3xl"
          description="只切换生效版本及同批索引，保留最新来源、Git 历史和草稿。"
          onClose={() => { if (!submitting) setPreview(null); }}>
          <ReleaseComparison preview={preview} warehouse={warehouse} />
          {policyMismatch && <Notice tone="danger" className="mt-3">
            A 区模式或召回设置不同，无法直接回滚。请先通过 A 区治理核对并发布策略变更。
          </Notice>}
          {targetUnavailable && <Notice tone="danger" className="mt-3">回滚目标不可用。请在完整性校验通过后重新对比。</Notice>}
          <div className="mt-4 flex justify-end gap-2">
            <Button disabled={submitting} onClick={() => setPreview(null)}>取消</Button>
            <Button variant="danger" disabled={locked || !!targetUnavailable || !!policyMismatch} onClick={() => void rollback(preview.target.release_id, preview)}>
              {submitting ? '正在回滚…' : '确认回滚'}
            </Button>
          </div>
        </AccessibleModal>
      )}
      <AccessibleModal open={reason !== null} title={mode === 'full' ? '全量构建' : '增量构建'}
        description={mode === 'full'
          ? '将按当前来源重建图索引和向量索引。完整性校验通过后统一切换，失败时保留原生效版本。'
          : '以当前生效版本为基准更新图索引和向量索引，复用未变内容的向量。完整性校验通过后原子切换生效版本。'}
        onClose={editor.dismiss}>
        <form className="space-y-4" onSubmit={event => { event.preventDefault(); void submit(); }}>
          <TextField id="build-reason" label="触发原因" size="medium" maxLength={200} required value={reason ?? ''}
            disabled={submitting} onValue={setReason} />
          {validation && <Notice tone="danger">{validation}</Notice>}
          {needsFull && mode === 'incremental' &&
            <Button onClick={() => { setMode('full'); setNeedsFull(false); setValidation(''); }}>切换到全量构建</Button>}
          <div className="flex justify-end gap-2">
            <Button disabled={submitting} onClick={editor.dismiss}>取消</Button>
            <Button type="submit" variant="primary" disabled={locked || !reason?.trim()}>{submitting ? '正在提交…' : '开始构建'}</Button>
          </div>
        </form>
      </AccessibleModal>
      {editor.confirmation}
    </section>
  );
}
