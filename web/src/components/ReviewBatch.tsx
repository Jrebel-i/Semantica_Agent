import type {components} from '../api/schema.generated';
import {createContext,useCallback,useContext,useEffect,useState,type ReactNode} from 'react';
import type {ApiRequestOptions} from '../lib/apiClient';
import type {DistillationProposalDetail as Detail} from '../lib/distillationApi';
import {detectBlockingGate,type ConflictRecord,type FormEditBuffer,type PendingItemRecord} from './DistillationReviewTabs';
import type {Binding} from './KnowledgeTopics';
import { BatchPreviewDrawer } from './BatchPreviewDrawer';
import type { FieldDraft } from './TargetedFieldEditor';
import type { QueueFilter } from './EvolutionInboxQueue';
import { filesConfirmed, requiresFileReview } from './LayeredCandidateReader';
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
  if(detail.impact_summary?.evidence_only || detail.commit_status==='evidence_only')
    return '批准仅证据修订需要知识资产权限（knowledge:assets）。';
  if(detail.alignment_generated) return '批准自动对齐提案需要知识资产权限（knowledge:assets）。';
  return '';
}

type Selected={detail:Detail;comment:string;error?:string;confirmed?:string[];disclosed?:boolean};
type Action='approve'|'reject';
type Result=components['schemas']['BatchResult'];
export type Draft={
  detail:Detail;editedYamls:Record<string,string>;formBuffers:Record<string,FormEditBuffer>;
  conflictsDraft:ConflictRecord[];pendingDraft:PendingItemRecord[];rationaleDraft:string;
  clarificationDraft:Record<string,string>;summaryNote:string;reviewComment:string;editMode:'yaml'|'form';
  topicBindings?:Binding[]; target?:FieldDraft;
};
type Queue={page:number;search:string;layer:string;sourceFilter:string;statusFilter:string;id?:string};
export type StoredSideDraft = { version: string; draft: SideDraft };
type State={
  sideDrafts:Map<string,StoredSideDraft>;saveSide:(scope:string,version?:string,value?:SideDraft)=>void;
  inboxFilters:Map<string,QueueFilter>;
  queues:Map<string,Queue>;
  selected:Map<string,Selected>;choose:(id:string,row?:Selected)=>void;
  drafts:Map<string,Draft>;filters:Map<string,{keyword:string;status:string;offset:number}>;
  refreshed:string[];deny:()=>void;
};
const Context=createContext<State|null>(null);
export const field='min-w-0 rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2 disabled:opacity-50';
export function useReview(){return useContext(Context)!;}

