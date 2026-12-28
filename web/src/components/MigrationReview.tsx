import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useState} from 'react';
import {AccessibleModal} from './AccessibleModal';
import {confirmDiscardEvidenceDrafts} from './MigrationEvidence';
import {MigrationRun} from './MigrationRun';
import {Pager,phase,RunProgress} from './MigrationProgress';
import {useMigrationPage,type Access,type Schema} from './useMigration';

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
    <Button aria-expanded={open} onClick={()=>setOpen(!open)}>核对迁移去向与出处</Button>
    {open && <ReviewPage key={JSON.stringify([access.projectId,proposal,revision])} access={access} proposal={proposal} revision={revision}/>}
  </section>;
}
function nextStep(run:Schema['SynthesisRunDetail']){
  const reason=run.blocker ?? '';
  if(reason.startsWith('业务分歧') || run.coverage.by_status.CONFLICTED)
    return '先核对双方出处和适用范围，消解分歧后重新分析。';
  if(reason.includes('人工稿')) return '先核对人工稿与候选文件的差异，保存修订后重新分析。';
  if(run.uncertain_batches || run.unconfirmed_request_ids?.length) return '先核对未确认的请求回执，避免重复计费。';
  if(/续扫|额度|预算/.test(reason) || (run.coverage.by_status.PENDING && run.available_actions?.includes('resume')))
    return '核对剩余出处和可用额度后继续原任务。';
  return '请在执行详情中核对阻断原因和可用操作。';
}

function ReviewPage({access,proposal,revision}:{access:Access;proposal:string;revision:number}){
  const [execution,setExecution]=useState('');
  const [page,setPage]=useState(1);
  const {data,busy,error,refresh}=useMigrationPage<Evidence,Schema['SynthesisEvidencePage']>(access,'reviews/'+encodeURIComponent(proposal)+'?expected_revision='+revision+'&page='+page);
  if(data && (data.version!==revision || data.runs?.some(r=>r.project_id!==access.projectId || r.proposal_id!==proposal || r.revision!==revision))) return <Notice tone="danger">提案或修订已变化，请重新核对。</Notice>;
  return <>
    <p>迁移完成后仍需审校、验证绑定并发布，才能按获准口径取数。</p>
    {busy && <Notice>正在核对迁移依据…</Notice>}
    {error && <Notice tone="danger">{error} <Button onClick={refresh}>重试</Button></Notice>}
    {data && <Button disabled={busy} onClick={refresh}>刷新证据与预算</Button>}
    {data?.total===0 && !data.runs?.length && <p>未关联跨篇执行，可从「跨篇归并」选择术语。</p>}
    {data?.runs?.map(run=><section key={run.synthesis_run_id} className="space-y-2 text-sm">
      <h4>{run.target} · {phase(run)} · 补证预算与续扫进度</h4>
      <RunProgress run={run}/>
      {run.phase==='blocked' && <p>{nextStep(run)}</p>}
      <Button className="max-w-full whitespace-normal text-left [overflow-wrap:anywhere]" onClick={()=>setExecution(run.synthesis_run_id)}>查看{run.target}的执行详情</Button>
    </section>)}
    <AccessibleModal open={!!execution} title="跨篇执行详情" onClose={()=>{
      if(!confirmDiscardEvidenceDrafts('当前有未保存的排除理由草稿，关闭弹窗将放弃未保存内容，继续吗？',access.projectId,execution)) return;
      setExecution('');
      refresh();
    }} maxWidthClass="max-w-3xl">
      {execution && <MigrationRun key={execution} access={access} id={execution} onChange={setExecution}/>}
    </AccessibleModal>
    <div className="grid gap-3 md:grid-cols-2">
      {data?.items.map((item,i)=><section key={item.fingerprint+i} className="min-w-0 rounded-lg border border-[var(--line)] p-3 [overflow-wrap:anywhere]">
        <h4>{item.anchor.doc_id} · {item.anchor.version_id} · {item.anchor.section_id} · 第 {item.anchor.start_line}–{item.anchor.end_line} 行</h4>
        {item.status==='EXCLUDED'?<p>已排除 · {item.reason}</p>:item.rules.length?<StatementRoutes item={item} projectId={access.projectId}/>:<p>待核实 · {item.reason}</p>}
      </section>)}
    </div>
    <Pager page={page} pages={data?.total_pages ?? 0} change={setPage}/>
  </>;
}
