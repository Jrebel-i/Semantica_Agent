import {apiRequest,RequestGenerationGuard} from '../lib/apiClient';
import {useChatSessions} from './ChatSessions';
import {useRef,useEffect,useState} from 'react';
import type {Execution} from '../lib/queryPlan';
import {usableAnalysis,type Analysis,type QueryResult} from '../lib/queryPreview';
import {Button} from './ui/Button';
import {Notice} from './ui/Notice';
import {TableContainer} from './ui/TableContainer';

function Statistics({analysis}:{analysis:Analysis}){
  return <TableContainer stickyHeader aria-label="滚动查看全量统计" className="max-h-80">
    <table className="tabular-nums">
      <caption className="p-3 text-left font-semibold">全量统计 · {analysis.total_rows} 行</caption>
      <thead>
        <tr>{['列名','非空数','空值数','合计','最小值','最大值','均值'].map(label=>
          <th scope="col" className="whitespace-nowrap text-right first:text-left" key={label}>{label}</th>)}</tr>
      </thead>
      <tbody>{analysis.columns.map(c=><tr key={c.name}>
        <th scope="row" className="min-w-28 max-w-64 text-left">{c.name}</th>
        {[c.count,c.nulls,c.sum,c.min,c.max,c.mean].map((value,i)=>
          <td key={i} className="whitespace-nowrap text-right">{value ?? '—'}</td>)}
      </tr>)}</tbody>
    </table>
  </TableContainer>;
}

export type AnalysisState=Analysis|'unknown'|'archived';
type Props={
  row:Execution;data:QueryResult;archived:boolean;projectId:string;
  state?:AnalysisState;save:(value:AnalysisState)=>void;invalidate:(problem:'expired'|'invalid')=>void;
};
export function QueryAnalysis({row,data,archived,state,save,projectId,invalidate}:Props){
  const {query_exec_id:id,row_count:total}=row;
  const end=Date.parse(data.expires_at);
  const analysis=row.analysis?.status==='completed'?row.analysis:typeof state==='string'?null:state ?? row.analysis;
  const {onUnauthorized,current,pending,runs}=useChatSessions();
  const [busy,setBusy]=useState(false);
  const unknown=state==='unknown';
  const guard=useRef(new RequestGenerationGuard()).current;
  const readOnly=state==='archived' || archived || current?.lifecycle!=='active';
  useEffect(()=>{
    if(readOnly || pending) setBusy(false);
    return ()=>guard.abort();
  },[guard,pending,readOnly]);

  async function analyze(){
    if(readOnly || pending || busy) return;
    if(Date.now()>=end) return invalidate('expired');
    setBusy(true);
    save('unknown');
    const {signal}=guard.next();
    const timer=window.setTimeout(()=>{
      guard.abort();
      setBusy(false);
    },60_000);
    signal.addEventListener('abort',()=>window.clearTimeout(timer),{once:true});
    const path='/api/v1/chat/queries/'+encodeURIComponent(id)+'/analyze?'+new URLSearchParams({project_id:projectId});
    const res=await apiRequest<Analysis>(path,{method:'POST',cache:'no-store',onUnauthorized,signal});
    window.clearTimeout(timer);
    if(signal.aborted) return;
    setBusy(false);
    if([401,403,404].includes(res.httpStatus)) return runs.revoke();
    if(Date.now()>=end || res.httpStatus===410) return invalidate('expired');
    if(res.code==='QUERY_RESULT_INVALID') return invalidate('invalid');
    if(res.code==='CHAT_ARCHIVED') return save('archived');
    if(res.code==='ANALYSIS_INTERRUPTED' && total!==null){
      return save({query_exec_id:id,status:'failed',columns:[],total_rows:total,error_code:res.code});
    }
    if(res.ok && res.data) save(res.data);
  }

  const running=analysis?.status==='running';
  const failed=analysis?.status==='failed';
  const label=busy?'正在分析完整结果…':unknown || running?'刷新分析状态':failed?'重试分析':'分析完整结果';
  const notice=unknown?'暂时无法确认分析状态，可刷新核对，无需重新取数。':
    running?'分析进行中，可稍后刷新状态。':failed?
      (analysis.error_code==='ANALYSIS_INTERRUPTED'?'分析中断':'分析暂不可用')+'，可使用原文件重试，无需重新取数。':'';
  return <div className="space-y-2 border-t border-[var(--line)] pt-3">
    <h4 className="text-[14px] font-semibold">完整分析</h4>
    <p className="text-[var(--sub)]">统计仅覆盖本次 SQL 返回的完整结果，受筛选条件和行数限制。</p>
    {analysis && !usableAnalysis(analysis,id,total,data.columns)?<Notice tone="danger">分析摘要核验失败，请重新打开会话核对。</Notice>:
      analysis?.status==='completed'?<>
        <Statistics analysis={analysis}/>
        <p className="text-[12px] text-[var(--sub)]">— 表示该列没有可统计的数值。</p>
      </>:readOnly?<Notice>归档后无法发起分析。</Notice>:<>
        {notice && !busy && <Notice tone={running?'info':'warning'}>{notice}</Notice>}
        <Button loading={busy} disabled={pending} onClick={()=>void analyze()}>{label}</Button>
      </>}
  </div>;
}
