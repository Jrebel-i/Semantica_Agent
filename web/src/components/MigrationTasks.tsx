import {operationText} from './operationLabels';
import { EmptyState } from './ui/EmptyState';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge } from './ui/StatusBadge';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect,useRef,useState} from 'react';
import {SplitPane} from './ui/SplitPane';
import {ArrowLeft, RefreshCw} from 'lucide-react';
import {useMigration,useMigrationPage,type Access,type Run,type Schema} from './useMigration';
import {confirmDiscardEvidenceDrafts,getRunDraftsSnapshot} from './MigrationEvidence';
import {MigrationRun,MigrationReviewLink} from './MigrationRun';

import {Pager,phase,outcomeSummary,routeSummary} from './MigrationProgress';

type Props={access:Access;initial:string;back:()=>void;selectBaseline?:(id:string)=>void};
export function MigrationTasks({access,initial,back,selectBaseline}:Props){
  const [task,setTask]=useState(initial);
  const [run,setRun]=useState('');
  const [tasksPage,setTasksPage]=useState(1);
  const [runsPage,setRunsPage]=useState(1);
  const [restore,setRestore]=useState('');
  const history=useMigrationPage<Schema['MigrationTaskSummary']>(access,'tasks?page='+tasksPage+'&page_size=10');
  const selected=history.data?.items?.find(item=>item.task_id===task);
  const top=useRef<HTMLButtonElement>(null);
  useEffect(()=>{if(!restore && !run) top.current?.focus();},[task,restore,run]);
  function selectRun(id:string){
    if(run===id) return;
    if(run && !confirmDiscardEvidenceDrafts('当前有未保存的排除理由草稿，切换概念将放弃未保存内容，继续吗？',access.projectId,run)) return;
    setRestore('');
    setRun(id);
  }
  function syncTask(id:string){
    if(id===task) return;
    setTask(id);
    setRunsPage(1);
    setTasksPage(1);
    history.refresh();
  }
  function goBack(){
    if(run){
      if(!confirmDiscardEvidenceDrafts('当前有未保存的排除理由草稿，返回概念列表将放弃未保存内容，继续吗？',access.projectId,run)) return;
      setRestore(run);
      setRun('');
    }else if(task){
      setRestore(task);
      setTask('');
      history.refresh();
    }else back();
  }
  return <>
    <Button ref={top} leadingIcon={<ArrowLeft size={16} aria-hidden="true"/>} onClick={goBack}>{run?'返回概念列表':task?'返回迁移任务':'返回范围选择'}</Button>
    {task?<Concepts syncTask={syncTask} access={access} task={task} run={run} page={runsPage} restore={restore} change={setRunsPage} open={selectRun}
        summary={selected?.asset_summary} refreshSummary={history.refresh}/>:
      <History history={history} access={access} page={tasksPage} restore={restore} change={setTasksPage}
        open={id=>{setRestore('');setRunsPage(1);setTask(id);}} selectBaseline={selectBaseline}/>}
  </>;
}

type ListProps={access:Access;page:number;restore:string;change:(page:number)=>void;open:(id:string)=>void};
const row='w-full min-w-0 flex-col items-start whitespace-normal p-3 text-left [overflow-wrap:anywhere]';
const modes:Record<string,string>={full:'全量',incremental:'增量',selected:'指定范围'};
type Summary = Schema['MigrationTaskSummary']['asset_summary'];
const assetTypes = [['ontology','本体'],['semantic_models','语义模型'],['mapping_files','Mapping 文件'],['bindings','绑定条目'],['topics','知识专题']] as const;
function TaskAssets({summary}: {summary:Summary}) {
  if (!summary) return <StatusBadge tone="neutral">资产统计未知</StatusBadge>;
  const count=(n?:number|null)=>summary.complete===true ? n ?? '未知' : n && n>0 ? `${n}（部分统计）` : '未知';
  return <span className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1 text-xs tabular-nums text-[var(--sub)]">
    {summary.complete!==true && <StatusBadge tone="amber">统计不完整</StatusBadge>}
    {assetTypes.map(([key,label])=><span key={key}>{label} 新增 {count(summary[`${key}_created`])} · 复用 {count(summary[`${key}_reused`])}</span>)}
    <span>待绑定指标 {count(summary.pending_metrics_count)}</span>
    <span>待补证 {count(summary.evidence_blocked_count)}</span>
    <span>待裁决 {count(summary.conflict_blocked_count)}</span>
  </span>;
}

