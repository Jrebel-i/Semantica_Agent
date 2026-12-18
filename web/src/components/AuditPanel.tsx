import {useEffect,useRef,useState} from 'react';
import {apiRequest,requestAuditCsv,RequestGenerationGuard,type ApiRequestOptions,type ApiResult} from '../lib/apiClient';
import {StatusBadge} from './ui/StatusBadge';
import {validAuditPage,type AuditPage} from '../lib/audit';

const root='/api/v1/admin/audit-logs';
const changed='审计记录已变化，请重新查询。';

function Records({data,trace,disabled}:{data:AuditPage;trace:(id:string)=>void;disabled:boolean}){
  return <>
    <p className="text-xs text-[var(--muted)]">当前 API 实例启动以来，链路上报丢弃 {data.traces_dropped} 条。审计事件独立保存。</p>
    <ol className="divide-y divide-[var(--line)]">
      {data.items.map(row=><li key={row.audit_id} className="space-y-2 py-4 [overflow-wrap:anywhere]">
        <div className="flex flex-wrap items-center gap-2">
          <StatusBadge tone="neutral">{row.category==='iam'?'权限':'取数'}</StatusBadge>
          <strong>{row.action}</strong>
          <span>{row.outcome}</span>
          <time className="text-xs tabular-nums text-[var(--muted)] sm:ml-auto" dateTime={row.created_at}>
            {new Date(row.created_at).toISOString().slice(0,19).replace('T',' ')} UTC
          </time>
        </div>
        <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-6 [&_dt]:text-xs [&_dt]:text-[var(--muted)]">
          <div><dt>请求号</dt><dd>
            <button className="max-w-full text-left text-[var(--accent)] underline underline-offset-2 disabled:opacity-50"
              disabled={disabled} aria-label={'追溯请求 '+row.request_id}
              onClick={()=>trace(row.request_id)}>{row.request_id}</button>
          </dd></div>
          <div><dt>操作者</dt><dd>{row.actor_user_id ?? '—'}</dd></div>
          <div><dt>项目</dt><dd>{row.project_id ?? '—'}</dd></div>
          <div><dt>目标</dt><dd>{row.target_id ?? '—'}</dd></div>
          <div><dt>发布版本</dt><dd>{row.release_id ?? '—'}</dd></div>
          <div><dt>审计编号</dt><dd>{row.audit_id}</dd></div>
        </dl>
      </li>)}
    </ol>
  </>;
}

