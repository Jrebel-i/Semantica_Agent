import {useEffect,useState} from 'react';
import {EvaluationDiagnosticsPanel} from './EvaluationDiagnosticsPanel';
import type {ApiRequestOptions} from '../lib/apiClient';
import {modelLabel} from './operationLabels';
import {EvidenceLocation} from './EvidenceLocation';
import type {components} from '../api/schema.generated';

export type Report=components['schemas']['EvalReport'];
export type Result=components['schemas']['EvalResult'];
type ComparisonReport=components['schemas']['ComparisonReport'];
const statuses={queued:'排队中',running:'评测中',failed:'执行失败',unauthorized:'未运行 · 未授权',pending_confirmation:'待本人确认',
  querying:'查询中',completed:'已完成'};
const failures:Record<string,string>={
  EVAL_MAPPING_UNAVAILABLE:"映射不可用，已拦截",EVAL_JOIN_FANOUT:"关联可能重复累加，已拦截",
  EVAL_CONFIRMATION_EXPIRED:'确认已过期',EVAL_JOB_INTERRUPTED:'任务中断',EVAL_INTERRUPTED:'评测中断',
  EVAL_RESULT_UNVERIFIED:'结果未验证',EVAL_QUERY_FAILED:'取数未成功',EVAL_SNAPSHOT_CHANGED:'评测条件已变化',
};
const percentage=(value:number|null)=>value===null?'不适用':Number((value*100).toFixed(2))+'%';
const verdict=(value:boolean|null)=>value==null?'未验证':value?'通过':'未通过';

function Metrics({report}:{report:Report}){
  return <section className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4">
    <p className="font-semibold">运行 {report.run_id} · {report.created_at}</p>
    <p>固定发布 <code>{report.release_id}</code> · {report.backend} · 数据版本 {report.data_version}</p>
    <p>Agent {report.agent_runner} / 模型 {modelLabel(report.model_id)} · 共 {report.total} 题 · 失败 {report.failed} · 未完成 {report.unfinished} · 未授权 {report.unauthorized}</p>
    <div className="grid gap-3 sm:grid-cols-3">
      {(['recall','clarification','consistency'] as const).map((key,i)=>{
        const metric=report[key];
        return <div className="rounded-lg bg-[var(--rail)] p-3" key={key}>
          <p>{['召回率 @'+report.k,'澄清正确率','结果一致率'][i]}</p>
          <strong>{metric.denominator?percentage(metric.value):'不适用'} · 分母 {metric.denominator}</strong>
        </div>;
      })}
    </div>
  </section>;
}

function Outcomes({item,prior}:{item:Result;prior?:Result}){
  const values=[
    ['召回率',item.recall,prior?.recall],
    ['澄清',item.clarification_ok,prior?.clarification_ok],
    ['业务回答',item.answer_ok,prior?.answer_ok],
    ['结果一致',item.result_ok,prior?.result_ok],
  ] as const;
  return <div className="grid gap-2 text-[13px] sm:grid-cols-2">
    {values.map(([label,now,old])=>{
      const direction=old==null || now==null || item.status!=='completed' || prior?.status!=='completed'?'':
        now>old?'提升':now<old?'退步':'持平';
      const show=(v:typeof now)=>typeof v==='number'?percentage(v):verdict(v);
      return <p key={label}>{label} · {old!==undefined && show(old)+' → '}{show(now)} {direction}</p>;
    })}
  </div>;
}

type Props={report:Report;baseline:Report|null;disabled:boolean;canRun:boolean;confirmable:boolean;
  onUnauthorized?:ApiRequestOptions['onUnauthorized'];review:(item:Result)=>void;retry:(item:Result)=>void};
