import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard,type ApiResult,type ApiRequestOptions} from '../lib/apiClient';

export type Schema=components['schemas'];
export type Run=Schema['SynthesisRunDetail'];
export type Page<T>={items:T[];page:number;total_pages:number;total:number};
export type Access={
  projectId:string;
  onUnauthorized?:ApiRequestOptions['onUnauthorized'];
  onDenied:(result:ApiResult<unknown>)=>void;
};
export const field='min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px] hover:bg-[var(--hover)] disabled:opacity-50';
export const primary='rounded-lg bg-[#24533f] px-3 py-2 text-[13px] font-medium text-white disabled:opacity-50';

export function migrationIssue(code:string){
  if(code==='A_SNAPSHOT_MISMATCH') return '导入清单不匹配，请刷新原文与版本。';
  if(code==='SYNTHESIS_SCOPE_CHANGED') return '范围或基准不可用，请核对废弃状态和当前发布后重新预览。';
  if(code==='SYNTHESIS_BUDGET_EXHAUSTED') return '任务或概念剩余额度不足，请核对已用预算。';
  if(code==='SYNTHESIS_ALREADY_LINKED') return '提案已关联迁移任务，请核对原任务。';
  if(code==='INVALID_EXCLUSION') return '排除理由不符合要求，请移除敏感内容后重试。';
  if(code==='PLATFORM_MODEL_NOT_CONFIGURED') return '平台模型网关未配置，请联系平台管理员。';
  if(/PLATFORM.*(KEY|SK|CREDENTIAL)|CREDENTIAL_/.test(code)) return '平台凭据不可用，请联系平台管理员。';
  if(/BUDGET|MODEL_WINDOW/.test(code)) return '模型预算缺失或窗口不足，请联系平台管理员核对预算。';
  if(code==='MODEL_CALL_ACTIVE') return '模型仍在调用中，请等待当前分片完成。';
  if(code==='MODEL_RESULT_UNKNOWN') return '本次调用结果未知，请核对请求回执后再重试。';
  if(code==='MIGRATION_MODEL_OUTPUT_LIMIT') return '模型输出达到上限，请核对失败分片和输出预算。';
  if(/MODEL.*(CONFIG|AVAILABLE|MISSING)|PLATFORM_MODEL/.test(code)) return '平台模型不可用，请联系平台管理员核对模型及预算。';
  return '';
}

export function useMigration({projectId,onUnauthorized,onDenied}:Access){
  const [conflict,setConflict]=useState(false);
  const [error,setError]=useState('');
  const [uncertain,setUncertain]=useState(false);
  const [busy,setBusy]=useState(false);
  const guard=useRef(new RequestGenerationGuard());
  useEffect(()=>{
    const current=guard.current;
    return ()=>current.abort();
  },[projectId]);
  async function request<T>(load:(signal:AbortSignal)=>Promise<ApiResult<T>>){
    const {signal}=guard.current.next();
    setBusy(true);
    setUncertain(false);
    setConflict(false);
    setError('');
    const res=await load(signal);
    if(signal.aborted) return;
    setBusy(false);
    if(res.httpStatus===401 || res.httpStatus===403){
      onDenied(res);
      if(res.httpStatus===401) onUnauthorized?.(res);
      return;
    }
    if(!res.ok || !res.data){
      setConflict(res.httpStatus===409);
      setUncertain(!res.httpStatus || res.httpStatus>=500 || res.httpStatus===408 || res.httpStatus<400);
      setError(migrationIssue(res.code) || (res.httpStatus===409?'版本或范围已变化，请刷新后重新核对。':'请求失败，请核对范围和授权后重试。'));
      return;
    }
    return res.data;
  }
  function send<T>(path:string,body?:unknown){
    return request(signal=>apiRequest<T>('/api/v1/distillation/'+encodeURIComponent(projectId)+'/synthesis-'+path,
      {signal,cache:'no-store',method:body?'POST':'GET',body}));
  }
  function cancel(){
    guard.current.abort();
    setBusy(false);
    setUncertain(false);
    setConflict(false);
    setError('');
  }
  return {busy,error,conflict,uncertain,setError,send,request,cancel};
}

export function useMigrationPage<T,Result extends Page<T> = Page<T>>(access:Access,path:string){
  const {send,busy,error,conflict}=useMigration(access);
  const [data,setData]=useState<Result>();
  const [revision,setRevision]=useState(0);
  const refresh=()=>setRevision(v=>v+1);
  useEffect(()=>{
    setData(undefined);
    let current=true;
    void send<Result>(path).then(result=>{if(current) setData(result);});
    return ()=>{current=false;};
  },[access.projectId,path,revision]);
  return {data,busy,error,conflict,refresh};
}
