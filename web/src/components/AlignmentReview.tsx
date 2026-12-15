import {useEffect,useRef,useState,type ReactNode} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard,type ApiRequestOptions} from '../lib/apiClient';
import {field,useReview} from './ReviewBatch';

type Props={projectId:string;readOnly:boolean;onUnauthorized:ApiRequestOptions['onUnauthorized'];
  render:(id?:string)=>ReactNode};
type Report=components['schemas']['AlignmentReport'];

export function AlignmentReview({projectId,readOnly,onUnauthorized,render}:Props){
  const {deny}=useReview();
  const [report,setReport]=useState<Report|null>(null);
  const [limit,setLimit]=useState('60');
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [id,setId]=useState('');
  const [round,setRound]=useState(0);
  const guard=useRef(new RequestGenerationGuard());
  const trigger=useRef<HTMLButtonElement|null>(null);
  const back=useRef<HTMLButtonElement>(null);
  useEffect(()=>{
    if(id) back.current?.focus();
    else trigger.current?.focus();
  },[id]);
  const valid=Number.isInteger(Number(limit)) && Number(limit)>0 && Number(limit)<=100;
  async function load(scan=false){
    const {signal}=guard.current.next();
    setBusy(true);
    setError('');
    const url='/api/v1/distillation/'+encodeURIComponent(projectId)+'/alignment';
    const res=await apiRequest<Report>(scan?url+'/scan':url,{onUnauthorized,signal,cache:'no-store',
      ...(scan?{method:'POST',body:{limit:Number(limit)}}:{})});
    if(signal.aborted) return;
    setBusy(false);
    if([401,403].includes(res.httpStatus)) return deny();
    if(!res.ok || !res.data){
      setReport(null);
      return setError('未能核对本批进度，请刷新对齐结果。');
    }
    setReport(res.data);
    if(scan) setRound(r=>r+1);
  }
  useEffect(()=>{
    const requests=guard.current;
    void load();
    return ()=>requests.abort();
  },[projectId]);
  return <>
    <section hidden={!!id} className="mb-3 space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4 text-sm [overflow-wrap:anywhere]">
      <h2 className="font-semibold">B-C 双向对齐</h2>
      <p>按证据优先级分批核对。离线关联和上游过滤仅作证据，不能直接套用到在线 SQL。</p>
      <div className="flex flex-wrap items-center gap-2">
        {!readOnly && <>
          <label>本批目标上限 <input className={field+' w-20'} type="number" min={1} max={100} value={limit}
            onChange={e=>setLimit(e.target.value)}/></label>
          <button className={field} disabled={!valid || busy} onClick={()=>void load(true)}>
            {report?.remaining?'继续扫描':'扫描对齐目标'}
          </button>
          {!valid && <span role="alert">每批请选择 1–100 个目标。</span>}
        </>}
        <button className={field} disabled={busy} onClick={()=>void load()}>刷新对齐结果</button>
      </div>
      {error && <p role="alert">{error}</p>}
      {busy && <p role="status">正在核对对齐进度…</p>}
      {report && <p role="status">本批处理 {report.processed} · 剩余 {report.remaining} · 失败 {report.failed}</p>}
      <div className="max-h-[55vh] space-y-2 overflow-y-auto">
        {report?.items?.map((row,i)=><article key={i} className="grid gap-3 rounded-xl bg-[var(--tint)] p-3 lg:grid-cols-2">
          <div className="min-w-0">
            <h3 className="font-medium">{row.direction==='term_to_b'?'授权术语找 B':'B2/B3 反查 C'} · {row.target}</h3>
            {row.evidence.map((text,k)=><p key={k} className="whitespace-pre-wrap">{text}</p>)}
          </div>
          <div className="min-w-0 space-y-1">
            <p>{row.reason}</p>
            {[row.previous_proposal_id,row.proposal_id].map((ref,n)=>ref && <button key={n} className={field}
              onClick={e=>{trigger.current=e.currentTarget;setId(ref);}}>{n?'核对提案 ':'上次提案 '}{ref}</button>)}
            {!row.proposal_id && <p>本次未生成提案</p>}
          </div>
        </article>)}
      </div>
    </section>
    {id && <button className={field} ref={back} onClick={()=>setId('')}>返回对齐结果</button>}
    <div key={id || round}>{render(id || undefined)}</div>
  </>;
}
