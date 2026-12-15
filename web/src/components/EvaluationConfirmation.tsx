import {useEffect,useState} from 'react';
import type {Report,Result} from './EvaluationReport';
import {AccessibleModal} from './AccessibleModal';

type Props={item:Result;report:Report;busy:boolean;close:()=>void;confirm:()=>void};
const code='max-h-64 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--paper)] p-3';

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
  return <AccessibleModal open title="确认执行两条评测 SQL" maxWidthClass="max-w-3xl" onClose={close}>
    <div className="space-y-3 text-sm [overflow-wrap:anywhere]">
      <p>{item.case_id} · 修订 {item.revision} · {item.question}</p>
      <p>发布 {report.release_id} · 测试数据版本 {report.data_version} · {query.dialect}</p>
      <p>将使用本人只读凭据执行下列两条 SQL，比较返回结果。请核对测试环境与查询范围。</p>
      <h3 className="font-semibold">候选 SQL</h3>
      <pre className={code}>{query.candidate_sql}</pre>
      <h3 className="font-semibold">金标 SQL</h3>
      <pre className={code}>{query.gold_sql}</pre>
      {expired?<p role="alert">确认已过期，请关闭并刷新报告。</p>:<p>有效期至 {new Date(expires).toLocaleString()}</p>}
      <button className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50"
        disabled={busy || expired || !query.candidate_sql?.trim() || !query.gold_sql?.trim() || !query.token || !query.dialect}
        onClick={confirm}>{busy?'正在提交…':'确认执行两条 SQL'}</button>
    </div>
  </AccessibleModal>;
}
