import {ModelRecord} from './MigrationModels';
import {field,type Run} from './useMigration';

const phases:Record<string,string>={
  queued:'排队或分析中',pausing:'正在暂停',paused:'已暂停',cancelled:'已取消',merged:'已归并',
  discovered:'已发现',blocked:'待核对',failed:'失败',
};
export function phase(run:Run){
  return phases[run.phase] ?? run.phase;
}
export function RunProgress({run}:{run:Run}){
  const c=run.coverage;
  return <div className="space-y-2 rounded-xl bg-[var(--tint)] p-3 [overflow-wrap:anywhere]">
    <p>发布 {run.release_id} · 执行版本 {run.version}</p>
    <ModelRecord/>
    <p>{c.denominator?'已发现的适用出处 '+c.denominator+' 处':'无适用证据'}</p>
    <p>失败出处 {c.by_status.FAILED ?? 0} · 不确定批次 {run.uncertain_batches ?? '未知'}</p>
    {run.available_actions?.includes('resume') && <p>长文可从检查点继续，未读和失败出处仍需核实。重试不确定批次前请核对请求，避免重复计费。</p>}
    {run.blocker && /模型|预算|窗口/.test(run.blocker) && <p>请联系平台管理员核对推理模型、核对模型和各自预算。</p>}
    <p>核实 {c.verified} · 归并 {c.merged} · 未读 {c.by_status.PENDING ?? 0} · 冲突 {c.by_status.CONFLICTED ?? 0}</p>
    {c.denominator>0 && <p>核实率 {(c.verified*100/c.denominator).toFixed(1)}% · 归并率 {(c.merged*100/c.denominator).toFixed(1)}%</p>}
    <p>已用 {run.usage.batches} 批 · 输入 {run.usage.input_tokens}/{run.usage.input_limit} · 输出 {run.usage.output_tokens}/{run.usage.output_limit} tokens</p>
    {c.required_statements>0 && <p>必要陈述 {c.required_statements} 条 · 已确认去向 {c.routed_statements} 条</p>}
    {run.blocker && <p>{run.blocker.startsWith('业务分歧')?'':'技术阻断 · '}{run.blocker}</p>}
    {c.blocked && <p>整份修订暂不能批准，请逐条核对依据。</p>}
  </div>;
}
export function Pager({page,pages,change}:{page:number;pages:number;change:(n:number)=>void}){
  return pages>1?<div className="flex flex-wrap items-center justify-between gap-2">
    <button className={field} disabled={page===1} onClick={()=>change(page-1)}>上一页</button>
    <span>第 {page} / {pages} 页</span>
    <button className={field} disabled={page>=pages} onClick={()=>change(page+1)}>下一页</button>
  </div>:null;
}