export function ReviewWorkspace({projectId,children,onUnauthorized,canAlign,canReadBuilds}:{
  canReadBuilds:boolean;
  projectId:string;canAlign:boolean;children:ReactNode;onUnauthorized:ApiRequestOptions['onUnauthorized'];
}){
  const [selected,setSelected]=useState(new Map<string,Selected>());
  const [sideDrafts,setSideDrafts]=useState(()=>new Map<string,StoredSideDraft>());
  useUnsavedChanges(sideDrafts.size>0);
  const saveSide=useCallback((scope:string,version?:string,value?:SideDraft)=>setSideDrafts(prev=>{
    const next=new Map(prev);
    if(version && value && JSON.stringify(value)!==JSON.stringify(emptySide)) next.set(scope,{version,draft:value});
    else next.delete(scope);
    return next;
  }),[]);
  const [drafts]=useState(()=>new Map<string,Draft>());
  const [inboxFilters]=useState(()=>new Map<string,QueueFilter>());
  const [queues]=useState(()=>new Map<string,Queue>());
  const [filters]=useState<State['filters']>(()=>new Map());
  const [refreshed,setRefreshed]=useState<string[]>([]);
  const [denied,setDenied]=useState(false);
  const [action,setAction]=useState<Action|null>(null);
  const pending=!!action;
  const [result,setResult]=useState('');
  const deny=useCallback(()=>setDenied(true),[]);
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
    else if((detail.impact_summary?.evidence_only || detail.commit_status==='evidence_only') && !canReadBuilds) reasons.set(detail.proposal_id,'仅证据修订需要构建权限');
    else if(!disclosureReady(detail,disclosed)) reasons.set(detail.proposal_id,'请单独核对专题披露范围');
    else if(gate.blocked) reasons.set(detail.proposal_id,gate.message);
  }
  const approvable=reviewable.filter(row=>!reasons.has(row.detail.proposal_id));
  const rejectable=reviewable.filter(({comment})=>comment.trim());
  const targets=action==='approve'?approvable:rejectable;
  const needsPublish=targets.some(({detail})=>detail.impact_summary?.evidence_only || detail.commit_status==='evidence_only');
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
        drafts.delete(id);
        done.push(id);
      }else next.set(id,{...row,error:match?match.code+' · '+match.message:'结果未确认，请重新核对'});
    }
    setSelected(next);
    setRefreshed(done);
    setResult('本批成功 '+done.length+' 项，待核对 '+next.size+' 项。');
  }
  if(denied) return <p role="alert">当前无权访问此来源，请检查项目权限。</p>;
  return <Context.Provider value={{sideDrafts,saveSide,selected,choose,drafts,queues,inboxFilters,filters,refreshed,deny}}>
    {result && <p role="status">{result}</p>}
    {list.length>0 && <section className="mb-3 space-y-2 rounded-xl bg-[var(--tint)] p-3 text-sm [overflow-wrap:anywhere]">
      <p>跨页已选 {list.length} / 50 项 · 仅处理核对过的保存版本</p>
      {list.map(({detail:d,error,comment})=><div key={d.proposal_id}>
        {d.title} · {d.proposal_id} · rev {d.current_revision}
        {!comment.trim() && <p>驳回须填写理由，未填写时跳过。</p>}
        {reasons.has(d.proposal_id) && <p>{d.proposal_id} · {reasons.get(d.proposal_id)}，批量批准时跳过。</p>}
        {error && <p role="alert">{error}。保留原稿，请移出后核对最新修订。</p>}
        <button className="ml-2 underline" disabled={pending} onClick={()=>choose(d.proposal_id)}>移出 {d.proposal_id}</button>
      </div>)}
      <div className="flex flex-wrap gap-2">
        <button className={field} disabled={pending || !approvable.length} onClick={()=>setAction('approve')}>批量批准</button>
        <button className={field} disabled={pending || !rejectable.length} onClick={()=>setAction('reject')}>批量驳回</button>
      </div>
    </section>}
    {action && <BatchPreviewDrawer canCommit={canAlign} canPublish={canAlign && canReadBuilds} needsPublish={needsPublish} projectId={projectId} items={items} initialMode={action==='reject'?'none':needsPublish?'approve_publish':'approve_handoff'}
      close={()=>setAction(null)} done={finish} denied={result=>{if(result.httpStatus===401) onUnauthorized?.(result);deny();}}>
      <div className="space-y-3 [overflow-wrap:anywhere]">
        {targets.length<list.length && <p>跳过 {list.length-targets.length} 项，保留勾选以便核对。</p>}
        {targets.map(({detail:d,comment})=><section key={d.proposal_id}>
          <h3>{d.title} · {d.proposal_id} · rev {d.current_revision}</h3>
          <p>意见 · {comment || '未填写'}</p>
          <p>清单 {d.manifest_sha256} · 证据 {d.evidence_sha256}</p>
          <details open><summary>完整候选</summary><SavedFiles detail={d}/></details>
        </section>)}
      </div>
    </BatchPreviewDrawer>}
    <fieldset disabled={pending} className="min-w-0">{children}</fieldset>
  </Context.Provider>;
}

export function SavedFiles({detail}:{detail:Detail}){
  return detail.files.map(f=><div key={f.file_path}>
    <p>{detail.impact_summary?.evidence_only ? '原文件（无变更）' : f.operation} · {f.file_path} · 基准 {f.base_commit ?? '未知'}</p>
    <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all bg-[var(--sheet)] p-2">{f.operation==='delete'?f.diff_text:f.yaml_content}</pre>
  </div>);
}

export function ReviewChoice({detail,dirty,comment,disclosed,read}:{detail:Detail;dirty:boolean;comment:string;disclosed:boolean;read:()=>void}){
  const layered=requiresFileReview(detail);
  const {selected,choose}=useReview();
  const id=detail.proposal_id;
  const row=selected.get(id);
  const stale=row && (!filesConfirmed(detail,row.confirmed) || (row.disclosed && (!disclosureReady(detail,disclosed) ||
    JSON.stringify(row.detail.impact_summary?.topic_evidence)!==JSON.stringify(detail.impact_summary?.topic_evidence))) || row.detail.blocking_count!==detail.blocking_count || row.detail.synthesis_blocked!==detail.synthesis_blocked || row.detail.current_revision!==detail.current_revision ||
    row.detail.evidence_sha256!==detail.evidence_sha256 || row.detail.manifest_sha256!==detail.manifest_sha256);
  useEffect(()=>{
    if(dirty || stale || detail.status!=='pending_review') choose(id);
    else if(row && row.comment!==comment) choose(id,{...row,comment});
  },[dirty,stale,detail.status,choose,id,row,comment]);
  if(detail.status!=='pending_review') return null;
  return <div className="text-xs">
    {!layered && <details><summary className="cursor-pointer">核对整份已保存内容（{detail.files.length} 个文件）</summary>
      <SavedFiles detail={detail}/>
    </details>}
    {layered && <button className={field} disabled={dirty} onClick={read}>逐文件核对</button>}
    <label className="inline-flex items-center gap-2 py-2">
      <input type="checkbox" checked={!!row} disabled={dirty || (layered && !row) || !detail.evidence_sha256 ||
        !detail.manifest_sha256 || (!row && selected.size>=50)}
        onChange={e=>choose(id,e.target.checked && !layered?{detail,comment,disclosed:disclosed && disclosureReady(detail,true)}:undefined)}/>
      已审阅整份修订，加入批量
    </label>
    {dirty && <p role="status">存在未保存的修改，切页将暂存于本次审校。请保存后重新核对。</p>}
  </div>;
}
