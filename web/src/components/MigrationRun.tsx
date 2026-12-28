import { PageHeader } from './ui/PageHeader';
import { Panel } from './ui/Panel';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect,useState} from 'react';
import {phase,RunProgress} from './MigrationProgress';
import {clearEvidenceDrafts,MigrationEvidence,useHasDirtyEvidenceDrafts} from './MigrationEvidence';
import {useUnsavedChanges} from './UnsavedChanges';
import {useMigration,type Access,type Run,type Schema} from './useMigration';

const actions:Record<string,string>={pause:'暂停',resume:'继续原任务',reanalyze:'用最新版重新分析',cancel:'取消执行'};
type Props={access:Access;id:string;onChange:(id:string)=>void};
export function MigrationRun({access,id,onChange}:Props){
  const [run,setRun]=useState<Run>();
  const [confirm,setConfirm]=useState('');
  const [ack,setAck]=useState(false);
  const {busy,error,setError,send}=useMigration(access);
  const hasDirtyDrafts=useHasDirtyEvidenceDrafts(access.projectId,id);
  useUnsavedChanges(hasDirtyDrafts);
  useEffect(()=>()=>clearEvidenceDrafts(access.projectId,id),[access.projectId,id]);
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
    if(!run || busy || !run.available_actions.includes(action)) return;
    if(['reanalyze','cancel','resume'].includes(action) && hasDirtyDrafts &&
      !window.confirm(`当前有未保存的排除理由草稿，${actions[action]}将放弃未保存内容，继续吗？`)) return;
    const result=await send<Schema['SynthesisControlResult']>(path+'/'+action,{
      expected_version:run.version,idempotency_key:crypto.randomUUID(),retry_uncertain:action==='resume' && ack,
    });
    setConfirm('');
    if(!result) return;
    if(['reanalyze','cancel','resume'].includes(action)) clearEvidenceDrafts(access.projectId,id);
    if(action==='reanalyze' && result.previous_id===id) onChange(result.synthesis_run_id);
    else await refresh();
  }
  const c=run?.coverage;
  return <>
    <PageHeader as="h2" compact title={run?run.target+' · '+phase(run):'概念进度'}
      actions={<Button size="sm" disabled={busy} onClick={()=>void refresh()}>刷新执行</Button>}/>
    {busy && !run && <Notice>正在读取执行…</Notice>}
    {error && <Notice tone="danger">{error}</Notice>}
    {run && c && <>
      <RunProgress run={run}/>
      <fieldset aria-label="执行操作" className="flex flex-wrap gap-2" disabled={busy || !!error || !!confirm}>
        {run.available_actions.filter(a=>Object.hasOwn(actions,a)).map(a=><Button key={a} variant={a==='cancel'?'danger':'secondary'}
          onClick={()=>a==='cancel'||a==='reanalyze'||(a==='resume' && (run.uncertain_batches || run.unconfirmed_request_ids?.length))?setConfirm(a):void act(a)}>{actions[a]}</Button>)}
      </fieldset>
      {confirm && <div className="space-y-2 rounded-lg border border-[var(--line)] p-3">
        {confirm==='resume'?<>
          <p>请逐笔核对网关请求，重试可能重复计费。</p>
          {run.unconfirmed_request_ids?.map(k=><p key={k}>{k}</p>)}
          <label className="block"><input type="checkbox" checked={ack} onChange={e=>setAck(e.target.checked)}/> 已核对以上请求，允许重试</label>
        </>:<p>{confirm==='cancel'?'将停止本次执行，保留已用额度与检查点。':'将按最新发布创建新执行。可核验且输入与配置一致的成功批次会复用，其他批次会重新计费。'}</p>}
        <Button variant={confirm==='cancel'?'danger':'primary'} disabled={busy || (confirm==='resume' && !ack)} onClick={()=>void act(confirm)}>确认{actions[confirm]}</Button>
        <Button disabled={busy} onClick={()=>{setAck(false);setConfirm('');}}>返回</Button>
      </div>}
      <Panel title="审校提案">
        {run.proposal_id?<a className="block text-[var(--accent)] underline underline-offset-2" target="_blank" rel="noopener noreferrer"
          href={'/p/'+encodeURIComponent(access.projectId)+'/distillation/all?proposal='+encodeURIComponent(run.proposal_id)}>
          核对审校提案 {run.proposal_id} · 修订 {run.revision}（新窗口）</a>:<p>{c.destinations?.skip===c.required_statements && c.required_statements>0?'无需生成资产':'尚无提案'}</p>}
      </Panel>
      {!error && <MigrationEvidence access={access} run={run} path={path} refresh={refresh} disabled={busy} key={run.synthesis_run_id}/>}
    </>}
  </>;
}
