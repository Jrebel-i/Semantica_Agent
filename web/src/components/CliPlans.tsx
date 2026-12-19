import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard} from '../lib/apiClient';
import {isPlanSummary,type PlanSummary} from '../lib/queryPlan';
import {AccessibleModal} from './AccessibleModal';
import {useChatSessions} from './ChatSessions';
import {QueryScope} from './QueryCard';
import {CliPhysicalRequest,PhysicalColumns,isPurpose,isScope,type Purpose,type Decision} from './CliPhysicalRequest';

const purposesPath='/api/v1/chat/physical-requests';

type Plan=components['schemas']['CliPlan'] & {plan_summary:PlanSummary};
const control='rounded-lg border border-[var(--line)] px-3 py-2 enabled:hover:bg-[var(--hover)] disabled:opacity-50';

function isPlan(value:unknown,projectId:string):value is Plan {
  if(!value || typeof value!=='object') return false;
  const row=value as Partial<Plan>;
  return row.project_id===projectId && typeof row.confirmed==='boolean' &&
    [row.sa_id,row.sa_name,row.sql,row.created_at].every(v=>typeof v==='string' && v.trim()) &&
    isPlanSummary(row.plan_summary) && row.plan_summary.version===row.plan_id &&
    (row.plan_summary.request_type==='physical_check' ?
      typeof row.physical_request_id==='string' && /^[a-f0-9]{64}$/.test(row.physical_request_id) &&
      isScope(row.plan_summary.physical_scope) &&
      JSON.stringify(row.plan_summary.tables)===JSON.stringify(row.plan_summary.physical_scope.map(s=>s.table)) :
      row.physical_request_id==null);
}

