import { useEffect, useRef, useState } from 'react';
import { actOnEvolutionCase, getEvolutionCase, type CaseAction, type DistillationProposalDetail as Detail, type EvolutionCase, type InboxRow, type ResolutionOp } from '../lib/distillationApi';
import type { ApiResult } from '../lib/apiClient';
import { field, type SideDraft } from './ReviewBatch';
import { AccessibleModal } from './AccessibleModal';
import { object } from './semanticBrowser';

const actions:Record<CaseAction['action'],string>={merge:'合并',supplement:'补证',answered_by_existing:'已有口径可答',defer:'暂缓',assign_domain_owner:'指派域负责人',close_duplicate:'关闭重复'};
type Editor={draft:SideDraft;change:(patch:Partial<SideDraft>)=>void;reset:()=>void};
function CaseForm({data,projectId,denied,done,draft,change,reset}:Editor & {data:EvolutionCase;projectId:string;denied:(result:ApiResult<unknown>)=>void;done:()=>void}) {
  const {action,reason,target,owner,domain}=draft;
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const controller=useRef<AbortController|null>(null);
  useEffect(()=>()=>controller.current?.abort(),[]);
  async function submit(){
    if(!data.case_id || !data.generation || busy) return;
    const {signal}=controller.current=new AbortController();
    const payload:CaseAction={expected_generation:data.generation,action,reason:reason.trim()};
    setBusy(true); setError('');
    if(action==='merge') {
      const other=await getEvolutionCase(projectId,target.trim(),signal);
      if(signal.aborted) return;
      if([401,403].includes(other.httpStatus)) return denied(other);
      if(!other.ok || other.data?.case_id!==target.trim() || !other.data.generation || other.data.case_id===data.case_id){
        setBusy(false);return setError('请核对目标事项及其版本。');
      }
      payload.target_case_id=other.data.case_id;payload.target_expected_generation=other.data.generation;
    }
    if(action==='assign_domain_owner'){payload.owner_user_id=owner.trim();payload.domain_key=domain.trim();}
    const result=await actOnEvolutionCase(projectId,data.case_id,payload,signal);
    if(signal.aborted) return;
    setBusy(false);
    if([401,403].includes(result.httpStatus)) return denied(result);
    if(result.ok && result.data?.case_id===data.case_id && result.data.generation===data.generation+1) done();
    else setError(`${result.message} · ${result.requestId ?? '处置未确认'}`);
  }
  return <form className="grid gap-2" onSubmit={e=>{e.preventDefault();void submit();}}>
    <select className={field} aria-label="处置方式" value={action} onChange={e=>change({action:e.target.value as CaseAction['action']})}>
      {Object.entries(actions).map(([id,label])=><option key={id} value={id}>{label}</option>)}
    </select>
    {action==='merge' && <input required className={field} aria-label="目标事项" placeholder="目标事项 ID" value={target} onChange={e=>change({target:e.target.value})}/>}
    {action==='assign_domain_owner' && <><input required className={field} aria-label="业务域" placeholder="业务域" value={domain} onChange={e=>change({domain:e.target.value})}/>
      <input required className={field} aria-label="负责人" placeholder="负责人 ID" value={owner} onChange={e=>change({owner:e.target.value})}/></>}
    <textarea className={field} maxLength={512} aria-label="处置理由" placeholder="处置理由" value={reason} onChange={e=>change({reason:e.target.value})}/>
    <button type="button" disabled={busy} onClick={reset}>重置处置</button>
    {error && <p role="alert">{error}</p>}<button className="wb-btn wb-btn-primary" disabled={busy}>确认处置</button>
  </form>;
}

export const isVerifiableSource = (s: Record<string, unknown>) =>
  typeof s.requires_personal_verification === 'boolean' ? s.requires_personal_verification : s.source_channel === 'correction';

