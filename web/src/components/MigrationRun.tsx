import {operationText} from './operationLabels';
import {apiRequest} from '../lib/apiClient';
import { PageHeader } from './ui/PageHeader';
import { Panel } from './ui/Panel';
import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect,useId,useRef,useState} from 'react';
import {StatusBadge} from './ui/StatusBadge';
import {phase,RunProgress} from './MigrationProgress';
import {clearEvidenceDrafts,MigrationEvidence,useHasDirtyEvidenceDrafts} from './MigrationEvidence';
import {useUnsavedChanges} from './UnsavedChanges';
import {useMigration,type Access,type Run,type Schema} from './useMigration';

const actions:Record<string,string>={pause:'暂停',resume:'继续原任务',reanalyze:'用最新版重新分析',cancel:'取消执行'};
type Props={access:Access;id:string;onChange:(id:string)=>void;onTaskSync?:(taskId:string)=>void;onResolved?:()=>void;workbench?:boolean};

export function MigrationReviewLink({run,primary=false}:{run:Run;primary?:boolean}){
  return <a className={primary?'wb-btn wb-btn-primary max-w-full whitespace-normal text-left [overflow-wrap:anywhere]':'inline-flex min-h-9 max-w-full items-center text-[var(--accent)] underline underline-offset-2 [overflow-wrap:anywhere]'}
    href={'/p/'+encodeURIComponent(run.project_id)+'/distillation/all?migration='+encodeURIComponent(run.synthesis_run_id)}>
    在演进工作台查看{run.target} · {phase(run)}</a>;
}

const blockers = {
  conflict:['待裁决','请核对双方出处、适用范围和有效期，确认应采用的口径。','amber'],
  evidence:['待补证','缺少可核验的原文或适用条件，请补充出处和业务依据。','amber'],
  dependency:['依赖受阻','请先核对依赖的定义、映射或上游提案。','amber'],
  technical:['技术故障','执行未完成，请核对失败批次、模型配置和请求回执。','danger'],
  budget:['预算不足','请核对剩余出处和可用额度，必要时联系平台管理员。','danger'],
  authorization:['授权受限','请联系管理员核对项目权限与来源访问范围。','danger'],
  stale:['基准已过期','当前发布或文档快照已变化，需要依据最新版重新核对。','amber'],
} as const;

export function MigrationSummary({run,recover}:{run:Run;recover?:()=>void}){
  const details=run.blocker_details;
  const scope=typeof details?.scope==='string' ? operationText(details.scope) : '';
  const codes=Array.isArray(details?.codes)
    ? details.codes.filter((code):code is string=>typeof code==='string' && /^[A-Z][A-Z0-9_]+$/.test(code) && code!==run.blocker_code)
    : [];
  const info=run.blocker_kind && blockers[run.blocker_kind];
  const outcome=run.outcome && phase({...run,review_kind:null,phase:run.outcome});
  return <div className="space-y-3 text-sm [overflow-wrap:anywhere]">
    {(info || run.blocker || run.blocker_code || scope || codes.length>0) && <section className="space-y-2 border-l-2 border-[var(--warning)] pl-3">
      <div className="flex flex-wrap items-center gap-2">
        {info && <StatusBadge tone={info[2]}>{info[0]}</StatusBadge>}
        {run.blocker && <strong>{operationText(run.blocker)}</strong>}
      </div>
      {info && <p>{info[1]}</p>}
      {scope && <p>适用范围 · <span>{scope}</span></p>}
      <div className="flex flex-wrap gap-2 text-xs text-[var(--sub)]">
        {run.blocker_code && <code>{operationText(run.blocker_code)}</code>}
        {codes.map(code=><code key={code}>{code}</code>)}
      </div>
    </section>}
    {run.baseline_stale && <Notice tone="warning" title="基准快照已更新，原执行证据已过期，无法直接留存或补证"
      action={recover && run.available_actions.includes('reanalyze') && <Button variant="primary" onClick={recover}>{actions.reanalyze}</Button>}/>}
    {outcome && <p aria-live="polite">执行结果 · <strong>{outcome}</strong></p>}
    {run.outcome==='commit_failed' && <Notice tone="warning">请在关联提案中先核对提交回执。结果未知时先对账，基线冲突时核对差异并重新审校，确认失败后再重试。</Notice>}
    {run.outcome==='pending_review' && run.review_history?.some(entry=>entry.decision==='supplement') &&
      <Notice>补证后需人工重审，请在关联提案中核对修订和新增依据。</Notice>}
    {!!run.coverage.destinations?.review_blocker && <Notice tone="warning">只审阻断提案不能直接批准或提交，请先核对阻断陈述与原文。</Notice>}
    {Boolean(run.uncertain_batches || run.unconfirmed_request_ids?.length) && <p>先核对未确认的请求回执，避免重复计费。</p>}
    <RunProgress run={{...run,blocker:null}}/>
  </div>;
}

