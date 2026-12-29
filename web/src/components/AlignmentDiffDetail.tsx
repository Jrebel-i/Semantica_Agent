import {useEffect, useId, useRef, useState, type RefObject} from 'react';
import {apiRequest, reportUnauthorized, RequestGenerationGuard, type ApiRequestOptions, type ApiResult} from '../lib/apiClient';
import {
  ignoreAlignmentTarget, listAlignmentIgnores, unignoreAlignmentTarget,
  type AlignmentIgnore, type AlignmentSide, type DeclarativeAlignmentItem as Item,
  type DeclarativeAlignmentReport as Report,
} from '../lib/distillationApi';
import {useReview} from './ReviewBatch';
import {useUnsavedChanges} from './UnsavedChanges';
import {Button} from './ui/Button';
import {Notice} from './ui/Notice';
import {StatusBadge} from './ui/StatusBadge';

export const alignmentStates = {all:'全部', open:'待处理', in_review:'审校中', pending_publish:'待发布', ignored:'已忽略', resolved:'已自动关闭'};
export const severityTone = {hard:'danger', soft:'amber', diagnostic:'neutral'} as const;

export function affectedAssets(group: Item[], fallback = true) {
  const seen = new Set<string>();
  for (const row of group) {
    const raw = row.observed?.affected_refs;
    const impactPrefix='C 影响 ';
    const refs = Array.isArray(raw) ? raw : row.evidence?.find(line => line.startsWith(impactPrefix))?.slice(impactPrefix.length).split('、');
    if (refs) {
      for (const ref of refs) if (typeof ref === 'string' && ref.trim()) seen.add(ref.trim());
    } else if (fallback) seen.add(row.target_ref ?? row.target);
  }
  return Array.from(seen);
}

export function alignmentError(message:string,result:ApiResult<unknown>){
  return result.requestId ? `${message}（请求编号 ${result.requestId}）` : message;
}

export function historical(row:Item,report:Report){
  return row.coverage_complete===false || report.coverage_complete===false ||
    (row.generation!=null && report.generation!=null && row.generation!==report.generation);
}

type Draft={reason:string;error?:string;staleRow?:Item};
export function useIgnoreWorkspace(){
  const [drafts,setDrafts]=useState<Record<string,Draft>>({});
  const [saving,setSaving]=useState('');
  useUnsavedChanges(Object.values(drafts).some(item=>!!item.reason.trim()));
  const guard=useRef(new RequestGenerationGuard());
  const restore=useRef<{opener:HTMLButtonElement|null;fallback:RefObject<HTMLButtonElement|null>} | undefined>(undefined);
  useEffect(()=>{
    const requests=guard.current;
    return ()=>requests.abort();
  },[]);
  useEffect(()=>{
    if(saving || !restore.current) return;
    const {opener,fallback}=restore.current;
    restore.current=undefined;
    if(opener?.isConnected && !opener.disabled) opener.focus();
    else fallback.current?.focus();
  },[saving]);
  function update(key:string,draft?:Draft){
    setDrafts(previous=>{
      const next={...previous};
      if(draft) next[key]=draft;
      else delete next[key];
      return next;
    });
  }
  function clear(){
    guard.current.abort();
    restore.current=undefined;
    setDrafts({});
    setSaving('');
  }
  return {drafts,update,saving,setSaving,guard,restore,clear};
}

type IgnoreProps = {
  workspace:ReturnType<typeof useIgnoreWorkspace>;
  fallback:RefObject<HTMLButtonElement|null>;
  projectId:string;
  row:Item;
  side:AlignmentSide;
  ignores:AlignmentIgnore[];
  disabled:boolean;
  denied:(result:ApiResult<unknown>)=>boolean;
  reload:()=>Promise<void>;
};