type Resolve=(op:ResolutionOp | ResolutionOp[])=>void;
function Resolutions({detail,resolve,data,draft,change,reset}:Editor & {detail:Detail;resolve:Resolve;data?:EvolutionCase}) {
  const {note,conclusions}=draft;
  const sources=detail.revision_sources?.filter(s=>isVerifiableSource(s) && s.source_id) ?? [];
  const verification=sources.some(s=>s.source_channel==='gaps')?'个人核验':'纠错核验';
  const ids=[...new Set(sources.map(s=>String(s.source_id)))];
  const staged=Object.keys(conclusions).length>0;
  const complete=ids.length>0 && ids.every(id=>Object.hasOwn(conclusions,id));
  function verify(){
    if(!complete) return;
    const ops:ResolutionOp[]=[...new Set(ids.map(id=>conclusions[id]))].map(conclusion=>({
      op:'verify_correction',conclusion,source_refs:ids.filter(id=>conclusions[id]===conclusion),
    }));
    if(note.trim()) ops.push({op:'record_rationale',rationale:rationale('')});
    resolve(ops);
  }
  const rationale=(choice:string)=>[detail.decision_rationale,choice,note.trim()].filter(Boolean).join('\n');
  const record=(choice:string)=>resolve({op:'record_rationale',rationale:rationale(choice)});
  return <div className="grid gap-2">
    <textarea className={field} aria-label="裁决说明" placeholder="适用范围、补证要求或核验说明" value={note} onChange={e=>change({note:e.target.value})}/>
    <fieldset disabled={staged} className="grid min-w-0 gap-2">
    {detail.conflicts?.filter(c=>c.conflict_id && c.status!=='resolved').map(c=><div key={String(c.conflict_id)}>
      {(['side_a','side_b'] as const).map(side=>{
        const claim=String(object(c[side]).claim ?? '');
        return <button key={side} className={field} onClick={()=>resolve({op:'resolve_conflict',conflict_id:String(c.conflict_id),chosen_side:side,resolution_rationale:rationale(claim || side)})}>
          {claim.includes('排除')?'采用排除口径':'采用'+(side==='side_a'?'甲':'乙')+'方'} · {claim}</button>;
      })}
    </div>)}
    <button className={field} onClick={()=>record('拆分适用范围')}>拆分适用范围</button>
    <button className={field} onClick={()=>record('继续补证')}>继续补证</button>
    {detail.pending_items?.filter(p=>p.item_id && !['QUARANTINED','RESOLVED'].includes(String(p.status)) && !('depends_on_metrics' in p) && !/join:|JOIN|关联证明/i.test(`${p.target_ref} ${p.description}`)).map(p=>
      <button key={String(p.item_id)} className={field} disabled={!note.trim()} onClick={()=>resolve({op:'resolve_pending',item_id:String(p.item_id),resolution_note:note.trim()})}>核实 · {String(p.description)}</button>)}
    {detail.ambiguous_candidates?.map(p=>Array.isArray(p.candidates) && p.candidates.map(id=><button key={`${p.item_id}:${id}`} className={field} onClick={()=>resolve({op:'select_candidate',item_id:String(p.item_id),candidate_id:String(id)})}>选择 {String(id)}</button>))}
    </fieldset>
    {staged && <small>请先提交全部{verification}或重置裁决。</small>}
    {sources.map(s=>{
      const id=String(s.source_id);
      const claim=data?.claim_groups.find(group=>group.signal_ids.some(signal=>signal===s.signal_id))?.claim;
      const summary=data?.signals.find(signal=>signal.signal_id===s.signal_id)?.summary;
      const kind=s.source_channel==='gaps'?'主动补充':'纠错';
      return <label key={id}>{[`${kind} ${id}`,claim,summary].filter(Boolean).join(' · ')}
      <select className={field} value={conclusions[id] ?? ''} onChange={e=>change({conclusions:{...conclusions,[id]:e.target.value as SideDraft['conclusions'][string]}})}>
        <option disabled value="">核验结论</option><option value="accepted">采纳</option><option value="partially_accepted">部分采纳</option><option value="rejected">不采纳</option><option value="unrelated">无关</option>
      </select></label>;})}
    {!!ids.length && <button className={field} disabled={!complete} onClick={verify}>提交全部{verification}</button>}
    <button className={field} onClick={reset}>重置裁决</button>
  </div>;
}

