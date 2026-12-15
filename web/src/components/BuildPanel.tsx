import { Link } from 'react-router-dom';
import { buildWorkbenchPath } from '../lib/routes';
import { BuildImpact } from './BuildDiffPanel';
import { ArrowRight } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import { listBuilds, startBuild, type BuildMode, type BuildItem, type BuildPage } from '../lib/buildsApi';
import type { ProjectItem } from '../lib/projectsApi';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView, type RequestViewState } from './RequestStateView';

const secondary = 'rounded-lg border border-[var(--line)] px-3 py-1.5 hover:bg-[var(--hover)] disabled:opacity-50';
const primary = 'rounded-lg bg-[var(--primary)] px-3 py-1.5 text-white hover:bg-[var(--primary-hover)] disabled:opacity-50';
const stages: Record<string, string> = {
  queued: '排队中', graph: '写入图索引', vectors: '写入向量索引',
  verify: '双库校验', published: '已发布', failed: '构建失败',
};

function BuildDiagram({ job, warehouse }: { job: BuildItem; warehouse: boolean }) {
  return (
    <div className="grid items-center gap-3 rounded-xl bg-[var(--rail)] p-3 sm:grid-cols-[1fr_auto_1fr_auto_1fr]">
      <div className="space-y-1">
        <p>A 区文档 · {job.a_version ?? '无快照'}</p>
        {warehouse && <p>B 区 · {job.b_version ? `已拉取 ${job.b_version}` : '无快照'}</p>}
        <p>C 区 · {job.c_commit ? `已提交 ${job.c_commit}` : '无提交'}</p>
      </div>
      <ArrowRight aria-hidden className="h-4 w-4 rotate-90 text-[var(--muted)] sm:rotate-0" />
      <div className="space-y-1 tabular-nums">
        <p>图索引 {job.graph_count} / {job.graph_total}</p>
        <p>向量索引 {job.chunk_count} / {job.chunk_total}</p>
        {job.mode === 'incremental' && <p>复用向量 {job.reused_chunks}</p>}
      </div>
      <ArrowRight aria-hidden className="h-4 w-4 rotate-90 text-[var(--muted)] sm:rotate-0" />
      <p>发布版本 · {job.release_id ?? '尚未发布'}</p>
    </div>
  );
}

interface Props {
  project: ProjectItem;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
}

