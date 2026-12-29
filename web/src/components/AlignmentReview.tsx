import { useEffect, useRef, useState, type ReactNode } from 'react';
import { apiRequest, reportUnauthorized, RequestGenerationGuard, type ApiRequestOptions, type ApiResult } from '../lib/apiClient';
import {
  ignoreAlignmentTarget, listAlignmentIgnores, unignoreAlignmentTarget,
  type AlignmentIgnore, type AlignmentIgnoreTarget, type AlignmentSide, type AlignmentState,
  type DeclarativeAlignmentItem, type DeclarativeAlignmentReport,
} from '../lib/distillationApi';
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
const sides = {c_head:'C_head（审定主线）', c_live:'C_live（在线发布）'};
const states = {all:'全部', open:'待处理', in_review:'审校中', pending_publish:'待发布', ignored:'已忽略', resolved:'已自动关闭'};
const severityTone = {hard:'danger', soft:'amber', diagnostic:'neutral'} as const;

function fingerprint(row: DeclarativeAlignmentItem, side: AlignmentSide): AlignmentIgnoreTarget | undefined {
  const {target_ref, diff_kind, diff_fingerprint} = row;
  if (target_ref && diff_kind && diff_fingerprint) return {reconcile_side:side, target_ref, diff_kind, diff_fingerprint};
}

export function AlignmentReview(props: Props) {
  return <AlignmentWorkspace key={props.projectId} {...props}/>;
}