export function ClaimGroupsBar({row,detail,projectId,disabled,resolve,denied,done,staleDraft,restoreStale,discardStale,...editor}:Editor & {
  row?:InboxRow;detail:Detail|null;projectId:string;disabled:boolean;resolve:Resolve;denied:(result:ApiResult<unknown>)=>void;done:()=>void;
  staleDraft?:SideDraft;restoreStale?:()=>void;discardStale?:()=>void;
}) {
  const [data,setData]=useState<EvolutionCase>();
  const [error,setError]=useState('');
  const [open,setOpen]=useState(false);
  const [narrow,setNarrow]=useState(()=>window.innerWidth<=1120);
  const caseId=row?.case_id;
  useEffect(()=>{
    const resize=()=>{setNarrow(window.innerWidth<=1120);if(window.innerWidth>1120) setOpen(false);};
    window.addEventListener('resize',resize);return ()=>window.removeEventListener('resize',resize);
  },[]);
  useEffect(()=>{
    if(!caseId) return;
    const controller=new AbortController();
    void getEvolutionCase(projectId,caseId,controller.signal).then(result=>{
      if(controller.signal.aborted) return;
      if([401,403].includes(result.httpStatus)) return denied(result);
      if(!result.ok || result.data?.case_id!==caseId || result.data.proposal_id!==row.proposal_id || result.data.generation!==row.generation)
        return setError(`事项已变化或无法读取，请刷新列表。${result.requestId ?? ''}`);
      setData(result.data);
    });
    return ()=>controller.abort();
  },[caseId,row?.generation,row?.proposal_id,projectId,denied]);
  const content=<section className="min-w-0 space-y-3 text-sm [overflow-wrap:anywhere]">
    <h3 className="font-semibold">立场与证据</h3>
    {error && <p role="alert">{error}</p>}
    {staleDraft && <div role="alert" className="space-y-2 rounded-lg bg-[var(--tint)] p-2 text-xs">
      <p>事项版本或修订已更新，已保留旧版右栏草稿。请核对差异并恢复或舍弃。</p>
      <details><summary className="cursor-pointer">核对旧版右栏草稿</summary>
        <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-all">{JSON.stringify(staleDraft,null,2)}</pre>
      </details>
      <div className="flex flex-wrap gap-2">
        {restoreStale && <button type="button" className={field} onClick={restoreStale}>恢复到当前版本</button>}
        {discardStale && <button type="button" className={field} onClick={discardStale}>舍弃旧版右栏草稿</button>}
      </div>
    </div>}
    {data?.claim_groups.map((group,i)=><article key={i} className="border-l-2 border-[var(--accent)] pl-2">
      <p>{group.claim}</p><small>独立 {group.unique_reporters} 人 · 触发 {group.trigger_count} 次</small>
      {group.authority_signal_ids.map(id=><p className="mt-1 bg-[var(--tint)] p-2" key={id}>权威制度 · {data.signals.find(s=>s.signal_id===id)?.summary ?? id}</p>)}
      {group.signal_ids.filter(id=>!group.authority_signal_ids.includes(id)).map(id=><p key={id}>普通意见 · {data.signals.find(s=>s.signal_id===id)?.summary ?? id}</p>)}
    </article>)}
    {detail?.evidence_items?.map((e,i)=><p key={i}>{String(e.target_ref ?? '')} · {String(e.excerpt ?? '')}</p>)}
    {!caseId && !detail?.evidence_items?.length && <p>暂无立场或证据摘录</p>}
    <fieldset disabled={disabled || !!staleDraft} className="min-w-0">
      {data && !data.proposal_id && <CaseForm {...editor} projectId={projectId} data={data} denied={denied} done={done}/>}
      {detail?.status==='pending_review' && (!caseId || data) && <Resolutions {...editor} data={data} detail={detail} resolve={resolve}/>}
    </fieldset>
  </section>;
  if(!narrow || !row?.proposal_id && row?.case_id) return content;
  return <><button className="wb-btn wb-btn-border" onClick={()=>setOpen(true)}>查看立场与证据</button>
    <AccessibleModal open={open} title="事项依据" maxWidthClass="ml-auto max-w-md" onClose={()=>setOpen(false)}>{content}</AccessibleModal></>;
}
