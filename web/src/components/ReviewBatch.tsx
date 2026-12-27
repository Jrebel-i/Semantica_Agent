import type {components} from '../api/schema.generated';
import {createContext,useCallback,useContext,useEffect,useRef,useState,type ReactNode} from 'react';
import {apiRequest,type ApiRequestOptions} from '../lib/apiClient';
import type {DistillationProposalDetail as Detail} from '../lib/distillationApi';
import {detectBlockingGate,type ConflictRecord,type FormEditBuffer,type PendingItemRecord} from './DistillationReviewTabs';
import type {Binding} from './KnowledgeTopics';
import {AccessibleModal} from './AccessibleModal';

export function missingApprovalPermission(detail:Detail, hasAssets:boolean){
  if(hasAssets) return '';
  if(detail.impact_summary?.evidence_only || detail.commit_status==='evidence_only')
    return '批准仅证据修订需要知识资产权限（knowledge:assets）。';
  if(detail.alignment_generated) return '批准自动对齐提案需要知识资产权限（knowledge:assets）。';
  return '';
}

type Selected={detail:Detail;comment:string;error?:string};
type Action='approve'|'reject';
type Result=components['schemas']['BatchResult'];
export type Draft={
  detail:Detail;editedYamls:Record<string,string>;formBuffers:Record<string,FormEditBuffer>;
  conflictsDraft:ConflictRecord[];pendingDraft:PendingItemRecord[];rationaleDraft:string;
  clarificationDraft:Record<string,string>;summaryNote:string;reviewComment:string;editMode:'yaml'|'form';
  topicBindings?:Binding[];
};
type Queue={page:number;search:string;layer:string;sourceFilter:string;statusFilter:string;id?:string};
type State={
  queues:Map<string,Queue>;
  selected:Map<string,Selected>;choose:(id:string,row?:Selected)=>void;
  drafts:Map<string,Draft>;filters:Map<string,{keyword:string;status:string;offset:number}>;
  refreshed:string[];deny:()=>void;
};
const Context=createContext<State|null>(null);
export const field='min-w-0 rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2 disabled:opacity-50';
export function useReview(){return useContext(Context)!;}

