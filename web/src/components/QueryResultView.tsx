import {QueryAnalysis,type AnalysisState} from './QueryAnalysis';
import {useEffect,useRef,useState} from 'react';
import {requestQueryExport,RequestGenerationGuard,type ExportFormat} from '../lib/apiClient';
import type {Execution} from '../lib/queryPlan';
import {chartColumns,usablePreview,type QueryResult} from '../lib/queryPreview';
import {useChatSessions} from './ChatSessions';

const control='min-w-0 max-w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 text-xs hover:bg-[var(--hover)] disabled:opacity-50 aria-pressed:bg-[var(--primary)] aria-pressed:text-white';
const formats=['xlsx','csv','json'] as const;

function PreviewTable({data}:{data:QueryResult}){
  return <div tabIndex={0} aria-label="滚动查看预览" className="max-h-80 overflow-auto rounded-lg border border-[var(--line)]">
    <table className="w-full text-left text-xs tabular-nums">
      <thead className="sticky top-0 bg-[var(--sheet)]">
        <tr>{data.columns.map(c=><th scope="col" className="px-3 py-2" key={c}>{c}</th>)}</tr>
      </thead>
      <tbody>{data.preview.map((row,i)=><tr key={i} className="border-t border-[var(--line)]">
        {data.columns.map(c=><td key={c} className="min-w-24 max-w-80 whitespace-pre-wrap px-3 py-2">
          {row[c]===null?<span className="italic text-[var(--muted)]">NULL</span>:row[c]}
        </td>)}
      </tr>)}</tbody>
    </table>
  </div>;
}

function PreviewChart({data,numeric}:{data:QueryResult;numeric:string[]}){
  const [metric,setMetric]=useState(numeric[0]);
  const [label,setLabel]=useState(data.columns.find(c=>!numeric.includes(c)) ?? '');
  const max=Math.max(...data.preview.map(row=>Math.abs(Number(row[metric])))) || 1;
  return <figure className="space-y-2 text-xs">
    <figcaption>仅按预览行绘图，不代表全量统计。条长按绝对值近似缩放，数值保留原文。</figcaption>
    <div className="flex flex-wrap gap-2">
      <select className={control} aria-label="行标签" value={label} onChange={e=>setLabel(e.target.value)}>
        <option value="">行号</option>{data.columns.map(c=><option key={c}>{c}</option>)}
      </select>
      <select className={control} aria-label="绘图数值" value={metric} onChange={e=>setMetric(e.target.value)}>
        {numeric.map(c=><option key={c}>{c}</option>)}
      </select>
    </div>
    <ol className="space-y-2">
      {data.preview.map((row,i)=>{
        const value=Number(row[metric]);
        return <li key={i} className="grid grid-cols-[1fr_2fr_1fr] items-center gap-2">
          <span>{label?row[label] ?? 'NULL':i+1}</span>
          <div className="relative h-4 rounded bg-[var(--paper)]" aria-hidden="true">
            <span className="absolute inset-y-0 left-1/2 border-l border-[var(--muted)]"/>
            <span className="absolute inset-y-0.5 rounded-sm bg-[var(--accent)]"
              style={{width:Math.abs(value)/max*50+'%',[value<0?'right':'left']:'50%'}}/>
          </div>
          <span className="text-right tabular-nums">{row[metric] ?? 'NULL'}</span>
        </li>;
      })}
    </ol>
  </figure>;
}

const statuses={queued:'排队中',submitting:'正在提交',polling:'查询中',failed:'取数失败',completed:'已完成',unknown:'提交结果未知，禁止重复取数'};
type Props={row:Execution;projectId:string;archived:boolean};
type Issue='expired'|'invalid';
const issues={expired:'结果已过期，预览与下载已关闭。',invalid:'结果完整性校验失败，预览与下载已关闭。'};

export function QueryResultView({latest,row,projectId,archived}:Props & {latest:boolean}){
  const data=row.status==='completed'?row.result:null;
  const [open,setOpen]=useState(latest && !!data);
  const [issue,setIssue]=useState<Issue|null>(null);
  const [analysis,save]=useState<AnalysisState>();
  const problem=data && !usablePreview(data,row.row_count)?'invalid':
    data && Date.parse(data.expires_at)<=Date.now()?'expired':issue;
  const status=problem==='invalid'?'文件校验失败':problem==='expired'?'文件过期':statuses[row.status];
  return <details open={open} className="min-w-0 border-t border-[var(--line)] pt-2">
    <summary className="cursor-pointer" onClick={e=>{e.preventDefault();setOpen(!open);}}>
      {row.request_type==='physical_check' && <strong className="block">仅核对物理数据，未核验业务口径</strong>}
      {row.request_type==='business_metric' && <strong className="block">业务指标 · {row.target_names?.join('、')}</strong>}
      取数 {row.version} · {status}{row.row_count!==null && ' · '+row.row_count+' 行'} · {row.elapsed_ms} ms
    </summary>
    <p>{row.dialect} · {row.created_at} · 记录 {row.query_exec_id}</p>
    {row.error_code && <p>错误码 {row.error_code}</p>}
    <pre className="whitespace-pre-wrap rounded-lg bg-[var(--paper)] p-3 text-[13px]">{row.sql}</pre>
    {open && row.status==='completed' && (problem?<p role="status">{issues[problem]}</p>:data?
      <Result row={row} data={data} projectId={projectId} archived={archived} invalidate={setIssue}>
        {row.request_type!=='physical_check' && <QueryAnalysis row={row} data={data} projectId={projectId} archived={archived}
          state={analysis} save={save} invalidate={setIssue}/>}
      </Result>:
      <p>暂无可用文件，历史结果可能已过期。</p>)}
  </details>;
}