export function AlignmentIgnoreControl({projectId,row,side,ignores,disabled,denied,reload,workspace,fallback}:IgnoreProps) {
  const key=`${projectId}:${side}:${row.scope_epoch ?? 1}:${row.target_ref}:${row.diff_fingerprint}`;
  const draft=workspace.drafts[key];
  const open=!!draft && row.state!=='ignored';
  const reason=draft?.reason ?? '';
  const stale=draft?.staleRow===row;
  const error=draft?.staleRow && !stale?'':draft?.error;
  const saving=!!workspace.saving;
  const returnFocus=useRef(false);
  const opener=useRef<HTMLButtonElement>(null);
  const field=useRef<HTMLTextAreaElement>(null);
  const id=useId();
  useEffect(()=>{if(open) field.current?.focus();},[open,error]);
  useEffect(()=>{
    if(returnFocus.current && !disabled && !saving && !open){
      opener.current?.focus();
      returnFocus.current=false;
    }
  },[disabled,saving,open]);
  const {target_ref,diff_fingerprint,scope_epoch}=row;
  if (!target_ref || !diff_fingerprint || !row.state || row.state==='resolved') return null;
  const ignored=row.state==='ignored';
  const record=ignores.find(item=>item.reconcile_side===side && item.target_ref===target_ref &&
    item.diff_fingerprint===diff_fingerprint && (scope_epoch==null || item.scope_epoch===scope_epoch));
  const locked=disabled || saving || stale;
  function close(){
    workspace.update(key);
    returnFocus.current=true;
  }
  async function submit(){
    if(locked || (ignored && !record)) return;
    const trimmed=reason.trim();
    if(!ignored && (!trimmed || Array.from(trimmed).length>512)){
      workspace.update(key,{reason,error:'请填写 1–512 个字符的忽略理由。'});
      field.current?.focus();
      return;
    }
    const {signal}=workspace.guard.current.next();
    workspace.setSaving(key);
    workspace.update(key,{reason});
    const result=ignored && record ? await unignoreAlignmentTarget(projectId,record.ignore_id,signal)
      : await ignoreAlignmentTarget(projectId,{reconcile_side:side,target_ref,diff_fingerprint,
          expected_scope_epoch:scope_epoch ?? 1,reason:trimmed},signal);
    if(signal.aborted || denied(result)) return;
    if(!result.ok){
      workspace.setSaving('');
      const conflict=result.httpStatus===409;
      workspace.update(key,{reason,staleRow:conflict?row:undefined,
        error:alignmentError(conflict?'对齐范围已变化，请刷新对齐结果后重试。':'未能更新忽略记录，请核对后重试。',result)});
      return;
    }
    workspace.restore.current={opener:opener.current,fallback};
    workspace.update(key);
    await reload();
    if(!signal.aborted) workspace.setSaving('');
  }
  return <div className="min-w-0 space-y-2">
    {ignored && record && <p>忽略理由 · {record.reason}</p>}
    <Button ref={opener} size="sm" disabled={locked || (ignored && !record)} aria-disabled={locked || (ignored && !record)} aria-expanded={ignored?undefined:open}
      onClick={()=>{if(!locked) ignored?void submit():open?close():workspace.update(key,{reason:''});}}>{ignored?'取消忽略':'忽略该指纹'}</Button>
    {open && !ignored && <form noValidate className="space-y-2 text-sm" onSubmit={e=>{e.preventDefault();void submit();}}
      onKeyDown={e=>{if(e.key==='Escape' && !saving){e.stopPropagation();close();}}}>
      <label htmlFor={id} className="block font-medium">忽略理由</label>
      <textarea id={id} ref={field} required readOnly={saving} value={reason} className="wb-field min-h-20 w-full py-2"
        aria-invalid={!!error} aria-describedby={`${id}-help${error?' '+id+'-error':''}`}
        onChange={e=>workspace.update(key,{...(stale?draft:{}),reason:e.target.value})}/>
      <p id={`${id}-help`} className="text-xs text-[var(--sub)]">必填，1–512 字。仅绑定当前差异指纹 fingerprint 和范围版本 scope_epoch（{scope_epoch ?? 1}），不恢复取数权限。</p>
      {error && <Notice id={`${id}-error`} tone="danger">{error}</Notice>}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" type="submit" variant="primary" disabled={locked}>确认忽略</Button>
        <Button size="sm" disabled={saving} onClick={close}>取消</Button>
      </div>
    </form>}
    {ignored && !record && !disabled && <p>未找到匹配的忽略记录，请刷新核对。</p>}
    {(ignored || !open) && error && <Notice tone="danger">{error}</Notice>}
  </div>;
}

const peerLabels={
  unavailable:'暂无法比较', failed:'对侧加载失败，无法核对', incomplete:'对侧扫描未覆盖',
  ambiguous:'对侧存在多条差异，无法唯一匹配', absent:'对侧无此差异',
};
type PeerStatus=keyof typeof peerLabels;

type Props={
  projectId:string;
  fingerprint:string;
  side:AlignmentSide;
  readOnly:boolean;
  canReadBuilds?:boolean;
  onUnauthorized:ApiRequestOptions['onUnauthorized'];
  onOpenProposal?:(id:string)=>void;
  onChanged?:()=>void;
  onDenied?:(result:ApiResult<unknown>)=>void;
  ignoreWorkspace?:ReturnType<typeof useIgnoreWorkspace>;
  resolved?:boolean;
  targetRef?:string;
};

export function AlignmentDiffDetail(props:Props){
  return <FocusedDiff key={JSON.stringify([props.projectId,props.side,props.fingerprint,props.readOnly])} {...props}/>;
}

