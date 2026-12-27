import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest, RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import { readBuildDiff } from '../lib/buildsApi';
import { getDistillationItem } from '../lib/distillationApi';
import { sanitizeWorkbenchSearch } from '../lib/routes';
import { useReview } from './ReviewBatch';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { TableContainer } from './ui/TableContainer';
import { Toolbar } from './ui/Toolbar';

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
type Progress = {
  proposal: string; target: string; reasons: string[]; recovered: boolean;
  approval: string; commit: string; verification: string; recovery: string;
};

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
    const recovered = verified === true && impact?.status === 'recovered' && impact.causes.length > 0 &&
      impact.causes.every(cause => cause.recovery_basis);
    setProgress({
      proposal, target: ref, recovered, reasons: origin.disabled[ref] ?? [],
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
    <Panel hidden={!!id} title="B-C 双向对齐" className="mb-3 space-y-3 text-[14px] [overflow-wrap:anywhere]"
      badge={matches && report?.b_version && <StatusBadge className="whitespace-normal" tone="info">对齐批次 · {report.b_version}</StatusBadge>}>
      {report && !matches && <Notice tone="danger">来源报告仅供历史追溯。预期批次 {batch ?? '未知'}，当前对齐批次 {report.b_version ?? '未核实'}。请返回快照差异核对最新候选。</Notice>}
      <Notice tone="warning">缺少表关联证明、依据已撤回或定义受损时禁止取数。批准和提交后还须重验发布与恢复依据。</Notice>
      <p>按证据优先级分批核对。离线关联和上游过滤仅作证据，不能直接套用到在线 SQL。</p>
      <Toolbar className="items-end [&>div]:items-end" actions={<Button disabled={busy} onClick={() => void load()}>刷新对齐结果</Button>}>
        {!readOnly && matches && <>
          <TextField id="alignment-limit" label="本批目标上限" size="medium" type="number" min={1} max={100} value={limit}
            onValue={setLimit} error={!valid && '每批请选择 1–100 个目标。'} />
          <Button variant="primary" disabled={!valid || busy} onClick={() => void load(true)}>
            {report?.remaining ? '继续扫描' : '扫描对齐目标'}
          </Button>
        </>}
      </Toolbar>
      {error && <Notice tone="danger">{error}</Notice>}
      {busy && <p role="status">正在核对对齐进度…</p>}
      {matches && report && <p role="status">本批处理 {report.processed} · 剩余 {report.remaining} · 失败 {report.failed}</p>}
      {matches && !busy && !error && report?.items?.length === 0 && <EmptyState title="本批暂无对齐目标"/>}
      {matches && !!report?.items?.length && <TableContainer aria-label="对齐目标与证据" stickyHeader className="max-h-[55vh]">
        <table className="min-w-[600px] table-fixed">
          <thead><tr><th scope="col">目标与原因</th><th scope="col" className="w-2/5">关联证据</th><th scope="col">提案与修复</th></tr></thead>
          <tbody>{report.items.map((row, i) => <tr key={row.proposal_id ?? `${row.direction}-${row.target}-${i}`} className="align-top">
          <th scope="row" className="space-y-2 font-normal">
            <StatusBadge tone="neutral">{row.direction === 'term_to_b' ? '授权术语找 B' : 'B2/B3 反查 C'}</StatusBadge>
            <p className="font-mono font-semibold">{row.target}</p>
            <p className="text-[var(--sub)]">{row.reason}</p>
          </th>
          <td>{row.evidence.length ? <ol className="list-decimal space-y-2 pl-4">
            {row.evidence.map((text, k) => <li key={k} className="whitespace-pre-wrap">{text}</li>)}
          </ol> : '暂无关联证据'}</td>
          <td><div className="flex flex-wrap gap-2">
            {[row.previous_proposal_id, row.proposal_id].map((ref, n) => ref && <Button key={n} size="sm" className="max-w-full whitespace-normal" disabled={busy}
              onClick={e => {
                if (n && linked) setRepair({ proposal_id: ref, target: row.target });
                trigger.current = e.currentTarget;
                setId(ref);
              }}>{n ? '核对提案 ' : '上次提案 '}{ref}</Button>)}
            {!row.proposal_id && <StatusBadge tone="neutral">本次未生成提案</StatusBadge>}
            {linked && canReadBuilds && row.proposal_id && <Button size="sm" disabled={busy}
              onClick={() => void readProgress({ proposal_id: row.proposal_id!, target: row.target })}>回读修复进度</Button>}
          </div></td>
          </tr>)}</tbody>
        </table>
      </TableContainer>}
      {matches && canReadBuilds && repair && !report?.items?.some(row => row.proposal_id === repair.proposal_id) &&
        <Button disabled={busy} onClick={() => void readProgress(repair)}>回读修复进度</Button>}
      {matches && progress && <ol aria-label="修复进度" className="grid gap-2 rounded-xl bg-[var(--tint2)] p-4 text-[13px] sm:grid-cols-2">
        <li className="font-semibold sm:col-span-2">受影响定义 · <code>{progress.target}</code></li>
        {!!progress.reasons.length && <li className="sm:col-span-2">来源批次停用原因 · {progress.reasons.join('、')}</li>}
        <li className="sm:col-span-2">提案 · {progress.proposal}</li>
        <li>审批 · {progress.approval}</li><li>提交 · {progress.commit}</li>
        <li>重验 · {progress.verification}</li>
        <li className={progress.recovered ? 'font-semibold text-[var(--success)]' : 'font-semibold text-[var(--danger)]'}>恢复 · {progress.recovery}</li>
      </ol>}
    </Panel>
    {id && <Button ref={back} onClick={() => { setId(''); void load(); }}>返回对齐结果</Button>}
    {matches && (!linked || id) && <div key={id || round}>{render(id || undefined)}</div>}
  </>;
}