const fields={keyword:'关键词',request_id:'请求号',actor_user_id:'操作者编号',project_id:'项目编号',action:'动作',outcome:'结果',target_id:'目标编号'};
const empty={keyword:'',request_id:'',actor_user_id:'',project_id:'',action:'',outcome:'',target_id:'',category:''};
const control='min-w-0 rounded-lg border border-[var(--line)] px-3 py-2 disabled:opacity-50';
const button=control+' bg-[var(--sheet)] enabled:hover:bg-[var(--hover)]';
export function AuditPanel({onUnauthorized}:Pick<ApiRequestOptions,'onUnauthorized'>){
  const focusPage=useRef(false);
  const request=useRef<HTMLInputElement>(null);
  const guard=useRef(new RequestGenerationGuard()).current;
  const [data,setData]=useState<AuditPage|null>(null);
  const [draft,setDraft]=useState(empty);
  const [applied,setApplied]=useState<{filters:typeof empty;page:number;cutoff?:string}>({filters:empty,page:1});
  const [problem,setProblem]=useState('');
  const [notice,setNotice]=useState('');
  const [saving,setSaving]=useState(false);
  const dirty=Object.keys(empty).some(key=>draft[key as keyof typeof empty]!==applied.filters[key as keyof typeof empty]);
  const filters=new URLSearchParams(Object.entries(applied.filters).filter(([,value])=>value)).toString();
  const [requestId,setRequestId]=useState<string|null>(null);
  const [denied,setDenied]=useState(false);
  function blocked(res:ApiResult<unknown>){
    setRequestId(res.requestId);
    if(res.httpStatus===409 && res.code==='AUDIT_SNAPSHOT_CHANGED'){
      setData(null);
      setProblem(changed);
      return true;
    }
    if(res.httpStatus!==401 && res.httpStatus!==403) return false;
    setData(null);
    setDenied(true);
    setProblem('当前账号无权查看审计台账。');
    if(res.httpStatus===401) onUnauthorized?.({code:'UNAUTHORIZED',message:'登录已失效，请重新登录。',requestId:null});
    return true;
  }
  useEffect(()=>{
    const {signal}=guard.next();
    setData(null);
    setProblem('');
    setNotice('');
    setSaving(false);
    const params=new URLSearchParams(filters);
    if(applied.cutoff) params.set('cutoff',applied.cutoff);
    params.set('page',String(applied.page));
    params.set('page_size','20');
    void apiRequest<AuditPage>(root+'?'+params,{signal,cache:'no-store'}).then(res=>{
      if(signal.aborted || blocked(res)) return;
      if(res.ok && validAuditPage(res.data,applied.page)){
        if(applied.cutoff && applied.cutoff!==res.data.cutoff) setProblem(changed);
        else setData(res.data);
      }
      else setProblem(res.httpStatus===422?'筛选条件无效，请检查后重新提交。':'无法核对审计记录，请重新加载。');
    });
    return ()=>guard.abort();
  },[guard,onUnauthorized,applied,filters]);

  function navigate(page:number){
    focusPage.current=true;
    setData(null);
    setApplied({filters:applied.filters,page,cutoff:data?.cutoff});
  }

  function restoreFocus(node:HTMLParagraphElement|null){
    if(!node || !focusPage.current) return;
    focusPage.current=false;
    if(document.activeElement===document.body) node.focus();
  }

  async function download(){
    if(saving || dirty || !data?.total) return;
    setSaving(true);
    setNotice('');
    const {signal}=guard.next();
    const params=new URLSearchParams(filters);
    params.set('cutoff',data.cutoff);
    const res=await requestAuditCsv(root+'/export?'+params,signal);
    if(signal.aborted) return;
    setSaving(false);
    if(blocked(res)) return;
    if(res.code==='AUDIT_EXPORT_LIMIT') return setNotice('超过 10,000 条，请缩小筛选范围。');
    if(!res.ok || !res.data) return setNotice('导出失败，未保存文件。请重试。');
    const link=document.createElement('a');
    link.href=URL.createObjectURL(res.data);
    link.download='audit-logs.csv';
    try{link.click();setNotice('已发起审计 CSV 下载。');}
    catch{setNotice('无法发起下载，请检查浏览器设置。');}
    finally{URL.revokeObjectURL(link.href);}
  }

  if(denied) return <p role="alert">{problem}{requestId && ' request_id: '+requestId}</p>;
  return <section className="min-w-0 space-y-4 text-[13px]">
    <h2 className="text-base font-semibold">取数与权限审计</h2>
    <form onSubmit={e=>{e.preventDefault();if(!saving) setApplied({filters:draft,page:1});}}>
      <fieldset disabled={saving} className="min-w-0 space-y-3 border-b border-[var(--line)] pb-4">
        <legend className="text-xs text-[var(--muted)]">关键词模糊匹配编号、动作和结果，其他条件精确匹配。点击请求号可清空其他条件，追溯同一请求。导出包含所有匹配记录，最多 10,000 条。</legend>
        <div className="grid gap-2 sm:grid-cols-2 min-[921px]:grid-cols-4 [&_input]:min-w-0">
          {Object.entries(fields).map(([key,label])=><label key={key} className="grid gap-1">{label}
            <input ref={key==='request_id'?request:undefined} autoComplete="off" className={control+' bg-[var(--sheet)]'} maxLength={64} value={draft[key as keyof typeof fields]}
              onChange={e=>setDraft({...draft,[key]:e.target.value})}/>
          </label>)}
          <label className="grid gap-1">事件类别
            <select className={control+' bg-[var(--sheet)]'} value={draft.category} onChange={e=>setDraft({...draft,category:e.target.value})}>
              <option value="">全部</option><option value="iam">权限</option><option value="query">取数</option>
            </select>
          </label>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button className={control+' bg-[var(--primary)] text-white'}>应用筛选</button>
          <button type="button" className={button} onClick={()=>{setDraft(empty);setApplied({filters:empty,page:1});}}>清空筛选</button>
          <button type="button" className={button+' sm:ml-auto'} disabled={!data?.total || dirty} onClick={()=>void download()}>导出 CSV</button>
        </div>
      </fieldset>
    </form>
    <p>审计与导出范围 · {applied.filters.project_id || '全部项目'} · 已应用筛选条件</p>
    {(problem || notice) && requestId && <p className="text-xs text-[var(--muted)]">request_id: {requestId}</p>}
    {dirty && <p role="status">筛选条件已修改，请先应用筛选。</p>}
    {problem && <div className="space-y-2">
      <p role="alert" tabIndex={-1} ref={restoreFocus}>{problem}</p>
      <button className={button} disabled={dirty} onClick={()=>navigate(1)}>重新加载</button>
    </div>}
    {!data && !problem && <p role="status">正在加载审计台账…</p>}
    {(notice || saving) && <p role="status">{saving?'正在导出…':notice}</p>}
    {data && <>
      <div className="flex flex-wrap items-center gap-2">
        <p tabIndex={-1} ref={restoreFocus} className="mr-auto">共 {data.total} 条 · 第 {data.page} 页</p>
        <button className={button} disabled={saving || dirty || data.page<=1}
          onClick={()=>navigate(data.page-1)}>上一页</button>
        <button className={button} disabled={saving || dirty || data.page>=data.total_pages}
          onClick={()=>navigate(data.page+1)}>下一页</button>
      </div>
      <Records data={data} disabled={saving || dirty} trace={id=>{
        const filters={...empty,request_id:id};
        setDraft(filters);
        setApplied({filters,page:1});
        request.current?.focus();
      }}/>
      {!data.items.length && <p role="status">暂无符合条件的审计事件。</p>}
    </>}
  </section>;
}
