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
type Props={access:Access;id:string;onChange:(id:string)=>void;onResolved?:()=>void;workbench?:boolean};

export function MigrationReviewLink({run}:{run:Run}){
  return <a className="inline-flex min-h-9 items-center text-[var(--accent)] underline underline-offset-2"
    href={'/p/'+encodeURIComponent(run.project_id)+'/distillation/all?migration='+encodeURIComponent(run.synthesis_run_id)}>
    在演进工作台查看{run.target} · {phase(run)}</a>;
}

export function MigrationRun(props:Props){
  return <RunDetail key={JSON.stringify([props.access.projectId,props.id])} {...props}/>;
}

function RunDetail({access,id,onChange,onResolved,workbench}:Props){
  const [run,setRun]=useState<Run>();
  const [confirm,setConfirm]=useState('');
  const [ack,setAck]=useState(false);
  const [reason,setReason]=useState('');
  const [decision,setDecision]=useState<'supplement'|'keep'>('supplement');
  const [attempt,setAttempt]=useState<{key:string;version:number}>();
  useUnsavedChanges(!!reason.trim());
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
    else {
      await refresh();
      if(workbench) onResolved?.();
    }
  }
  async function review(){
    if(!run?.review_kind || busy || !reason.trim() || hasDirtyDrafts) return;
    const attemptKey=attempt?.version===run.version?attempt.key:crypto.randomUUID();
    setAttempt({version:run.version,key:attemptKey});
    const result=await send<Schema['SynthesisControlResult']>(path+'/review',{
      expected_version:run.version,idempotency_key:attemptKey,decision,reason:reason.trim(),
    });
    if(!result) return;
    if(result.synthesis_run_id!==id || result.version!==run.version+1){
      setError('执行已变化，请刷新核对。');
      return;
    }
    setReason('');
    setAttempt(undefined);
    await refresh();
    onResolved?.();
  }
  const c=run?.coverage;
  return <>
    <PageHeader as="h2" compact title={run?run.target+' · '+phase(run):'概念进度'}
      actions={<Button size="sm" disabled={busy} onClick={()=>void refresh()}>刷新执行</Button>}/>
    {busy && !run && <Notice>正在读取执行…</Notice>}
    {error && <Notice tone="danger">{error}</Notice>}
    {run && c && <>
      <RunProgress run={run}/>
      {!workbench && run.review_kind && <MigrationReviewLink run={run}/>}
      {workbench && run.review_kind && <Panel title={phase(run)} className="space-y-3">
        <p>当前线上口径保持不变。{c.denominator
          ?'请对照下方原文、适用范围与已发布定义。'
          :'冻结版本没有可核验的出处。补充说明会留档，仍需可核验的原文才能生成提案。'}</p>
        <fieldset className="space-y-2" disabled={busy || !!confirm}>
          <legend className="font-medium">处理方式</legend>
          <div className="flex flex-wrap gap-x-5 gap-y-2">
            {(['supplement','keep'] as const).map(value=><label key={value} className="flex min-h-9 items-center gap-2">
              <input type="radio" name={'review-'+id} checked={decision===value}
                onChange={()=>{setDecision(value);setAttempt(undefined);}}/>
              {value==='keep'?'沿用现状':'补充依据并重新核对'}
            </label>)}
          </div>
          <label className="block">{decision==='keep'?'沿用现状的理由':'补充依据'}
            <textarea className="wb-field mt-1 min-h-24 py-2" maxLength={1024} value={reason}
              onChange={e=>{setReason(e.target.value);setAttempt(undefined);}}
              placeholder={decision==='keep'?'为什么保留现有定义？':'说明适用范围、生效时间、计算公式或原文位置。请勿填写敏感信息。'}/>
          </label>
          <p className="text-sm text-[var(--sub)]">{decision==='keep'
            ?'记录理由并结束本次核对，不更改已发布知识。'
            :'将使用平台额度重新比对原文。即使通过核验，变更也须人工审批。'}</p>
          {hasDirtyDrafts && <Notice tone="warning">请先处理下方未保存的排除理由。</Notice>}
          <Button disabled={!reason.trim() || !!error || hasDirtyDrafts} variant="primary" onClick={()=>void review()}>
            {decision==='keep'?'确认沿用现状':'提交补证并重新分析'}
          </Button>
        </fieldset>
      </Panel>}
      {!run.review_kind && reason.trim() && <Notice tone="warning">
        执行状态已变化，以下说明尚未提交。请复制保留或清除草稿。
        <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{reason}</p>
        <Button onClick={()=>setReason('')}>清除草稿</Button>
      </Notice>}
      {!!run.review_history?.length && <Panel title="处理记录" className="space-y-3 [overflow-wrap:anywhere]">
        {run.review_history.map(entry=><article key={entry.version}>
          <strong>{entry.decision==='keep'?'沿用现状':'已补证'} · {entry.user_id}</strong>
          <span className="ml-2 text-sm text-[var(--sub)]">{new Date(entry.created_at).toLocaleString()}</span>
          <p>{entry.blocker}</p><p className="whitespace-pre-wrap">{entry.reason}</p>
        </article>)}
      </Panel>}
      <fieldset aria-label="执行操作" className="flex flex-wrap gap-2" disabled={busy || !!error || !!confirm || !!reason.trim()}>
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
      {(!run.review_kind && run.phase!=='kept') && <Panel title="审校提案">
        {run.proposal_id?<a className="block text-[var(--accent)] underline underline-offset-2" target="_blank" rel="noopener noreferrer"
          href={'/p/'+encodeURIComponent(access.projectId)+'/distillation/all?proposal='+encodeURIComponent(run.proposal_id)}>
          核对审校提案 {run.proposal_id} · 修订 {run.revision}（新窗口）</a>:<p>{c.destinations?.skip===c.required_statements && c.required_statements>0?'无需生成资产':'尚无提案'}</p>}
      </Panel>}
      {!error && <MigrationEvidence access={access} run={run} path={path} refresh={refresh} disabled={busy} key={run.synthesis_run_id}/>}
    </>}
  </>;
}
