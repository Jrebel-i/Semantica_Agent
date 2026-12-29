import { IconButton } from './ui/IconButton';
import { Button } from './ui/Button';
import type {components} from '../api/schema.generated';
import {createContext,useCallback,useContext,useState,type ReactNode} from 'react';
import type {ApiRequestOptions} from '../lib/apiClient';
import type {DistillationProposalDetail as Detail} from '../lib/distillationApi';
import {detectBlockingGate,type ConflictRecord,type PendingItemRecord} from '../lib/reviewGates';
import type {Binding} from './KnowledgeTopics';
import { X } from 'lucide-react';
import { ReviewAuditDetails } from './ReviewAuditDetails';
import { StatusBadge } from './ui/StatusBadge';
import { labelOf } from '../lib/reviewLabels';
import { BatchPreviewDrawer } from './BatchPreviewDrawer';
import type {ActiveFieldEdit} from './ProposalChangesView';
import type {ReviewDraftState} from '../lib/reviewDraft';
import type {BatchChange} from '../lib/semanticsApi';
import type {ReviewQueueTab} from './ReviewProposalQueue';
import type { QueueFilter } from './EvolutionInboxQueue';
import { filesConfirmed, isEvidenceOnly } from '../lib/reviewFileChecks';
import { useUnsavedChanges } from './UnsavedChanges';
import type { CaseAction, ResolutionOp } from '../lib/distillationApi';

export type SideDraft={
  note:string; conclusions:Record<string,Extract<ResolutionOp,{op:'verify_correction'}>['conclusion']>;
  action:CaseAction['action'];reason:string;target:string;owner:string;domain:string;
};
export const emptySide:SideDraft={note:'',conclusions:{},action:'supplement',reason:'',target:'',owner:'',domain:''};
export function disclosureReady(detail:Detail, disclosed?:boolean){
  if(!detail.files.some(f=>f.layer==='knowledge')) return true;
  const rows=detail.impact_summary?.topic_evidence ?? [];
  return !!disclosed && Array.isArray(rows) && !rows.some(row=>row.needs_rebind);
}

export function missingApprovalPermission(detail:Detail, hasAssets:boolean){
  if(hasAssets) return '';
  if (isEvidenceOnly(detail))
    return '批准仅证据修订需要知识资产权限（knowledge:assets）。';
  if(detail.alignment_generated) return '批准自动对齐提案需要知识资产权限（knowledge:assets）。';
  return '';
}

type Selected={detail:Detail;comment:string;error?:string;confirmed?:string[];disclosed?:boolean};
type Action='approve'|'reject';
type Result=components['schemas']['BatchResult'];
export type Draft={
  detail:Detail;reviewDraft:ReviewDraftState;jointExtras:BatchChange[];jointPath:string;
  conflictsDraft:ConflictRecord[];pendingDraft:PendingItemRecord[];rationaleDraft:string;
  clarificationDraft:Record<string,string>;summaryNote:string;reviewComment:string;
  topicBindings?:Binding[]; target?:ActiveFieldEdit;
};
type Queue={tab:ReviewQueueTab;page:number;search:string;layer:string;sourceFilter:string;statusFilter:string;id?:string;caseId?:string};
export type StoredSideDraft = { version: string; draft: SideDraft };
export type DenialInfo = {code?:string; requestId?:string|null; message?:string};
export function denialDiagnostics(info?:DenialInfo) {
  const safe = (value:unknown) => typeof value==='string' && /^[a-zA-Z0-9_.:-]{1,128}$/.test(value) ? value : null;
  return {code:safe(info?.code) ?? 'ACCESS_DENIED', requestId:safe(info?.requestId)};
}
type State={
  sideDrafts:Map<string,StoredSideDraft>;saveSide:(scope:string,version?:string,value?:SideDraft)=>void;
  inboxFilters:Map<string,QueueFilter>;
  queues:Map<string,Queue>;
  selected:Map<string,Selected>;choose:(id:string,row?:Selected)=>void;
  drafts:Map<string,Draft>;saveDraft:(id:string,draft?:Draft)=>void;filters:Map<string,{keyword:string;status:string;offset:number}>;
  refreshed:string[];denied:boolean;
  deny: { ():void; (info?:DenialInfo):void };
};
const Context=createContext<State|null>(null);
export const field='min-w-0 rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2 disabled:opacity-50';
export function useReview(){return useContext(Context)!;}

