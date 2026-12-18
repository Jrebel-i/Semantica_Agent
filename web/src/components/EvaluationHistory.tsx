import {useEffect,useState} from 'react';
import type {components} from '../api/schema.generated';
import {modelLabel} from './operationLabels';
import {apiRequest,type ApiRequestOptions} from '../lib/apiClient';

type Summary=components['schemas']['EvalSummary'];
type Page=components['schemas']['PaginatedData_EvalSummary_'];
const control='rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 hover:bg-[var(--hover)] disabled:opacity-50';
type Props={base:string;projectId:string;busy:boolean;active?:string;baseline?:string;open:(summary:Summary,compare:boolean)=>void;
  deny:(requestId:string|null)=>void;onUnauthorized?:ApiRequestOptions['onUnauthorized']};

export function EvaluationHistory({base,projectId,busy,active,baseline,open,deny,onUnauthorized}:Props){
  const [page,setPage]=useState<Page|null>(null);
  const [query,setQuery]=useState({page:1});
  const [error,setError]=useState('');
  useEffect(()=>{
    const controller=new AbortController();
    const {signal}=controller;
    setPage(null);
    setError('');
    void apiRequest<Page>(base+'?page='+query.page+'&page_size=20',{signal,cache:'no-store',onUnauthorized}).then(res=>{
      if(signal.aborted) return;
      if([401,403].includes(res.httpStatus)) return deny(res.requestId);
      if(!res.ok || !res.data || res.data.page!==query.page || !Array.isArray(res.data.items) ||
        res.data.items.some(item=>item.project_id!==projectId || !item.agent_runner || !item.model_id || !item.release_id || !item.run_id)) return setError('运行记录暂时不可用，请刷新记录。'+(res.requestId?' request_id: '+res.requestId:''));
      setPage(res.data);
    });
    return ()=>controller.abort();
  },[base,projectId,query,onUnauthorized,deny]);

  return <section className="space-y-2">
    <div className="flex flex-wrap items-center gap-2">
      <h3 className="mr-auto font-semibold">我的评测记录</h3>
      <button className={control} disabled={busy} onClick={()=>setQuery({...query})}>刷新记录</button>
      {page && page.total_pages>1 && <>
        第 {page.page} / {page.total_pages} 页
        <button className={control} disabled={busy || page.page<=1} onClick={()=>setQuery({page:page.page-1})}>上一页</button>
        <button className={control} disabled={busy || page.page>=page.total_pages} onClick={()=>setQuery({page:page.page+1})}>下一页</button>
      </>}
    </div>
    {error?<p role="alert">{error}</p>:!page?<p role="status">正在读取运行记录…</p>:
      !page.items.length?<p>暂无运行记录。</p>:
      <div className="max-h-64 divide-y divide-[var(--line)] overflow-auto rounded-xl border border-[var(--line)]">
        {page.items.map(row=><div key={row.run_id} className="flex flex-wrap items-center gap-2 p-3">
          <button className="min-w-0 flex-1 basis-60 text-left hover:underline disabled:opacity-60" disabled={busy || baseline===row.run_id}
            aria-label={'查看运行 '+row.run_id} aria-pressed={active===row.run_id} onClick={()=>open(row,false)}>
            <strong>{row.run_id} · {row.release_id}</strong>
            <span className="block text-xs text-[var(--muted)]">{row.created_at} · Agent {row.agent_runner} · {modelLabel(row.model_id)} · {row.total} 题 · 失败 {row.failed} · 未完成 {row.unfinished} · 未授权 {row.unauthorized}</span>
          </button>
          <button className={control} disabled={busy || active===row.run_id || baseline===row.run_id}
            aria-label={'设为基准 '+row.run_id} onClick={()=>open(row,true)}>{baseline===row.run_id?'已设为基准':'设为基准'}</button>
        </div>)}
      </div>}
  </section>;
}