function sideItems(report:Report,side:AlignmentSide){
  return (report.items ?? []).filter(item=>(item.reconcile_side ?? report.reconcile_side ?? side)===side);
}

function FocusedDiff({projectId,fingerprint,side,readOnly,onUnauthorized,onOpenProposal,onChanged,onDenied,ignoreWorkspace,resolved,targetRef}:Props){
  const workspace=useReview();
  const local=useIgnoreWorkspace();
  const edits=ignoreWorkspace ?? local;
  const refresh=useRef<HTMLButtonElement>(null);
  const [data,setData]=useState<{row?:Item;peer?:Item;version?:string|null;ignores:AlignmentIgnore[];warning:string;peerStatus:PeerStatus;history:boolean}>();
  const [busy,setBusy]=useState(true);
  const [error,setError]=useState('');
  const [forbidden,setForbidden]=useState(false);
  const guard=useRef(new RequestGenerationGuard());
  const url=`/api/v1/distillation/${encodeURIComponent(projectId)}/alignment`;
  const other=side==='c_live'?'c_head':'c_live';
  function denied(result:ApiResult<unknown>){
    if(result.httpStatus!==401 && result.httpStatus!==403) return false;
    guard.current.abort();
    edits.clear();
    setData(undefined);
    setBusy(false);
    setError(alignmentError('无权访问对齐结果。',result));
    setForbidden(true);
    onDenied?.(result);
    workspace?.deny();
    reportUnauthorized(result, onUnauthorized);
    return true;
  }
  async function load(scan=false){
    const {signal}=guard.current.next();
    setBusy(true);
    setError('');
    if(scan){
      const result=await apiRequest<Report>(url+'/scan',{method:'POST',body:{limit:60,reconcile_side:side},signal});
      if(signal.aborted || denied(result)) return;
      if(!result.ok){setBusy(false);setError(alignmentError('扫描失败，请刷新对齐结果后重试。',result));return;}
      onChanged?.();
    }
    async function read(value:AlignmentSide){
      const path=url+'?reconcile_side='+value+(resolved && value===side?'&state=resolved':'');
      const result=await apiRequest<Report>(path,{signal,cache:'no-store'});
      if(!signal.aborted) denied(result);
      return result;
    }
    const [current,adjacent]=await Promise.all([read(side),read(other)]);
    if(signal.aborted) return;
    if(!current.ok || !current.data){setBusy(false);setError(alignmentError('未能读取对齐结果，请刷新重试。',current));return;}
    const rows=sideItems(current.data,side);
    const matches=rows.filter(item=>item.diff_fingerprint===fingerprint && (!targetRef || item.target_ref===targetRef));
    const row=rows.find(item=>item.alignment_id===fingerprint) ?? (matches.length===1?matches[0]:undefined);
    const version=current.data.b_version;
    let peer:Item|undefined;
    let warning='';
    const history=!!row && historical(row,current.data);
    let peerStatus:PeerStatus='unavailable';
    if(!adjacent.ok || !adjacent.data){
      peerStatus='failed';
      warning=alignmentError('另一侧对齐结果读取失败，请刷新重试。',adjacent);
    }else if(adjacent.data.coverage_complete===false) peerStatus='incomplete';
    else if(!version || !adjacent.data.b_version) warning='B 快照版本未知，暂无法比较。';
    else if(version!==adjacent.data.b_version) warning='两侧 B 快照不同，暂无法比较。';
    else if(row){
      const peers=sideItems(adjacent.data,other).filter(item=>item.target_ref===row.target_ref && item.diff_kind===row.diff_kind);
      const candidate=peers.find(item=>item.diff_fingerprint===row.diff_fingerprint) ?? (peers.length===1?peers[0]:undefined);
      if(candidate && historical(candidate,adjacent.data)) peerStatus='incomplete';
      else if(candidate) peer=candidate;
      else if(peers.length) peerStatus='ambiguous';
      else peerStatus=adjacent.data.coverage_complete?'absent':'incomplete';
    }
    let ignores:AlignmentIgnore[]=[];
    if(!readOnly && row?.state==='ignored'){
      const list=await listAlignmentIgnores(projectId,signal);
      if(signal.aborted || denied(list)) return;
      if(list.ok && list.data) ignores=list.data.items;
      else setError(alignmentError('未能核对忽略记录，请刷新重试。',list));
    }
    setData({row,peer,version,ignores,warning,peerStatus,history});
    setBusy(false);
  }
  useEffect(()=>{
    const requests=guard.current;
    void load();
    return ()=>requests.abort();
  },[]);
  if(forbidden) return <Notice tone="danger">{error}</Notice>;
  const row=data?.row;
  const assets=row?affectedAssets([row],false):[];
  const proposal=row?.proposal_id;
  return <section aria-label="B-C 对齐差异" className="min-w-0 space-y-4 text-sm [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center gap-2">
      <h3 className="mr-auto font-semibold">{side==='c_live'?'C_live':'C_head'} · {row?.target_ref ?? '对齐差异'}</h3>
      <Button ref={refresh} disabled={busy || !!edits.saving} onClick={()=>void load()}>刷新对齐结果</Button>
      {!readOnly && <Button disabled={busy || !!edits.saving} onClick={()=>void load(true)}>扫描对齐目标</Button>}
    </div>
    {busy && <p role="status">正在核对对齐进度…</p>}
    {error && <Notice tone="danger">{error}</Notice>}
    {data?.warning && <Notice tone="warning">{data.warning}</Notice>}
    {data && !row && <Notice>未找到唯一匹配的差异，目标可能已关闭或基准已变化。</Notice>}
    {row && data && <>
      <div className="flex flex-wrap items-center gap-2">
        <StatusBadge tone={severityTone[row.severity]}>{row.severity}</StatusBadge>
        {row.state && <StatusBadge tone="neutral">{alignmentStates[row.state]}</StatusBadge>}
        <StatusBadge tone="info">{row.diff_kind}</StatusBadge>
        <span>累计发现 {row.occurrence_count ?? '未知'} 次</span>
      </div>
      <p className="font-medium">{row.reason}</p>
      <Comparison live={side==='c_live'?row:data.peer} head={side==='c_head'?row:data.peer} current={row} version={data.version} history={data.history} peerStatus={peerLabels[data.peerStatus]}/>
      <section><h4 className="font-semibold">受影响的 C 区资产</h4>
        {assets.length?<ul className="list-disc pl-5 font-mono">{assets.map(ref=><li key={ref}>{ref}</li>)}</ul>:<p>未提供影响清单</p>}
      </section>
      <section><h4 className="font-semibold">关联证据</h4>
        {row.evidence?.length?<ol className="list-decimal whitespace-pre-wrap pl-5">{row.evidence.map((line,i)=><li key={i}>{line}</li>)}</ol>:<p>暂无关联证据</p>}
      </section>
      <p className="text-xs text-[var(--sub)]">差异指纹 <code>{row.diff_fingerprint}</code> · 范围版本 {row.scope_epoch ?? '未知'}</p>
      {proposal && (onOpenProposal?<Button onClick={()=>onOpenProposal(proposal)}>核对提案 {proposal}</Button>:
        <a className="text-[var(--accent)] underline" href={`/p/${encodeURIComponent(projectId)}/distillation/all?proposal=${encodeURIComponent(proposal)}`}>核对提案 {proposal}</a>)}
      {!readOnly && <AlignmentIgnoreControl key={JSON.stringify([row.target_ref,row.diff_fingerprint,row.scope_epoch])}
        workspace={edits} fallback={refresh} projectId={projectId} row={row} side={side} ignores={data.ignores}
        disabled={busy || !!error || data.history || (!data.peer && data.peerStatus!=='absent')} denied={denied}
        reload={async()=>{onChanged?.();await load();}}/>}
    </>}
  </section>;
}

