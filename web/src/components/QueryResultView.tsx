import {QueryAnalysis,type AnalysisState} from './QueryAnalysis';
import {useEffect,useRef,useState} from 'react';
import {requestQueryExport,RequestGenerationGuard,type ExportFormat} from '../lib/apiClient';
import type {Execution} from '../lib/queryPlan';
import {chartColumns,usablePreview,type QueryResult} from '../lib/queryPreview';
import {useChatSessions} from './ChatSessions';
import {Button} from './ui/Button';
import {EmptyState} from './ui/EmptyState';
import {Notice} from './ui/Notice';
import {Panel} from './ui/Panel';
import {StatusBadge} from './ui/StatusBadge';
import {TableContainer} from './ui/TableContainer';

const views=['数据表','预览图','SQL'] as const;
const formats=['xlsx','csv','json'] as const;

function PreviewTable({data}:{data:QueryResult}){
  return <TableContainer stickyHeader aria-label="滚动查看预览" className="max-h-80">
    <table className="tabular-nums">
      <thead>
        <tr>{data.columns.map(c=><th scope="col" className="min-w-28 max-w-80" key={c}>{c}</th>)}</tr>
      </thead>
      <tbody>{data.preview.map((row,i)=><tr key={i}>
        {data.columns.map(c=><td key={c} className="max-w-80 whitespace-pre-wrap">
          {row[c]===null?<span className="italic text-[var(--muted)]">NULL</span>:row[c]}
        </td>)}
      </tr>)}</tbody>
    </table>
  </TableContainer>;
}

function parseNum(raw: unknown) {
  if (raw == null || typeof raw === 'boolean' || (typeof raw === 'string' && !raw.trim())) return NaN;
  return Number(raw);
}

function PreviewChart({data,numeric}:{data:QueryResult;numeric:string[]}){
  const [metric,setMetric]=useState(numeric[0]);
  const [label,setLabel]=useState(data.columns.find(c=>!numeric.includes(c)) ?? '');
  const activeMetric = numeric.includes(metric) ? metric : numeric[0];
  const activeLabel = data.columns.includes(label) ? label : '';
  const points = data.preview.map((row,i) => {
    const raw = row[activeMetric];
    const value = parseNum(raw);
    return {value, raw, label: String(activeLabel ? row[activeLabel] ?? 'NULL' : i+1)};
  });
  const canLine = points.length >= 2 && points.every(p => Number.isFinite(p.value) && p.value >= 0);
  const max = Math.max(...points.map(p => Math.abs(p.value)).filter(Number.isFinite), 0) || 1;
  const step = Math.max(1, Math.ceil(points.length / 6));
  const last = points.length - 1;
  const plotted = canLine ? points.map((p,i) => ({...p, x:60 + i / last * 528, y:210 - p.value / max * 158})) : [];
  // The mandatory last label can land just one point after a regular tick.
  const staggerLast = last % step !== 0 && last % step * 528 / last < 76;
  return <figure className="space-y-3 text-[13px]">
    <figcaption className="text-[var(--sub)]">仅按预览行绘图，不代表全量统计。{canLine?'趋势线按预览行连接。':'数值含负数、NULL 或不足两行，使用横向条形图。'}</figcaption>
    <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,10rem),1fr))] gap-3">
      <label>行标签<select className="wb-field mt-1 min-h-9" aria-label="行标签" value={activeLabel} onChange={e=>setLabel(e.target.value)}>
        <option value="">行号</option>{data.columns.map(c=><option key={c}>{c}</option>)}
      </select></label>
      <label>绘图数值<select className="wb-field mt-1 min-h-9" aria-label="绘图数值" value={activeMetric} onChange={e=>setMetric(e.target.value)}>
        {numeric.map(c=><option key={c}>{c}</option>)}
      </select></label>
    </div>
    {canLine ? <div tabIndex={0} className="overflow-x-auto rounded-xl bg-[var(--rail)]">
      <svg viewBox="0 0 640 266" role="img" aria-label={`${activeMetric} 预览趋势图`} className="w-full min-w-[480px] text-[14px]">
        <path d="M60 42V210H588" fill="none" stroke="var(--line)"/>
        <text x="50" y="214" textAnchor="end" fill="var(--muted)">0</text>
        <polyline fill="none" stroke="var(--accent)" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round"
          points={plotted.map(p=>`${p.x},${p.y}`).join(' ')} />
        {plotted.map(({x,y,label,raw},i)=>{
          const tick = i % step === 0 || i === last;
          const offset = staggerLast && i === last ? 20 : 0;
          const nearPrevious = offset && Math.abs(y - plotted[last - last % step].y) < 18;
          const chars = Array.from(label);
          return <g key={i} textAnchor="middle">
            <title>{`${label}: ${raw}`}</title>
            <circle cx={x} cy={y} r="4" fill="var(--accent)"/>
            {(points.length <= 8 || tick) && raw && <text x={x} y={y-12-(nearPrevious ? 30 : 0)} fill="var(--accent)">
              {raw.length > 8 ? raw.slice(0,7)+'…' : raw}
            </text>}
            {tick && <>
              <path d={`M${x} 210v6`} stroke="var(--muted)"/>
              <text x={x} y={234+offset} fill="var(--sub)">{chars.length > 5 ? chars.slice(0,4).join('')+'…' : label}</text>
            </>}
          </g>;
        })}
      </svg>
    </div> : <ol className="space-y-2">{points.map(({value,label,raw},i)=>{
      const finite = Number.isFinite(value);
      return <li key={i} className="grid grid-cols-[1fr_2fr_1fr] items-center gap-2">
        <span>{label}</span>
        <div className="relative h-4 bg-[var(--line)]" aria-hidden="true">
          <span className="absolute inset-y-0 left-1/2 border-l border-[var(--muted)]"/>
          <span className="absolute inset-y-0.5 bg-[var(--accent)]"
            style={{width:finite ? Math.abs(value)/max*50+'%' : '0%', [value<0?'right':'left']:'50%'}}/>
        </div>
        <span className="text-right tabular-nums">{finite ? raw : 'NULL'}</span>
      </li>;
    })}</ol>}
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
  const tone=problem==='invalid' || row.status==='failed'?'danger':problem || row.status==='unknown'?'amber':data?'green':'info';
  return <details open={open} className="min-w-0 space-y-3 border-t border-[var(--line)] pt-3">
    <summary className="cursor-pointer py-1 text-[14px] font-medium tabular-nums" onClick={e=>{e.preventDefault();setOpen(!open);}}>
      {row.request_type==='physical_check' && <strong className="block">仅核对物理数据，未核验业务口径</strong>}
      {row.request_type==='business_metric' && <strong className="block">业务指标 · {row.target_names?.join('、')}</strong>}
      取数 {row.version} · {status}{row.row_count!==null && ' · '+row.row_count+' 行'} · {row.elapsed_ms} ms
      <StatusBadge tone={tone} dot className="ml-2">{row.dialect}</StatusBadge>
    </summary>
    {row.status==='failed' && <Notice tone="danger">本次执行未返回可用结果。{row.error_code && `错误码 ${row.error_code}`}</Notice>}
    {row.status!=='failed' && row.error_code && <Notice tone="warning">错误码 {row.error_code}</Notice>}
    {open && row.status==='completed' && (problem?<Notice tone="warning">{issues[problem]}</Notice>:data?
      <Result row={row} data={data} projectId={projectId} archived={archived} invalidate={setIssue}>
        {row.request_type!=='physical_check' && <QueryAnalysis row={row} data={data} projectId={projectId} archived={archived}
          state={analysis} save={save} invalidate={setIssue}/>}
      </Result>:
      <Notice tone="warning">暂无可用文件，历史结果可能已过期。</Notice>)}
    {(!data || problem) && <>
      <p className="text-[12px] text-[var(--sub)]">{row.created_at} · 记录 {row.query_exec_id}</p>
      <ExecutionSql row={row}/>
    </>}
  </details>;
}