function AlignmentWorkspace({ projectId, readOnly, onUnauthorized, render }: Props) {
  const { deny } = useReview();
  const [report, setReport] = useState<DeclarativeAlignmentReport | null>(null);
  const [ignores, setIgnores] = useState<AlignmentIgnore[]>([]);
  const [side, setSide] = useState<AlignmentSide>('c_head');
  const [filter, setFilter] = useState<AlignmentState | 'all'>('all');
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
  const url = '/api/v1/distillation/' + encodeURIComponent(projectId) + '/alignment';

  function denied(result: ApiResult<unknown>) {
    if (!reportUnauthorized(result, onUnauthorized) && result.httpStatus !== 403) return false;
    deny();
    return true;
  }

  async function load(scan = false, selected = side) {
    if (scan && (readOnly || !valid || busy)) return;
    const { signal } = guard.current.next();
    setBusy(true);
    setError('');
    const path = selected === 'c_live' ? url + '?reconcile_side=c_live' : url;
    const scoped = selected === 'c_live' || report?.reconcile_side || report?.items?.some(row => row.reconcile_side);
    const res = await apiRequest<DeclarativeAlignmentReport>(scan ? url + '/scan' : path, { signal, cache:'no-store',
      ...(scan ? {method:'POST', body:{limit:Number(limit), ...(scoped && {reconcile_side:selected})}} : {}) });
    if (signal.aborted || denied(res)) return;
    if (!res.ok || !res.data) {
      setBusy(false);
      setError(res.code === 'ALIGNMENT_STALE' ? '对齐基准已变化，请刷新对齐结果。' : '未能读取最新对齐结果，请刷新重试。');
      return;
    }
    setReport(res.data);
    setIgnores([]);
    if (scan) setRound(r => r + 1);
    if (!readOnly && res.data.items?.some(row => row.state === 'ignored' && !row.ignore_id)) {
      const list = await listAlignmentIgnores(projectId, signal);
      if (signal.aborted || denied(list)) return;
      const entries = Array.isArray(list.data) ? list.data : list.data?.items;
      if (list.ok && Array.isArray(entries)) setIgnores(entries);
      else setError('未能核对忽略记录，请刷新重试。');
    }
    setBusy(false);
  }

  async function changeIgnore(target: AlignmentIgnoreTarget, ignoreId?: string) {
    if (readOnly || busy || error) return;
    const {signal} = guard.current.next();
    setBusy(true);
    const result = ignoreId ? await unignoreAlignmentTarget(projectId, ignoreId, signal)
      : await ignoreAlignmentTarget(projectId, target, signal);
    if (signal.aborted || denied(result)) return;
    if (!result.ok) {
      setBusy(false);
      setError('未能更新忽略记录，请刷新核对当前指纹。');
      return;
    }
    if (ignoreId && filter === 'ignored') setFilter('open');
    await load();
  }

  useEffect(() => {
    const requests = guard.current;
    void load();
    return () => requests.abort();
  }, []);
  const sideRows = (report?.items ?? []).filter(row => (row.reconcile_side ?? report?.reconcile_side ?? 'c_head') === side);
  const rows = sideRows.filter(row => filter === 'all' || row.state === filter);
  return <>
    <Panel hidden={!!id} title="B-C 持续对齐工作台" className="mb-3 space-y-3 text-[14px] [overflow-wrap:anywhere]"
      badge={report?.b_version && <StatusBadge className="whitespace-normal" tone="info">B_latest · {report.b_version}</StatusBadge>}>
      <div role="group" aria-label="对账侧" className="flex flex-wrap gap-2">
        {(['c_head','c_live'] as const).map(value => <Button key={value} aria-pressed={side === value} disabled={busy}
          variant={side === value ? 'primary' : 'secondary'} onClick={() => {
            if (side === value) return;
            setSide(value);
            if (report?.reconcile_side || !report?.items?.some(row => row.reconcile_side === value)) {
              setReport(null);
              void load(false, value);
            }
          }}>{sides[value]}</Button>)}
      </div>
      <p>{side === 'c_head' ? '核对已提交的修订。提交后仍需重验发布。' : '核对当前发布的线上影响。'}忽略只影响待办，不恢复取数权限。</p>
      <Toolbar className="items-end [&>div]:items-end" actions={<Button disabled={busy} onClick={() => void load()}>刷新对齐结果</Button>}>
        {!readOnly && <>
          <TextField id="alignment-limit" label="本批目标上限" size="medium" type="number" min={1} max={100} value={limit}
            onValue={setLimit} error={!valid && '每批请选择 1–100 个目标。'} />
          <Button variant="primary" disabled={!valid || busy} onClick={() => void load(true)}>
            {report?.remaining ? '继续扫描' : '扫描对齐目标'}
          </Button>
        </>}
      </Toolbar>
      {error && <Notice tone="danger">{error}</Notice>}
      {busy && <p role="status">正在核对对齐进度…</p>}
      {report && <p role="status">本批处理 {report.processed} · 剩余 {report.remaining} · 失败 {report.failed}
        {report.generation != null && ` · 第 ${report.generation} 轮`}
        {report.coverage_complete != null && (report.coverage_complete ? ' · 扫描完整' : ' · 扫描未完成，暂不自动关闭未发现的问题')}</p>}
      <div role="group" aria-label="状态筛选" className="flex flex-wrap gap-1">
        {(Object.keys(states) as (keyof typeof states)[]).map(value => <Button key={value} size="sm" aria-pressed={filter === value}
          variant={filter === value ? 'secondary' : 'ghost'} onClick={() => setFilter(value)}>{states[value]}</Button>)}
      </div>
      {!busy && !error && !rows.length && <EmptyState title={side === 'c_live' && !sideRows.length && !report?.coverage_complete
        ? '暂无完整的线上对账结果，无法确认线上影响' : '当前筛选下暂无对齐目标'}/>}
      {!!rows.length && <TableContainer aria-label="对齐目标与证据" stickyHeader className="max-h-[55vh]">
        <table className="min-w-[660px] table-fixed">
          <thead><tr><th scope="col">目标与原因</th><th scope="col" className="w-2/5">关联证据</th><th scope="col">状态与操作</th></tr></thead>
          <tbody>{rows.map((row, i) => {
            const target = fingerprint(row, side);
            const ignoreId = row.ignore_id ?? ignores.find(item => item.reconcile_side === side && item.target_ref === row.target_ref &&
              item.diff_kind === row.diff_kind && item.diff_fingerprint === row.diff_fingerprint)?.ignore_id;
            return <tr key={`${row.target_ref ?? row.target}-${row.diff_kind}-${i}`} className="align-top">
              <th scope="row" className="space-y-2 font-normal">
                <p className="font-mono font-semibold">{row.target_ref ?? row.target}</p>
                <div className="flex flex-wrap gap-1">
                  {row.diff_kind && <StatusBadge tone="info">{row.diff_kind}</StatusBadge>}
                  {row.severity && <StatusBadge tone={severityTone[row.severity]}>{row.severity}</StatusBadge>}
                  {row.direction && <StatusBadge tone="neutral">{row.direction === 'term_to_b' ? '授权术语找 B' : 'B2/B3 反查 C'}</StatusBadge>}
                </div>
                <p className="text-[var(--sub)]">{row.reason}</p>
                {row.occurrence_count != null && <p>累计发现 {row.occurrence_count} 次</p>}
              </th>
              <td>{row.evidence?.length ? <ol className="list-decimal space-y-2 pl-4">
                {row.evidence.map((text, k) => <li key={k} className="whitespace-pre-wrap">{text}</li>)}
              </ol> : '暂无关联证据'}
                {row.diff_fingerprint && <details><summary className="cursor-pointer">差异指纹</summary><code>{row.diff_fingerprint}</code></details>}
              </td>
              <td><div className="flex flex-wrap gap-2">
                {row.state && <StatusBadge tone={row.state === 'resolved' ? 'green' : 'info'}>{states[row.state]}</StatusBadge>}
                {[row.previous_proposal_id, row.proposal_id].map((ref, n) => ref && <Button key={n} size="sm" className="max-w-full whitespace-normal" disabled={busy}
                  onClick={e => { trigger.current = e.currentTarget; setId(ref); }}>{n ? '核对提案 ' : '上次提案 '}{ref}</Button>)}
                {!readOnly && target && row.state && row.state !== 'resolved' && (row.state === 'ignored'
                  ? <Button size="sm" disabled={busy || !!error || !ignoreId} onClick={() => ignoreId && void changeIgnore(target, ignoreId)}>取消忽略</Button>
                  : <Button size="sm" disabled={busy || !!error} onClick={() => void changeIgnore(target)}>忽略该指纹</Button>)}
              </div></td>
            </tr>;
          })}</tbody>
        </table>
      </TableContainer>}
    </Panel>
    {id && <Button ref={back} onClick={() => { setId(''); void load(); }}>返回对齐结果</Button>}
    <div key={id || round}>{render(id || undefined)}</div>
  </>;
}