function SelectionList({list,approvable,reasons,pending}:{
  list:Selected[]; approvable:Selected[]; reasons:Map<string,string>; pending:boolean;
}) {
  const {choose}=useReview();
  const remove=(id:string)=><IconButton size="sm" className="shrink-0" label={`移出 ${id}`}
    disabled={pending} onClick={()=>choose(id)}><X size={15} aria-hidden="true" /></IconButton>;
  const chips=<ul className="flex max-h-40 flex-wrap gap-1.5 overflow-auto">
    {approvable.map(({detail:d,comment})=><li key={d.proposal_id} className="flex max-w-full items-center gap-2 rounded-full bg-[var(--tint2)] pl-3 text-xs">
      <span className="max-w-56 truncate" title={`${d.title} (${d.proposal_id})`}>{d.title}</span>
      <span className="shrink-0 text-[var(--sub)]">第 {d.current_revision} 次修订</span>
      {!comment.trim() && <span className="shrink-0 text-[11px] text-[var(--muted)]">未填驳回理由</span>}
      {remove(d.proposal_id)}
    </li>)}
  </ul>;
  return <>
    {list.map(({detail:d,error})=>{
      if(!error && !reasons.has(d.proposal_id)) return null;
      return <div key={d.proposal_id} className={`flex items-center justify-between gap-2 rounded-lg px-3 py-1 text-xs ${error?'bg-[var(--rose)] text-[var(--danger)]':'bg-[var(--warm)] text-[var(--warning)]'}`}>
        <div>
          <strong>{d.title} · 第 {d.current_revision} 次修订</strong>
          {reasons.has(d.proposal_id) && <p>{d.proposal_id} · {reasons.get(d.proposal_id)}，批量批准时跳过。</p>}
          {error && <p role="alert">{error}。保留原稿，请移出后核对最新修订。</p>}
        </div>
        {remove(d.proposal_id)}
      </div>;
    })}
    {approvable.length>3 ? <details>
      <summary className="cursor-pointer text-xs text-[var(--accent)] open:mb-2">查看可批准的 {approvable.length} 项</summary>
      {chips}
    </details> : approvable.length>0 && chips}
    {list.some(row=>!row.comment.trim()) && <p className="text-xs text-[var(--sub)]">驳回须填写理由，未填写时跳过。</p>}
  </>;
}

