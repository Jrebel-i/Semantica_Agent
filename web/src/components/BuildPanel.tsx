import { startColdstartBuild } from '../lib/promotionApi';
import { useDraftDismissal } from './useDraftDismissal';
import { Link } from 'react-router-dom';
import { buildWorkbenchPath } from '../lib/routes';
import { ArrowRight, Files, Layers, RefreshCw, Send } from 'lucide-react';
import { EmptyState } from './ui/EmptyState';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge } from './ui/StatusBadge';
import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiRequestOptions, type ApiResult } from '../lib/apiClient';
import {
  listBuilds, rollbackRelease, startBuild, type RollbackPreview, type BuildMode, type BuildItem, type BuildPage,
} from '../lib/buildsApi';
import type { ProjectItem } from '../lib/projectsApi';
import { DocumentPolicy, policyLabel } from './DocumentPolicy';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView, type RequestViewState } from './RequestStateView';

import { BuildSources } from './BuildSources';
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
  const card = 'min-w-0 space-y-1 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-[var(--sub)]';
  const heading = 'mb-2 flex items-center gap-2 text-sm font-semibold text-[var(--ink)]';
  const arrow = 'size-4 place-self-center text-[var(--muted)]';
  return (
    <div className="grid gap-2 grid-cols-[1fr_auto_1fr_auto_1fr]">
      <div className={card}>
        <p className={heading}><Files size={16} aria-hidden />来源快照</p>
        <p>A 区文档 · {job.a_version ?? '无快照'}</p>
        {warehouse && <p>B 区 · {job.b_version ? `采用批次 ${job.b_version}` : '无快照'}</p>}
        <p>C 区 · {job.c_commit ? `已提交 ${job.c_commit}` : '无提交'}</p>
      </div>
      <ArrowRight aria-hidden className={arrow} />
      <div className={`${card} tabular-nums`}>
        <p className={heading}><Layers size={16} aria-hidden />索引构建</p>
        <p>图索引 {job.graph_count} / {job.graph_total}</p>
        <p>向量索引 {job.chunk_count} / {job.chunk_total}</p>
        {job.integrity === 'verified' && <p>新增向量分块 {job.chunk_total - job.reused_chunks}</p>}
      </div>
      <ArrowRight aria-hidden className={arrow} />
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
  const [submitting, setSubmitting] = useState(false);
  const [rollbackError, setRollbackError] = useState('');
  const [rollbackUnverified, setRollbackUnverified] = useState(false);
  const [preview, setPreview] = useState<RollbackPreview | null>(null);
  const [mode, setMode] = useState<BuildMode>('full');
  const [reason, setReason] = useState<string | null>(null);
  const rollbackCheck = useRef<RollbackPreview | null>(null);
  const initialReason = useRef('');
  const editor = useDraftDismissal(reason !== null && reason !== initialReason.current, submitting, () => setReason(null));
  const poll = useRef<number | undefined>(undefined);
  const [needsFull, setNeedsFull] = useState(false);
  const [validation, setValidation] = useState('');
  const [focusId, setFocusId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const target = useRef<HTMLElement>(null);
  const guard = useRef(new RequestGenerationGuard());
  const [request, setRequest] = useState({ page: 1 });
  const warehouse = project.type === 'warehouse';
  const canColdstart = warehouse && project.status === 'active';
  const unauthorized = useRef(onUnauthorized);
  unauthorized.current = onUnauthorized;

  function accessDenied(result: ApiResult<unknown>, governance = false) {
    if (result.kind !== 'forbidden' && result.kind !== 'unauthorized') return false;
    guard.current.abort();
    window.clearTimeout(poll.current);
    rollbackCheck.current = null;
    initialReason.current = '';
    setHistory(null);
    setFocusId(null);
    setPreview(null);
    setReason(null);
    setSubmitting(false);
    setChecking(false);
    setNotice('');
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
    const requests = guard.current;
    const { generation, signal } = requests.next();
    void listBuilds(project.project_id, request.page, signal).then(result => {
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
      setHistory(result.data);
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
  }, [project.project_id, request]);

  useEffect(() => {
    if (focusId && history?.items.some(job => job.job_id === focusId) && target.current) {
      setSelectedId(focusId);
      target.current.focus();
      setFocusId(null);
    }
  }, [focusId, history]);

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
    const { generation, signal } = guard.current.next();
    const result = await rollbackRelease(project.project_id, releaseId, signal,
      confirmation ? { expected_release_id: confirmation.current.release_id } : undefined);
    if (!guard.current.isCurrent(generation)) return;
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
      setRollbackUnverified(true);
      setNotice(`回滚目标 ${releaseId} · 待回读生效版本`);
    }
    setPreview(null);
    setChecking(true);
    setRequest({ page: 1 });
  }

  async function coldstart() {
    if (!canColdstart || locked || !history || history.current) return;
    setSubmitting(true);
    setNotice('正在提交 R0 冷启动构建…');
    setRollbackError('');
    const { generation, signal } = guard.current.next();
    const result = await startColdstartBuild(project.project_id, signal);
    if (!guard.current.isCurrent(generation)) return;
    setSubmitting(false);
    if (accessDenied(result)) return;
    if (result.ok && result.data?.job_id) {
      setNotice(`R0 冷启动构建已受理 · ${result.data.job_id}，请核对发布状态。`);
      setFocusId(result.data.job_id);
    } else if (result.httpStatus === 409) {
      const trace = result.requestId ? ` (request_id: ${result.requestId})` : '';
      setNotice(`R0 发布冲突（409）· ${rollbackErrors[result.code] ?? result.message} 请核对构建记录。${trace}`);
    } else {
      const trace = result.requestId ? ` (request_id: ${result.requestId})` : '';
      setNotice(`未能确认 R0 提交结果 · ${result.message || result.code}，请核对构建记录。${trace}`);
    }
    setChecking(true);
    setRequest({ page: 1 });
  }

  async function submit() {
    if (locked || (mode === 'incremental' && !history?.current) || !reason?.trim()) return;
    setSubmitting(true);
    const { generation, signal } = guard.current.next();
    const result = await startBuild(project.project_id, mode, reason.trim(), signal);
    if (!guard.current.isCurrent(generation)) return;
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
  const active = history.items.find(item => item.job_id === history.active_job_id);
  const currentUnverified = !!rollbackCheck.current || rollbackUnverified;
  const job = history.items.find(item => item.job_id === (focusId ?? selectedId)) ?? active ?? history.items[0];
  const online = history.current;
  const selectedLive = !!job?.release_id && job.release_id === online?.release_id;
  const retrievalPath = (release: string) => buildWorkbenchPath({ projectId: project.project_id, view: 'retrieval' }) + '?release_id=' + encodeURIComponent(release);
  return (
    <section className="min-w-0 space-y-5 text-[13px] [overflow-wrap:anywhere]">
      <PageHeader title="双轨构建" subtitle="将知识编译为图索引和向量索引。完整性校验通过后原子切换生效版本，失败时保留原版本。"
        actions={<Button leadingIcon={<RefreshCw size={16} aria-hidden />} disabled={submitting} loading={checking}
          onClick={() => { setChecking(true); setRequest({ page: history.page }); }}>刷新构建记录</Button>} />
      <Panel className="space-y-4">
        <div className="grid items-start gap-4 grid-cols-[2fr_1fr_1fr]">
          <div>
            <h2 className="text-base font-semibold text-[var(--accent)]">
              {currentUnverified ? '回滚前版本' : '当前生效版本'} · {history.current?.release_id ?? '尚未发布'}
            </h2>
            {!online && <p>暂无生效版本，首次发布请先全量构建。</p>}
            {online && !currentUnverified && <div className="mt-1 flex flex-wrap items-center gap-x-3 text-xs text-[var(--sub)]">
              {online.published_at && <span>发布于 {new Date(online.published_at).toLocaleString()}</span>}
              {canDebug && online.release_id && online.integrity === 'verified' &&
                <Link className="text-[var(--accent)] underline underline-offset-4" to={retrievalPath(online.release_id)}>核对线上检索</Link>}
            </div>}
          </div>
          <div><p className="mb-1 text-[var(--sub)]">在途任务</p>
            {history.active_job_id ? <Button size="sm" className="max-w-full whitespace-normal" onClick={() => {
              setFocusId(history.active_job_id);
              if (!active) setRequest({ page: 1 });
            }}>查看进行中的任务 · {history.active_job_id}</Button> : '暂无在途任务'}
          </div>
          <div><p className="mb-1 text-[var(--sub)]">候选状态</p>
            {active ? <BuildStage job={active} /> : <StatusBadge tone="neutral">
              {history.active_job_id ? '请查看在途任务' : '暂无在途候选'}
            </StatusBadge>}
            {active && !active.retry_pending && <p className="mt-1 text-xs tabular-nums text-[var(--sub)]">
              图节点 {active.graph_count}/{active.graph_total} · 分块 {active.chunk_count}/{active.chunk_total}
            </p>}
          </div>
        </div>
        {!currentUnverified && <>
          <BuildSources history={history} projectId={project.project_id} {...{ warehouse, canReview, canAlign }} />
          {online && <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-xs text-[var(--sub)]">
            <ReleaseChecks release={online} />
            <span>图节点 {online.graph_count} · 向量分块 {online.chunk_count}</span>
          </div>}
        </>}
      </Panel>
      <div className={`grid gap-4 ${history.current ? 'grid-cols-2' : ''}`}>
        <Panel title={history.current ? '常规更新' : '首次发布'} description={history.current ? '更新图索引和向量索引，复用未变内容的向量。' : '首次全量构建将生成图索引和向量索引。'}>
          <Toolbar>
            {!history.current && fullBuild}
            <Button variant={history.current ? 'primary' : 'secondary'} disabled={locked || !history.current}
              onClick={() => openConfirmation('incremental')}>增量构建</Button>
            {canColdstart && !history.current && <Button disabled={locked}
              onClick={event => { if (event.detail <= 1) void coldstart(); }}>R0 纯 B 区冷启动发布</Button>}
          </Toolbar>
          {canColdstart && !history.current && <p className="mt-2 text-[var(--sub)]">仅限首次发布。A、C 区为空时，可用 R0 仅发布已确认的 B1/B2/B3 与粒度，跳过空 C 区校验。发布成功后即可使用历史 SQL 发现与冷启动。</p>}
        </Panel>
        {history.current && <Panel title="全量重建与策略"
          description="校验通过后整版切换。回滚请在构建记录中选择历史版本并核对差异。">
          <Toolbar>
            {fullBuild}
            {canGovernDocuments && project.status === 'active' && (
              <DocumentPolicy projectId={project.project_id} locked={locked} accessDenied={result => accessDenied(result, true)}
                onSubmitted={jobId => {
                  setNotice(jobId ? 'A 区候选已提交，发布成功后切换。' : '未能确认提交结果，请先核对构建记录。');
                  setFocusId(jobId ?? null);
                  setChecking(true);
                  setRequest({ page: 1 });
                }} />
            )}
          </Toolbar>
        </Panel>}
      </div>
      {rollbackError && <Notice tone="danger">{rollbackError}</Notice>}
      {notice && <Notice>{notice}</Notice>}
      {problem && <RequestStateView state={problem} />}
      <Panel variant="section" title={`构建记录 · ${history.total}`} className="space-y-3">
        {!job ? <EmptyState icon={<Layers size={24} />} title="暂无构建记录"
          description="首次发布请点击「全量构建」，通过校验后自动切换为生效版本。" /> : <>
          <BuildHistoryTable history={history} selected={job} locked={locked || !!preview}
            currentUnverified={currentUnverified}
            onSelect={setFocusId} onCompare={release => void rollback(release)} />
          <PageControls prefix="build" page={history.page} totalPages={history.total_pages} total={history.total}
            busy={submitting || checking} setPage={update => { setSelectedId(null); setRequest({ page: update(history.page) }); }} />
          <article id="build-detail" ref={target} tabIndex={-1} aria-label="构建详情" className="wb-card space-y-3 p-4">
          <Toolbar>
            <h3 className="font-semibold">构建详情 · <span>{job.job_id}</span></h3>
            <BuildStage job={job} />
          </Toolbar>
          <BuildDiagram job={job} warehouse={warehouse} current={selectedLive} unverified={currentUnverified} />
          {canDebug && !selectedLive && !currentUnverified && job.release_id && job.status === 'succeeded' && job.integrity === 'verified' && (
            <Link className="mr-4 inline-block text-[var(--accent)] underline underline-offset-4"
              to={retrievalPath(job.release_id)}>
              {warehouse ? '按此发布核对维值与检索' : '核对历史发布的检索结果'}
            </Link>
          )}
          {job.status === 'failed' && (
            <Notice role="note" tone="danger" action={
              <Button disabled={locked || (job.mode === 'incremental' && !history.current)}
                onClick={() => openConfirmation(job.mode === 'incremental' ? 'incremental' : 'full', job.trigger_reason)}>
                {job.mode === 'incremental' ? '重试增量构建' : '重试全量构建'}
              </Button>
            }>
              <p>{job.failure === 'BUILD_EMBEDDING_UNAVAILABLE' ? '向量服务多次未响应，请检查服务后重试。' : job.failure || '未提供失败原因'}</p>
              {online && !currentUnverified && <p>检索仍使用发布 {online.release_id}。</p>}
              {job.document_mode && <p>重试沿用当前生效策略。策略变更需重新进入 A 区治理。</p>}
            </Notice>
          )}
          </article>
        </>}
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
