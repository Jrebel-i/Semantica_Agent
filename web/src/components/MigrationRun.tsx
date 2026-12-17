import {useEffect,useState} from 'react';
import {phase} from './MigrationProgress';
import {MigrationEvidence} from './MigrationEvidence';
import {field,primary,useMigration,type Access,type Run,type Schema} from './useMigration';

const actions:Record<string,string>={pause:'暂停',resume:'继续原任务',reanalyze:'用最新版重新分析',cancel:'取消执行'};
type Props={access:Access;id:string;onChange:(id:string)=>void};
export function MigrationRun({access,id,onChange}:Props){
  const [run,setRun]=useState<Run>();
  const [confirm,setConfirm]=useState('');
  const [ack,setAck]=useState(false);
  const {busy,error,setError,send}=useMigration(access);
  const path='runs/'+encodeURIComponent(id);
  async function refresh(){
    setConfirm('');
    setAck(false);
    const data=await send<Run>(path);
    if(data && (data.project_id!==access.projectId || data.synthesis_run_id!==id)){
      setRun(undefined);
      setError('执行归属不一致，请重新核对。');
      return;
    }
    setRun(data);
  }
  useEffect(()=>{void refresh();},[id]);
  useEffect(()=>{
    if(!run || busy || error || confirm || !['queued','pausing'].includes(run.phase)) return;
    const timer=window.setTimeout(()=>void refresh(),5000);
    return ()=>window.clearTimeout(timer);
  },[run,busy,error,confirm]);
  async function act(action:string){
    if(!run || busy) return;
    const result=await send<Schema['SynthesisControlResult']>(path+'/'+action,{
      expected_version:run.version,idempotency_key:crypto.randomUUID(),retry_uncertain:action==='resume' && ack,
    });
    setConfirm('');
    if(!result) return;
    if(action==='reanalyze' && result.previous_id===id) onChange(result.synthesis_run_id);
    else await refresh();
  }
  const c=run?.coverage;
  return <>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">{run?run.target+' · '+phase(run):'概念进度'}</h3>
      <button className={field} disabled={busy} onClick={()=>void refresh()}>刷新执行</button>
    </div>
    {busy && !run && <p role="status">正在读取执行…</p>}
    {error && <p role="alert">{error}</p>}
    {run && c && <>
      <div className="space-y-2 rounded-xl bg-[var(--tint)] p-3">
        <p>发布 {run.release_id} · 执行版本 {run.version}</p>
        <p>{c.denominator?'已发现的适用出处 '+c.denominator+' 处':'无适用证据'}</p>
        <p>核实 {c.verified} · 归并 {c.merged} · 未读 {c.by_status.PENDING ?? 0} · 冲突 {c.by_status.CONFLICTED ?? 0}</p>
        {c.denominator>0 && <p>核实率 {(c.verified*100/c.denominator).toFixed(1)}% · 归并率 {(c.merged*100/c.denominator).toFixed(1)}%</p>}
        <p>已用 {run.usage.batches} 批 · 输入 {run.usage.input_tokens}/{run.usage.input_limit} · 输出 {run.usage.output_tokens}/{run.usage.output_limit} tokens</p>
        {c.required_statements>0 && <p>必要陈述 {c.required_statements} 条 · 已确认去向 {c.routed_statements} 条</p>}
        {run.blocker && <p>{run.blocker.startsWith('业务分歧')?'':'技术阻断 · '}{run.blocker}</p>}
        {c.blocked && <p>整份修订暂不能批准，请逐条核对依据。</p>}
        {run.proposal_id?<a className="block underline" target="_blank" rel="noopener noreferrer"
          href={'/p/'+encodeURIComponent(access.projectId)+'/distillation/all?proposal='+encodeURIComponent(run.proposal_id)}>
          核对审校提案 {run.proposal_id} · 修订 {run.revision}（新窗口）</a>:<p>{c.destinations?.skip===c.required_statements && c.required_statements>0?'无需生成资产':'尚无提案'}</p>}
      </div>
      <fieldset className="flex flex-wrap gap-2" disabled={busy || !!error}>
        {run.available_actions.filter(a=>actions[a]).map(a=><button key={a} className={field}
          onClick={()=>a==='cancel'||a==='reanalyze'||(a==='resume' && (run.uncertain_batches || run.unconfirmed_request_ids?.length))?setConfirm(a):void act(a)}>{actions[a]}</button>)}
      </fieldset>
      {confirm && <div className="space-y-2 rounded-lg border border-[var(--line)] p-3">
        {confirm==='resume'?<>
          <p>请逐笔核对网关请求，重试可能重复计费。</p>
          {run.unconfirmed_request_ids.map(k=><p key={k}>{k}</p>)}
          <label className="block"><input type="checkbox" checked={ack} onChange={e=>setAck(e.target.checked)}/> 已核对以上请求，允许重试</label>
        </>:<p>{confirm==='cancel'?'将停止本次执行，保留已用额度与检查点。':'将按最新发布版本创建新执行并重新计费，保留原执行记录。'}</p>}
        <button className={primary} disabled={busy || (confirm==='resume' && !ack)} onClick={()=>void act(confirm)}>确认{actions[confirm]}</button>
        <button className={field} disabled={busy} onClick={()=>setConfirm('')}>返回</button>
      </div>}
      {!error && <MigrationEvidence access={access} run={run} path={path} refresh={refresh} key={run.version}/>}
    </>}
  </>;
}
