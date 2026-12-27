import {useCallback,useEffect,useRef,useState} from 'react';
import {apiRequest,RequestGenerationGuard,type ApiRequestOptions} from '../lib/apiClient';
import type {ProjectItem} from '../lib/projectsApi';
import {resolvePersonalModel,type PersonalModels} from './usePersonalModels';
import {modelLabel} from './operationLabels';
import {WorkbenchTabs} from './WorkbenchTabs';
import {Notice} from './ui/Notice';
import {PageHeader} from './ui/PageHeader';
import type {components} from '../api/schema.generated';
import {CasePanel} from './CasePanel';
import {EvaluationReport,type Report,type Result} from './EvaluationReport';
import {EvaluationConfirmation,RunConfirmation} from './EvaluationConfirmation';
import {EvaluationHistory} from './EvaluationHistory';

type Props={project:ProjectItem;models:PersonalModels;ask:boolean;workspace:boolean;bound:boolean;hasKey:boolean;onUnauthorized?:ApiRequestOptions['onUnauthorized']};
type Start=components['schemas']['Start'] & {expected_case_revisions:Record<string,number>};
type Summary=components['schemas']['EvalSummary'];
type Case=components['schemas']['CaseItem'];
function matches(summary:Summary,row:Report){
  return summary.run_id===row.run_id && summary.project_id===row.project_id && summary.release_id===row.release_id &&
    summary.agent_runner===row.agent_runner && summary.model_id===row.model_id && summary.total===row.total && summary.data_version===row.data_version;
}
const control='min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 hover:bg-[var(--hover)] disabled:opacity-50 aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]';
const primary='rounded-lg bg-[var(--primary)] px-3 py-2 text-white hover:bg-[var(--primary-hover)] disabled:opacity-50';

