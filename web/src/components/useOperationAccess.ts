import {useCallback, useLayoutEffect, useRef, useState} from 'react';
import type {ApiRequestOptions} from '../lib/apiClient';

export type AccessResult = {httpStatus:number; requestId:string|null};

// A denied write also invalidates previously loaded details and pending follow-up reads.
export function useOperationAccess(onUnauthorized:ApiRequestOptions['onUnauthorized']) {
  const [denied,setDenied]=useState<{kind:'unauthorized'|'forbidden'; requestId:string|null}|null>(null);
  const active=useRef(true);
  useLayoutEffect(()=>{
    active.current=true;
    return ()=>{active.current=false;};
  },[]);
  const deny=useCallback((res:AccessResult)=>{
    if (!active.current) return true;
    if (![401,403].includes(res.httpStatus)) return false;
    active.current=false;
    setDenied({kind:res.httpStatus===401?'unauthorized':'forbidden',requestId:res.requestId});
    if(res.httpStatus===401) onUnauthorized?.({code:'AUTH_TOKEN_EXPIRED',message:'请重新登录',requestId:res.requestId});
    return true;
  },[onUnauthorized]);
  return {deny,denied};
}
