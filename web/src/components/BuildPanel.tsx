import { listWarehouseBuilds, startColdstartBuild } from '../lib/promotionApi';
import { useDraftDismissal } from './useDraftDismissal';
import { Link } from 'react-router-dom';
import { buildWorkbenchPath } from '../lib/routes';
import { AssetImpacts } from './AssetImpacts';
import { BuildImpact } from './BuildDiffPanel';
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

const secondary = 'wb-btn wb-btn-border disabled:opacity-50';
const primary = 'wb-btn wb-btn-primary disabled:opacity-50';
const stages: Record<string, string> = {
  queued: '排队中', graph: '写入图索引', vectors: '写入向量索引',
  missing_index: '索引缺失，需重新构建',
  verify: '完整性校验', published: '已发布', failed: '构建失败',
};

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

function BuildDiagram({ job, warehouse }: { job: BuildItem; warehouse: boolean }) {
  const card = 'min-w-0 space-y-1 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-[var(--sub)]';
  const heading = 'mb-2 flex items-center gap-2 text-sm font-semibold text-[var(--ink)]';
  const arrow = 'size-4 place-self-center rotate-90 text-[var(--muted)] min-[721px]:rotate-0';
  return (
    <div className="grid gap-2 min-[721px]:grid-cols-[1fr_auto_1fr_auto_1fr]">
      <div className={card}>
        <p className={heading}><Files size={16} aria-hidden />来源快照</p>
        <p>A 区文档 · {job.a_version ?? '无快照'}</p>
        {warehouse && <p>B 区 · {job.b_version ? `已拉取 ${job.b_version}` : '无快照'}</p>}
        <p>C 区 · {job.c_commit ? `已提交 ${job.c_commit}` : '无提交'}</p>
      </div>
      <ArrowRight aria-hidden className={arrow} />
      <div className={`${card} tabular-nums`}>
        <p className={heading}><Layers size={16} aria-hidden />索引构建</p>
        <p>图索引 {job.graph_count} / {job.graph_total}</p>
        <p>向量索引 {job.chunk_count} / {job.chunk_total}</p>
        <p>维值索引 · 随构建状态未单独上报</p>
      </div>
      <ArrowRight aria-hidden className={arrow} />
      <div className={card}>
        <p className={heading}><Send size={16} aria-hidden />生效发布</p>
        <p>发布版本 · {job.release_id ?? '尚未发布'}</p>
        <ReleaseChecks release={job} />
      </div>
    </div>
  );
}

function ReleaseComparison({ preview, warehouse }: { preview: RollbackPreview; warehouse: boolean }) {
  return (
    <div className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2">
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
      <p>仍然禁用 · {preview.disabled.join('、') || '无'}</p>
      {preview.pending && <p>回滚后仍有待发布的来源变更。</p>}
    </div>
  );
}

interface Props {
  project: ProjectItem;
  canGovernDocuments: boolean;
  canDebug: boolean;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
}

export function BuildPanel(props: Props) {
  return <ProjectBuildPanel key={props.project.project_id} {...props} />;
}

