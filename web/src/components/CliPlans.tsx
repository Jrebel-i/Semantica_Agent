import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard} from '../lib/apiClient';
import {isPlanSummary,type PlanSummary} from '../lib/queryPlan';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';
import {QueryScope} from './QueryCard';

type Plan=components['schemas']['CliPlan'] & {plan_summary:PlanSummary};
const control='rounded-lg border border-[var(--line)] px-3 py-2 enabled:hover:bg-[var(--hover)] disabled:opacity-50';

function isPlan(value:unknown,projectId:string):value is Plan {
  if(!value || typeof value!=='object') return false;
  const row=value as Partial<Plan>;
  return row.project_id===projectId && typeof row.confirmed==='boolean' &&
    [row.sa_id,row.sa_name,row.sql,row.created_at].every(v=>typeof v==='string' && v.trim()) &&
    isPlanSummary(row.plan_summary) && row.plan_summary.version===row.plan_id;
}

export function CliPlans({projectId,bound}:{projectId:string;bound:boolean}){
  const {onUnauthorized}=useChatSessions();
  const requests=useRef(new RequestGenerationGuard());
  const [now,tick]=useState(Date.now);
  const previous=useRef<string|null>(null);
  const [problem,setProblem]=useState('');
  const [open,setOpen]=useState(false);
  const [busy,setBusy]=useState(false);
  const [items,setItems]=useState<Plan[]>([]);
  const [selected,select]=useState<Plan|null>(null);
  useEffect(()=>{
    const guard=requests.current;
    return ()=>guard.abort();
  },[]);

  useEffect(()=>{
    const deadlines=items.map(p=>p.plan_summary.expires_at*1000).filter(t=>t>now);
    if(!deadlines.length) return;
    const timer=window.setTimeout(()=>tick(Date.now()),Math.min(Math.min(...deadlines)-Date.now(),2_147_483_647));
    return ()=>window.clearTimeout(timer);
  },[items,now]);

  async function load(plan?:Plan){
    if(plan && Date.now()>=plan.plan_summary.expires_at*1000) return tick(Date.now());
    tick(Date.now());
    const {signal}=requests.current.next();
    setProblem('');
    setOpen(true);
    setBusy(true);
    const suffix=plan?'/'+encodeURIComponent(plan.plan_id)+'/confirm':'';
    const result=await apiRequest<unknown>('/api/v1/chat/plans'+suffix+'?'+new URLSearchParams({project_id:projectId}),{
      signal,onUnauthorized,cache:'no-store',
      ...(plan && {method:'POST',body:{version:plan.plan_id,sha256:plan.plan_summary.sha256}}),
    });
    if(signal.aborted) return;
    setBusy(false);
    const data=result.data;
    if(result.ok && data && typeof data==='object'){
      if(!plan && 'items' in data && Array.isArray(data.items) &&
        data.items.every((item:unknown)=>isPlan(item,projectId)) &&
        new Set(data.items.map((item:Plan)=>item.plan_id)).size===data.items.length){
        return setItems(data.items);
      }
      if(plan && isPlan(data,projectId) && data.confirmed && data.plan_id===plan.plan_id &&
        data.sa_id===plan.sa_id && data.sql===plan.sql && data.created_at===plan.created_at &&
        (Object.keys(plan.plan_summary) as (keyof PlanSummary)[]).every(key=>
          JSON.stringify(data.plan_summary[key])===JSON.stringify(plan.plan_summary[key]))){
        select(data);
        return setItems(items.map(item=>item===plan?data:item));
      }
    }
    select(null);
    setItems([]);
    if([401,403,404].includes(result.httpStatus)) return setProblem('当前无权访问或计划已移除。');
    if(result.httpStatus===412) return setProblem('请绑定个人只读取数凭据后再试。');
    if(result.code==='QUERY_TARGET_INVALID') return setProblem(result.message);
    if([409,410,422].includes(result.httpStatus)) return setProblem('计划已失效或状态已变化。请重新加载核对，失效时回到原 CLI 会话重新校验并确认。');
    if(!result.ok) return setProblem('暂时无法确认计划状态，请重新加载核对。');
    setProblem('计划信息异常，请重新加载。');
  }

  function close(){
    requests.current.abort();
    setItems([]);
    select(null);
    previous.current=null;
    setOpen(false);
  }

  const notice=selected && (
    selected.plan_summary.expires_at*1000<=now?'计划已过期，请回到原 CLI 会话重新校验并确认。':
    selected.confirmed?'已授权，请返回原 CLI 会话继续取数。':
    !bound?'请绑定个人只读取数凭据后再确认。':''
  );
  return <>
    <button className={control} onClick={()=>void load()}>确认 CLI 取数</button>
    <AccessibleModal open={open} title="我的 CLI 取数计划" maxWidthClass="max-w-2xl" onClose={close}
      description="仅授权原 CLI 会话使用相同 SQL 和方言执行一次。确认后仍需回到 CLI 发起取数。">
      <div className="space-y-3 [overflow-wrap:anywhere]">
        <p>当前项目 · {projectId}</p>
        {busy && <p role="status">正在同步取数计划…</p>}
        {problem && <><p role="alert">{problem}</p><button autoFocus className={control} onClick={()=>void load()}>重新加载</button></>}
        {!busy && !problem && !items.length && <p>暂无 CLI 取数计划。</p>}
        {selected?<div className="space-y-3">
          <button autoFocus className={control} disabled={busy} onClick={()=>{
            previous.current=selected.plan_id;
            select(null);
          }}>返回计划列表</button>
          <h3 className="font-semibold">{selected.sa_name} · {selected.sa_id} · {selected.created_at}</h3>
          <QueryScope summary={selected.plan_summary}/>
          <pre className="whitespace-pre-wrap rounded-lg bg-[var(--paper)] p-3">{selected.sql}</pre>
          {notice?<p tabIndex={-1} ref={node=>{if(node && selected.confirmed) node.focus();}} role="status">{notice}</p>:
            <button className={control} disabled={busy} onClick={()=>void load(selected)}>仅授权此计划一次</button>}
        </div>:items.map(item=><button key={item.plan_id} ref={node=>{
          if(node && previous.current===item.plan_id){
            previous.current=null;
            node.focus();
          }
        }} className={control+' block w-full text-left'} onClick={()=>select(item)}>
          <strong>{item.sa_name} · {item.sa_id}</strong>
          <span className="block">{item.created_at} · {item.plan_summary.dialect} · {item.plan_id} · {item.plan_summary.expires_at*1000<=now?'已过期':item.confirmed?'已授权':'待确认'}</span>
          <code className="block truncate">{item.sql}</code>
        </button>)}
      </div>
    </AccessibleModal>
  </>;
}