export function CliPlans({projectId,bound,openSignal,hideTrigger}:{projectId:string;bound:boolean;openSignal?:number;hideTrigger?:boolean}){
  const {onUnauthorized}=useChatSessions();
  const requests=useRef(new RequestGenerationGuard());
  const [now,tick]=useState(Date.now);
  const previous=useRef<string|null>(null);
  const [problem,setProblem]=useState('');
  const [open,setOpen]=useState(false);
  const [busy,setBusy]=useState(false);
  const [items,setItems]=useState<Plan[]>([]);
  const [cards,setCards]=useState<Purpose[]>([]);
  const [feedback,setFeedback]=useState('');
  const [selected,select]=useState<Plan|null>(null);
  useEffect(()=>{
    const guard=requests.current;
    return ()=>guard.abort();
  },[]);

  useEffect(()=>{
    const deadlines=[...items.map(p=>p.plan_summary.expires_at),...cards.map(c=>c.expires_at)].map(t=>t*1000).filter(t=>t>now);
    if(!deadlines.length) return;
    const timer=window.setTimeout(()=>tick(Date.now()),Math.min(Math.min(...deadlines)-Date.now(),2_147_483_647));
    return ()=>window.clearTimeout(timer);
  },[items,cards,now]);

  async function load(plan?:Plan,decision?:{card:Purpose;action:Decision}){
    const card=decision?.card;
    if ((plan && (!bound || plan.confirmed || !isPlan(plan,projectId))) || (card && !isPurpose(card,projectId))) return;
    const expiry=card?.expires_at ?? plan?.plan_summary.expires_at;
    if(expiry && Date.now()>=expiry*1000) return tick(Date.now());
    setFeedback('');
    tick(Date.now());
    const {signal}=requests.current.next();
    setProblem('');
    setOpen(true);
    setBusy(true);
    const query='?'+new URLSearchParams({project_id:projectId});
    const opts={signal,onUnauthorized,cache:'no-store' as const};
    const plansPath='/api/v1/chat/plans';
    let path=plansPath;
    let body;
    if(decision){
      path=`${purposesPath}/${decision.card.request_id}/${decision.action}`;
      body={sha256:decision.card.sql_sha256};
    }else if(plan){
      path+=`/${encodeURIComponent(plan.plan_id)}/confirm`;
      body={version:plan.plan_id,sha256:plan.plan_summary.sha256};
    }
    const [primary,pending]=await Promise.all([
      apiRequest<unknown>(path+query,{...opts,...(body && {method:'POST',body})}),
      body?null:apiRequest<{items:unknown[]}>(purposesPath+query,opts),
    ]);
    if(signal.aborted) return;
    tick(Date.now());
    setBusy(false);
    const result=pending && !pending.ok?pending:primary;
    const data=result.data;
    if(result.ok && card && decision?.action==='cancel' && data===null){
      setCards(cards.filter(c=>c!==card));
      return setFeedback('已取消请求，未提交查询。');
    }
    if(result.ok && data && typeof data==='object'){
      if(card && decision?.action==='declare' && isPlan(data,projectId) && !data.confirmed &&
        data.physical_request_id===card.request_id &&
        data.sa_id===card.sa_id && data.sa_name===card.sa_name && data.sql===card.sql &&
        data.plan_summary.request_type==='physical_check' && data.plan_summary.sha256===card.sql_sha256 &&
        data.plan_summary.release_id===card.release_id && data.plan_summary.dialect===card.dialect &&
        data.plan_summary.expires_at<=card.expires_at &&
        JSON.stringify(data.plan_summary.physical_scope)===JSON.stringify(card.scope)){
        setCards(cards.filter(c=>c!==card));
        setItems([data,...items]);
        return select(data);
      }
      const requests=pending?.data?.items;
      if(Array.isArray(requests) && requests.every((c):c is Purpose=>isPurpose(c,projectId)) &&
        new Set(requests.map(c=>c.request_id)).size===requests.length && 'items' in data && Array.isArray(data.items) &&
        data.items.every((item:unknown)=>isPlan(item,projectId)) &&
        new Set(data.items.map((item:Plan)=>item.plan_id)).size===data.items.length){
        setCards(requests);
        return setItems(data.items);
      }
      if(plan && isPlan(data,projectId) && data.confirmed && data.plan_id===plan.plan_id &&
        data.physical_request_id===plan.physical_request_id && data.sa_name===plan.sa_name &&
        data.sa_id===plan.sa_id && data.sql===plan.sql && data.created_at===plan.created_at &&
        (Object.keys(plan.plan_summary) as (keyof PlanSummary)[]).every(key=>
          JSON.stringify(data.plan_summary[key])===JSON.stringify(plan.plan_summary[key]))){
        select(data);
        return setItems(items.map(item=>item===plan?data:item));
      }
    }
    select(null);
    setItems([]);
    setCards([]);
    if(card && [409,410,422].includes(result.httpStatus)) return setProblem('请求已过期或状态已变化，请重新加载核对。'+(result.code==='QUERY_TARGET_INVALID'?result.message:''));
    if([401,403,404].includes(result.httpStatus)) return setProblem('当前无权访问，或请求、计划已移除。请核对项目和账号。');
    if(result.httpStatus===412) return setProblem('请绑定个人只读取数凭据后再试。');
    if(result.code==='QUERY_TARGET_INVALID') return setProblem(result.message);
    if([409,410,422].includes(result.httpStatus)) return setProblem('计划已失效或状态已变化。请重新加载核对，失效时回到原 CLI 会话重新校验并确认。');
    if(!result.ok) return setProblem('暂时无法确认计划状态，请重新加载核对。');
    setProblem('计划信息异常，请求或计划不属于当前项目或内容不匹配。请重新加载。');
  }

  function close(){
    requests.current.abort();
    setCards([]);
    setItems([]);
    select(null);
    previous.current=null;
    setBusy(false);
    setOpen(false);
  }

  const notice=selected && (
    selected.plan_summary.expires_at*1000<=now?'计划已过期，请回到原 CLI 会话重新校验并确认。':
    selected.confirmed?'已授权，请返回原 CLI 会话，在原 MCP 会话中执行。':
    !bound?'请绑定个人只读取数凭据后再确认。':''
  );
  const lastSignal=useRef(openSignal ?? 0);
  useEffect(()=>{
    if(openSignal && openSignal!==lastSignal.current){
      lastSignal.current=openSignal;
      void load();
    }
  },[openSignal]);

  return <>
    {!hideTrigger && <button className={control} onClick={()=>void load()}>确认 CLI 取数</button>}
    <AccessibleModal open={open} title="CLI 物理核查声明与执行计划确认" maxWidthClass="max-w-2xl" onClose={close}
      description="声明目的后需另行确认执行计划。仅授权原 MCP 会话使用相同 SQL 和方言执行一次，请返回原客户端执行。">
      <div className="space-y-3 [overflow-wrap:anywhere]">
        <p>当前项目 · {projectId}</p>
        {busy && <p role="status">正在同步取数计划…</p>}
        {problem && <><p role="alert">{problem}</p><button autoFocus className={control} onClick={()=>void load()}>重新加载</button></>}
        {feedback && <p role="status">{feedback}</p>}
        {!selected && cards.map(card=><CliPhysicalRequest key={card.request_id} card={card} now={now} busy={busy}
          decide={action=>void load(undefined,{card,action})}/>)}
        {!busy && !problem && !cards.length && !items.length && <p>暂无 CLI 取数计划。</p>}
        {selected?<div className="space-y-3">
          <button autoFocus className={control} disabled={busy} onClick={()=>{
            previous.current=selected.plan_id;
            select(null);
          }}>返回计划列表</button>
          <h3 className="font-semibold">{selected.sa_name} · {selected.sa_id} · {selected.created_at}</h3>
          {selected.plan_summary.request_type==='physical_check' && Array.isArray(selected.plan_summary.physical_scope) && <>
            <h3 className="font-semibold">第二步 · 执行计划确认</h3>
            <p>请求 <code>{selected.physical_request_id}</code></p>
            <PhysicalColumns scope={selected.plan_summary.physical_scope}/>
          </>}
          <QueryScope summary={selected.plan_summary}/>
          <pre className="whitespace-pre-wrap rounded-lg bg-[var(--paper)] p-3">{selected.sql}</pre>
          {notice?<p tabIndex={-1} ref={node=>{if(node && selected.confirmed) node.focus();}} role="status">{notice}</p>:
            <button className={control} disabled={busy} onClick={()=>void load(selected)}>{selected.plan_summary.request_type==='physical_check'?'确认执行此计划一次':'仅授权此计划一次'}</button>}
        </div>:items.map(item=><button key={item.plan_id} ref={node=>{
          if(node && previous.current===item.plan_id){
            previous.current=null;
            node.focus();
          }
        }} disabled={busy} className={control+' block w-full text-left'} onClick={()=>select(item)}>
          {item.physical_request_id && <span className="block font-semibold">仅核对物理数据，未核验业务口径 · 请求 {item.physical_request_id}</span>}
          <strong>{item.sa_name} · {item.sa_id}</strong>
          <span className="block">{item.created_at} · {item.plan_summary.dialect} · {item.plan_id} · {item.plan_summary.expires_at*1000<=now?'已过期':item.confirmed?'已授权':'待确认'}</span>
          <code className="block truncate">{item.sql}</code>
        </button>)}
      </div>
    </AccessibleModal>
  </>;
}