export function ReviewWorkspace({projectId,children,onUnauthorized,canAlign}:{
  projectId:string;canAlign:boolean;children:ReactNode;onUnauthorized:ApiRequestOptions['onUnauthorized'];
}){
  const [selected,setSelected]=useState(new Map<string,Selected>());
  const [drafts]=useState(()=>new Map<string,Draft>());
  const [queues]=useState(()=>new Map<string,Queue>());
  const [filters]=useState<State['filters']>(()=>new Map());
  const [refreshed,setRefreshed]=useState<string[]>([]);
  const [denied,setDenied]=useState(false);
  const [action,setAction]=useState<Action|null>(null);
  const [pending,setPending]=useState(false);
  const [result,setResult]=useState('');
  const controller=useRef<AbortController|null>(null);
  useEffect(()=>()=>controller.current?.abort(),[]);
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
  for(const {detail} of reviewable){
    const gate=detectBlockingGate(detail);
    const missing=missingApprovalPermission(detail,canAlign);
    if(missing) reasons.set(detail.proposal_id,missing);
    else if(detail.files.some(f=>f.layer==='knowledge')) reasons.set(detail.proposal_id,'请单独核对专题披露范围');
    else if(gate.blocked) reasons.set(detail.proposal_id,gate.message);
  }
  const approvable=reviewable.filter(row=>!reasons.has(row.detail.proposal_id));
  const rejectable=reviewable.filter(({comment})=>comment.trim());
  const targets=action==='approve'?approvable:rejectable;
  async function decide(decision:Action){
    if(pending || !targets.length) return;
    const items=targets.map(({detail:d,comment})=>({proposal_id:d.proposal_id,action:decision,
      expected_revision:d.current_revision,expected_manifest_sha256:d.manifest_sha256,
      expected_evidence_sha256:d.evidence_sha256,comment:comment.trim()}));
    const {signal}=controller.current=new AbortController();
    setPending(true);
    const response=await apiRequest<Result>('/api/v1/distillation/'+encodeURIComponent(projectId)+'/batch-decision',
      {method:'POST',body:{items,protocol_version:1} satisfies components['schemas']['BatchRequest'],signal,onUnauthorized});
    if(signal.aborted) return;
    setPending(false);
    setAction(null);
    if(response.httpStatus===401 || response.httpStatus===403) return deny();
    const next=new Map(selected);
    const done:string[]=[];
    for(const row of targets){
      const id=row.detail.proposal_id;
      const match=response.ok && response.data?.items?.find(r=>r.proposal_id===id);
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
  const verb=action==='approve'?'批准':'驳回';
  return <Context.Provider value={{selected,choose,drafts,queues,filters,refreshed,deny}}>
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
    <AccessibleModal open={!!action} onClose={()=>{if(!pending)setAction(null);}} title={'批量'+verb+'整份修订'} maxWidthClass="max-w-3xl">
      <div className="space-y-3 [overflow-wrap:anywhere]">
        {targets.length<list.length && <p>跳过 {list.length-targets.length} 项，保留勾选以便核对。</p>}
        {targets.map(({detail:d,comment})=><section key={d.proposal_id}>
          <h3>{d.title} · {d.proposal_id} · rev {d.current_revision}</h3>
          <p>意见 · {comment || '未填写'}</p>
          <p>清单 {d.manifest_sha256} · 证据 {d.evidence_sha256}</p>
          <SavedFiles detail={d}/>
        </section>)}
        <p>逐项裁决。批准后等待提交和构建，发布后才生效。</p>
        {action && <button className={field} disabled={pending || !targets.length}
          onClick={()=>void decide(action)}>确认{verb} {targets.length} 项</button>}
      </div>
    </AccessibleModal>
    <fieldset disabled={pending} className="min-w-0">{children}</fieldset>
  </Context.Provider>;
}

export function SavedFiles({detail}:{detail:Detail}){
  return detail.files.map(f=><div key={f.file_path}>
    <p>{detail.impact_summary?.evidence_only ? '原文件（无变更）' : f.operation} · {f.file_path} · 基准 {f.base_commit ?? '未知'}</p>
    <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all bg-[var(--sheet)] p-2">{f.operation==='delete'?f.diff_text:f.yaml_content}</pre>
  </div>);
}

export function ReviewChoice({detail,dirty,comment}:{detail:Detail;dirty:boolean;comment:string}){
  const {selected,choose}=useReview();
  const id=detail.proposal_id;
  const row=selected.get(id);
  const stale=row && (row.detail.blocking_count!==detail.blocking_count || row.detail.synthesis_blocked!==detail.synthesis_blocked || row.detail.current_revision!==detail.current_revision ||
    row.detail.evidence_sha256!==detail.evidence_sha256 || row.detail.manifest_sha256!==detail.manifest_sha256);
  useEffect(()=>{
    if(dirty || stale || detail.status!=='pending_review') choose(id);
    else if(row && row.comment!==comment) choose(id,{...row,comment});
  },[dirty,stale,detail.status,choose,id,row,comment]);
  if(detail.status!=='pending_review') return null;
  return <div className="text-xs">
    <details><summary className="cursor-pointer">核对整份已保存内容（{detail.files.length} 个文件）</summary>
      <SavedFiles detail={detail}/>
    </details>
    <label className="inline-flex items-center gap-2 py-2">
      <input type="checkbox" checked={!!row} disabled={dirty || !detail.files.length || !detail.evidence_sha256 ||
        !detail.manifest_sha256 || (!row && selected.size>=50)}
        onChange={e=>choose(id,e.target.checked?{detail,comment}:undefined)}/>
      已审阅整份修订，加入批量
    </label>
    {dirty && <p role="status">存在未保存的修改，切页将暂存于本次审校。请保存后重新核对。</p>}
  </div>;
}
