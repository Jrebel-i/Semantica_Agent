import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect,useState} from 'react';
import {apiRequest} from '../lib/apiClient';
import {AccessibleModal} from './AccessibleModal';
import {confirmDiscardEvidenceDrafts} from './MigrationEvidence';
import {MigrationRun,MigrationSummary} from './MigrationRun';
import {Pager,phase} from './MigrationProgress';
import {useMigration,type Access,type Schema} from './useMigration';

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

function ReviewPage({access,proposal,revision}:{access:Access;proposal:string;revision:number}){
  const [execution,setExecution]=useState('');
  const [page,setPage]=useState(1);
  const [data,setData]=useState<Schema['SynthesisEvidencePage']>();
  const [stale,setStale]=useState(false);
  const {request,busy,error}=useMigration(access);
  const url=`/api/v1/distillation/${encodeURIComponent(access.projectId)}/synthesis-reviews/${encodeURIComponent(proposal)}?expected_revision=${revision}&page=${page}`;
  async function refresh(){
    setData(undefined);
    setStale(false);
    const result=await request(async signal=>{
      const response=await apiRequest<Schema['SynthesisEvidencePage']>(url,{signal,cache:'no-store'});
      if(!signal.aborted && response.httpStatus===409 && response.code==='A_EVIDENCE_STALE') setStale(true);
      return response;
    });
    if(result) setData(result);
  }
  useEffect(()=>{void refresh();},[url]);
  if(stale) return <Notice tone="warning">
    <p>基准快照已过期，请在业务文档的「迁移任务」中找到原执行，用最新版重新分析后再核对证据。</p>
    <a className="mr-3 underline" href={`/p/${encodeURIComponent(access.projectId)}/knowledge/documents`}>前往业务文档</a>
    <Button onClick={refresh}>重新核对证据</Button>
  </Notice>;
  if(data && (data.version!==revision || data.runs?.some(r=>r.project_id!==access.projectId || r.proposal_id!==proposal || r.revision!==revision))) return <Notice tone="danger">提案或修订已变化，请重新核对。</Notice>;
  return <>
    <p>迁移完成后仍需审校、验证绑定并发布，才能按获准口径取数。</p>
    {busy && <Notice>正在核对迁移依据…</Notice>}
    {error && <Notice tone="danger">{error} <Button onClick={refresh}>重试</Button></Notice>}
    {data && <Button disabled={busy} onClick={refresh}>刷新证据与预算</Button>}
    {data?.total===0 && !data.runs?.length && <p>未关联跨篇执行，可从「跨篇归并」选择术语。</p>}
    {data?.runs?.map(run=><section key={run.synthesis_run_id} className="space-y-2 text-sm">
      <h4>{run.target} · {phase(run)} · 补证预算与续扫进度</h4>
      <MigrationSummary run={run}/>
      <Button className="max-w-full whitespace-normal text-left [overflow-wrap:anywhere]" onClick={()=>setExecution(run.synthesis_run_id)}>查看{run.target}的执行详情</Button>
    </section>)}
    <AccessibleModal open={!!execution} title="跨篇执行详情" onClose={()=>{
      if(!confirmDiscardEvidenceDrafts('当前有未保存的排除理由草稿，关闭弹窗将放弃未保存内容，继续吗？',access.projectId,execution)) return;
      setExecution('');
      refresh();
    }} maxWidthClass="max-w-3xl">
      {execution && <MigrationRun key={execution} access={access} id={execution} onChange={setExecution}/>}
    </AccessibleModal>
    <div className="grid gap-3 grid-cols-2">
      {data?.items.map((item,i)=><section key={item.fingerprint+i} className="min-w-0 rounded-lg border border-[var(--line)] p-3 [overflow-wrap:anywhere]">
        <h4>{item.anchor.doc_id} · {item.anchor.version_id} · {item.anchor.section_id} · 第 {item.anchor.start_line}–{item.anchor.end_line} 行</h4>
        {item.status==='EXCLUDED'?<p>已排除 · {item.reason}</p>:item.rules.length?<StatementRoutes item={item} projectId={access.projectId}/>:<p>待核实 · {item.reason}</p>}
      </section>)}
    </div>
    <Pager page={page} pages={data?.total_pages ?? 0} change={setPage}/>
  </>;
}
