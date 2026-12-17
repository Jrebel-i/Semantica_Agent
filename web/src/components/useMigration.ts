import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard,type ApiResult,type ApiRequestOptions} from '../lib/apiClient';

export type Schema=components['schemas'];
export type Run=Schema['SynthesisRunDetail'];
export type Page<T>={items:T[];page:number;total_pages:number;total:number};
export type Access={
  projectId:string;
  onUnauthorized?:ApiRequestOptions['onUnauthorized'];
  onDenied:()=>void;
};
export const field='min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px] hover:bg-[var(--hover)] disabled:opacity-50';
export const primary='rounded-lg bg-[#24533f] px-3 py-2 text-[13px] font-medium text-white disabled:opacity-50';

export function useMigration({projectId,onUnauthorized,onDenied}:Access){
  const [conflict,setConflict]=useState(false);
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const guard=useRef(new RequestGenerationGuard());
  useEffect(()=>{
    const current=guard.current;
    return ()=>current.abort();
  },[]);
  async function request<T>(load:(signal:AbortSignal)=>Promise<ApiResult<T>>){
    const {signal}=guard.current.next();
    setBusy(true);
    setConflict(false);
    setError('');
    const res=await load(signal);
    if(signal.aborted) return;
    setBusy(false);
    if(res.httpStatus===401 || res.httpStatus===403){
      onDenied();
      if(res.httpStatus===401) onUnauthorized?.(res);
      return;
    }
    if(!res.ok || !res.data){
      setConflict(res.httpStatus===409);
      setError(res.httpStatus===409?'版本或范围已变化，请刷新后重新核对。':res.message || '请求失败，请重试。');
      return;
    }
    return res.data;
  }
  function send<T>(path:string,body?:unknown){
    return request(signal=>apiRequest<T>('/api/v1/distillation/'+encodeURIComponent(projectId)+'/synthesis-'+path,
      {signal,cache:'no-store',method:body?'POST':'GET',body}));
  }
  return {busy,error,conflict,setError,send,request};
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
