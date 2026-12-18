import {useEffect,useRef,useState} from 'react';
import {ModelRecord} from './MigrationModels';
import {field,useMigration,useMigrationPage,type Access,type Run,type Schema} from './useMigration';
import {MigrationRun} from './MigrationRun';

import {Pager,phase} from './MigrationProgress';

type Props={access:Access;initial:string;back:()=>void;selectBaseline?:(id:string)=>void};
export function MigrationTasks({access,initial,back,selectBaseline}:Props){
  const [task,setTask]=useState(initial);
  const [run,setRun]=useState('');
  const [tasksPage,setTasksPage]=useState(1);
  const [runsPage,setRunsPage]=useState(1);
  const [restore,setRestore]=useState('');
  const top=useRef<HTMLButtonElement>(null);
  useEffect(()=>{top.current?.focus();},[task,run]);
  function goBack(){
    if(run){
      setRestore(run);
      setRun('');
    }else if(task){
      setRestore(task);
      setTask('');
    }else back();
  }
  return <>
    <button ref={top} className={field} onClick={goBack}>{run?'返回概念列表':task?'返回迁移任务':'返回范围选择'}</button>
    {run?<MigrationRun key={run} id={run} access={access} onChange={setRun}/>:
      task?<Concepts access={access} task={task} page={runsPage} restore={restore} change={setRunsPage} open={setRun}/>:
      <History access={access} page={tasksPage} restore={restore} change={setTasksPage}
        open={id=>{setRunsPage(1);setTask(id);}} selectBaseline={selectBaseline}/>}
  </>;
}

type ListProps={access:Access;page:number;restore:string;change:(page:number)=>void;open:(id:string)=>void};
const row='block w-full rounded-lg border border-[var(--line)] p-3 text-left hover:bg-[var(--tint)]';
const modes:Record<string,string>={full:'全量',incremental:'增量',selected:'指定范围'};
function History({access,page,restore,change,open,selectBaseline}:ListProps & Pick<Props,'selectBaseline'>){
  const {data,busy,error,refresh}=useMigrationPage<Schema['MigrationTaskSummary']>(access,'tasks?page='+page+'&page_size=10');
  return <>
    <div className="flex items-center justify-between"><h3>迁移任务</h3>
      <button className={field} disabled={busy} onClick={refresh}>刷新任务</button>
    </div>
    {busy && <p role="status">正在读取任务…</p>}
    {error && <p role="alert">{error}</p>}
    {data && !data.items.length && <p>暂无迁移任务。</p>}
    {data?.items.map(t=><div key={t.task_id} className="space-y-1">
      <button autoFocus={t.task_id===restore} className={row} onClick={()=>open(t.task_id)}>
        <strong>{modes[t.mode] ?? t.mode} · 已归并 {t.merged}/{t.total} · 待核对 {t.blocked}</strong>
        <p className="text-xs text-[var(--muted)]">{new Date(t.created_at).toLocaleString()} · 发布 {t.release_id} · 任务 {t.task_id}</p>
      </button>
      {selectBaseline && t.mode!=='selected' && t.total>0 && t.merged===t.total &&
        <button className={field} onClick={()=>selectBaseline(t.task_id)}>用作增量基准</button>}
    </div>)}
    <Pager page={page} pages={data?.total_pages ?? 0} change={change}/>
  </>;
}
function Concepts({access,task,page,restore,change,open}:ListProps & {task:string}){
  const {data,busy,error,refresh,conflict}=useMigrationPage<Run>(access,'tasks/'+encodeURIComponent(task)+'?page='+page+'&page_size=10');
  if(data?.items.some(r=>r.project_id!==access.projectId || r.task_id!==task)) return <p role="alert">任务归属不一致，请重新核对。</p>;
  return <>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3>任务 {task} · {data?.total ?? '…'} 个概念</h3>
      <button className={field} disabled={busy} onClick={refresh}>刷新进度</button>
    </div>
    <ModelRecord/>
    {busy && <p role="status">正在读取概念…</p>}
    {error && <p role="alert">{error}</p>}
    {conflict && <ExpiredRuns task={task} access={access} open={open}/>}
    {data?.items.map(r=><button key={r.synthesis_run_id} autoFocus={r.synthesis_run_id===restore}
      className={row} onClick={()=>open(r.synthesis_run_id)}>
      <strong>{r.target} · {phase(r)}</strong>
      <p>已归并 {r.coverage.merged}/{r.coverage.denominator} · 未读 {r.coverage.by_status.PENDING ?? 0} · 冲突 {r.coverage.by_status.CONFLICTED ?? 0}</p>
      {r.blocker && <p>{r.blocker}</p>}
    </button>)}
    <Pager page={page} pages={data?.total_pages ?? 0} change={change}/>
  </>;
}

function ExpiredRuns({access,task,open}:Pick<ListProps,'access'|'open'> & {task:string}){
  const {send,busy,error}=useMigration(access);
  const [references,setReferences]=useState<Schema['TaskReferences']>();
  const [confirmation,setConfirmation]=useState<{id:string;key:string}>();
  async function recover(ref:Schema['RecoveryReference']){
    if(busy || confirmation?.id!==ref.synthesis_run_id || !ref.available_actions.includes('reanalyze')) return;
    const result=await send<Schema['SynthesisControlResult']>('runs/'+encodeURIComponent(confirmation.id)+'/reanalyze',{
      expected_version:ref.version,idempotency_key:confirmation.key,
    });
    if(result?.previous_id===confirmation.id) open(result.synthesis_run_id);
  }
  useEffect(()=>{
    void send<Schema['TaskReferences']>('tasks/'+encodeURIComponent(task)+'/references').then(setReferences);
  },[task]);
  return <div className="space-y-3">
    <p>冻结版本已过期，无法读取原执行详情。请核对执行编号。</p>
    {error && <p role="alert">{error}</p>}
    {references?.items.map(ref=><div key={ref.synthesis_run_id} className="flex flex-wrap items-center gap-2">
      执行 {ref.synthesis_run_id}
      {ref.available_actions?.includes('reanalyze') ? confirmation?.id===ref.synthesis_run_id ? <>
        <p>将使用最新发布创建新执行，可能重新计费。原人工稿会保留。</p>
        <button className={field} disabled={busy} onClick={()=>void recover(ref)}>确认用最新版重新分析</button>
        <button className={field} disabled={busy} onClick={()=>setConfirmation(undefined)}>返回</button>
      </> : <button className={field} disabled={busy || !!confirmation}
        onClick={()=>setConfirmation({id:ref.synthesis_run_id,key:crypto.randomUUID()})}>用最新版重新分析</button>
        : <span>当前无可用恢复操作</span>}
    </div>)}
  </div>;
}
