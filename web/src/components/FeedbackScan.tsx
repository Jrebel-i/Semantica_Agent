import {maxBatchBytes,scanWindow,sqlBatch} from '../lib/feedbackScan';
import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest, RequestGenerationGuard, type ApiRequestOptions} from '../lib/apiClient';

type Report=components['schemas']['ScanReport'];
type Props={
  project:components['schemas']['ProjectItem'];
  channel:'conversation'|'coldstart';
  canScan:boolean;
  onDenied:()=>void;
  onScanned:()=>void;
  onUnauthorized?:ApiRequestOptions['onUnauthorized'];
};
const field='block w-full min-w-0 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2';
const utcMinute=(date:number)=>new Date(date).toISOString().slice(0,16);

export function FeedbackScan({project,channel,canScan,onDenied,onUnauthorized,onScanned}:Props){
  const sql=channel==='coldstart';
  const base='/api/v1/distillation/'+encodeURIComponent(project.project_id)+'/'+channel;
  const upload=useRef<HTMLInputElement>(null);
  const batchText=useRef<HTMLTextAreaElement>(null);
  const guard=useRef(new RequestGenerationGuard());
  const [reports,setReports]=useState<Report[]>([]);
  const [loading,setLoading]=useState(true);
  const [busy,setBusy]=useState(false);
  const [problem,setProblem]=useState('');
  const [revision,setRevision]=useState(0);
  const [authorized,setAuthorized]=useState(false);
  const [now]=useState(Date.now);
  useEffect(()=>{
    const requests=guard.current;
    const {signal}=requests.next();
    setLoading(true);
    setProblem('');
    void apiRequest<Report[]>(base+'/scans',{signal,onUnauthorized,cache:'no-store'}).then(result=>{
      if(signal.aborted) return;
      setLoading(false);
      if([401,403].includes(result.httpStatus)) return onDenied();
      if(!result.ok || !Array.isArray(result.data) || result.data.some(row=>row.channel!==channel)){
        setProblem('扫描记录加载失败，请刷新重试。');
        return;
      }
      setReports(result.data);
    });
    return ()=>requests.abort();
  },[base,channel,onDenied,onUnauthorized,revision]);

  function clearBatch(){
    if(upload.current) upload.current.value='';
    if(batchText.current) batchText.current.value='';
    setAuthorized(false);
    setProblem('');
  }

  async function scan(form:HTMLFormElement){
    if(loading || busy || !authorized || !canScan || project.status!=='active') return;
    const input=new FormData(form);
    const start=String(input.get('start'));
    const end=String(input.get('end'));
    const limit=Number(input.get('limit'));
    const range=scanWindow(start,end,limit);
    if(!range) return setProblem('请核对时间窗和扫描上限。结束须晚于开始，跨度不能超过 90 天。');
    setAuthorized(false);
    setProblem('');
    setBusy(true);
    const {signal}=guard.current.next();
    let batch;
    if(sql){
      try{
        batch=await sqlBatch(input,upload.current?.files?.[0]);
      }catch{
        if(signal.aborted) return;
        setBusy(false);
        setProblem('请核对 JSON 批次、字段格式和 1 MiB 限制，上传和粘贴只能选择一种。');
        return;
      }
    }
    if(signal.aborted) return;
    const body={...range,...batch};
    if(sql && new TextEncoder().encode(JSON.stringify(body)).length>maxBatchBytes){
      setBusy(false);
      return setProblem('请求超过 1 MiB，请减少记录。');
    }
    const result=await apiRequest<Report>(base+(sql?'/scan':'/extract'),{method:'POST',body,signal,onUnauthorized});
    if(signal.aborted) return;
    setBusy(false);
    if([401,403].includes(result.httpStatus)) return onDenied();
    const row=result.data;
    if(result.httpStatus===413) return setProblem('请求超过 1 MiB，请减少记录。');
    if(result.httpStatus===422) return setProblem('请检查时间窗、授权范围和扫描参数。');
    if(!result.ok || row?.channel!==channel) return setProblem('无法确认扫描结果，请先刷新记录。');
    clearBatch();
    setReports(previous=>[row,...previous.filter(item=>item.scan_id!==row.scan_id)].slice(0,20));
    onScanned();
  }

  return <section className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3">
    {sql?<p>仅静态分析获准且已脱敏的历史 SQL，不会执行 SQL。常量必须另有独立证据，成稿仍需审校。</p>:<p>仅扫描本人已完成的澄清、纠错，以及本项目已审定并转交的工单。排除评测、附件、凭据和结果行。澄清偏好仅作线索，成稿仍需审校。</p>}
    {project.status==='active' && (canScan?<form onSubmit={e=>{e.preventDefault();void scan(e.currentTarget);}}>
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        <div className="grid gap-3 md:grid-cols-3" onChange={()=>setAuthorized(false)}>
          <label className="min-w-0">开始时间（UTC）<input name="start" required type="datetime-local" defaultValue={utcMinute(now-7*86400000)} className={field}/></label>
          <label className="min-w-0">结束时间（UTC）<input name="end" required type="datetime-local" defaultValue={utcMinute(now)} className={field}/></label>
          <label>扫描上限<input name="limit" type="number" required min={1} max={100} defaultValue={100} className={field}/></label>
        </div>
        <p className="text-xs text-[var(--muted)]">包含开始时间，不包含结束时间。最多 90 天，每次 1–100 条。</p>
        {sql && <div className="space-y-2" onChange={()=>setAuthorized(false)}>
          <label>最低模板频次<input type="number" name="min_frequency" required min={1} max={100} defaultValue={2} className={field}/></label>
          <p>上传或粘贴 UTF-8 JSON 数组，1–100 条，请求最多 1 MiB。请移除结果行、凭据和个人信息。</p>
          <details>
            <summary className="cursor-pointer text-[var(--accent)]">查看 JSON 格式</summary>
            <p>source_id 只允许 1–64 位英文字母、数字、下划线和连字符。occurred_at 须含时区。dialect 为 Doris 或 Presto。每条 sql 最多 8000 字符。</p>
            <code>{'[{"source_id":"query_1","occurred_at":"2026-01-01T12:00:00Z","dialect":"Presto","sql":"SELECT quantity FROM orders"}]'}</code>
          </details>
          <label className="block">上传 JSON 文件<input ref={upload} type="file" className={field} accept=".json,application/json"/></label>
          <label className="block">脱敏 SQL 批次<textarea ref={batchText} autoComplete="off" spellCheck={false} name="batch" rows={4} className={field}/></label>
          <button type="button" className="text-[var(--accent)] underline" onClick={clearBatch}>清空批次</button>
        </div>}
        <label className="flex items-center gap-2"><input type="checkbox" checked={authorized}
          onChange={e=>setAuthorized(e.target.checked)}/>我已获授权扫描上述范围</label>
        <button className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white disabled:opacity-50" disabled={!authorized || loading}>
          {busy?'扫描中…':sql?'扫描历史 SQL':'扫描对话'}
        </button>
      </fieldset>
    </form>:<p>扫描需要同时具备问数与审校权限。</p>)}
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">最近扫描</h3>
      <button className="text-[var(--accent)]" disabled={busy || loading} onClick={()=>setRevision(n=>n+1)}>刷新记录</button>
    </div>
    {problem && <p role="alert">{problem}</p>}
    {loading && <p role="status">正在读取扫描记录…</p>}
    {!loading && !reports.length && !problem && <p>暂无扫描记录。</p>}
    {reports[0] && <Summary row={reports[0]}/>}
    {reports.length>1 && <details>
      <summary className="cursor-pointer text-[var(--accent)]">更早的扫描（{reports.length-1}）</summary>
      {reports.slice(1).map(row=><Summary key={row.scan_id} row={row}/>)}
    </details>}
  </section>;
}

function Summary({row}:{row:Report}){
  return <div className="space-y-1 border-t border-[var(--line)] pt-2">
    <p>{row.scan_id} · 发布版本 {row.release_id} · {row.created_at}</p>
    <p className="text-xs text-[var(--muted)]">{row.start} 至 {row.end}</p>
    <p className="flex flex-wrap gap-x-4 gap-y-1 font-medium" role="status">
      <span>扫描 {row.scanned}</span><span>去重 {row.deduplicated}</span><span>入队 {row.queued}</span>
      <span>成稿 {row.drafted}</span><span>失败 {row.failed}</span><span>跳过 {row.skipped}</span>
    </p>
    <div className="max-h-36 overflow-y-auto">
      {row.failures?.map((reason,index)=><p key={index}>{reason}</p>)}
    </div>
  </div>;
}