export function MigrationRun(props:Props){
  return <RunDetail key={JSON.stringify([props.access.projectId,props.id])} {...props}/>;
}

function RunDetail({access,id,onChange,onTaskSync,onResolved,workbench}:Props){
  const [run,setRun]=useState<Run & {uncertain_requests?:string[]}>();
  const requestIds=Array.from(new Set([...(run?.uncertain_requests ?? []),...(run?.unconfirmed_request_ids ?? [])]));
  const needsAck=!!(requestIds.length || run?.uncertain_batches);
  const [confirm,setConfirm]=useState('');
  const [ack,setAck]=useState(false);
  const [reason,setReason]=useState('');
  const [choice,setChoice]=useState<'supplement'|'keep'>('supplement');
  const decisions=(['supplement','keep'] as const).filter(value=>!run?.baseline_stale && run?.available_actions.includes(value));
  const decision=decisions.includes(choice)?choice:decisions.at(0);
  const acknowledgeSupplement=needsAck && decision==='supplement';
  const [supplementAck,setSupplementAck]=useState(false);
  const [validation,setValidation]=useState('');
  const reasonField=useRef<HTMLTextAreaElement>(null);
  const errorId=useId();
  const [attempt,setAttempt]=useState<{key:string;version:number}>();
  useUnsavedChanges(!!reason.trim());
  const {busy,error,setError,send,request,conflict}=useMigration(access);
  const fieldError=workbench && decision ? validation || (attempt ? error : '') : '';
  useEffect(()=>{if(fieldError) reasonField.current?.focus();},[fieldError]);
  const hasDirtyDrafts=useHasDirtyEvidenceDrafts(access.projectId,id);
  useUnsavedChanges(hasDirtyDrafts);
  useEffect(()=>()=>clearEvidenceDrafts(access.projectId,id),[access.projectId,id]);
  const path='runs/'+encodeURIComponent(id);
  async function refresh(){
    setConfirm('');
    setAck(false);
    setSupplementAck(false);
    const data=await request(async signal=>{
      const result=await apiRequest<Run>(`/api/v1/distillation/${encodeURIComponent(access.projectId)}/synthesis-${path}`,{signal,cache:'no-store'});
      if(!signal.aborted && [401,403,404,409].includes(result.httpStatus)) setRun(undefined);
      return result;
    });
    if(data && (data.project_id!==access.projectId || data.synthesis_run_id!==id)){
      setRun(undefined);
      setError('执行归属不一致，请重新核对。');
      return;
    }
    if(data){
      setValidation('');
      if(data.task_id) onTaskSync?.(data.task_id);
      setRun(data);
    }
  }
  useEffect(()=>{void refresh();},[id]);
  useEffect(()=>{
    if(!run || busy || error || confirm || !['queued','pausing'].includes(run.phase)) return;
    const timer=window.setTimeout(()=>void refresh(),5000);
    return ()=>window.clearTimeout(timer);
  },[run,busy,error,confirm]);
  async function act(action:string){
    if(!run || busy || !run.available_actions.includes(action)) return;
    const retry=action==='resume' || action==='reanalyze';
    if(retry && needsAck && !ack) return;
    if(['reanalyze','cancel','resume'].includes(action) && (hasDirtyDrafts || !!reason.trim()) &&
      !window.confirm(`当前有未保存的草稿或理由，${actions[action]}将放弃未保存内容，继续吗？`)) return;
    const result=await send<Schema['SynthesisControlResult']>(path+'/'+action,{
      expected_version:run.version,idempotency_key:crypto.randomUUID(),retry_uncertain:retry && ack,
    });
    setConfirm('');
    setAck(false);
    if(!result) return;
    if(['reanalyze','cancel','resume'].includes(action)) clearEvidenceDrafts(access.projectId,id);
    if(action==='reanalyze' && result.previous_id===id) onChange(result.synthesis_run_id);
    else {
      await refresh();
      if(workbench) onResolved?.();
    }
  }
  async function review(){
    if(!run || !decision || busy || hasDirtyDrafts || conflict || (error && !attempt) || (acknowledgeSupplement && !supplementAck)) return;
    if(!reason.trim()){
      setValidation(decision==='keep'?'请填写沿用现状的理由。':'请填写补充依据。');
      reasonField.current?.focus();
      return;
    }
    const attemptKey=attempt?.version===run.version?attempt.key:crypto.randomUUID();
    setAttempt({version:run.version,key:attemptKey});
    const result=await send<Schema['SynthesisControlResult']>(path+'/review',{
      expected_version:run.version,idempotency_key:attemptKey,decision,reason:reason.trim(),
      ...(acknowledgeSupplement ? {retry_uncertain:true} : {}),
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
  function editReview(){
    if(attempt && !conflict) setError('');
    setValidation('');
    setAttempt(undefined);
  }
  const c=run?.coverage;
  const primaryAction=!decision && !run?.review_kind && !confirm && !run?.proposal_id && !error &&
    ['resume','reanalyze'].find(action=>run?.available_actions.includes(action));
  return <div className="min-w-0 space-y-3 [overflow-wrap:anywhere]">
    <PageHeader as="h2" compact title={run?run.target+' · '+phase(run):'概念进度'}
      actions={<Button variant={error && (!attempt || conflict)?'primary':'secondary'} size="sm" disabled={busy} onClick={()=>void refresh()}>刷新执行</Button>}/>
    {busy && !run && <Notice>正在读取执行…</Notice>}
    {error && !fieldError && <Notice tone="danger">{error}</Notice>}
    {run && c && <>
      <MigrationSummary run={run} recover={!busy && !error && !confirm?()=>needsAck?setConfirm('reanalyze'):void act('reanalyze'):undefined}/>
      {!workbench && !run.baseline_stale && (decision || run.review_kind) && <MigrationReviewLink run={run} primary={!confirm && !error}/>}
      {workbench && run.review_kind && !run.baseline_stale && !decision && <Notice>当前没有可用的业务处理操作，请刷新执行并核对权限。</Notice>}
      {workbench && decision && <Panel title="业务处理" className="space-y-3">
        <p>当前线上口径保持不变。{c.denominator
          ?'请对照下方原文、适用范围与已发布定义。'
          :'冻结版本没有可核验的出处。补充说明会留档，仍需可核验的原文才能生成提案。'}</p>
        <fieldset className="min-w-0 space-y-2" disabled={busy || !!confirm}>
          <legend className="font-medium">处理方式</legend>
          <div className="flex flex-wrap gap-x-5 gap-y-2">
            {decisions.map(value=><label key={value} className="flex min-h-9 items-center gap-2">
              <input type="radio" name={'review-'+id} checked={decision===value}
                onChange={()=>{setChoice(value);editReview();}}/>
              {value==='keep'?'沿用现状':'补充依据并重新核对'}
            </label>)}
          </div>
          <label className="block">{decision==='keep'?'沿用现状的理由':'补充依据'}
            <textarea ref={reasonField} required aria-invalid={!!fieldError} aria-describedby={fieldError?errorId:undefined}
              className="wb-field mt-1 min-h-24 py-2" maxLength={1024} value={reason}
              onChange={e=>{setReason(e.target.value);editReview();}}
              placeholder={decision==='keep'?'为什么保留现有定义？':'说明适用范围、生效时间、计算公式或原文位置。请勿填写敏感信息。'}/>
          </label>
          <p className="text-sm text-[var(--sub)]">{decision==='keep'
            ?'记录理由并结束本次核对，不更改已发布知识。'
            :'将使用平台额度重新比对原文。即使通过核验，变更也须人工审批。'}</p>
          {acknowledgeSupplement && <div className="space-y-1">
            {requestIds.map(id=><p key={id}>{operationText(id)}</p>)}
            <label><input type="checkbox" checked={supplementAck} onChange={e=>setSupplementAck(e.target.checked)}/> 已核对未确认请求，允许补证重试并可能重复计费</label>
          </div>}
          {hasDirtyDrafts && <Notice tone="warning">请先处理下方未保存的排除理由。</Notice>}
          {fieldError && <Notice id={errorId} tone="danger">{fieldError}</Notice>}
          <Button disabled={conflict || (!!error && !attempt) || hasDirtyDrafts || (acknowledgeSupplement && !supplementAck)} variant={confirm || conflict?'secondary':'primary'} onClick={()=>void review()}>
            {decision==='keep'?'确认沿用现状':'提交补证并重新分析'}
          </Button>
        </fieldset>
      </Panel>}
      {!decision && reason.trim() && <Notice tone="warning">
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
      {!run.baseline_stale && <fieldset aria-label="执行操作" className="flex min-w-0 flex-wrap gap-2" disabled={busy || !!error || !!confirm || !!reason.trim()}>
        {run.available_actions.filter(a=>Object.hasOwn(actions,a)).map(a=><Button key={a} variant={a==='cancel'?'danger':a===primaryAction?'primary':'secondary'}
          onClick={()=>a==='cancel'||a==='reanalyze'||(a==='resume' && needsAck)?setConfirm(a):void act(a)}>{actions[a]}</Button>)}
      </fieldset>}
      {confirm && <div className="space-y-2 rounded-lg border border-[var(--line)] p-3">
        {confirm!=='cancel' && needsAck?<>
          <p>请逐笔核对网关请求，重试可能重复计费。</p>
          {requestIds.map(k=><p key={k}>{k}</p>)}
          <label className="block"><input type="checkbox" checked={ack} onChange={e=>setAck(e.target.checked)}/> 已核对以上请求，允许重试</label>
        </>:<p>{confirm==='cancel'?'将停止本次执行，保留已用额度与检查点。':'将按最新发布创建新执行。可核验且输入与配置一致的成功批次会复用，其他批次会重新计费。'}</p>}
        <Button variant={confirm==='cancel'?'danger':'primary'} disabled={busy || (confirm!=='cancel' && needsAck && !ack)} onClick={()=>void act(confirm)}>确认{actions[confirm]}</Button>
        <Button disabled={busy} onClick={()=>{setAck(false);setConfirm('');}}>返回</Button>
      </div>}
      {(!run.review_kind && run.phase!=='kept') && <Panel title="审校提案">
        {run.proposal_id?<a className={!confirm && !error && !run.baseline_stale && !decision && ['commit_failed','pending_review','approved'].includes(run.outcome ?? '')
          ? 'wb-btn wb-btn-primary max-w-full whitespace-normal text-left [overflow-wrap:anywhere]' : 'block text-[var(--accent)] underline underline-offset-2'} target="_blank" rel="noopener noreferrer"
          href={'/p/'+encodeURIComponent(access.projectId)+'/distillation/all?proposal='+encodeURIComponent(run.proposal_id)}>
          核对审校提案 {run.proposal_id} · 修订 {run.revision}（新窗口）</a>:<p>{c.destinations?.skip===c.required_statements && c.required_statements>0?'无需生成资产':'尚无提案'}</p>}
      </Panel>}
      {!error && !run.baseline_stale && <MigrationEvidence access={access} run={run} path={path} refresh={refresh} disabled={busy} key={run.synthesis_run_id}/>}
    </>}
  </div>;
}
