import {operationText} from './operationLabels';
import { EmptyState } from './ui/EmptyState';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge } from './ui/StatusBadge';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect,useRef,useState} from 'react';
import {ModelRecord} from './MigrationModels';
import {useMigration,useMigrationPage,type Access,type Run,type Schema} from './useMigration';
import {confirmDiscardEvidenceDrafts} from './MigrationEvidence';
import {MigrationRun,MigrationReviewLink} from './MigrationRun';

import {Pager,phase,outcomeSummary,routeSummary} from './MigrationProgress';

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
      if(!confirmDiscardEvidenceDrafts('当前有未保存的排除理由草稿，返回概念列表将放弃未保存内容，继续吗？',access.projectId,run)) return;
      setRestore(run);
      setRun('');
    }else if(task){
      setRestore(task);
      setTask('');
    }else back();
  }
  return <>
    <Button ref={top} onClick={goBack}>{run?'返回概念列表':task?'返回迁移任务':'返回范围选择'}</Button>
    {run?<MigrationRun key={run} id={run} access={access} onChange={setRun}/>:
      task?<Concepts access={access} task={task} page={runsPage} restore={restore} change={setRunsPage} open={setRun}/>:
      <History access={access} page={tasksPage} restore={restore} change={setTasksPage}
        open={id=>{setRunsPage(1);setTask(id);}} selectBaseline={selectBaseline}/>}
  </>;
}

type ListProps={access:Access;page:number;restore:string;change:(page:number)=>void;open:(id:string)=>void};
const row='w-full min-w-0 flex-col items-start whitespace-normal p-3 text-left [overflow-wrap:anywhere]';
const modes:Record<string,string>={full:'全量',incremental:'增量',selected:'指定范围'};
function History({access,page,restore,change,open,selectBaseline}:ListProps & Pick<Props,'selectBaseline'>){
  const {data,busy,error,refresh}=useMigrationPage<Schema['MigrationTaskSummary']>(access,'tasks?page='+page+'&page_size=10');
  return <>
    <PageHeader as="h2" compact title="迁移任务" actions={
      <Button size="sm" disabled={busy} onClick={refresh}>刷新任务</Button>
    }/>
    {busy && <Notice>正在读取任务…</Notice>}
    {error && <Notice tone="danger">{error}</Notice>}
    {data && !data.items.length && <EmptyState title="暂无迁移任务。" description="返回范围选择，预览要迁移的文档和取证范围。"/>}
    {data?.items.map(t=><div key={t.task_id} className="flex flex-wrap items-center gap-2">
      <Button autoFocus={t.task_id===restore} className={`${row} flex-1 basis-64`} onClick={()=>open(t.task_id)}>
        <span className="flex flex-wrap items-center gap-2">
          <strong>{modes[t.mode] ?? t.mode} · 已归并 {t.merged}/{t.total}</strong>
          {t.outcomes ? <span>{outcomeSummary(t.outcomes)}</span> : <StatusBadge tone={t.blocked ? 'amber' : 'neutral'}>待核对 {t.blocked}</StatusBadge>}
        </span>
        <span className="text-xs text-[var(--muted)]">{new Date(t.created_at).toLocaleString()} · 发布 {t.release_id} · 任务 {t.task_id}</span>
      </Button>
      {selectBaseline && t.mode!=='selected' && t.total>0 && t.merged===t.total &&
        <Button onClick={()=>selectBaseline(t.task_id)}>用作增量基准</Button>}
    </div>)}
    <Pager page={page} pages={data?.total_pages ?? 0} change={change}/>
  </>;
}
function Concepts({access,task,page,restore,change,open}:ListProps & {task:string}){
  const {data,busy,error,refresh,conflict}=useMigrationPage<Run>(access,'tasks/'+encodeURIComponent(task)+'?page='+page+'&page_size=10');
  if(data?.items.some(r=>r.project_id!==access.projectId || r.task_id!==task)) return <Notice tone="danger">任务归属不一致，请重新核对。</Notice>;
  return <>
    <PageHeader as="h2" compact title="任务进度" subtitle={`任务 ${task} · ${data?.total ?? '…'} 个概念`}
      actions={<Button size="sm" disabled={busy} onClick={refresh}>刷新进度</Button>}/>
    <ModelRecord/>
    {busy && <Notice>正在读取概念…</Notice>}
    {error && <Notice tone="danger">{error}</Notice>}
    {conflict && <ExpiredRuns task={task} access={access} open={open}/>}
    {data?.items.map(r=><div key={r.synthesis_run_id} className="min-w-0 [overflow-wrap:anywhere]">
      <Button autoFocus={r.synthesis_run_id===restore}
      className={row} onClick={()=>open(r.synthesis_run_id)}>
      <strong>{r.target} · {phase(r)}</strong>
      <span>出处已归并 {r.coverage.merged}/{r.coverage.denominator} · 未读 {r.coverage.by_status.PENDING ?? 0} · 冲突 {r.coverage.by_status.CONFLICTED ?? 0}</span>
      {r.coverage.routed_statements>0 && <span className="text-xs text-[var(--sub)]">陈述去向 · {routeSummary(r.coverage)}</span>}
      {r.blocker && <span className="rounded-md bg-[var(--warm)] px-2 py-1 text-[var(--warning)]">{operationText(r.blocker)}</span>}
      </Button>
      {r.review_kind && <MigrationReviewLink run={r}/>}
    </div>)}
    <Pager page={page} pages={data?.total_pages ?? 0} change={change}/>
  </>;
}

