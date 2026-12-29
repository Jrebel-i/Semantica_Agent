import {maxBatchBytes,normalizeScanCounters,scanWindow,sqlBatch} from '../lib/feedbackScan';
import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest, RequestGenerationGuard, type ApiRequestOptions} from '../lib/apiClient';
import type {DenialInfo} from './ReviewBatch';

import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField, TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';
import {scanColdstart} from '../lib/coldstartApi';

type Report=components['schemas']['ScanReport'];
const buckets=new Map([
  ['SQL_OUT_OF_WINDOW_OR_DUPLICATE','超出时间窗或重复'],
  ['SQL_DIALECT_OR_SYNTAX_INVALID','方言或语法错误'],
  ['SQL_UNSAFE_OR_NON_READONLY','不安全或非只读'],
  ['SQL_SENSITIVE_OR_REDACTED','敏感或已脱敏内容'],
  ['SQL_TABLE_NOT_IN_B1','表不在已发布 B1'],
  ['SQL_TABLE_QUARANTINED_OR_UNQUERYABLE','表已隔离或不可查询'],
  ['SQL_COLUMN_NOT_FOUND','字段不存在'],
  ['SQL_GRAIN_UNVERIFIED','粒度未验证'],
  ['SQL_MAPPING_UNMAPPED_OR_AMBIGUOUS','未映射或映射有歧义'],
]);

function receipt(row:Report,channel:Report['channel']):Report|null {
  if(!row || row.channel!==channel || typeof row.scan_id!=='string' || !row.scan_id || typeof row.release_id!=='string' ||
    ![row.start,row.end,row.created_at].every(value=>typeof value==='string' && Number.isFinite(Date.parse(value)))) return null;
  const counts=normalizeScanCounters(row);
  if(!counts) return null;
  const {scan_id,release_id,start,end,created_at,mode,
    discovered=0,qualified=0,failures=[],structured_failures=[],error_buckets={}}=row;
  if(mode!=null && (channel==='conversation'?mode!=='interaction':mode!=='discovery' && mode!=='mapped')) return null;
  if(!error_buckets || typeof error_buckets!=='object' || Array.isArray(error_buckets) ||
    ![discovered,qualified,...Object.values(error_buckets)]
      .every(n=>Number.isSafeInteger(n) && n>=0) ||
    !Array.isArray(failures) || !failures.every(reason=>typeof reason==='string') ||
    !Array.isArray(structured_failures) || !structured_failures.every(item=>item && Number.isSafeInteger(item.index) &&
      item.index>0 && typeof item.code==='string' && buckets.has(item.code))) return null;
  return {scan_id,channel,release_id,start,end,created_at,mode,...counts,discovered,qualified,
    failures:channel==='conversation'?failures:[],
    error_buckets:Object.fromEntries(Object.entries(error_buckets).filter(([code])=>buckets.has(code))),
    structured_failures:structured_failures.map(({index,code})=>({index,code}))};
}
type Props={
  project:components['schemas']['ProjectItem'];
  channel:'conversation'|'coldstart';
  canScan:boolean;
  onDenied:(info?:DenialInfo)=>void;
  onScanned:()=>void;
  onUnauthorized?:ApiRequestOptions['onUnauthorized'];
};
const field='wb-field mt-1 min-h-[36px] min-w-0 py-2';
const utcMinute=(date:number)=>new Date(date).toISOString().slice(0,16);

