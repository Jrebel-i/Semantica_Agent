import {useEffect,useState} from 'react';
import type {components} from '../api/schema.generated';
import type {Report,Result} from './EvaluationReport';
import {modelLabel} from './operationLabels';
import {AccessibleModal} from './AccessibleModal';
import {Button} from './ui/Button';
import {Notice} from './ui/Notice';
import {Panel} from './ui/Panel';

type Props={item:Result;report:Report;busy:boolean;close:()=>void;confirm:()=>void};
const code='max-h-64 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--paper)] p-3';

export function RunConfirmation({project,agent,payload,cases,disabled,close,confirm}:{
  project:string;agent?:string;payload:components['schemas']['Start'];cases:components['schemas']['CaseItem'][];
  disabled:boolean;close:()=>void;confirm:()=>void;
}){
  return <AccessibleModal open title="确认运行评测" onClose={close} description="请核对本人问数权限、个人空间及模型凭据。"
    footer={<>
      <Button data-initial-focus onClick={close}>取消</Button>
      <Button variant="primary" disabled={disabled || !payload.expected_release_id?.trim()} onClick={confirm}>确认开始评测</Button>
    </>}>
    <div className="space-y-3 text-sm [overflow-wrap:anywhere]">
      <Panel variant="subtle" className="space-y-2">
        <p>{project} · Agent {agent} · 模型 {modelLabel(payload.model_id)}</p>
        <p>发布 {payload.expected_release_id || '缺失'} · 已启用 {cases.length} 题</p>
      </Panel>
      <ul className="max-h-64 overflow-y-auto divide-y divide-[var(--line)]">
        {cases.map(row=><li key={row.case_id} className="py-2">{row.case_id} · 修订 {row.revision} · {row.gold.question}</li>)}
      </ul>
      <Notice tone="warning">使用个人模型额度。版本变化时须重新确认，数仓取数另行确认。</Notice>
    </div>
  </AccessibleModal>;
}

export function EvaluationConfirmation({item,report,busy,close,confirm}:Props){
  const query=item.query!;
  const expires=Date.parse(query.expires_at);
  const [expired,setExpired]=useState(!(expires>Date.now()));
  useEffect(()=>{
    let timer:number;
    function check(){
      if(!(expires>Date.now())) return setExpired(true);
      timer=window.setTimeout(check,Math.min(expires-Date.now(),2147483647));
    }
    check();
    return ()=>window.clearTimeout(timer);
  },[expires]);
  return <AccessibleModal open title="确认执行两条评测 SQL" maxWidthClass="max-w-3xl" onClose={()=>{if(!busy) close();}}
    footer={<>
      <Button data-initial-focus disabled={busy} onClick={close}>取消</Button>
      <Button variant="primary" loading={busy}
        disabled={busy || expired || !query.candidate_sql?.trim() || !query.gold_sql?.trim() || !query.token || !query.dialect}
        onClick={confirm}>{busy?'正在提交…':'确认执行两条 SQL'}</Button>
    </>}>
    <div className="space-y-3 text-sm [overflow-wrap:anywhere]">
      <p>{item.case_id} · 修订 {item.revision} · {item.question}</p>
      <p>Agent {report.agent_runner} · 模型 {modelLabel(report.model_id)}</p>
      <p>发布 {report.release_id} · 测试数据版本 {report.data_version} · {query.dialect}</p>
      <Notice tone="warning">将使用本人只读凭据执行下列两条 SQL，比较返回结果。请核对测试环境与查询范围。</Notice>
      <h3 className="font-semibold">候选 SQL</h3>
      <pre className={code}>{query.candidate_sql}</pre>
      <h3 className="font-semibold">金标 SQL</h3>
      <pre className={code}>{query.gold_sql}</pre>
      {expired?<Notice tone="danger">确认已过期，请关闭并刷新报告。</Notice>:<p>有效期至 {new Date(expires).toLocaleString()}</p>}
    </div>
  </AccessibleModal>;
}