function ExpiredRuns({access,task,open}:Pick<ListProps,'access'|'open'> & {task:string}){
  const {send,busy,error}=useMigration(access);
  const [references,setReferences]=useState<Schema['TaskReferences']>();
  const [confirmation,setConfirmation]=useState<{id:string;key:string}>();
  const [retryUncertain,setRetryUncertain]=useState(false);
  async function recover(ref:Schema['RecoveryReference']){
    if(busy || confirmation?.id!==ref.synthesis_run_id || !ref.available_actions.includes('reanalyze')) return;
    const result=await send<Schema['SynthesisControlResult']>('runs/'+encodeURIComponent(confirmation.id)+'/reanalyze',{
      expected_version:ref.version,idempotency_key:confirmation.key,retry_uncertain:retryUncertain,
    });
    if(result?.previous_id===confirmation.id){
      setRetryUncertain(false);
      open(result.synthesis_run_id);
    }
  }
  useEffect(()=>{
    void send<Schema['TaskReferences']>('tasks/'+encodeURIComponent(task)+'/references').then(setReferences);
  },[task]);
  return <div className="space-y-3">
    <Notice tone="warning">冻结版本已过期，无法读取原执行详情。请核对执行编号。</Notice>
    {error && <Notice tone="danger">{error}</Notice>}
    {references?.items.map(ref=><div key={ref.synthesis_run_id} className="flex flex-wrap items-center gap-2">
      执行 {ref.synthesis_run_id}
      {ref.available_actions?.includes('reanalyze') ? confirmation?.id===ref.synthesis_run_id ? <>
        <p>将使用最新发布创建新执行，可能重新计费。原人工稿会保留。</p>
        <label className="inline-flex items-center gap-1.5 text-xs">
          <input type="checkbox" checked={retryUncertain} onChange={e=>setRetryUncertain(e.target.checked)}/>
          已核对未确认请求（允许重试不确定批次）
        </label>
        <Button disabled={busy} onClick={()=>void recover(ref)}>确认用最新版重新分析</Button>
        <Button disabled={busy} onClick={()=>{setConfirmation(undefined);setRetryUncertain(false);}}>返回</Button>
      </> : <Button disabled={busy || !!confirmation}
        onClick={()=>{setRetryUncertain(false);setConfirmation({id:ref.synthesis_run_id,key:crypto.randomUUID()});}}>用最新版重新分析</Button>
        : <span>当前无可用恢复操作</span>}
    </div>)}
  </div>;
}