function Result({row,data,projectId,archived,invalidate,children}:Props & {children:React.ReactNode;data:QueryResult;invalidate:(issue:Issue)=>void}){
  const {pending,runs,onUnauthorized}=useChatSessions();
  const [chart,setChart]=useState(false);
  const [busy,setBusy]=useState<ExportFormat|null>(null);
  const [notice,setNotice]=useState('');
  const guard=useRef(new RequestGenerationGuard()).current;
  const id=row.query_exec_id;
  const end=Date.parse(data.expires_at);
  useEffect(()=>{
    let timer:number;
    function check(){
      const left=end-Date.now();
      if(left<=0){
        guard.abort();
        invalidate('expired');
      }else timer=window.setTimeout(check,Math.min(left,2147483647));
    }
    check();
    return ()=>{guard.abort();window.clearTimeout(timer);};
  },[end,guard,invalidate]);
  useEffect(()=>{
    if(archived || pending){guard.abort();setBusy(null);}
  },[archived,pending,guard]);

  async function download(format:ExportFormat){
    if(busy || pending || archived) return;
    if(Date.now()>=end) return invalidate('expired');
    if(!globalThis.crypto?.subtle) return setNotice('需使用 HTTPS 安全连接核验下载文件。');
    setNotice('');
    setBusy(format);
    const {signal}=guard.next();
    const res=await requestQueryExport(projectId,id,format,signal);
    if(signal.aborted) return;
    setBusy(null);
    if(res.httpStatus===401) onUnauthorized?.(res);
    if([401,403,404].includes(res.httpStatus)) return runs.revoke();
    if(Date.now()>=end || res.httpStatus===410) return invalidate('expired');
    if(res.code==='QUERY_RESULT_INVALID') return invalidate('invalid');
    if(res.code==='QUERY_EXPORT_LIMIT') return setNotice('超过该格式容量，请选择其他格式。');
    if(!res.ok || !res.data) return setNotice('下载中断或文件核验失败，未保存文件。请重试。');
    const link=document.createElement('a');
    link.href=URL.createObjectURL(res.data.blob);
    link.download=res.data.filename;
    try{link.click();setNotice('文件核验通过，已发起下载。');}
    finally{URL.revokeObjectURL(link.href);}
  }

  const numeric=chartColumns(data);
  return <section aria-label={'查询结果 '+id} className="mt-3 min-w-0 space-y-3 rounded-xl bg-[var(--paper)] p-3">
    <p className="font-medium">完整结果 {row.row_count} 行 · 预览 {data.preview.length} 行 · {data.columns.length} 列</p>
    <div className="flex flex-wrap gap-2">
      <button className={control} aria-pressed={!chart} onClick={()=>setChart(false)}>数据表</button>
      <button className={control} aria-pressed={chart} disabled={!numeric.length} onClick={()=>setChart(true)}>预览图</button>
    </div>
    {row.row_count!==null && data.preview.length<row.row_count && <p>仅展示部分结果，完整数据请查看下载文件。</p>}
    {!!numeric.length && <p className="text-xs text-[var(--muted)]">数值按原单位展示。列名未标注单位时，请核对指标定义。</p>}
    {chart && numeric.length?<PreviewChart data={data} numeric={numeric}/>:<PreviewTable data={data}/>}
    {!row.row_count?<p>没有匹配行，已保留列名。</p>:!numeric.length && <p>预览中没有可绘图的数值列。</p>}
    <p className="text-xs text-[var(--muted)]">执行 {id} · 完整文件于 {new Date(end).toLocaleString()} 到期</p>
    {archived?<p>项目已归档，无法下载。</p>:<div className="flex flex-wrap gap-2">
      {formats.map(f=><button className={control} key={f} disabled={pending || !!busy}
        onClick={()=>void download(f)}>下载 {f.toUpperCase()}</button>)}
    </div>}
    {(busy || notice) && <p role="status">{busy?'正在下载并核验 '+busy.toUpperCase()+'…':notice}</p>}
    {children}
  </section>;
}