type HistoryProps=ListProps & Pick<Props,'selectBaseline'> & {history:ReturnType<typeof useMigrationPage<Schema['MigrationTaskSummary']>>};
function History({history,page,restore,change,open,selectBaseline}:HistoryProps){
  const {data,busy,error,refresh}=history;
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
        <TaskAssets summary={t.asset_summary}/>
        <span className="text-xs text-[var(--muted)]">{new Date(t.created_at).toLocaleString()} · 发布 {t.release_id} · 任务 {t.task_id}</span>
      </Button>
      {selectBaseline && t.mode!=='selected' && t.total>0 && t.merged===t.total &&
        <Button onClick={()=>selectBaseline(t.task_id)}>用作增量基准</Button>}
    </div>)}
    <Pager page={page} pages={data?.total_pages ?? 0} change={change}/>
  </>;
}
function ExpiredDrafts({projectId,run}:{projectId:string;run:string}){
  const [drafts]=useState(()=>Object.values(getRunDraftsSnapshot(projectId,run)).filter(text=>text.trim()));
  return drafts.length ? <Notice tone="warning">排除理由尚未提交，请复制保留。
    {drafts.map((text,i)=><p key={i} className="whitespace-pre-wrap">{text}</p>)}
  </Notice> : null;
}

type ConceptProps=ListProps & {task:string;run:string;summary:Summary;refreshSummary:()=>void;syncTask:(id:string)=>void};
function Concepts({access,task,run,page,restore,change,open,summary,refreshSummary,syncTask}:ConceptProps){
  const [replacement,setReplacement]=useState<{task:string;id:string}>();
  const syncing=replacement?.task===task && run===replacement.id;
  function replace(id:string){
    setReplacement({task,id});
    open(id);
  }
  const restored=useRef<HTMLButtonElement>(null);
  useEffect(()=>{if(restore) restored.current?.focus();},[restore]);
  const {data,busy,error,refresh,conflict}=useMigrationPage<Run>(access,'tasks/'+encodeURIComponent(task)+'?page='+page+'&page_size=10');
  if(data?.items.some(r=>r.project_id!==access.projectId || r.task_id!==task)) return <Notice tone="danger">任务归属不一致，请重新核对。</Notice>;
  return <>
    <PageHeader as="h2" compact title="任务进度" subtitle={syncing?'正在核对新任务…':`任务 ${task} · ${data?.total ?? '…'} 个概念`}
      actions={<Button size="sm" leadingIcon={<RefreshCw size={14} aria-hidden="true"/>} disabled={busy || conflict || syncing} onClick={()=>{refresh();refreshSummary();}}>刷新进度</Button>}/>
    <div aria-live="polite" className="border-y border-[var(--line)] py-2"><TaskAssets summary={syncing?undefined:summary}/></div>
    <SplitPane className="max-h-[72vh] tabular-nums [overflow-wrap:anywhere]" master={syncing?<Notice>正在读取新任务…</Notice>:<div className="space-y-2 p-1">
    {busy && <Notice>正在读取概念…</Notice>}
    {error && <Notice tone="danger">{error}</Notice>}
    {conflict && <ExpiredRuns task={task} access={access} open={replace}/>}
    {data?.items.map(r=><div key={r.synthesis_run_id} className="min-w-0 [overflow-wrap:anywhere]">
      <Button ref={r.synthesis_run_id===restore?restored:undefined} aria-pressed={r.synthesis_run_id===run}
        className={`${row} aria-pressed:bg-[var(--tint)] aria-pressed:font-semibold aria-pressed:text-[var(--accent)]`}
        onClick={()=>open(r.synthesis_run_id)}>
      <strong>{r.target} · <StatusBadge tone={r.blocker || r.review_kind?'amber':'neutral'}>{phase(r)}</StatusBadge></strong>
      <span>出处已归并 {r.coverage.merged}/{r.coverage.denominator} · 未读 {r.coverage.by_status.PENDING ?? 0} · 冲突 {r.coverage.by_status.CONFLICTED ?? 0}</span>
      {r.coverage.routed_statements>0 && <span className="text-xs text-[var(--sub)]">陈述去向 · {routeSummary(r.coverage)}</span>}
      {r.blocker && <span className="rounded-md bg-[var(--warm)] px-2 py-1 text-[var(--warning)]">{operationText(r.blocker)}</span>}
      </Button>
      {r.review_kind && r.synthesis_run_id!==run && <MigrationReviewLink run={r}/>}
    </div>)}
    <Pager page={page} pages={data?.total_pages ?? 0} change={next=>{
      if(run && !confirmDiscardEvidenceDrafts('切换概念页将放弃未保存的排除理由，继续吗？',access.projectId,run)) return;
      open('');
      change(next);
    }}/>
    </div>} detail={<div className="min-w-0 space-y-3 p-1" key={run}>
      {conflict && !syncing?<ExpiredDrafts projectId={access.projectId} run={run}/>:run?<MigrationRun id={run} access={access} onChange={replace} onTaskSync={syncTask}/>:data && <>
        <h3 className="font-semibold">{data.total?'选择概念核对执行':'暂无概念'}</h3>
        {data.total>0 && <p className="text-[var(--sub)]">选择左侧概念，查看冻结核验回执、预算和逐条依据。待补证与待裁决事项请在演进工作台处理。</p>}
        {!!data.items.length && data.items.every(r=>!r.verification_receipt) && <p>历史记录未知</p>}
      </>}
    </div>}/>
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
