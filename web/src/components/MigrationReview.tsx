import {useState} from 'react';
import {Pager} from './MigrationProgress';
import {field,useMigrationPage,type Access,type Schema} from './useMigration';

const labels:Record<string,string>={
  topic:'专题段落',process:'背景与流程',concept:'本体概念',rule:'业务规则',scenario:'业务场景',
  metric_candidate:'公式候选',metric:'正式指标候选',unassigned:'待归属本体',
  pending_metrics:'待绑定，不能取数',reference:'仅引用',skip:'确认跳过 · 无需生成资产',
  reuse:'复用既有定义',conflict:'待审冲突',
};
type Evidence=Schema['SynthesisEvidenceItem'];
export function StatementRoutes({item,projectId}:{item:Evidence;projectId:string}){
  return <div className="space-y-2 text-sm [overflow-wrap:anywhere]">
    {item.rules.map(link=><section key={link.fingerprint} className="space-y-1">
      <strong>{link.conflict_quote?'业务分歧':link.destination?labels[link.destination]:'待核对'}</strong>
      {link.target_ref && <p>{link.target_ref}</p>}
      {link.paragraph && <p>专题段落 · {link.paragraph}</p>}
      {link.scope && <p>适用范围 · {link.scope}　{link.effective_from || '起始不限'} 至 {link.effective_to || '截止不限'}</p>}
      {link.conflict_quote && <blockquote className="whitespace-pre-wrap bg-[var(--tint)] p-2">{link.conflict_quote}</blockquote>}
      {link.alternatives?.map(a=><div key={a.ref} className="rounded border border-[var(--line)] p-2">
        <p>已发布 · {a.path} · {a.ref}</p><blockquote>{a.definition}</blockquote>
      </div>)}
      <p>{link.reason}</p>
      {link.proposal_id && <a className="underline" href={'/p/'+encodeURIComponent(projectId)+'/distillation/all?proposal='+encodeURIComponent(link.proposal_id)}>核对待归属提案</a>}
    </section>)}
  </div>;
}

export function MigrationReview({access,proposal,revision}:{access:Access;proposal:string;revision:number}){
  const [open,setOpen]=useState(false);
  return <section className="space-y-2">
    <button className={field} aria-expanded={open} onClick={()=>setOpen(!open)}>核对迁移去向与出处</button>
    {open && <ReviewPage access={access} proposal={proposal} revision={revision}/>}
  </section>;
}
function ReviewPage({access,proposal,revision}:{access:Access;proposal:string;revision:number}){
  const [page,setPage]=useState(1);
  const {data,busy,error,refresh}=useMigrationPage<Evidence>(access,'reviews/'+encodeURIComponent(proposal)+'?expected_revision='+revision+'&page='+page);
  return <>
    <p>迁移完成后仍需审校、验证绑定并发布，才能按获准口径取数。</p>
    {busy && <p role="status">正在核对迁移依据…</p>}
    {error && <p role="alert">{error} <button className={field} onClick={refresh}>重试</button></p>}
    <div className="grid gap-3 md:grid-cols-2">
      {data?.items.map((item,i)=><article key={item.fingerprint+i} className="min-w-0 rounded-lg border border-[var(--line)] p-3 [overflow-wrap:anywhere]">
        <h4>{item.anchor.doc_id} · {item.anchor.version_id} · {item.anchor.section_id} · 第 {item.anchor.start_line}–{item.anchor.end_line} 行</h4>
        {item.status==='EXCLUDED'?<p>已排除 · {item.reason}</p>:<StatementRoutes item={item} projectId={access.projectId}/>}
      </article>)}
    </div>
    <Pager page={page} pages={data?.total_pages ?? 0} change={setPage}/>
  </>;
}
