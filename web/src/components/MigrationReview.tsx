import {operationText} from './operationLabels';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect,useId,useMemo,useState} from 'react';
import {migrationLocations} from './migrationLocations';
import type {ProposalFileSnapshot} from '../lib/distillationApi';
import {MappingChain,MappingStatus,TopicAndFilters,type RouteContext} from './MigrationRoutes';
import {apiRequest} from '../lib/apiClient';
import {AccessibleModal} from './AccessibleModal';
import {confirmDiscardEvidenceDrafts} from './MigrationEvidence';
import {MigrationRun,MigrationSummary} from './MigrationRun';
import {Pager,phase,destinationLabel} from './MigrationProgress';
import {useMigration,type Access,type Schema} from './useMigration';

type Evidence=Schema['SynthesisEvidenceItem'];
function RouteReferences({label,values,shown=[]}:{label:string;values?:string[];shown?:string[]}){
  if (!Array.isArray(values)) return null;
  const refs = Array.from(new Set(values.filter((ref):ref is string=>typeof ref==='string' && !!ref.trim())));
  if (!refs.length) return null;
  return <div>
    <p>{label} {refs.length} 项</p>
    <ul className="space-y-1 text-xs text-[var(--sub)]">
      {refs.filter(ref=>!shown.includes(ref)).map(ref=><li key={ref}><code>{operationText(ref)}</code></li>)}
    </ul>
  </div>;
}

type Files={files?:ProposalFileSnapshot[];onSelectFile?:(path:string)=>void};
type ReviewProps=Files & {access:Access;proposal:string;revision:number};
export function StatementRoutes({item,projectId,files,onSelectFile,locations=migrationLocations(files)}:Files & {item:Evidence;projectId:string;locations?:RouteContext['locations']}){
  return <div className="min-w-0 space-y-3 divide-y divide-[var(--line)] text-sm tabular-nums [overflow-wrap:anywhere]">
    {item.rules.map(link=><Statement key={link.fingerprint} link={link} projectId={projectId} locations={locations} onSelectFile={onSelectFile}/>)}
  </div>;
}

function Statement({link,projectId,...context}:RouteContext & {link:Schema['SynthesisRuleLink'];projectId:string}) {
  const verified=link.mapping_status==='bound' || link.mapping_status==='reused';
  const anchor=useId();
  const name=link.target_display_name ?? link.display_name;
  const bindings=link.mapping_details?.map(mapping=>mapping.binding_ref);
  return <section className="min-w-0 space-y-2 pt-2">
      <header className="flex flex-wrap items-center gap-2">
        {name && <strong>{operationText(name)}</strong>}
        <MappingStatus status={link.mapping_status}/>
        <span className="font-medium">{link.conflict_quote?'业务分歧':destinationLabel(link.destination)}</span>
      </header>
      {link.target_ref && <p className="text-xs text-[var(--sub)]"><code>{operationText(link.target_ref)}</code></p>}
      <RouteReferences label={verified?'已核验映射':'历史映射引用'} values={link.mapping_refs?.length ? link.mapping_refs : bindings} shown={bindings}/>
      {link.mapping_details?.map(mapping=><MappingChain key={mapping.binding_ref} mapping={mapping} name={name}/>)}
      <TopicAndFilters link={link} anchor={anchor} {...context}/>
      <RouteReferences label="专题引用方" values={link.topic_owners}/>
      {(link.scope || link.effective_from || link.effective_to) && <p>适用范围 · {link.scope || '未记录'}　{link.effective_from || '起始不限'} 至 {link.effective_to || '截止不限'}</p>}
      {(link.conflict_quote || !!link.alternatives?.length) && <div className="grid min-w-0 grid-cols-2 gap-2">
      {link.conflict_quote && <blockquote className="whitespace-pre-wrap bg-[var(--tint)] p-2">{link.conflict_quote}</blockquote>}
      {link.alternatives?.map(a=><div key={a.ref} className="rounded border border-[var(--line)] p-2">
        <p>已发布 · {a.path} · {a.ref}</p><blockquote>{a.definition}</blockquote>
      </div>)}
      </div>}
      {link.reason!==link.topic_details?.write_reason && <p>{operationText(link.reason)}</p>}
      {link.proposal_id && <a className="underline" href={'/p/'+encodeURIComponent(projectId)+'/distillation/all?proposal='+encodeURIComponent(link.proposal_id)}>{link.destination==='unassigned'?'核对待归属提案':'核对关联提案'}</a>}
    </section>;
}

export function MigrationReview({access,proposal,revision,...files}:ReviewProps){
  const [open,setOpen]=useState(false);
  return <section className="min-w-0 space-y-2 [overflow-wrap:anywhere]">
    <Button aria-expanded={open} onClick={()=>setOpen(!open)}>核对迁移去向与出处</Button>
    {open && <ReviewPage key={JSON.stringify([access.projectId,proposal,revision])} access={access} proposal={proposal} revision={revision} {...files}/>}
  </section>;
}

function ReviewPage({access,proposal,revision,files,onSelectFile}:ReviewProps){
  const locations=useMemo(()=>migrationLocations(files),[files]);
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
    <div className="grid min-w-0 grid-cols-2 gap-3 tabular-nums">
      {data?.items.map((item,i)=><section key={item.fingerprint+i} className={`min-w-0 rounded-lg border border-[var(--line)] p-3 [overflow-wrap:anywhere] ${item.rules.some(rule=>rule.filter_facts?.length || rule.mapping_details?.length || rule.conflict_quote)?'col-span-2':''}`}>
        <h4>{item.anchor.doc_id} · {item.anchor.version_id} · {item.anchor.section_id} · 第 {item.anchor.start_line}–{item.anchor.end_line} 行</h4>
        {item.status==='EXCLUDED'?<p>已排除 · {item.reason}</p>:item.rules.length?<StatementRoutes item={item} projectId={access.projectId} locations={locations} onSelectFile={onSelectFile}/>:<p>待核实 · {item.reason}</p>}
      </section>)}
    </div>
    <Pager page={page} pages={data?.total_pages ?? 0} change={setPage}/>
  </>;
}