export function EvaluationPanel({project,models,ask,workspace,bound,hasKey,onUnauthorized}:Props){
  const base='/api/v1/eval/'+encodeURIComponent(project.project_id)+'/runs';
  const guard=useRef(new RequestGenerationGuard()).current;
  const [eligible,setEligible]=useState(false);
  const [ids,change]=useState<string[]>([]);
  const selected=useRef(new Map<string,Case>()).current;
  const [release,setRelease]=useState<string|null>(null);
  const [caseGeneration,refreshCases]=useState(0);
  const [confirmStart,setConfirmStart]=useState<{payload:Start;cases:Case[]}|null>(null);
  const [requestId,setRequestId]=useState<string|null>(null);
  const snapshots=useRef(new Map<string,string>()).current;
  const [choice,choose]=useState<{agent?:string;model?:string}>({});
  const {runners,runner,options,model}=resolvePersonalModel(models,choice);
  const [history,showHistory]=useState(false);
  const [baseline,compare]=useState<Report|null>(null);
  const [review,setReview]=useState<Result|null>(null);
  const [report,setReport]=useState<Report|null>(null);
  const [preparing,setPreparing]=useState(false);
  const [busy,setBusy]=useState(false);
  const [needsRefresh,setNeedsRefresh]=useState(false);
  const [problem,setProblem]=useState('');
  const [denied,setDenied]=useState(false);
  const [uncertain,setUncertain]=useState<Start|null>(null);
  useEffect(()=>()=>guard.abort(),[guard]);
  const canRun=ask && hasKey && workspace && project.status==='active';
  const confirmable=ask && bound && project.type==='warehouse' && project.status==='active' &&
    !!report?.data_version;
  const deny=useCallback((requestId:string|null)=>{
    setRequestId(requestId);
    guard.abort();setDenied(true);setReport(null);compare(null);setReview(null);setConfirmStart(null);
    setUncertain(null);change([]);selected.clear();snapshots.clear();
  },[guard,selected,snapshots]);

  function invalidateStart(runId?:string){
    setUncertain(null);
    change([]);
    selected.clear();
    setEligible(false);
    refreshCases(n=>n+1);
    setProblem('评测题目修订或发布版本已变化，请刷新确认后再执行。'+(runId?' 请在历史报告核对运行 '+runId:' '));
  }

  async function load(target:string|Summary,asBaseline=false,start?:Start,action?:{item:Result;kind:'retry'|'confirm'}){
    const id=typeof target==='string'?target:target.run_id;
    if(busy) return;
    const query=action?.item.query;
    const suffix=action?'/cases/'+encodeURIComponent(action.item.case_id)+'/'+action.kind:'';
    const body=action?.kind==='confirm'?{token:query?.token}:start;
    if(action) setNeedsRefresh(true);
    setBusy(true);
    setProblem('');
    const {signal}=guard.next();
    setRequestId(null);
    if(action?.kind==='retry'){
      const current=await apiRequest<Report>(base+'/'+encodeURIComponent(id),{signal,onUnauthorized,cache:'no-store'});
      if(signal.aborted) return;
      if([401,403].includes(current.httpStatus)) return deny(current.requestId);
      const fresh=current.data;
      const item=fresh?.items?.find(row=>row.case_id===action.item.case_id);
      if(!current.ok || fresh?.project_id!==project.project_id || fresh.run_id!==id ||
        fresh.release_id!==report?.release_id || fresh.agent_runner!==report.agent_runner || fresh.model_id!==report.model_id ||
        item?.revision!==action.item.revision || item.status!=='failed' || !item.retryable || item.query_exec_ids?.length!==0){
        setBusy(false);setRequestId(current.requestId);
        return setProblem('无法确认该题仍可重试，未重复执行。请刷新报告。');
      }
    }
    const res=await apiRequest<Report>(base+(id?'/'+encodeURIComponent(id):'')+suffix,{
      method:start || action?'POST':'GET',body,signal,onUnauthorized,cache:'no-store',
    });
    if(signal.aborted) return;
    setBusy(false);
    setReview(null);
    if([401,403].includes(res.httpStatus)) return deny(res.requestId);
    setRequestId(res.requestId);
    const row=res.data;
    const acknowledged=row?.project_id===project.project_id && row.run_id || undefined;
    if(start && res.httpStatus===409) return invalidateStart(acknowledged);
    const unreadableSuccess=!res.ok && res.httpStatus>=200 && res.httpStatus<300;
    if(start && (!res.httpStatus || res.httpStatus>=500 || unreadableSuccess || (res.ok && !acknowledged))){
      setUncertain(start);
      return setProblem('运行尚未确认，请查看评测报告或重试原请求。');
    }
    if(start) setUncertain(null);
    if(!res.ok || row?.project_id!==project.project_id || !row.run_id || (id && row.run_id!==id) ||
      !row.release_id || !row.agent_runner || !row.model_id ||
      (typeof target!=='string' && !matches(target,row)) ||
      (start && (row.agent_runner!==start.agent_runner || row.model_id!==start.model_id ||
        (start.expected_release_id && start.expected_release_id!==row.release_id))) ||
      !row.recall || !row.clarification || !row.consistency || !Array.isArray(row.items) ||
      !row.items.length || row.items.length!==row.total || new Set(row.items.map(item=>item?.case_id)).size!==row.total ||
      row.items.some(item=>!item?.case_id || !Number.isSafeInteger(item.revision) || item.revision<1 || !Array.isArray(item.missing_refs) || !Array.isArray(item.missing_choices) ||
        !Array.isArray(item.query_exec_ids) || (item.query && (!item.query.token || !item.query.candidate_sql || !item.query.gold_sql)))){
      if(start && acknowledged) return invalidateStart(acknowledged);
      if(res.httpStatus===409) return setProblem('评测条件已变化，请刷新报告核对题目和发布版本。');
      if(res.httpStatus===412) return setProblem('请先核对个人凭据和测试数据配置。');
      if(action) return setProblem('操作未确认，请刷新报告核对，勿重复提交。');
      if(id===report?.run_id && res.httpStatus===404) setReport(null);
      return setProblem(start?'未能开始评测，请核对已启用题目、当前发布及个人模型。':'报告加载失败，请重新选择运行。');
    }
    const snapshot=JSON.stringify([row.release_id,row.data_version,row.agent_runner,row.model_id,
      row.items.map(item=>[item.case_id,item.revision,item.question]).sort()]);
    if((snapshots.has(row.run_id) && snapshots.get(row.run_id)!==snapshot) ||
       (start && (Object.keys(start.expected_case_revisions).length!==row.total || row.items.some(item=>
         start.expected_case_revisions[item.case_id]!==item.revision)))){
      if(start) return invalidateStart(row.run_id);
      return setProblem('发布、模型或题目修订不一致，已停止操作。请核对历史报告。');
    }
    snapshots.set(row.run_id,snapshot);
    if(asBaseline) return compare(row);
    if(start){
      change([]);
      setUncertain(null);
      compare(null);
      showHistory(true);
    }
    setNeedsRefresh(false);
    setReport(row);
  }
  useEffect(()=>{
    if(!history || !report?.unfinished || busy || problem || needsRefresh || review || denied) return;
    const timer=window.setTimeout(()=>void load(report.run_id),2000);
    return ()=>window.clearTimeout(timer);
  },[history,report,busy,problem,review,denied]);

  function act(item:Result,kind:'retry'|'confirm'){
    if(!report || busy || problem || needsRefresh || item.query_exec_ids.length || !report.items.includes(item)) return;
    if(kind==='retry' && (!canRun || item.status!=='failed' || !item.retryable)) return;
    if(kind==='confirm' && (!confirmable || item.status!=='pending_confirmation' || !item.query ||
      !(Date.parse(item.query.expires_at)>Date.now()))) return;
    void load(report.run_id,false,undefined,{item,kind});
  }

  async function start(){
    if(!canRun || !eligible || !runner || !model || preparing || busy || uncertain) return;
    setProblem('');setRequestId(null);
    let cases=ids.flatMap(id=>selected.get(id) ?? []);
    let releaseId=release;
    if(!ids.length){
      const {signal}=guard.next();
      setPreparing(true);
      const res=await apiRequest<components['schemas']['EvalCasePage']>(
        `/api/v1/eval/${encodeURIComponent(project.project_id)}/cases?status=approved&page=1&page_size=100`,
        {signal,cache:'no-store',onUnauthorized});
      if(signal.aborted) return;
      setPreparing(false);
      if([401,403].includes(res.httpStatus)) return deny(res.requestId);
      setRequestId(res.requestId);
      const page=res.data;
      if(!res.ok || !page || page.page!==1 || !Array.isArray(page.items) || page.items.length!==page.total || page.total_pages>1){
        return setProblem('无法核对全部已启用题，请刷新题库或勾选最多 100 题。');
      }
      cases=page.items;
      releaseId=page.current_release_id;
    }
    if(!cases.length || cases.length>100 || (ids.length && ids.length!==cases.length) ||
      new Set(cases.map(row=>row.case_id)).size!==cases.length || cases.some(row=>row.project_id!==project.project_id ||
        row.status!=='approved' || !row.case_id || !Number.isSafeInteger(row.revision) || row.revision<1)) return invalidateStart();
    if(!releaseId?.trim()){
      return setProblem('当前项目尚无生效发布版本，无法确认并启动评测，请刷新题库。');
    }
    const id=Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
    setConfirmStart({cases,payload:{client_request_id:id,agent_runner:runner.agent_id,model_id:model.model_id,
      expected_case_revisions:Object.fromEntries(cases.map(row=>[row.case_id,row.revision])),
      expected_release_id:releaseId,...(ids.length && {case_ids:ids})}});
  }

  if(denied) return <p role="alert">无权访问当前项目的评测记录，请刷新权限。{requestId && ' request_id: '+requestId}</p>;
  return <section className="space-y-5 text-sm [overflow-wrap:anywhere]">
    <PageHeader title="效果评估" subtitle={project.name} />
    <WorkbenchTabs label="效果评估" tabs={{cases:'题库管理',reports:'评测报告'}} active={history?'reports':'cases'}
      select={id=>showHistory(id==='reports')} disabled={busy || preparing}>
    {preparing && <p role="status">正在核对已启用的题目…</p>}
    {busy && <p role="status">正在核对评测记录…</p>}
    {problem && <p role="alert">{problem}{requestId && ' request_id: '+requestId}</p>}
    {history && needsRefresh && !busy && !problem && <p role="alert">请刷新当前报告核对操作结果。</p>}
    {history?<>
      <EvaluationHistory base={base} projectId={project.project_id} active={report?.run_id} baseline={baseline?.run_id}
        busy={busy} deny={deny} onUnauthorized={onUnauthorized} open={load}/>
      {baseline && <button className={control} disabled={busy} onClick={()=>compare(null)}>取消基准 · {baseline.run_id}</button>}
      {report && <>
        <button className={control} disabled={busy} onClick={()=>void load(report.run_id)}>刷新报告</button>
        <EvaluationReport report={report} baseline={baseline} onUnauthorized={onUnauthorized} disabled={busy || !!problem || needsRefresh}
          canRun={canRun} confirmable={confirmable} review={setReview} retry={item=>act(item,'retry')}/>
        {review && confirmable && <EvaluationConfirmation item={review} report={report} busy={busy}
          close={()=>setReview(null)} confirm={()=>act(review,'confirm')}/>}
      </>}
    </>:<>
      {uncertain && canRun && <button className={control} disabled={busy} onClick={()=>void load('',false,uncertain)}>重试原请求</button>}
      {canRun?<fieldset disabled={busy || !!models.pending || !!uncertain} className="flex min-w-0 flex-wrap items-center gap-3 rounded-[13px] border border-[var(--line)] bg-[var(--sheet)] p-4 sm:p-5 [&_select]:max-w-full">
        <p className="w-full text-[13px] text-[var(--muted)]">使用本人模型，固定当前发布和题目修订。一次最多 100 题，未勾选时运行全项目已启用题。数仓取数另需确认。</p>
        <select className={control} aria-label="评测运行器" value={runner?.agent_id ?? ''} onChange={e=>choose({agent:e.target.value})}>
          {runners.map(r=><option key={r.agent_id} value={r.agent_id}>{r.display_name}</option>)}
        </select>
        <select className={control} aria-label="评测模型" value={model?options.indexOf(model):-1} onChange={e=>choose({...choice,model:options[Number(e.target.value)]?.model_id})}>
          {options.map((m,index)=><option key={m.model_id} value={index}>{modelLabel(m.model_id)}</option>)}
        </select>
        {ids.length>0 && <button className={control} onClick={()=>change([])}>清空选择</button>}
        <button className={primary} aria-disabled={preparing} disabled={!model || !eligible} onClick={start}>{ids.length?'运行已选 '+ids.length+' 题':'运行全部已启用题'}</button>
        {!model && !models.pending && <p>{models.error || '暂无可用模型，请检查个人模型偏好。'}</p>}
        {models.retry && <button className={control} onClick={models.retry}>重读模型</button>}
      </fieldset>:<Notice tone="warning">启动评测需活动项目、问数权限、个人空间和已绑定的个人模型凭据。</Notice>}
      {confirmStart && canRun && eligible && <RunConfirmation project={project.name} agent={runner?.display_name}
        {...confirmStart} disabled={busy || !confirmStart.payload.expected_release_id?.trim() || runner?.agent_id!==confirmStart.payload.agent_runner || model?.model_id!==confirmStart.payload.model_id}
        close={()=>setConfirmStart(null)} confirm={()=>{setConfirmStart(null);void load('',false,confirmStart.payload);}}/>}
      <div inert={preparing || busy}>
      <CasePanel key={caseGeneration} project={project} onRelease={setRelease} onDenied={deny} onEligibility={setEligible} onUnauthorized={onUnauthorized} selection={canRun && !busy && !uncertain?{ids,change:(next,row)=>{
        if(row) selected.set(row.case_id,row);
        change(next);
      }}:undefined}/>
      </div>
    </>}
    </WorkbenchTabs>
  </section>;
}