export function ReviewWorkspace({projectId,children,onUnauthorized,canAlign,canReadBuilds}:{
  canReadBuilds:boolean;
  projectId:string;canAlign:boolean;children:ReactNode;onUnauthorized:ApiRequestOptions['onUnauthorized'];
}){
  const [selected,setSelected]=useState(new Map<string,Selected>());
  const [sideDrafts,setSideDrafts]=useState(()=>new Map<string,StoredSideDraft>());
  const [denied,setDenied]=useState<ReturnType<typeof denialDiagnostics>>();
  useUnsavedChanges(!denied && sideDrafts.size>0);
  const saveSide=useCallback((scope:string,version?:string,value?:SideDraft)=>setSideDrafts(prev=>{
    const next=new Map(prev);
    if(version && value && JSON.stringify(value)!==JSON.stringify(emptySide)) next.set(scope,{version,draft:value});
    else next.delete(scope);
    return next;
  }),[]);
  const [drafts]=useState(()=>new Map<string,Draft>());
  const [hasDrafts,setHasDrafts]=useState(false);
  const saveDraft=useCallback((id:string,draft?:Draft)=>{
    if(draft) drafts.set(id,draft); else drafts.delete(id);
    setHasDrafts(drafts.size>0);
  },[drafts]);
  useUnsavedChanges(!denied && hasDrafts);
  const [inboxFilters]=useState(()=>new Map<string,QueueFilter>());
  const [queues]=useState(()=>new Map<string,Queue>());
  const [filters]=useState<State['filters']>(()=>new Map());
  const [refreshed,setRefreshed]=useState<string[]>([]);
  const [action,setAction]=useState<Action|null>(null);
  const pending=!!action;
  const [result,setResult]=useState('');
  const deny=useCallback((info?:DenialInfo)=>{
    drafts.clear();
    queues.clear();
    inboxFilters.clear();
    filters.clear();
    setHasDrafts(false);
    setSideDrafts(new Map());
    setSelected(new Map());
    setAction(null);
    setResult('');
    setRefreshed([]);
    const diagnostics=denialDiagnostics(info);
    setDenied(previous=>previous && !info?.code && !info?.requestId ? previous : diagnostics);
  },[drafts,queues,inboxFilters,filters]);
  const choose=useCallback((id:string,row?:Selected)=>setSelected(prev=>{
    if(!row && !prev.has(id)) return prev;
    const next=new Map(prev);
    if(row) next.set(id,row);
    else next.delete(id);
    return next;
  }),[]);
  const list=Array.from(selected.values());
  const reviewable=list.filter(row=>!row.error);
  const reasons=new Map<string,string>();
  for(const {detail,disclosed,confirmed} of reviewable){
    const gate=detectBlockingGate(detail);
    const missing=missingApprovalPermission(detail,canAlign);
    if(missing) reasons.set(detail.proposal_id,missing);
    else if(!filesConfirmed(detail,confirmed)) reasons.set(detail.proposal_id,'请逐文件核对当前修订');
    else if (isEvidenceOnly(detail) && !canReadBuilds) reasons.set(detail.proposal_id,'仅证据修订需要构建权限');
    else if(!disclosureReady(detail,disclosed)) reasons.set(detail.proposal_id,'请单独核对专题披露范围');
    else if(gate.blocked) reasons.set(detail.proposal_id,gate.message);
  }
  const approvable=reviewable.filter(row=>!reasons.has(row.detail.proposal_id));
  const rejectable=reviewable.filter(({comment})=>comment.trim());
  const targets=action==='approve'?approvable:rejectable;
  const needsPublish = targets.some(({ detail }) => isEvidenceOnly(detail));
  const items=targets.map(({detail:d,comment,disclosed})=>({proposal_id:d.proposal_id,action:action ?? 'approve',
    ...(disclosed && action==='approve'?{disclosure:'confirmed' as const}:{}), expected_revision:d.current_revision,
    expected_manifest_sha256:d.manifest_sha256,expected_evidence_sha256:d.evidence_sha256,comment:comment.trim()}));
  function finish(data:Result){
    setAction(null);
    const next=new Map(selected);
    const done:string[]=[];
    for(const row of targets){
      const id=row.detail.proposal_id;
      const match=data?.items?.find(r=>r.proposal_id===id);
      if(match && match.ok===true){
        next.delete(id);
        saveDraft(id);
        done.push(id);
      }else next.set(id,{...row,error:match?match.code+' · '+match.message:'结果未确认，请重新核对'});
    }
    setSelected(next);
    setRefreshed(done);
    setResult('本批成功 '+done.length+' 项，待核对 '+next.size+' 项。');
  }
  if(denied) return <div role="alert" className="space-y-2 text-sm [overflow-wrap:anywhere]">
    <p>当前无权访问此来源，请检查项目权限。</p>
    <p>code <code>{denied.code}</code> · request_id <code>{denied.requestId || '未知'}</code></p>
    <Button onClick={()=>setDenied(undefined)}>重新核验权限</Button>
  </div>;
  return <Context.Provider value={{sideDrafts,saveSide,selected,choose,drafts,saveDraft,queues,inboxFilters,filters,refreshed,denied:!!denied,deny}}>
    {result && <p role="status">{result}</p>}
    {list.length>0 && <section className="mb-3 space-y-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-sm [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p>跨页已选 {list.length} / 50 项 · 仅处理核对过的保存版本</p>
        <div className="flex flex-wrap gap-2">
          <Button variant="primary" disabled={pending || !approvable.length} onClick={()=>setAction('approve')}>批量批准</Button>
          <Button variant="danger" disabled={pending || !rejectable.length} onClick={()=>setAction('reject')}>批量驳回</Button>
        </div>
      </div>
      <SelectionList list={list} approvable={approvable} reasons={reasons} pending={pending} />
    </section>}
    {action && <BatchPreviewDrawer canCommit={canAlign} canPublish={canAlign && canReadBuilds} needsPublish={needsPublish} projectId={projectId} items={items} initialMode={action==='reject'?'none':needsPublish?'approve_publish':'approve_handoff'}
      close={()=>setAction(null)} done={finish} denied={result=>{if(result.httpStatus===401) onUnauthorized?.(result);deny(result);}}>
      <div className="space-y-3 [overflow-wrap:anywhere]">
        {targets.length<list.length && <p>跳过 {list.length-targets.length} 项，保留勾选以便核对。</p>}
        {targets.map(({detail:d,comment})=><section key={d.proposal_id} className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="font-semibold">{d.title}</h3>
            <StatusBadge tone="neutral">第 {d.current_revision} 次修订</StatusBadge>
          </div>
          <p className="whitespace-pre-wrap text-[var(--sub)]">意见 · {comment || '未填写'}</p>
          <ReviewAuditDetails items={[
            {label:'提案编号',value:d.proposal_id},
            {label:'清单指纹 (SHA-256)',value:d.manifest_sha256},
            {label:'证据指纹 (SHA-256)',value:d.evidence_sha256},
          ]} />
          <details open><summary className="cursor-pointer font-medium text-[var(--accent)]">完整候选</summary><SavedFiles detail={d}/></details>
        </section>)}
      </div>
    </BatchPreviewDrawer>}
    <fieldset disabled={pending} className="min-w-0">{children}</fieldset>
  </Context.Provider>;
}

export function SavedFiles({detail}:{detail:Detail}){
  const unchanged = isEvidenceOnly(detail);
  return detail.files.map(f=><div key={f.file_path} className="mt-2 space-y-1 text-xs [overflow-wrap:anywhere]">
    <p className="font-mono">{unchanged ? '原文件（无变更）' : labelOf({create:'新增',update:'修订',delete:'删除'},f.operation)} · {f.file_path}</p>
    <p className="text-[var(--sub)]">基准 {f.base_commit ?? '未知'}</p>
    <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-[var(--line)] bg-[var(--sheet)] p-3 font-mono leading-5">{f.operation==='delete'?f.diff_text:f.yaml_content}</pre>
  </div>);
}
