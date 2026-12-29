import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { apiRequest, reportUnauthorized, RequestGenerationGuard, type ApiRequestOptions, type ApiResult } from '../lib/apiClient';
import {
  listAlignmentIgnores, type AlignmentIgnore, type AlignmentSide, type AlignmentState,
  type DeclarativeAlignmentItem, type DeclarativeAlignmentReport,
} from '../lib/distillationApi';
import { AlignmentDiffDetail, AlignmentIgnoreControl, affectedAssets, alignmentError, alignmentStates as states, historical, severityTone, useIgnoreWorkspace } from './AlignmentDiffDetail';
export { AlignmentDiffDetail } from './AlignmentDiffDetail';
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
  render?: (id?: string) => ReactNode;
  focusFingerprint?: string;
  focusSide?: AlignmentSide;
  embedded?: boolean;
  onChanged?: () => void;
  onOpenProposal?: (id:string) => void;
};
const sides = {c_head:'C_head（审定主线）', c_live:'C_live（在线发布）'};

function groupByCause(rows: DeclarativeAlignmentItem[]) {
  const groups = new Map<string, DeclarativeAlignmentItem[]>();
  for (const row of rows) {
    const key = JSON.stringify([row.diff_kind, row.target_ref ?? row.target]);
    const group = groups.get(key);
    if (group) group.push(row);
    else groups.set(key, [row]);
  }
  return Array.from(groups);
}

export function AlignmentReview(props: Props) {
  return <AlignmentWorkspace key={JSON.stringify([props.projectId, props.search, props.focusFingerprint, props.focusSide, props.readOnly])} {...props}/>;
}