const action='rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50';
export function EvaluationReport({report,baseline,disabled,canRun,confirmable,review,retry,onUnauthorized}:Props){
  const [serverComparison,setServerComparison]=useState<ComparisonReport | null>(null);
  useEffect(()=>{setServerComparison(null);},[report.project_id,report.run_id,baseline?.run_id]);
  const failure=(result:Result)=>result.status==='completed' && (
    [result.answer_ok,result.clarification_ok,result.result_ok].includes(false) ||
    (result.recall_denominator>0 && (result.recall===0 || result.missing_refs.length>0))
  );
  const previous=new Map(baseline?.items.map(item=>[item.case_id,item]));
  const serverItems=serverComparison &&
    serverComparison.baseline_run.run_id===baseline?.run_id &&
    serverComparison.candidate_run.run_id===report.run_id
    ? new Map(serverComparison.items.map(item=>[item.case_id,item]))
    : null;
  const aligned=report.items.filter(item=>{
    const old=previous.get(item.case_id);
    if (!old || old.revision!==item.revision || old.status==='unauthorized' || item.status==='unauthorized') return false;
    const serverStatus=serverItems?.get(item.case_id)?.status;
    return !serverStatus || !['case_drifted','unauthorized','baseline_only','candidate_only'].includes(serverStatus);
  });
  const present=new Set(report.items.map(item=>item.case_id));
  return <>
    <h3 className="font-semibold">当前报告</h3>
    <Metrics report={report}/>
    {baseline && <>
      <h3 className="font-semibold">基准报告</h3>
      <Metrics report={baseline}/>
      <p>已对齐 {aligned.length} 题{serverItems ? '（已按服务端核验）' : ''}</p>
      <p className="text-[var(--muted)]">汇总按各次运行的完整范围展示。逐题仅比较相同题号和修订，顺序为基准 → 当前。</p>
      {baseline.items.filter(item=>!present.has(item.case_id)).map(item=>
        <p key={item.case_id}>仅基准{item.status==='unauthorized'?' · 基准未授权':''} · {item.case_id} · 修订 {item.revision} · {item.question}</p>)}
    </>}
    <EvaluationDiagnosticsPanel key={report.project_id+'/'+report.run_id} report={report} baseline={baseline}
      onUnauthorized={onUnauthorized} onComparison={setServerComparison}/>
    <h3 className="font-semibold">逐题结果</h3>
    {report.items.map(item=>{
      const old=previous.get(item.case_id);
      const serverStatus=serverItems?.get(item.case_id)?.status;
      const serverDrifted=serverStatus==='case_drifted';
      const authorized=item.status!=='unauthorized' && old?.status!=='unauthorized' && serverStatus!=='unauthorized';
      const prior=authorized && old?.revision===item.revision && !serverDrifted ? old : undefined;
      return <details key={item.case_id} className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4">
        <summary className="cursor-pointer">
          <strong>{item.question}</strong>
          <span className="ml-2 text-[var(--accent)]">{statuses[item.status]}</span>
          {failure(item) &&
            <span className="ml-2 font-medium text-[var(--danger)]">不通过</span>}
          {item.status==='queued' && <span className="ml-2">未运行</span>}
          <span className="mt-1 block text-xs text-[var(--muted)]">{item.case_id} · 修订 {item.revision}</span>
          {old?.status==='unauthorized' && <span className="mr-2">基准未授权</span>}
          {baseline && !prior && (
            !old ? <span>新增题</span>
            : old.revision!==item.revision ? <span>{'修订变化 · '+old.revision+' → '+item.revision}</span>
            : serverDrifted ? <span>金标已漂移（服务端核验）</span>
            : null
          )}
        </summary>
        <p className="text-xs text-[var(--muted)]">本题分母 · 金标引用 {item.recall_denominator} · 需澄清 {item.clarification_denominator} · 已授权 {item.consistency_denominator}</p>
        <Outcomes item={item} prior={prior}/>
        {prior && <p className="text-xs text-[var(--muted)]">基准 · {statuses[prior.status]}{failure(prior) && ' · 不通过'} · 缺失引用 {prior.missing_refs.join('、') || '无'} · 缺失澄清选项 {prior.missing_choices.join('、') || '无'}</p>}
        {item.sources?.map(source=><p key={source.ref+'#'+source.anchor}>本版引用 · <EvidenceLocation item={source}/></p>)}
        {!!item.missing_refs.length && <p>缺失引用 · <code>{item.missing_refs.join('、')}</code></p>}
        {!!item.missing_choices.length && <p>缺失澄清选项 · <span>{item.missing_choices.join('、')}</span></p>}
        {item.error_code && <p>{failures[item.error_code] ?? '请按运行编号核对失败原因'}</p>}
        {canRun && item.status==='failed' && item.retryable && !item.query_exec_ids.length &&
          <button className={action} disabled={disabled} onClick={()=>retry(item)}>重试此题</button>}
        {item.status==='pending_confirmation' && !item.query_exec_ids.length &&
          (confirmable && item.query?<button className={action} disabled={disabled} onClick={()=>review(item)}>核对双 SQL</button>:
            <p>未授权。请核对活动项目、问数权限、个人只读凭据与测试数据版本。</p>)}
        {!!item.query_exec_ids.length && <p>执行编号 · {item.query_exec_ids.join('、')}</p>}
      </details>;
    })}
  </>;
}
