import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard} from '../lib/apiClient';
import {checkedPlan,inFlight,type Execution,type Plan,type Validation} from '../lib/queryPlan';
import {useChatSessions} from './ChatSessions';

type Queries=components['schemas']['Queries'];

function planConflict(code:string){
  return code==='QUERY_RELEASE_CHANGED'
    ? '发布已切换，请在当前发布下重新提问。'
    : '计划已失效，请重新校验。若已切换发布，请在新发布下重新提问。';
}

function rejected(value:Validation|null){
  const labels={syntax:'只读语法',catalog_schema:'表字段与口径',partition_filter:'分区过滤'};
  const failed=Object.entries(labels).filter(([k])=>value?.checks?.[k]?.passed===false).map(([,label])=>label);
  const errors=Array.isArray(value?.errors)?value.errors.filter(s=>typeof s==='string'):[];
  return [failed.length?failed.join('、')+'未通过':'校验未通过',...errors].join(' · ');
}

export function useMessageQuery(path:string,projectId:string,bound?:boolean){
  const {onUnauthorized,runs}=useChatSessions();
  const guard=useRef(new RequestGenerationGuard());
  const [plan,setPlan]=useState<Plan|null>(null);
  const [rows,setRows]=useState<Execution[]>([]);
  const [busy,setBusy]=useState(true);
  const [notice,setNotice]=useState('');
  const [credentialBlocked,setCredentialBlocked]=useState(false);
  const [refresh,setRefresh]=useState(false);
  const [uncertain,setUncertain]=useState<string|null>(null);
  const active=rows.some(inFlight);

  async function request<T>(action:string,body?:unknown){
    const {signal}=guard.current.next();
    setBusy(true);
    setRefresh(false);
    setNotice('');
    const res=await apiRequest<T>(path+action+'?'+new URLSearchParams({project_id:projectId}),
      {method:body?'POST':'GET',body,cache:'no-store',onUnauthorized,signal});
    if(signal.aborted) return;
    setBusy(false);
    if([401,403].includes(res.httpStatus)){
      runs.revoke();
      return;
    }
    return res;
  }
  async function load(){
    const res=await request<Queries>('queries');
    if(!res) return;
    if(!res.ok || !Array.isArray(res.data?.executions)){
      setRefresh(true);
      return setNotice('无法核对取数记录，请刷新状态。');
    }
    const {executions}=res.data;
    setRows(executions);
    const next=checkedPlan(res.data.plan);
    setPlan(next);
    if(uncertain && !executions.some(r=>r.version===uncertain)){
      setRefresh(true);
      setNotice('提交结果未知，请稍后刷新状态，切勿重复取数。');
    }else setUncertain(null);
  }
  useEffect(()=>{
    setCredentialBlocked(false);
  },[bound]);
  useEffect(()=>{
    const requests=guard.current;
    setCredentialBlocked(false);
    void load();
    return ()=>requests.abort();
  },[path,projectId]);
  useEffect(()=>{
    if(!active || busy || refresh) return;
    const timer=window.setTimeout(()=>void load(),1500);
    return ()=>window.clearTimeout(timer);
  },[rows,busy,refresh]);

  async function revalidate(sql:string,dialect:string){
    setPlan(null);
    const res=await request<Validation>('revalidate-sql',{sql,dialect});
    if(!res) return;
    const next=res.ok && checkedPlan(res.data);
    if(!next){
      if(res.code==='SQL_VALIDATION_FAILED') setNotice(rejected(res.data));
      else if(res.httpStatus===409) setNotice(planConflict(res.code));
      else setNotice('未能完成校验，已保留输入。');
      return false;
    }
    setPlan(next);
    return true;
  }
  async function execute({summary:{version,sha256}}:Plan){
    const res=await request<Execution>('execute-query',{version,sha256});
    if(!res) return;
    if(res.ok && res.data?.query_exec_id && res.data.version===version){
      setCredentialBlocked(false);
      setRows([res.data,...rows]);
    }else if(res.code==='QUERY_TARGET_INVALID'){
      setPlan(null);
      setNotice(res.message);
    }else if(res.code==='QUERY_PLAN_STALE' || res.code==='QUERY_RELEASE_CHANGED'){
      setNotice(planConflict(res.code));
    }else if(res.httpStatus===412){
      setCredentialBlocked(true);
      setNotice('请绑定个人只读取数凭据后，再重新打开会话。');
    }else{
      setRefresh(true);
      if(res.code==='QUERY_IN_PROGRESS') return setNotice('已有查询正在处理，请刷新状态。');
      setUncertain(version);
      setNotice('提交结果未知，请稍后刷新状态，切勿重复取数。');
    }
  }
  return {plan,rows,busy,active,notice,credentialBlocked,refresh,load,revalidate,execute};
}
