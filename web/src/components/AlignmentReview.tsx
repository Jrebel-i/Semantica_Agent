import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest, RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import { readBuildDiff } from '../lib/buildsApi';
import { getDistillationItem } from '../lib/distillationApi';
import { sanitizeWorkbenchSearch } from '../lib/routes';
import { field, useReview } from './ReviewBatch';

type Props = {
  projectId: string;
  readOnly: boolean;
  search?: string;
  canReadBuilds?: boolean;
  onUnauthorized: ApiRequestOptions['onUnauthorized'];
  render: (id?: string) => ReactNode;
};
type Report = components['schemas']['AlignmentReport'];
type Repair = { proposal_id: string; target: string };
type Progress = { proposal: string; approval: string; commit: string; verification: string; recovery: string };

export function AlignmentReview({ projectId, readOnly, search = '', canReadBuilds, onUnauthorized, render }: Props) {
  const { deny } = useReview();
  const params = new URLSearchParams(sanitizeWorkbenchSearch(search));
  const batch = params.get('b_version');
  const job = params.get('job_id');
  const entity = params.get('entity_ref');
  const linked = !!(batch || job || entity);
  const [report, setReport] = useState<Report | null>(null);
  const [progress, setProgress] = useState<Progress | null>(null);
  // A commit invalidates the scan's C baseline. Retain only locators for a fresh authorized read.
  const [repair, setRepair] = useState<Repair | null>(null);
  const [limit, setLimit] = useState('60');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [id, setId] = useState('');
  const [round, setRound] = useState(0);
  const guard = useRef(new RequestGenerationGuard());
  const trigger = useRef<HTMLButtonElement | null>(null);
  const back = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (id) back.current?.focus();
    else trigger.current?.focus();
  }, [id]);
  const valid = Number.isInteger(Number(limit)) && Number(limit) > 0 && Number(limit) <= 100;
  const matches = !linked || (!!job && !!batch && report?.b_version === batch);
  const url = '/api/v1/distillation/' + encodeURIComponent(projectId) + '/alignment';

  async function load(scan = false) {
    if (scan && (!matches || readOnly || !valid)) return;
    const { signal } = guard.current.next();
    setBusy(true);
    setProgress(null);
    setError('');
    const res = await apiRequest<Report>(scan ? url + '/scan' : url, { onUnauthorized, signal, cache: 'no-store',
      ...(scan ? { method: 'POST', body: { limit: Number(limit), ...(batch && { expected_b_version: batch }) } } : {}) });
    if (signal.aborted) return;
    setBusy(false);
    if ([401, 403].includes(res.httpStatus)) return deny();
    if (!res.ok || !res.data) {
      setReport(null);
      setError(res.code === 'ALIGNMENT_STALE' ? '对齐基准已变化，请刷新对齐结果。' : '未能核对本批进度，请刷新对齐结果。');
      return;
    }
    if (batch && res.data.b_version !== batch) setRepair(null);
    setReport(res.data);
    if (scan) setRound(r => r + 1);
  }

  async function readProgress(row: Repair) {
    const proposal = row.proposal_id;
    if (!matches || !canReadBuilds || !proposal || !job || !batch) return;
    const { signal } = guard.current.next();
    setBusy(true);
    setProgress(null);
    setError('');
    const [detailResult, buildResult] = await Promise.all([
      getDistillationItem(projectId, proposal, signal), readBuildDiff(projectId, job, '', 0, signal),
    ]);
    if (signal.aborted) return;
    setBusy(false);
    for (const result of [detailResult, buildResult]) {
      if (result.kind === 'unauthorized') onUnauthorized?.(result);
      if (result.kind === 'unauthorized' || result.kind === 'forbidden') return deny();
    }
    const detail = detailResult.data;
    const page = buildResult.data;
    const origin = page?.report;
    const ref = entity ?? row.target;
    if (!detailResult.ok || !buildResult.ok || !detail || !page || !origin || origin.job_id !== job ||
        origin.target_snapshot_id !== batch || detail.project_id !== projectId || detail.proposal_id !== proposal ||
        detail.source !== 'b_zone_alignment' || detail.b_snapshot_ref !== batch ||
        (!origin.affected.includes(ref) && !Object.hasOwn(origin.disabled, ref)) ||
        (row.target !== ref && !detail.affected_metrics?.includes(ref))) {
      setError('无法将该修订与来源构建、批次及受损定义对应，请核对提案。');
      return;
    }
    setRepair({ proposal_id: proposal, target: row.target });
    const active = page.current;
    const delivery = detail.delivery;
    const verified = detail.status === 'approved' && !!detail.committed_sha && delivery?.effective &&
      delivery.state === 'succeeded' && !!active?.release_id && active.release_id === delivery.current_release &&
      active.c_commit === (delivery.build_commit || detail.committed_sha) && active.b_version === batch &&
      active.integrity === 'verified' && page.impacts_verified === true;
    const impact = page.impacts?.find(item => item.ref === ref);
    const recovered = verified && impact?.status === 'recovered' && impact.causes.length > 0 &&
      impact.causes.every(cause => cause.recovery_basis);
    setProgress({
      proposal,
      approval: detail.status === 'approved' ? `已批准 · 修订 ${detail.current_revision}` : detail.status === 'rejected' ? '已驳回' : '待审校',
      commit: detail.committed_sha || '未提交',
      verification: verified ? `通过 · 发布 ${active.release_id}` : delivery?.state === 'failed' ? '构建失败' : '尚未核实生效',
      recovery: recovered ? `已恢复 · ${impact.causes.map(cause => cause.recovery_basis).join('、')}` : '未确认恢复，禁止取数',
    });
  }

  useEffect(() => {
    const requests = guard.current;
    void load();
    return () => requests.abort();
  }, [projectId]);
  return <>
    {linked && <p className="mb-3 text-sm [overflow-wrap:anywhere]">来源候选 · {job ?? '未知构建'} / {batch ?? '未知批次'} {entity}</p>}
    <section hidden={!!id} className="mb-3 space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4 text-sm [overflow-wrap:anywhere]">
      <h2 className="font-semibold">B-C 双向对齐</h2>
      {report && !matches && <p role="alert">来源报告仅供历史追溯。预期批次 {batch ?? '未知'}，当前对齐批次 {report.b_version ?? '未核实'}。请返回快照差异核对最新候选。</p>}
      {matches && report?.b_version && <p>对齐批次 · {report.b_version}</p>}
      <p>缺少表关联证明、依据已撤回或定义受损时禁止取数。批准和提交后还须重验发布与恢复依据。</p>
      <p>按证据优先级分批核对。离线关联和上游过滤仅作证据，不能直接套用到在线 SQL。</p>
      <div className="flex flex-wrap items-center gap-2">
        {!readOnly && matches && <>
          <label>本批目标上限 <input className={field + ' w-20'} type="number" min={1} max={100} value={limit}
            onChange={e => setLimit(e.target.value)} /></label>
          <button className={field} disabled={!valid || busy} onClick={() => void load(true)}>
            {report?.remaining ? '继续扫描' : '扫描对齐目标'}
          </button>
          {!valid && <span role="alert">每批请选择 1–100 个目标。</span>}
        </>}
        <button className={field} disabled={busy} onClick={() => void load()}>刷新对齐结果</button>
      </div>
      {error && <p role="alert">{error}</p>}
      {busy && <p role="status">正在核对对齐进度…</p>}
      {matches && report && <p role="status">本批处理 {report.processed} · 剩余 {report.remaining} · 失败 {report.failed}</p>}
      <div className="max-h-[55vh] space-y-2 overflow-y-auto">
        {matches && report?.items?.map((row, i) => <article key={i} className="grid gap-3 rounded-xl bg-[var(--tint)] p-3 lg:grid-cols-2">
          <div className="min-w-0">
            <h3 className="font-medium">{row.direction === 'term_to_b' ? '授权术语找 B' : 'B2/B3 反查 C'} · {row.target}</h3>
            {row.evidence.map((text, k) => <p key={k} className="whitespace-pre-wrap">{text}</p>)}
          </div>
          <div className="min-w-0 space-y-1">
            <p>{row.reason}</p>
            {[row.previous_proposal_id, row.proposal_id].map((ref, n) => ref && <button key={n} className={field} disabled={busy}
              onClick={e => {
                if (n && linked) setRepair({ proposal_id: ref, target: row.target });
                trigger.current = e.currentTarget;
                setId(ref);
              }}>{n ? '核对提案 ' : '上次提案 '}{ref}</button>)}
            {!row.proposal_id && <p>本次未生成提案</p>}
            {linked && canReadBuilds && row.proposal_id && <button className={field} disabled={busy}
              onClick={() => void readProgress({ proposal_id: row.proposal_id!, target: row.target })}>回读修复进度</button>}
          </div>
        </article>)}
      </div>
      {matches && canReadBuilds && repair && !report?.items?.some(row => row.proposal_id === repair.proposal_id) &&
        <button className={field} disabled={busy} onClick={() => void readProgress(repair)}>回读修复进度</button>}
      {matches && progress && <ol aria-label="修复进度">
        <li>提案 · {progress.proposal}</li>
        <li>审批 · {progress.approval}</li><li>提交 · {progress.commit}</li>
        <li>重验 · {progress.verification}</li><li>恢复 · {progress.recovery}</li>
      </ol>}
    </section>
    {id && <button className={field} ref={back} onClick={() => { setId(''); void load(); }}>返回对齐结果</button>}
    {matches && (!linked || id) && <div key={id || round}>{render(id || undefined)}</div>}
  </>;
}
