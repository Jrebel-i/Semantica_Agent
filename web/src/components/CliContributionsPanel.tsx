import { useLayoutEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import { readContributions, revokeContribution, type CliContribution } from '../lib/evolutionChatApi';
import type { SessionData } from '../lib/authApi';
import { AccessibleModal } from './AccessibleModal';

const stages = {
  captured:'已捕获', clustered:'已归并事项', drafted:'已生成初稿', in_review:'审校中',
  sealed_or_committed:'已封组/已提交', published:'已发布',
} satisfies Record<CliContribution['stage'],string>;
const control = 'max-w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 disabled:opacity-50';
type Props = {projectId:string|null; onUnauthorized:ApiRequestOptions['onUnauthorized']};

export function CliContributionsPanel({session,projectId,onUnauthorized}:Props & {session:SessionData}) {
  const [all,setAll] = useState(false);
  const scope = all ? null : projectId;
  const grants = session.authorized_projects?.filter(p=>!scope || p.project_id===scope)
    .map(p=>[p.project_id,p.status,p.effective_permissions]);
  const access = JSON.stringify([session.session_id,session.user.user_id,session.user.permissions,projectId,scope,grants]);
  return <section aria-label="我授权的 CLI 演进线索" className="min-w-0 space-y-3 border-t border-[var(--line)] py-4 text-[13px] [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="text-base font-semibold">我授权的 CLI 演进线索</h3>
      <select aria-label="线索项目范围" className={control} value={scope?'current':'all'} onChange={e=>setAll(e.target.value==='all')}>
        {projectId && <option value="current">当前项目 · {projectId}</option>}
        <option value="all">全部有权项目</option>
      </select>
    </div>
    <ContributionList key={access} projectId={scope} onUnauthorized={onUnauthorized}/>
  </section>;
}

function ContributionList({projectId,onUnauthorized}:Props) {
  const [rows,setRows] = useState<CliContribution[]|null>(null);
  const [target,setTarget] = useState<CliContribution|null>(null);
  const [reason,setReason] = useState('');
  const [error,setError] = useState('');
  const [busy,setBusy] = useState(false);
  const [revision,setRevision] = useState(0);
  const guard = useRef(new RequestGenerationGuard());
  const writing = useRef(false);
  const statusRefs = useRef(new Map<string, HTMLSpanElement | null>());
  const [focusKey, setFocusKey] = useState<string | null>(null);

  function denied(status:number, requestId?:string|null) {
    if (status!==401 && status!==403) return false;
    setRows(null);
    setTarget(null);
    setReason('');
    const rid = requestId ? `（请求号 ${requestId}）` : '';
    setError((status===401?'登录已失效，请重新登录。':'无权访问这些线索，请核对项目权限。')+rid);
    return true;
  }

  useLayoutEffect(()=>{
    if (!focusKey || target) return;
    statusRefs.current.get(focusKey)?.focus({preventScroll:true});
    setFocusKey(null);
  },[focusKey, target]);

  useLayoutEffect(()=>{
    const requests = guard.current;
    const {generation,signal} = requests.next();
    setError('');
    void readContributions(projectId,{signal,onUnauthorized}).then(result=>{
      if (!requests.isCurrent(generation) || result.aborted || denied(result.httpStatus, result.requestId)) return;
      const data = result.data;
      if (!result.ok || !Array.isArray(data) || data.some(row=>!row?.clue_id || !row.project_id ||
          (projectId && row.project_id!==projectId) || !Object.hasOwn(stages,row.stage) || !['ACTIVE','REVOKED'].includes(row.state))) {
        setError('暂时无法读取授权线索。'+(result.requestId ? `请求号 ${result.requestId}` : ''));
        return;
      }
      setRows(data);
    });
    return ()=>requests.abort();
  },[projectId,onUnauthorized,revision]);

  async function revoke() {
    if (!target || target.state!=='ACTIVE' || writing.current) return;
    writing.current=true;
    setBusy(true);
    setError('');
    const {generation,signal} = guard.current.next();
    const result = await revokeContribution(target,{reason:reason.trim() || '本人撤回'},{signal,onUnauthorized});
    if (!guard.current.isCurrent(generation)) return;
    writing.current=false;
    setBusy(false);
    if (denied(result.httpStatus, result.requestId)) return;
    const updated = result.data;
    if (!result.ok || updated?.project_id!==target.project_id || updated.clue_id!==target.clue_id || updated.state!=='REVOKED') {
      setError((result.httpStatus===422?'请检查撤回原因。':'未能确认撤回，请重试。')+(result.requestId ? `请求号 ${result.requestId}` : ''));
      return;
    }
    const rowKey = JSON.stringify([updated.project_id, updated.clue_id]);
    setRows(prev=>prev?.map(row=>row===target?updated:row) ?? null);
    setTarget(null);
    setReason('');
    setFocusKey(rowKey);
  }
  function close() {
    if (writing.current) return;
    setTarget(null);
    setReason('');
    setError('');
  }
  return <>
    {error && !target && <p role="status">{error} <button className="underline" onClick={()=>setRevision(n=>n+1)}>重新读取线索</button></p>}
    {!rows && !error && <p>正在读取授权线索…</p>}
    {rows?.length===0 && <p className="text-[var(--muted)]">此范围内暂无本人授权的线索。</p>}
    {rows?.map(row=>{
      const rowKey = JSON.stringify([row.project_id,row.clue_id]);
      return <div key={rowKey} className="space-y-1 border-t border-[var(--line)] pt-3 leading-6">
      <div className="flex flex-wrap items-center gap-2">
        <strong>{stages[row.stage]}</strong>
        <span ref={el=>{statusRefs.current.set(rowKey, el);}} tabIndex={-1} className="wb-chip focus:outline-none">
          {row.state==='ACTIVE'?'授权中':'已撤回'} · {row.state}
        </span>
        {row.state==='ACTIVE' && <button type="button" className={control+' ml-auto'} onClick={()=>setTarget(row)}>撤回授权</button>}
      </div>
      <p>{row.project_id} · <code>{row.selected_ref ?? '未指定定义'}</code> · 线索 {row.clue_id}</p>
      <p className="text-[var(--muted)]">授权版本 {row.consent_version} · 创建时间 <time dateTime={row.created_at}>{new Date(row.created_at).toLocaleString()}</time></p>
      {row.revoked_at && <p>撤回时间 <time dateTime={row.revoked_at}>{new Date(row.revoked_at).toLocaleString()}</time></p>}
      {row.state==='REVOKED' && <p>撤回原因 · {row.reason || '未填写'}。后续使用需重新核验来源。</p>}
    </div>;})}
    <AccessibleModal open={!!target} title="撤回这条线索的授权？" onClose={close}>
      {target && <form className="space-y-4 text-sm [overflow-wrap:anywhere]" onSubmit={e=>{e.preventDefault(); void revoke();}}>
        <p>{target.project_id} · {target.selected_ref ?? '未指定定义'} · 线索 {target.clue_id} · {stages[target.stage]}</p>
        <p className="text-xs text-[var(--muted)]">创建时间 <time dateTime={target.created_at}>{new Date(target.created_at).toLocaleString()}</time></p>
        <p>撤回后，相关事项需要重新核验来源。此操作不会直接回滚已发布的知识。</p>
        <label className="block">撤回原因
          <input data-initial-focus className={control+' mt-1 block w-full'} placeholder="选填，最多 256 字，请勿填写敏感信息" maxLength={256}
            disabled={busy} value={reason} onChange={e=>setReason(e.target.value)}/>
        </label>
        {error && <p role="alert">{error}</p>}
        <div className="flex flex-wrap justify-end gap-2">
          <button type="button" className={control} disabled={busy} onClick={close}>取消</button>
          <button className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50" disabled={busy}>{busy?'撤回中…':'确认撤回'}</button>
        </div>
      </form>}
    </AccessibleModal>
  </>;
}