function ProjectBuildPanel({ project, canGovernDocuments, canDebug, onUnauthorized }: Props) {
  const [history, setHistory] = useState<BuildPage | null>(null);
  const [problem, setProblem] = useState<RequestViewState | null>(null);
  const [checking, setChecking] = useState(false);
  const [notice, setNotice] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [rollbackError, setRollbackError] = useState('');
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
    const load = warehouse ? listWarehouseBuilds : listBuilds;
    void load(project.project_id, request.page, signal).then(result => {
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
  }, [project.project_id, request, warehouse]);

  useEffect(() => {
    if (focusId && target.current) {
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
      const message = rollbackErrors[result.code] ??
        (confirmation && (result.httpStatus < 400 || result.httpStatus >= 500)
          ? '未能确认回滚结果，请核对当前生效版本。' : result.message);
      setRollbackError(result.ok ? '未收到完整的版本信息，请重新核对。' : `${message}（${result.code}）`);
    } else if (result.data.current?.release_id !== history.current?.release_id ||
      result.data.target?.release_id !== releaseId) {
      setRollbackError('版本已变化，请重新对比。');
    } else if (!confirmation) {
      setPreview(result.data);
      return;
    } else {
      rollbackCheck.current = result.data;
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

  return (
    <section className="space-y-4 text-[13px] [overflow-wrap:anywhere]">
      <PageHeader title="双轨构建" actions={
        <>
          {canGovernDocuments && history.current && project.status === 'active' && (
            <DocumentPolicy projectId={project.project_id} locked={locked} accessDenied={result => accessDenied(result, true)}
              onSubmitted={jobId => {
                setNotice(jobId ? 'A 区候选已提交，发布成功后切换。' : '未能确认提交结果，请先核对构建记录。');
                setFocusId(jobId ?? null);
                setChecking(true);
                setRequest({ page: 1 });
              }} />
          )}
          <button className={secondary} disabled={submitting} onClick={() => { setChecking(true); setRequest({ page: history.page }); }}>
            <RefreshCw size={14} aria-hidden="true" />刷新构建记录
          </button>
          {canColdstart && <button type="button" className={secondary} disabled={locked || !!history.current}
            onClick={event => { if (event.detail <= 1) void coldstart(); }}>R0 纯 B 区冷启动发布</button>}
          <button className={secondary} disabled={locked} onClick={() => openConfirmation('full')}>全量构建</button>
          <button className={primary} disabled={locked || !history.current}
            onClick={() => openConfirmation('incremental')}>增量构建</button>
        </>
      } />
      <p className="text-[var(--muted)]">仅证据修订可沿用同一提交。请按发布号核对生效内容，候选失败不会替换原发布。</p>
      {canColdstart && <p className="text-[var(--sub)]">仅限首次发布。A、C 区为空时，可用 R0 仅发布已确认的 B1/B2/B3 与粒度，跳过空 C 区校验。发布成功后即可使用历史 SQL 发现与冷启动。</p>}
      {history.active_job_id && <p>构建中 · {history.active_job_id} · 候选校验通过后切换</p>}
      {!rollbackCheck.current && <AssetImpacts items={history.impacts} verified={history.impacts_verified} />}
      {rollbackError && <p role="alert">{rollbackError}</p>}
      {notice && <p role="status">{notice}</p>}
      {problem && <RequestStateView state={problem} />}
      <div className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4">
        {history.current ? (
          <>
            <h3 className="font-semibold text-[var(--accent)]">{rollbackCheck.current ? '回滚前版本' : '当前生效版本'} · {history.current.release_id}</h3>
            <BuildDiagram job={history.current} warehouse={warehouse} />
          </>
        ) : <p>暂无生效版本，首次发布请先全量构建。</p>}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-[15px] font-semibold">构建记录 · {history.total}</h3>
        {history.active_job_id && (
          <button className={secondary} onClick={() => {
            setFocusId(history.active_job_id);
            setRequest({ page: 1 });
          }}>查看进行中的任务 · {history.active_job_id}</button>
        )}
      </div>
      {!warehouse && history.report && <BuildImpact report={history.report} />}
      {history.items.length === 0 && (
        <EmptyState icon={<Layers size={24} />} title="暂无构建记录"
          description="首次发布请点击右上角「全量构建」生成图索引与向量索引，通过校验后自动切换为生效版本。" />
      )}
      {history.items.map(job => (
        <article key={job.job_id} ref={focusId === job.job_id ? target : undefined} tabIndex={-1}
          className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4 focus:outline-[var(--accent)]">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h4 className="font-semibold">{job.mode === 'full' ? '全量' : '增量'} · {job.job_id}</h4>
            <StatusBadge tone={job.status === 'failed' || job.stage === 'missing_index' ? 'danger' : job.status === 'succeeded' ? 'green' : 'amber'}>
              {job.status !== 'succeeded' && '候选 · '}
              {job.status === 'pending_dispatch' ? '等待调度' : stages[job.stage] ?? '等待状态更新'}
            </StatusBadge>
          </div>
          <p className="text-[var(--muted)]">{new Date(job.created_at).toLocaleString()} · {job.trigger_reason}</p>
          <BuildDiagram job={job} warehouse={warehouse} />
          {canDebug && job.release_id && job.status === 'succeeded' && job.integrity === 'verified' && (
            <Link className="mr-4 inline-block text-[var(--accent)] underline underline-offset-4"
              to={buildWorkbenchPath({ projectId: project.project_id, view: 'retrieval' }) + '?release_id=' + encodeURIComponent(job.release_id)}>
              按此发布核对维值与检索
            </Link>
          )}
          {warehouse && (
            <Link className="inline-block text-[var(--accent)] underline underline-offset-4"
              to={buildWorkbenchPath({ projectId: project.project_id, view: 'builds', subView: 'diff' })
                + '?job_id=' + encodeURIComponent(job.job_id)}>查看快照差异</Link>
          )}
          {job.status === 'succeeded' && job.release_id && history.current?.release_id &&
            job.release_id !== history.current.release_id && (
              <button className={secondary} disabled={locked || !!preview}
                onClick={() => void rollback(job.release_id!)}>
                对比并回滚
              </button>
            )}
          {job.status === 'failed' && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="text-red-700 dark:text-red-300">{job.failure || '未提供失败原因'}</p>
              {job.document_mode && <p>重试沿用当前生效策略。策略变更需重新进入 A 区治理。</p>}
              <button className={secondary} disabled={locked || (job.mode === 'incremental' && !history.current)}
                onClick={() => openConfirmation(job.mode === 'incremental' ? 'incremental' : 'full', job.trigger_reason)}>
                {job.mode === 'incremental' ? '重试增量构建' : '重试全量构建'}
              </button>
            </div>
          )}
        </article>
      ))}
      {history.total_pages > 1 && (
        <nav aria-label="构建记录分页" className="flex items-center justify-center gap-3">
          <button className={secondary} disabled={submitting || history.page <= 1}
            onClick={() => setRequest({ page: history.page - 1 })}>上一页</button>
          {history.page} / {history.total_pages}
          <button className={secondary} disabled={submitting || history.page >= history.total_pages}
            onClick={() => setRequest({ page: history.page + 1 })}>下一页</button>
        </nav>
      )}
      {preview && (
        <AccessibleModal open title="核对回滚版本" maxWidthClass="max-w-3xl"
          description="只切换生效版本及同批索引，保留最新来源、Git 历史和草稿。"
          onClose={() => { if (!submitting) setPreview(null); }}>
          <ReleaseComparison preview={preview} warehouse={warehouse} />
          {policyMismatch && <p role="alert" className="mt-3 text-red-700 dark:text-red-300">
            A 区模式或召回设置不同，无法直接回滚。请先通过 A 区治理核对并发布策略变更。
          </p>}
          {targetUnavailable && (
            <p role="alert" className="mt-3 text-red-700 dark:text-red-300">
              回滚目标不可用。请在完整性校验通过后重新对比。
            </p>
          )}
          <div className="mt-4 flex justify-end gap-2">
            <button className={secondary} disabled={submitting} onClick={() => setPreview(null)}>取消</button>
            <button className={primary} disabled={locked || !!targetUnavailable || !!policyMismatch} onClick={() => void rollback(preview.target.release_id, preview)}>
              {submitting ? '正在回滚…' : '确认回滚'}
            </button>
          </div>
        </AccessibleModal>
      )}
      <AccessibleModal open={reason !== null} title={mode === 'full' ? '全量构建' : '增量构建'}
        description={mode === 'full'
          ? '将按当前来源重建图索引和向量索引。完整性校验通过后统一切换，失败时保留原生效版本。'
          : '以当前生效版本为基准，复用未变向量并重验受影响对象。完整性校验后按策略发布，受损路径可能被隔离。'}
        onClose={editor.dismiss}>
        <form className="space-y-4" onSubmit={event => { event.preventDefault(); void submit(); }}>
          <label className="block">触发原因
            <input className="mt-2 block w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2"
              maxLength={200} required value={reason ?? ''} disabled={submitting}
              onChange={event => setReason(event.target.value)} />
          </label>
          {validation && <p role="alert">{validation}</p>}
          {needsFull && mode === 'incremental' &&
            <button type="button" className={secondary} onClick={() => { setMode('full'); setNeedsFull(false); setValidation(''); }}>切换到全量构建</button>}
          <div className="flex justify-end gap-2">
            <button type="button" className={secondary} disabled={submitting} onClick={editor.dismiss}>取消</button>
            <button className={primary} disabled={locked || !reason?.trim()}>{submitting ? '正在提交…' : '开始构建'}</button>
          </div>
        </form>
      </AccessibleModal>
      {editor.confirmation}
    </section>
  );
}