function ExecutionSql({row}:{row:Execution}){
  return <pre tabIndex={0} aria-label="本次执行 SQL" className="max-h-80 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--rail)] p-3 font-mono text-[13px] leading-[21px]">{row.sql}</pre>;
}

function Result({row,data,projectId,archived,invalidate,children}:Props & {children:React.ReactNode;data:QueryResult;invalidate:(issue:Issue)=>void}){
  const {pending,runs,onUnauthorized}=useChatSessions();
  const [view,setView]=useState<typeof views[number]>('数据表');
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
  return <Panel variant="section" aria-label={'查询结果 '+id} className="space-y-3 text-[13px] leading-5 [overflow-wrap:anywhere]">
    <div className="space-y-1">
      <p className="text-[15px] font-semibold tabular-nums">完整结果 {row.row_count} 行 · 预览 {data.preview.length} 行 · {data.columns.length} 列</p>
      {row.row_count!==null && data.preview.length<row.row_count && <p className="text-[var(--sub)]">仅展示部分结果，完整数据请查看下载文件。</p>}
      {!!numeric.length && <p className="text-[var(--sub)]">数值按原单位展示。列名未标注单位时，请核对指标定义。</p>}
    </div>
    <div role="group" aria-label="结果视图" className="wb-segment max-w-full flex-wrap">
      {views.map(name=><Button key={name} variant="ghost" size="sm" className="wb-segment-btn"
        aria-pressed={view===name} disabled={name==='预览图' && !numeric.length} onClick={()=>setView(name)}>{name}</Button>)}
    </div>
    {view==='SQL'?<ExecutionSql row={row}/>:view==='预览图' && numeric.length?<PreviewChart data={data} numeric={numeric}/>:<>
      <PreviewTable data={data}/>
      {!row.row_count?<EmptyState title="没有匹配行，已保留列名。" description="请核对时间范围和过滤条件。"/>:
        !numeric.length && <Notice>预览中没有可绘图的数值列。</Notice>}
    </>}
    {children}
    <div className="space-y-2 border-t border-[var(--line)] pt-3">
      <p className="text-[12px] text-[var(--sub)]">执行 {id} · {new Date(row.created_at).toLocaleString()} · 完整文件于 {new Date(end).toLocaleString()} 到期</p>
      {archived?<Notice>项目已归档，无法下载。</Notice>:<div className="flex flex-wrap gap-2">
        {formats.map(f=><Button key={f} loading={busy===f} disabled={pending || !!busy}
          onClick={()=>void download(f)}>下载 {f.toUpperCase()}</Button>)}
      </div>}
      {(busy || notice) && <Notice>{busy?'正在下载并核验 '+busy.toUpperCase()+'…':notice}</Notice>}
    </div>
  </Panel>;
}
