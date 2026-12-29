import { Button } from './ui/Button';
import { isVerifiableSource } from '../lib/reviewGates';
import { useEffect, useId, useRef, useState } from 'react';
import { CASE_ACTION_LABELS, SOURCE_KIND_LABELS, VERDICT_OPTIONS, labelOf } from '../lib/reviewLabels';
import { ReviewMarkdownView } from './ReviewMarkdownView';
import { StatusBadge } from './ui/StatusBadge';
import { actOnEvolutionCase, getEvolutionCase, type CaseAction, type DistillationProposalDetail as Detail, type EvolutionCase, type InboxRow, type ResolutionOp } from '../lib/distillationApi';
import type { ApiResult } from '../lib/apiClient';
import { field, type SideDraft } from './ReviewBatch';
import { AccessibleModal } from './AccessibleModal';
import { object } from './semanticBrowser';

const secondary = 'min-w-0 whitespace-normal';
type Editor={draft:SideDraft;change:(patch:Partial<SideDraft>)=>void;reset:()=>void};
function CaseForm({data,projectId,denied,done,draft,change,reset,focusedFeedback}:Editor & {focusedFeedback?:boolean;data:EvolutionCase;projectId:string;denied:(result:ApiResult<unknown>)=>void;done:()=>void}) {
  const {action,reason,target,owner,domain}=draft;
  const needsChoice = focusedFeedback && action==='supplement';
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const controller=useRef<AbortController|null>(null);
  useEffect(()=>()=>controller.current?.abort(),[]);
  async function submit(){
    if(!data.case_id || !data.generation || busy || needsChoice) return;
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
    <select className={field} aria-label="处置方式" required value={needsChoice ? "" : action} onChange={e=>change({action:e.target.value as CaseAction['action']})}>
      {focusedFeedback && <option value="" disabled>其他处理方式</option>}
      {Object.entries(CASE_ACTION_LABELS).filter(([id])=>!focusedFeedback || id!=='supplement').map(([id,label])=><option key={id} value={id}>{label}</option>)}
    </select>
    {action==='merge' && <input required className={field} aria-label="目标事项" placeholder="目标事项 ID" value={target} onChange={e=>change({target:e.target.value})}/>}
    {action==='assign_domain_owner' && <><input required className={field} aria-label="业务域" placeholder="业务域" value={domain} onChange={e=>change({domain:e.target.value})}/>
      <input required className={field} aria-label="负责人" placeholder="负责人 ID" value={owner} onChange={e=>change({owner:e.target.value})}/></>}
    <textarea className={field} maxLength={512} aria-label="处置理由" placeholder="处置理由" value={reason} onChange={e=>change({reason:e.target.value})}/>
    {error && <p role="alert">{error}</p>}
    <div className="flex flex-wrap gap-2">
      <Button type="submit" variant="primary" disabled={busy || needsChoice}>确认处置</Button>
      <Button variant="ghost" type="button" disabled={busy} onClick={reset}>重置处置</Button>
    </div>
  </form>;
}

const excerptLabels: Record<string, string> = {
  name: '名称', name_cn: '中文名称', display_name: '显示名称', title: '标题', description: '业务说明',
  question: '问题', reason: '原因', expected_definition: '期望定义', definition: '定义', summary: '摘要',
  formula: '业务公式', sql: 'SQL', dataset: '所属数据集', scope: '适用范围', effective_from: '生效日期', effective_to: '截止日期',
};
function EvidenceExcerpt({ excerpt }: { excerpt: unknown }) {
  if (excerpt == null || excerpt === '') return null;
  const text = typeof excerpt === 'string' ? excerpt : JSON.stringify(excerpt, null, 2);
  let value = excerpt;
  if (typeof excerpt === 'string' && /^\s*(?:\{|\[)/.test(text)) {
    try { value = JSON.parse(text); } catch { /* 截断的摘录按原文展示。 */ }
  }
  if (!value || typeof value !== 'object') return <ReviewMarkdownView compact text={text}/>;
  const fields = Object.entries(object(value)).filter(([key, item]) =>
    (Object.hasOwn(excerptLabels, key) || /\p{Script=Han}/u.test(key)) &&
    (typeof item === 'string' || typeof item === 'number') && item !== '');
  return <>
    {fields.length > 0 && <dl className="space-y-1">
      {fields.map(([key, item]) => <div key={key}>
        <dt className="text-xs text-[var(--muted)]">{excerptLabels[key] ?? key}</dt>
        <dd className="whitespace-pre-wrap">{String(item)}</dd>
      </div>)}
    </dl>}
    <details><summary className="cursor-pointer text-xs text-[var(--accent)]">查看原始结构</summary>
      <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-all text-xs">{text}</pre>
    </details>
  </>;
}

type Resolve=(op:ResolutionOp | ResolutionOp[])=>void;
type Sources = Map<string, Record<string, unknown>>;
function Resolutions({detail,resolve,data,draft,change,reset,sources}:Editor & {detail:Detail;resolve:Resolve;data?:EvolutionCase;sources:Sources}) {
  const {note,conclusions}=draft;
  const radioGroup = useId();
  const verification=[...sources.values()].some(s=>s.source_channel==='gaps')?'个人核验':'纠错核验';
  const ids=[...sources.keys()];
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
    {detail.conflicts?.filter(c=>c.conflict_id && c.status!=='resolved').map(c=><div className="grid gap-1 rounded-lg bg-[var(--paper)] p-2" key={String(c.conflict_id)}>
      {(['side_a','side_b'] as const).map(side=>{
        const claim=String(object(c[side]).claim ?? '');
        return <Button key={side} className={secondary} onClick={()=>resolve({op:'resolve_conflict',conflict_id:String(c.conflict_id),chosen_side:side,resolution_rationale:rationale(claim || side)})}>
          {claim.includes('排除')?'采用排除口径':'采用'+(side==='side_a'?'甲':'乙')+'方'} · {claim}</Button>;
      })}
    </div>)}
    <div className="flex flex-wrap gap-1">
      <Button variant="ghost" className="px-2 text-[var(--accent)]" onClick={()=>record('拆分适用范围')}>记录拆分建议</Button>
      <Button variant="ghost" className="px-2 text-[var(--accent)]" onClick={()=>record('继续补证')}>记录补证要求</Button>
    </div>
    {detail.pending_items?.filter(p=>p.item_id && !['QUARANTINED','RESOLVED'].includes(String(p.status)) && !('depends_on_metrics' in p) && !/join:|JOIN|关联证明/i.test(`${p.target_ref} ${p.description}`)).map(p=>
      <Button key={String(p.item_id)} className={secondary} disabled={!note.trim()} onClick={()=>resolve({op:'resolve_pending',item_id:String(p.item_id),resolution_note:note.trim()})}>核实 · {String(p.description)}</Button>)}
    {detail.ambiguous_candidates?.map(p=>Array.isArray(p.candidates) && p.candidates.map(id=><Button key={`${p.item_id}:${id}`} className={secondary} onClick={()=>resolve({op:'select_candidate',item_id:String(p.item_id),candidate_id:String(id)})}>选择 {String(id)}</Button>))}
    </fieldset>
    {staged && <small>请先提交全部{verification}或重置裁决。</small>}
    {[...sources].map(([id, s], index) => {
      const claim=data?.claim_groups.find(group=>group.signal_ids.some(signal=>signal===s.signal_id))?.claim;
      const summary=data?.signals.find(signal=>signal.signal_id===s.signal_id)?.summary;
      const sourceKind=typeof s.source_kind==='string' && s.source_kind ? labelOf(SOURCE_KIND_LABELS, s.source_kind, '') : '';
      const kind=sourceKind || (s.source_channel==='gaps'?'主动补充':'纠错');
      return <fieldset key={id} data-testid={`verify-source-${id}`} data-source-id={id}
        className="min-w-0 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3">
        <legend className="max-w-full px-1 font-medium">{[`${kind} #${index+1}`,claim,summary].filter(Boolean).join(' · ')}</legend>
        <div className="grid grid-cols-2 gap-2">
          {VERDICT_OPTIONS.map(({value,label}) => <label className="wb-verdict-pill" key={value}>
            <input type="radio" name={`${radioGroup}-${id}`} value={value} checked={conclusions[id]===value}
              onChange={()=>change({conclusions:{...conclusions,[id]:value}})}/>
            {label}
          </label>)}
        </div>
        {!claim && !summary && <details className="mt-2 text-xs text-[var(--muted)]">
          <summary className="cursor-pointer">来源溯源</summary>
          <span className="font-mono">{id}</span>
        </details>}
      </fieldset>;
    })}
    <div className="flex flex-wrap gap-1">
      {!!ids.length && <Button className="grow" variant="primary" disabled={!complete} onClick={verify}>提交全部{verification}</Button>}
      <Button variant="ghost" onClick={reset}>重置裁决</Button>
    </div>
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
  const sources: Sources = new Map();
  if (detail?.status === 'pending_review') {
    for (const source of detail.revision_sources ?? []) {
      if (source.source_id && isVerifiableSource(source)) sources.set(String(source.source_id), source);
    }
  }
  const verified = [...sources.keys()].filter(id => Object.hasOwn(editor.draft.conclusions, id)).length;
  const content=<section className="min-w-0 space-y-3 text-sm [overflow-wrap:anywhere]">
    <h3 className="font-semibold">立场与证据</h3>
    {sources.size > 0 && <label className="grid gap-1 text-xs font-medium text-[var(--accent)]">
      核验进度 {verified} / {sources.size}
      <progress className="h-1.5 w-full overflow-hidden rounded-full accent-[var(--accent)]" value={verified} max={sources.size}/>
    </label>}
    {error && <p role="alert">{error}</p>}
    {staleDraft && <div role="alert" className="space-y-2 rounded-lg bg-[var(--tint)] p-2 text-xs">
      <p>事项版本或修订已更新，已保留旧版右栏草稿。请核对差异并恢复或舍弃。</p>
      <details><summary className="cursor-pointer">核对旧版右栏草稿</summary>
        <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-all">{JSON.stringify(staleDraft,null,2)}</pre>
      </details>
      <div className="flex flex-wrap gap-2">
        {restoreStale && <Button type="button" className={secondary} onClick={restoreStale}>恢复到当前版本</Button>}
        {discardStale && <Button type="button" variant="danger" onClick={discardStale}>舍弃旧版右栏草稿</Button>}
      </div>
    </div>}
    {data?.claim_groups.map((group,i)=><section key={i} className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3">
      <p className="font-semibold">{group.claim}</p>
      <small className="text-[var(--muted)]">独立 {group.unique_reporters} 人 · 触发 {group.trigger_count} 次</small>
      {group.authority_signal_ids.map(id=><div className="rounded-lg border-l-4 border-[var(--accent)] bg-[var(--tint2)] p-2" key={id}>
        <StatusBadge tone="green">制度依据</StatusBadge>
        <p className="mt-1 font-medium">权威制度 · {data.signals.find(s=>s.signal_id===id)?.summary ?? '暂无摘要'}</p>
      </div>)}
      {group.signal_ids.filter(id=>!group.authority_signal_ids.includes(id)).map(id=><p className="border-t border-[var(--line)] pt-2 text-[var(--sub)]" key={id}>普通意见 · {data.signals.find(s=>s.signal_id===id)?.summary ?? '暂无摘要'}</p>)}
    </section>)}
    {detail?.evidence_items?.map((e,i)=><blockquote key={i} className="min-w-0 space-y-2 rounded-lg bg-[var(--rail)] p-3">
      <p className="text-xs text-[var(--muted)]">{String(e.target_ref || '证据摘录')}</p>
      <EvidenceExcerpt excerpt={e.excerpt}/>
    </blockquote>)}
    {!caseId && !detail?.evidence_items?.length && <p>暂无立场或证据摘录</p>}
    <fieldset disabled={disabled || !!staleDraft} className="min-w-0">
      {data && !data.proposal_id && <CaseForm {...editor} focusedFeedback={row?.work_kind==="feedback"} projectId={projectId} data={data} denied={denied} done={done}/>}
      {detail?.status==='pending_review' && (!caseId || data) && <Resolutions {...editor} sources={sources} data={data} detail={detail} resolve={resolve}/>}
    </fieldset>
  </section>;
  if(!narrow || !row?.proposal_id && row?.case_id) return content;
  return <><Button onClick={()=>setOpen(true)}>查看立场与证据
    {sources.size > 0 && <StatusBadge tone="green">核验 {verified} / {sources.size}</StatusBadge>}
  </Button>
    <AccessibleModal open={open} title="事项依据" maxWidthClass="ml-auto max-w-md" onClose={()=>setOpen(false)}>{content}</AccessibleModal></>;
}
