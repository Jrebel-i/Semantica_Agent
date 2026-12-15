import {useCallback,useEffect,useRef,useState} from 'react';
import {apiRequest,RequestGenerationGuard,type ApiRequestOptions} from '../lib/apiClient';
import type {ProjectItem} from '../lib/projectsApi';
import {resolvePersonalModel,type PersonalModels} from './usePersonalModels';
import {CasePanel} from './CasePanel';
import {EvaluationReport,type Report,type Result} from './EvaluationReport';
import {EvaluationConfirmation} from './EvaluationConfirmation';
import {EvaluationHistory} from './EvaluationHistory';

type Props={project:ProjectItem;models:PersonalModels;ask:boolean;workspace:boolean;bound:boolean;hasKey:boolean;onUnauthorized?:ApiRequestOptions['onUnauthorized']};
type Start={client_request_id:string;agent_runner:string;model_id:string;case_ids?:string[]};
const control='min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 hover:bg-[var(--hover)] disabled:opacity-50 aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]';
const primary='rounded-lg bg-[var(--primary)] px-3 py-2 text-white hover:bg-[var(--primary-hover)] disabled:opacity-50';

export function EvaluationPanel({project,models,ask,workspace,bound,hasKey,onUnauthorized}:Props){
  const base='/api/v1/eval/'+encodeURIComponent(project.project_id)+'/runs';
  const guard=useRef(new RequestGenerationGuard()).current;
  const [ids,change]=useState<string[]>([]);
  const [choice,choose]=useState<{agent?:string;model?:string}>({});
  const {runners,runner,options,model}=resolvePersonalModel(models,choice);
  const [history,showHistory]=useState(false);
  const [baseline,compare]=useState<Report|null>(null);
  const [review,setReview]=useState<Result|null>(null);
  const [report,setReport]=useState<Report|null>(null);
  const [busy,setBusy]=useState(false);
  const [needsRefresh,setNeedsRefresh]=useState(false);
  const [problem,setProblem]=useState('');
  const [denied,setDenied]=useState(false);
  const [uncertain,setUncertain]=useState<Start|null>(null);
  useEffect(()=>()=>guard.abort(),[guard]);
  const canRun=ask && hasKey && workspace && project.status==='active';
  const confirmable=ask && bound && project.type==='warehouse' && project.status==='active' &&
    !!report?.data_version;
  const deny=useCallback(()=>{guard.abort();setDenied(true);setReport(null);compare(null);},[guard]);

  async function load(id:string,asBaseline=false,start?:Start,action?:{item:Result;kind:'retry'|'confirm'}){
    if(busy) return;
    const query=action?.item.query;
    const suffix=action?'/cases/'+encodeURIComponent(action.item.case_id)+'/'+action.kind:'';
    const body=action?.kind==='confirm'?{token:query?.token}:start;
    if(action) setNeedsRefresh(true);
    setBusy(true);
    setProblem('');
    const {signal}=guard.next();
    const res=await apiRequest<Report>(base+(id?'/'+encodeURIComponent(id):'')+suffix,{
      method:start || action?'POST':'GET',body,signal,onUnauthorized,cache:'no-store',
    });
    if(signal.aborted) return;
    setBusy(false);
    setReview(null);
    if([401,403].includes(res.httpStatus)) return deny();
    const row=res.data;
    if(!res.ok || row?.project_id!==project.project_id || !row.run_id || (id && row.run_id!==id) ||
      !row.release_id || (row.run_id===report?.run_id && row.release_id!==report.release_id) ||
      !row.recall || !row.clarification || !row.consistency || !Array.isArray(row.items) ||
      !row.items.length || row.items.length!==row.total || new Set(row.items.map(item=>item?.case_id)).size!==row.total ||
      row.items.some(item=>!item?.case_id || !Array.isArray(item.missing_refs) || !Array.isArray(item.missing_choices) ||
        !Array.isArray(item.query_exec_ids) || (item.query && (!item.query.token || !item.query.candidate_sql || !item.query.gold_sql)))){
      if(start && (!res.httpStatus || res.httpStatus>=500 || res.ok)){
        setUncertain(start);
        return setProblem('运行尚未确认，请查看评测报告或重试原请求。');
      }
      if(start) setUncertain(null);
      if(res.httpStatus===409) return setProblem('评测条件已变化，请刷新报告核对题目和发布版本。');
      if(res.httpStatus===412) return setProblem('请先核对个人凭据和测试数据配置。');
      if(action) return setProblem('操作未确认，请刷新报告核对，勿重复提交。');
      if(id===report?.run_id && res.httpStatus===404) setReport(null);
      return setProblem(start?'未能开始评测，请核对已启用题目、当前发布及个人模型。':'报告加载失败，请重新选择运行。');
    }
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

  function start(){
    if(!canRun || !runner || !model || busy || uncertain) return;
    const id=Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
    void load('',false,{client_request_id:id,agent_runner:runner.agent_id,model_id:model.model_id,...(ids.length && {case_ids:ids})});
  }

  if(denied) return <p role="alert">无权访问当前项目的评测记录，请刷新权限。</p>;
  return <section className="space-y-4 text-sm [overflow-wrap:anywhere]">
    <div className="flex flex-wrap gap-2">
      <button className={control} disabled={busy} aria-pressed={!history} onClick={()=>showHistory(false)}>题库管理</button>
      <button className={control} disabled={busy} aria-pressed={history} onClick={()=>showHistory(true)}>评测报告</button>
    </div>
    {busy && <p role="status">正在核对评测记录…</p>}
    {problem && <p role="alert">{problem}</p>}
    {history && needsRefresh && !busy && !problem && <p role="alert">请刷新当前报告核对操作结果。</p>}
    {history?<>
      <EvaluationHistory base={base} projectId={project.project_id} active={report?.run_id} baseline={baseline?.run_id}
        busy={busy} deny={deny} onUnauthorized={onUnauthorized} open={load}/>
      {baseline && <button className={control} disabled={busy} onClick={()=>compare(null)}>取消基准 · {baseline.run_id}</button>}
      {report && <>
        <button className={control} disabled={busy} onClick={()=>void load(report.run_id)}>刷新报告</button>
        <EvaluationReport report={report} baseline={baseline} disabled={busy || !!problem || needsRefresh}
          canRun={canRun} confirmable={confirmable} review={setReview} retry={item=>act(item,'retry')}/>
        {review && confirmable && <EvaluationConfirmation item={review} report={report} busy={busy}
          close={()=>setReview(null)} confirm={()=>act(review,'confirm')}/>}
      </>}
    </>:<>
      {uncertain && canRun && <button className={control} disabled={busy} onClick={()=>void load('',false,uncertain)}>重试原请求</button>}
      {canRun?<fieldset disabled={busy || !!models.pending || !!uncertain} className="flex min-w-0 flex-wrap gap-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
        <p className="w-full text-[13px] text-[var(--muted)]">使用本人模型，固定当前发布和题目修订。一次最多 100 题，未勾选时运行全项目已启用题。数仓取数另需确认。</p>
        <select className={control} aria-label="评测运行器" value={runner?.agent_id ?? ''} onChange={e=>choose({agent:e.target.value})}>
          {runners.map(r=><option key={r.agent_id} value={r.agent_id}>{r.display_name}</option>)}
        </select>
        <select className={control} aria-label="评测模型" value={model?.model_id ?? ''} onChange={e=>choose({...choice,model:e.target.value})}>
          {options.map(m=><option key={m.model_id}>{m.model_id}</option>)}
        </select>
        {ids.length>0 && <button className={control} onClick={()=>change([])}>清空选择</button>}
        <button className={primary} disabled={!model} onClick={start}>{ids.length?'运行已选 '+ids.length+' 题':'运行全部已启用题'}</button>
        {!model && !models.pending && <p>{models.error || '暂无可用模型，请检查个人模型偏好。'}</p>}
        {models.retry && <button className={control} onClick={models.retry}>重读模型</button>}
      </fieldset>:<p>启动评测需活动项目、问数权限、个人空间和已绑定的个人模型凭据。</p>}
      <CasePanel project={project} onUnauthorized={onUnauthorized} selection={canRun && !busy && !uncertain?{ids,change}:undefined}/>
    </>}
  </section>;
}