const fields:Record<string,string>={table_fqn:'物理表',column:'列名',columns:'列',data_type:'数据类型',type:'类型',lineage:'血缘',requirements:'约束',candidates:'候选列'};
function Comparison({live,head,current,version,history,peerStatus}:{live?:Item;head?:Item;current:Item;version?:string|null;history:boolean;peerStatus:string}){
  const values=[live?.expected,head?.expected,current.observed];
  const keys=new Set(values.flatMap(value=>Object.keys(value ?? {})));
  keys.delete('affected_refs');
  return <div className="overflow-x-auto">
    <table aria-label="预期与实际差异" className="w-full table-fixed text-left text-[13px] [&_td]:p-2 [&_th]:p-2">
      <thead className="bg-[var(--tint)]"><tr><th>核对项</th><th>C_live</th><th>C_head</th><th>{history?'历史扫描记录（非最新快照）':'B_latest'}</th></tr></thead>
      <tbody><tr><th scope="row">版本</th><td>{live?'线上预期':peerStatus}</td><td>{head?'主线预期':peerStatus}</td><td>{history?'历史观测值':`实际 · ${version ?? '未知'}`}</td></tr>
        {Array.from(keys,key=><tr key={key} className="border-t border-[var(--line)] align-top"><th scope="row">{fields[key] ?? key}</th>
          {values.map((value,i)=>{
            const item=value?.[key];
            return <td key={i} className="whitespace-pre-wrap font-mono">{item===undefined?'—':item===null?'缺失':typeof item==='object'?JSON.stringify(item,null,2):String(item)}</td>;
          })}
        </tr>)}
      </tbody>
    </table>
  </div>;
}