export function BuildPanel({ project, onUnauthorized }: Props) {
  const [history, setHistory] = useState<BuildPage | null>(null);
  const [problem, setProblem] = useState<RequestViewState | null>(null);
  const [checking, setChecking] = useState(false);
  const [notice, setNotice] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [mode, setMode] = useState<BuildMode>('full');
  const [reason, setReason] = useState<string | null>(null);
  const [validation, setValidation] = useState('');
  const [focusId, setFocusId] = useState<string | null>(null);
  const target = useRef<HTMLElement>(null);
  const guard = useRef(new RequestGenerationGuard());
  const [request, setRequest] = useState({ page: 1 });
  const warehouse = project.type === 'warehouse';
  const unauthorized = useRef(onUnauthorized);
  unauthorized.current = onUnauthorized;

  useEffect(() => {
    const requests = guard.current;
    const { generation, signal } = requests.next();
    let timer: number | undefined;
    void listBuilds(project.project_id, request.page, signal).then(result => {
      if (!requests.isCurrent(generation)) return;
      setChecking(false);
      if (!result.ok || !result.data) {
        if (result.kind === 'unauthorized') unauthorized.current?.(result);
        if (result.kind === 'forbidden' || result.kind === 'unauthorized') setHistory(null);
        setProblem({
          kind: result.kind === 'forbidden' || result.kind === 'unauthorized' ? result.kind : 'error',
          message: result.message, code: result.code, requestId: result.requestId,
          onRetry: () => setRequest({ page: request.page }),
        });
        return;
      }
      setProblem(null);
      setHistory(result.data);
      if (result.data.active_job_id) {
        timer = window.setTimeout(() => setRequest({ page: request.page }), 2000);
      }
    });
    return () => {
      window.clearTimeout(timer);
      requests.abort();
    };
  }, [project.project_id, request]);

  useEffect(() => {
    if (focusId && target.current) {
      target.current.focus();
      setFocusId(null);
    }
  }, [focusId, history]);

  const locked = project.status !== 'active' || !!history?.active_job_id || submitting || checking || !!problem;

  async function submit() {
    if (locked || (mode === 'incremental' && !history?.current) || !reason?.trim()) return;
    setSubmitting(true);
    const { generation, signal } = guard.current.next();
    const result = await startBuild(project.project_id, mode, reason.trim(), signal);
    if (!guard.current.isCurrent(generation)) return;
    setSubmitting(false);
    if (result.kind === 'unauthorized') unauthorized.current?.(result);
    if (result.kind === 'forbidden' || result.kind === 'unauthorized') {
      setHistory(null);
      setProblem({ kind: result.kind, code: result.code, message: result.message });
      return;
    }
    const conflict = result.code === 'BUILD_QUEUE_LOCKED';
    if (conflict) {
      setNotice('项目已有构建任务，已转到构建记录。');
    } else if (result.ok && result.data) {
      setNotice(result.data.status === 'succeeded' ? '来源未变，已复用已发布版本。' : '');
    } else if (result.httpStatus === 0 || result.httpStatus >= 500 || result.httpStatus < 400) {
      setNotice('未能确认提交结果，请先核对构建记录。');
    } else {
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
    setMode(mode);
    setValidation('');
    setReason(initial);
  }

  if (!history) return <RequestStateView state={problem ?? { kind: 'loading', label: '正在读取构建记录…' }} />;

  return (
    <section className="space-y-4 text-[13px] [overflow-wrap:anywhere]">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-[17px] font-semibold">双轨构建</h2>
        <div className="flex flex-wrap gap-2">
          <button className={secondary} disabled={submitting} onClick={() => setRequest({ page: history.page })}>
            刷新构建记录
          </button>
          <button className={secondary} disabled={locked} onClick={() => openConfirmation('full')}>全量构建</button>
          <button className={primary} disabled={locked || !history.current}
            onClick={() => openConfirmation('incremental')}>增量构建</button>
        </div>
      </header>
      {notice && <p role="status">{notice}</p>}
      {problem && <RequestStateView state={problem} />}
      <div className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4">
        {history.current ? (
          <>
            <h3 className="font-semibold text-[var(--accent)]">当前生效版本 · {history.current.release_id}</h3>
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
      {history.items.length === 0 && <p className="text-[var(--muted)]">暂无构建记录</p>}
      {history.items.map(job => (
        <article key={job.job_id} ref={focusId === job.job_id ? target : undefined} tabIndex={-1}
          className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4 focus:outline-[var(--accent)]">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h4 className="font-semibold">{job.mode === 'full' ? '全量' : '增量'} · {job.job_id}</h4>
            <span className="text-[var(--accent)]">
              {job.status === 'pending_dispatch' ? '等待调度' : stages[job.stage] ?? job.stage}
            </span>
          </div>
          <p className="text-[var(--muted)]">{new Date(job.created_at).toLocaleString()} · {job.trigger_reason}</p>
          <BuildDiagram job={job} warehouse={warehouse} />
          {warehouse && (
            <Link className="inline-block text-[var(--accent)] underline underline-offset-4"
              to={buildWorkbenchPath({ projectId: project.project_id, view: 'builds', subView: 'diff' })
                + '?job_id=' + encodeURIComponent(job.job_id)}>查看快照差异</Link>
          )}
          {job.status === 'failed' && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="text-red-700 dark:text-red-300">{job.failure || '未提供失败原因'}</p>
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
      <AccessibleModal open={reason !== null} title={mode === 'full' ? '全量构建' : '增量构建'}
        description={mode === 'full'
          ? '将按当前来源重建图索引和向量索引。两库校验通过后统一切换，失败时保留原生效版本。'
          : '以当前生效版本为基准，复用未变向量并重验受影响对象。双库校验后按策略发布，受损路径可能被隔离。'}
        onClose={() => { if (!submitting) setReason(null); }}>
        <form className="space-y-4" onSubmit={event => { event.preventDefault(); void submit(); }}>
          <label className="block">触发原因
            <input className="mt-2 block w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2"
              maxLength={200} required value={reason ?? ''} disabled={submitting}
              onChange={event => setReason(event.target.value)} />
          </label>
          {validation && <p role="alert">{validation}</p>}
          <div className="flex justify-end gap-2">
            <button type="button" className={secondary} disabled={submitting} onClick={() => setReason(null)}>取消</button>
            <button className={primary} disabled={locked || !reason?.trim()}>{submitting ? '正在提交…' : '开始构建'}</button>
          </div>
        </form>
      </AccessibleModal>
    </section>
  );
}