export function FeedbackScan({project,channel,canScan,onDenied,onUnauthorized,onScanned}:Props){
  const sql=channel==='coldstart';
  const base='/api/v1/distillation/'+encodeURIComponent(project.project_id)+'/'+channel;
  const upload=useRef<HTMLInputElement>(null);
  const batchText=useRef<HTMLTextAreaElement>(null);
  const guard=useRef(new RequestGenerationGuard());
  const [mode,setMode]=useState<components['schemas']['HistoryWindow']['mode']>('discovery');
  const [interaction,setInteraction]=useState(true);
  const [reports,setReports]=useState<Report[]>([]);
  const [loading,setLoading]=useState(true);
  const [busy,setBusy]=useState(false);
  const [problem,setProblem]=useState('');
  const [revision,setRevision]=useState(0);
  const [authorized,setAuthorized]=useState(false);
  const [scope,setScope]=useState(()=>{
    const now=Date.now();
    return {start:utcMinute(now-7*86400000),end:utcMinute(now),limit:'100',min_frequency:'2'};
  });
  function parameter(name:keyof typeof scope){
    return {id:`${channel}-${name}`,name,value:scope[name],required:true,
      onValue:(value:string)=>setScope(previous=>({...previous,[name]:value}))};
  }
  useEffect(()=>{
    const requests=guard.current;
    const {signal}=requests.next();
    setLoading(true);
    setProblem('');
    void apiRequest<Report[]>(base+'/scans',{signal,onUnauthorized,cache:'no-store'}).then(result=>{
      if(signal.aborted) return;
      setLoading(false);
      if([401,403].includes(result.httpStatus)) {
        setReports([]);
        clearBatch();
        return onDenied({code:result.code,requestId:result.requestId});
      }
      const rows=result.ok && Array.isArray(result.data)?result.data.map(row=>receipt(row,channel)):null;
      if(!rows || !rows.every(row=>row!==null)){
        setProblem(`扫描记录加载失败，请刷新重试。code ${result.ok?'INVALID_RESPONSE':result.code} · request_id ${result.requestId || '未知'}`);
        return;
      }
      setReports(rows);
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
    const file=upload.current?.files?.[0];
    setAuthorized(false);
    const range=scanWindow(start,end,limit);
    if(!range) return setProblem('请核对时间窗和扫描上限。结束须晚于开始，跨度不能超过 90 天。');
    setProblem('');
    setBusy(true);
    const {signal}=guard.current.next();
    let body:components['schemas']['HistoryWindow']|undefined;
    if(sql){
      try{
        body={...range,...await sqlBatch(input,file,mode),mode};
      }catch{
        if(signal.aborted) return;
        setBusy(false);
        setProblem('请核对 JSON 批次、字段格式和 1 MiB 限制，上传和粘贴只能选择一种。');
        return;
      }
    }
    if(signal.aborted) return;
    if(body && new TextEncoder().encode(JSON.stringify(body)).length>maxBatchBytes){
      setBusy(false);
      return setProblem('请求超过 1 MiB，请减少记录。');
    }
    // Hide pasted SQL while the scan is in flight. Restore only for a current, authorized failure.
    if(body && batchText.current) batchText.current.value='';
    const result=body?await scanColdstart(project.project_id,body,signal,onUnauthorized)
      :await apiRequest<Report>(base+'/extract',{method:'POST',body:interaction?{...range,mode:'interaction'}:range,signal,onUnauthorized});
    if(signal.aborted) return;
    setBusy(false);
    if([401,403].includes(result.httpStatus)) {
      clearBatch();
      setReports([]);
      return onDenied({code:result.code,requestId:result.requestId});
    }
    function fail(message:string){
      if(body && batchText.current) batchText.current.value=String(input.get('batch') ?? '');
      setProblem(`${message} code ${result.ok?'INVALID_RESPONSE':result.code} · request_id ${result.requestId || '未知'}`);
    }
    const row=result.ok && result.data?receipt(result.data,channel):null;
    if(sql && result.httpStatus===409) return fail('请核对当前 B 区基线及发布状态后重新扫描。');
    if(result.httpStatus===413) return fail('请求超过 1 MiB，请减少记录。');
    if(result.httpStatus===422) return fail('请检查时间窗、授权范围和扫描参数。');
    if(!row || (sql ? row.mode!==mode : (row.mode==='interaction')!==interaction)) return fail('无法确认扫描结果，请先刷新记录。');
    clearBatch();
    setReports(previous=>[row,...previous.filter(item=>item.scan_id!==row.scan_id)].slice(0,20));
    onScanned();
  }

  return <Panel variant="section" title={sql?'历史 SQL 静态分析':'自主演化 · 对话采集'} className="space-y-4 text-[14px] [overflow-wrap:anywhere]">
    {sql?<p>仅静态分析获准且已脱敏的历史 SQL，不会执行 SQL。常量必须另有独立证据，成稿仍需审校。</p>:interaction?
      <p>仅提取当前发布版本中仍在保留期内的已授权轮次。平台模型将读取脱敏后的完整提问、用户看到的完整回答和每条 SQL 的正文与状态，并结合本轮纠错核对证据。回答和 SQL 执行成功都不能单独证明业务口径，成稿须人工审校。</p>:
      <p>扫描本人已完成的澄清、纠错、本项目获授权的 CLI 线索，以及已审定并转交的工单。排除评测、附件、凭据和结果行。澄清偏好仅作线索，成稿仍需审校。</p>}
    {project.status==='active' && (canScan?<form onSubmit={e=>{e.preventDefault();void scan(e.currentTarget);}}>
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        {!sql && <SelectField id="conversation-mode" label="对话扫描范围" value={interaction?'interaction':'summary'}
          onChange={e=>{setInteraction(e.target.value==='interaction');setAuthorized(false);setProblem('');}}>
          <option value="interaction">完整交互 · 提问、回答与 SQL</option>
          <option value="summary">摘要线索 · 澄清、纠错与转交工单</option>
        </SelectField>}
        <div className="grid gap-3 grid-cols-2 xl:grid-cols-3 [&>div]:min-w-0" onChange={()=>setAuthorized(false)}>
          <TextField label="开始时间（UTC）" type="datetime-local" {...parameter('start')}/>
          <TextField label="结束时间（UTC）" type="datetime-local" {...parameter('end')}/>
          <TextField label="扫描上限" type="number" min={1} max={100} {...parameter('limit')}/>
        </div>
        <p className="text-[13px] text-[var(--sub)]">包含开始时间，不包含结束时间。最多 90 天，每次 1–100 条。</p>
        {sql && <div className="space-y-2" onChange={()=>setAuthorized(false)}>
          <div className="grid gap-3 grid-cols-2 [&>div]:min-w-0">
          <SelectField id="history-mode" label="扫描模式" value={mode} onChange={e=>setMode(e.target.value==='mapped'?'mapped':'discovery')}>
            <option value="discovery">发现模式 · 从已发布 B1 提取模板</option>
            <option value="mapped">已映射模式 · 按现有映射校验</option>
          </SelectField>
          <TextField label="最低模板频次" type="number" min={1} max={100} {...parameter('min_frequency')}/>
          </div>
          <p>上传或粘贴 UTF-8 JSON 数组，1–100 条，请求最多 1 MiB。请移除结果行、凭据和个人信息。成功后清空输入，失败后请核对批次并重新确认授权。</p>
          <p>{mode==='discovery'?'发现模式允许混合方言，dialect 为 1–64 个字符，由服务端逐条分析并分桶。':'已映射模式仅支持 Doris 或 Presto。'}</p>
          <details>
            <summary className="cursor-pointer text-[var(--accent)]">查看 JSON 格式</summary>
            <p>source_id 只允许 1–64 位英文字母、数字、下划线和连字符。occurred_at 须含时区。每条 sql 最多 8000 字符。</p>
            <code>{'[{"source_id":"query_1","occurred_at":"2026-01-01T12:00:00Z","dialect":"Presto","sql":"SELECT quantity FROM orders"}]'}</code>
          </details>
          <label className="block">上传 JSON 文件<input ref={upload} type="file" className={field} accept=".json,application/json"/></label>
          <label className="block">脱敏 SQL 批次<textarea ref={batchText} autoComplete="off" spellCheck={false} name="batch" rows={4} className={field}/></label>
          <Button size="sm" variant="ghost" onClick={clearBatch}>清空批次</Button>
        </div>}
        <section aria-label="扫描范围预览" className="space-y-1 rounded-xl bg-[var(--tint2)] p-3 text-[13px] tabular-nums">
          <h3 className="font-semibold">扫描范围预览</h3>
          <p>{scope.start || '待填'} 至 {scope.end || '待填'}（UTC） · 上限 {scope.limit || '待填'} 条</p>
          {!sql && <p>{interaction?'本项目已授权的完整交互 · 按完成时间提取，跳过已采集轮次':'仅提取摘要线索'}</p>}
          {sql && <p>{mode==='discovery'?'发现模式':'已映射模式'} · 最低频次 {scope.min_frequency || '待填'} · 仅分析本次提供的批次</p>}
        </section>
        <Toolbar actions={<Button type="submit" variant="primary" loading={busy} disabled={!authorized || loading}>
          {busy?'扫描中…':sql?'扫描历史 SQL':interaction?'提取完整交互':'扫描对话'}
        </Button>}>
          <label className="flex items-center gap-2"><input type="checkbox" checked={authorized}
            onChange={e=>setAuthorized(e.target.checked)}/>我已获授权扫描上述范围</label>
        </Toolbar>
      </fieldset>
      {busy && <Button onClick={()=>{
        guard.current.abort();setBusy(false);clearBatch();setProblem('已取消等待，请刷新记录核对结果。');
      }}>取消等待</Button>}
    </form>:<Notice tone="warning">扫描需要同时具备问数与审校权限。</Notice>)}
    <Toolbar className="border-t border-[var(--line)] pt-3" actions={<Button size="sm" disabled={busy || loading} onClick={()=>setRevision(n=>n+1)}>{problem?'重试读取记录':'刷新记录'}</Button>}>
      <h3 className="font-semibold">最近扫描</h3>
    </Toolbar>
    {problem && <Notice tone="danger">{problem}</Notice>}
    {loading && <p role="status">正在读取扫描记录…</p>}
    {!loading && !reports.length && !problem && <EmptyState title="暂无扫描记录。"/>}
    {reports[0] && <Summary row={reports[0]}/>}
    {reports.length>1 && <details>
      <summary className="cursor-pointer text-[var(--accent)]">更早的扫描（{reports.length-1}）</summary>
      <ScanHistory rows={reports.slice(1)}/>
    </details>}
  </Panel>;
}

const counters=[['scanned','扫描'],['registered','登记'],['queued','入队'],['deduplicated','去重'],
  ['budget_blocked','预算阻塞'],['drafted','成稿'],['failed','失败'],['skipped','跳过']] as const;
const budgetWarning='部分条目因当日自动起草额度或调查预算受限暂未成稿，请查看对应条目的受限原因后重试。';

function ScanHistory({rows}:{rows:Report[]}) {
  return <div className="overflow-x-auto" tabIndex={0}>
    <table aria-label="扫描历史" className="w-full text-right text-[13px] tabular-nums [&_th]:p-2 [&_td]:p-2">
      <thead className="whitespace-nowrap bg-[var(--tint2)]"><tr><th className="text-left">扫描编号与时间</th>
        {counters.map(([key,label])=><th key={key}>{label}</th>)}
      </tr></thead>
      <tbody>{rows.map(row=><tr key={row.scan_id} className="border-b border-[var(--line)] align-top">
        <th scope="row" className="min-w-48 text-left font-normal">
          <details><summary className="cursor-pointer text-[var(--accent)]">{row.scan_id} · {row.created_at}</summary>
            <p>发布版本 {row.release_id} · {row.start} 至 {row.end}</p>
            {row.channel==='conversation' && <p>{row.mode==='interaction'?'完整交互':'摘要线索'}</p>}
            <ScanDiagnostics row={row}/>
          </details>
          {row.budget_blocked>0 && <p className="text-[var(--warning)]">{budgetWarning}</p>}
        </th>
        {counters.map(([key])=><td key={key}><Counter row={row} name={key}/></td>)}
      </tr>)}</tbody>
    </table>
  </div>;
}

function Counter({row,name,label}:{row:Report;name:typeof counters[number][0];label?:string}) {
  const text=label ? `${name==='scanned' && row.mode==='interaction'?'完整交互 · ':''}${label} ${row[name]}` : row[name];
  if(name==='budget_blocked' && row[name]>0) return <StatusBadge tone="amber">{text}</StatusBadge>;
  if(name==='drafted' || name==='failed') return <StatusBadge tone={!row[name]?'neutral':name==='drafted'?'green':'danger'}>{text}</StatusBadge>;
  return <span>{text}</span>;
}

function Summary({row}:{row:Report}){
  return <div className="space-y-1 border-t border-[var(--line)] pt-2">
    <p>{row.scan_id} · 发布版本 {row.release_id} · {row.created_at}</p>
    <p className="text-[12px] text-[var(--muted)]">{row.start} 至 {row.end}</p>
    <p className="flex flex-wrap gap-x-4 gap-y-1 font-medium" role="status">
      {counters.map(([name,label])=><Counter key={name} row={row} name={name} label={label}/>)}
    </p>
    {row.budget_blocked>0 && <Notice tone="warning">{budgetWarning}</Notice>}
    <ScanDiagnostics row={row}/>
  </div>;
}

function ScanDiagnostics({row}:{row:Report}) {
  return <div>
    {row.channel==='coldstart' && <>
      <p>{row.mode==='discovery'?'发现模式':row.mode==='mapped'?'已映射模式':'未记录扫描模式'} · <span>发现 {row.discovered??0}</span> <StatusBadge tone="info">达标 {row.qualified??0}</StatusBadge></p>
      <h4 className="pt-2 font-medium">错误分桶</h4>
      <ul className="grid gap-2 text-sm grid-cols-3">
        {Array.from(buckets,([code,label])=><li key={code} className="flex justify-between gap-2 border-b border-[var(--line)] py-2">
          {label} <strong>{row.error_buckets?.[code]??0}</strong>
        </li>)}
      </ul>
      <ol className="max-h-36 overflow-y-auto">
        {row.structured_failures?.map(({index,code},i)=><li key={i}>第 {index} 条 · {buckets.get(code)??'未知原因'}</li>)}
      </ol>
    </>}
    <div className="max-h-36 overflow-y-auto">
      {row.failures?.map((reason,index)=><p key={index}>{reason}</p>)}
    </div>
  </div>;
}