function AlignmentWorkspace({ projectId, readOnly, onUnauthorized, render, search, focusFingerprint, focusSide, embedded, onChanged, onOpenProposal }: Props) {
  const params = new URLSearchParams(search);
  const [selectedId, setSelectedId] = useState(focusFingerprint || params.get('alignment_id'));
  const [origin,setOrigin]=useState<{id:string;targetRef:string}>();
  const edits=useIgnoreWorkspace();
  const activeFilter=useRef<HTMLButtonElement>(null);
  const detailTrigger=useRef<HTMLButtonElement>(null);
  const restoreList=useRef(false);
  const workspace = useReview();
  const [report, setReport] = useState<DeclarativeAlignmentReport | null>(null);
  const [ignores, setIgnores] = useState<AlignmentIgnore[]>([]);
  const [side, setSide] = useState<AlignmentSide>(focusSide ?? (selectedId && params.get('reconcile_side') === 'c_live' ? 'c_live' : 'c_head'));
  const [filter, setFilter] = useState<AlignmentState | 'all'>('all');
  const [grouped, setGrouped] = useState(false);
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

  function clearDenied(result: ApiResult<unknown>) {
    guard.current.abort();
    edits.clear();
    setReport(null);
    setIgnores([]);
    setError(alignmentError('无权访问对齐结果。',result));
    setBusy(false);
  }
  function denied(result: ApiResult<unknown>) {
    if (!reportUnauthorized(result, onUnauthorized) && result.httpStatus !== 403) return false;
    workspace?.deny();
    clearDenied(result);
    return true;
  }

  async function load(scan = false, selected = side, resolved = filter === 'resolved'): Promise<void> {
    if (scan && (readOnly || !valid || busy)) return;
    const { signal } = guard.current.next();
    setBusy(true);
    setError('');
    const path = resolved ? `${url}?reconcile_side=${selected}&state=resolved`
      : selected === 'c_live' ? url + '?reconcile_side=c_live' : url;
    const scoped = selected === 'c_live' || report?.reconcile_side || report?.items?.some(row => row.reconcile_side);
    const res = await apiRequest<DeclarativeAlignmentReport>(scan ? url + '/scan' : path, { signal, cache:'no-store',
      ...(scan ? {method:'POST', body:{limit:Number(limit), ...(scoped && {reconcile_side:selected})}} : {}) });
    if (signal.aborted || denied(res)) return;
    if (!res.ok || !res.data) {
      setBusy(false);
      setError(alignmentError(res.code === 'ALIGNMENT_STALE' ? '对齐基准已变化，请刷新对齐结果。' : '未能读取最新对齐结果，请刷新重试。',res));
      return;
    }
    if (scan) {
      onChanged?.();
      setRound(r => r + 1);
      if (resolved) return load(false, selected, true);
    }
    setReport(res.data);
    setIgnores([]);
    if (!readOnly && res.data.items?.some(row => row.state === 'ignored')) {
      const list = await listAlignmentIgnores(projectId, signal);
      if (signal.aborted || denied(list)) return;
      const entries = list.data?.items;
      if (list.ok && Array.isArray(entries)) setIgnores(entries);
      else setError(alignmentError('未能核对忽略记录，请刷新重试。',list));
    }
    setBusy(false);
  }


  async function reloadAfterIgnore(undo:boolean, origin:AlignmentSide){
    if(undo && side===origin && filter==='ignored') setFilter('open');
    onChanged?.();
    await load();
  }
  const reload=useRef(reloadAfterIgnore);
  useLayoutEffect(()=>{reload.current=reloadAfterIgnore;});
  useEffect(() => {
    const requests = guard.current;
    if (!selectedId) void load();
    return () => requests.abort();
  }, [selectedId]);
  useEffect(()=>{
    if (restoreList.current && !selectedId && !busy && (report || error)) {
      restoreList.current=false;
      const trigger=detailTrigger.current;
      (trigger && !trigger.closest('details:not([open])') ? trigger : activeFilter.current)?.focus();
    }
  },[selectedId,busy,report,error]);
  const sideRows = (report?.items ?? []).filter(row => (row.reconcile_side ?? report?.reconcile_side ?? 'c_head') === side);
  const rows = sideRows.filter(row => filter === 'all' || row.state === filter);
  if (selectedId) return <>
    <Button disabled={!!edits.saving} onClick={()=>{
      restoreList.current=true;
      setBusy(true);
      setSelectedId(null);
    }}>返回对齐列表</Button>
    <AlignmentDiffDetail projectId={projectId} side={side} fingerprint={selectedId} readOnly={readOnly}
      targetRef={origin?.targetRef} resolved={filter==='resolved'} ignoreWorkspace={edits} onDenied={clearDenied}
      onUnauthorized={onUnauthorized} onOpenProposal={onOpenProposal} onChanged={onChanged}/>
  </>;
  return <>
    <Panel hidden={!!id} title="B-C 持续对齐工作台" className="mb-3 space-y-3 text-[14px] [overflow-wrap:anywhere]"
      badge={report?.b_version && <StatusBadge className="whitespace-normal" tone="info">B_latest · {report.b_version}</StatusBadge>}>
      {params.has('alignment_id') && <a className="inline-flex min-h-10 items-center text-[var(--accent)] hover:underline"
        href={`/p/${encodeURIComponent(projectId)}/distillation/all?view=actionable`}>返回统一待办</a>}
      <div role="group" aria-label="对账侧" className="flex flex-wrap gap-2">
        {(['c_head','c_live'] as const).map(value => <Button key={value} aria-pressed={side === value} disabled={busy}
          variant={side === value ? 'primary' : 'secondary'} onClick={() => {
            if (side === value) return;
            setSide(value);
            setReport(null);
            void load(false, value);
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
          ref={filter===value?activeFilter:undefined} disabled={busy} variant={filter === value ? 'secondary' : 'ghost'} onClick={() => {
            setFilter(value);
            if ((value === 'resolved') !== (filter === 'resolved')) {
              setReport(null);
              void load(false, side, value === 'resolved');
            }
          }}>{states[value]}</Button>)}
      </div>
      <div role="group" aria-label="对齐视图" className="flex flex-wrap gap-1">
        <Button size="sm" aria-pressed={!grouped} variant={grouped ? 'ghost' : 'secondary'} onClick={() => setGrouped(false)}>按明细列表</Button>
        <Button size="sm" aria-pressed={grouped} variant={grouped ? 'secondary' : 'ghost'} onClick={() => setGrouped(true)}>按根因汇总</Button>
      </div>
      {!busy && !error && !rows.length && <EmptyState title={side === 'c_live' && !sideRows.length && !report?.coverage_complete
        ? '暂无完整的线上对账结果，无法确认线上影响' : '当前筛选下暂无对齐目标'}/>}
      {!!rows.length && (grouped ? groupByCause(rows).map(([key, group]) => {
        const first = group[0];
        const assets = affectedAssets(group);
        return <details key={key}>
          <summary className="cursor-pointer py-2">{first.diff_kind ?? '未分类'} · {first.target_ref ?? first.target} · 受影响 {assets.length} 项资产（{group.length} 条记录）</summary>
          {assets.length > 0 && <ul aria-label="受影响资产" className="mb-2 flex flex-wrap gap-1.5 pl-4 font-mono text-xs">
            {assets.map(ref => <li key={ref}><code>{ref}</code></li>)}
          </ul>}
          {renderTable(group)}
        </details>;
      }) : renderTable(rows))}
    </Panel>
    {id && <Button ref={back} onClick={() => { setId(''); void load(); }}>返回对齐结果</Button>}
    {!embedded && <div key={id || round}>{render?.(id || undefined)}</div>}
  </>;

  function renderTable(items: DeclarativeAlignmentItem[]) {
    return <TableContainer aria-label="对齐目标与证据" stickyHeader className="max-h-[55vh]">
        <table className="min-w-[660px] table-fixed">
          <thead><tr><th scope="col">目标与原因</th><th scope="col" className="w-2/5">关联证据</th><th scope="col">状态与操作</th></tr></thead>
          <tbody>{items.map(row => {
            return <tr key={JSON.stringify([side,row.target_ref ?? row.target,row.diff_fingerprint,row.scope_epoch,row.diff_kind])} className="align-top">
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
                {[row.previous_proposal_id, row.proposal_id].map((ref, n) => {
                  if (!ref) return null;
                  const label=(n ? '核对提案 ' : '上次提案 ')+ref;
                  if (!onOpenProposal && (embedded || !render)) return <a key={n} className="text-[var(--accent)] underline"
                    href={`/p/${encodeURIComponent(projectId)}/distillation/all?proposal=${encodeURIComponent(ref)}`}>{label}</a>;
                  return <Button key={n} size="sm" className="max-w-full whitespace-normal" disabled={busy}
                    onClick={e => {
                      if(onOpenProposal) return onOpenProposal(ref);
                      trigger.current = e.currentTarget;
                      setId(ref);
                    }}>{label}</Button>;
                })}
                {(row.alignment_id || row.diff_fingerprint) && <Button size="sm" disabled={busy || !!edits.saving}
                  ref={origin?.id===(row.alignment_id || row.diff_fingerprint) && origin?.targetRef===row.target_ref?detailTrigger:undefined}
                  onClick={()=>{
                    const id=row.alignment_id || row.diff_fingerprint;
                    setOrigin({id,targetRef:row.target_ref});
                    setSelectedId(id);
                  }}>查看三方对比详情</Button>}
                {report && historical(row,report) && <p>历史扫描记录（非最新快照）</p>}
                {!readOnly && <AlignmentIgnoreControl projectId={projectId} row={row} side={side} ignores={ignores}
                  workspace={edits} fallback={activeFilter} disabled={busy || !!error || !report || historical(row,report)} denied={denied}
                  reload={()=>reload.current(row.state==='ignored',side)}/> }
              </div></td>
            </tr>;
          })}</tbody>
        </table>
      </TableContainer>;
  }
}
