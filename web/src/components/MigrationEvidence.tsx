import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect,useState} from 'react';
import {fetchZoneADocumentDetail} from '../lib/documentsApi';
import {SourceLine} from './DocumentBatchProgress';
import {StatementRoutes} from './MigrationReview';
import {Pager} from './MigrationProgress';
import {useMigration,type Access,type Run,type Schema} from './useMigration';

const states={PENDING:'未读',EXTRACTED:'已提取',VERIFIED:'已核实',MERGED:'已归并',
  CONFLICTED:'冲突',QUARANTINED:'已隔离',EXCLUDED:'已排除',FAILED:'失败'};
type Props={access:Access;run:Run;path:string;refresh:()=>void};
type Evidence=Schema['SynthesisEvidenceItem'];

export function MigrationEvidence(props:Props){
  const {access,path,run}=props;
  const [status,setStatus]=useState('');
  const [page,setPage]=useState(1);
  const [data,setData]=useState<Schema['SynthesisEvidencePage']>();
  const {send,busy,error,setError}=useMigration(access);
  async function load(){
    setData(undefined);
    const query=new URLSearchParams({page:String(page),page_size:'10',expected_version:String(run.version)});
    if(status) query.set('status',status);
    const result=await send<Schema['SynthesisEvidencePage']>(path+'/evidence?'+query);
    if(result && result.version!==run.version) return setError('证据版本已变化，请刷新执行。');
    setData(result);
  }
  useEffect(()=>{void load();},[page,status]);
  return <section className="space-y-3">
    {!!run.coverage.by_status.PENDING && <p>未读依据须逐条回看原文。阅读本身不会改变核验状态。适用的出处需继续核验，不适用时请逐条说明排除理由。</p>}
    <label className="flex flex-wrap items-center gap-2">证据状态
      <select className="wb-field min-h-9 py-2" value={status} onChange={e=>{setStatus(e.target.value);setPage(1);}}>
        <option value="">全部出处</option>
        {Object.entries(states).map(([value,name])=><option key={value} value={value}>{name}（{run.coverage.by_status[value] ?? 0}）</option>)}
      </select>
    </label>
    {busy && <Notice>正在读取证据…</Notice>}
    {error && <Notice tone="danger">{error} <Button onClick={()=>void load()}>重试</Button></Notice>}
    {data && !data.items.length && <p>没有符合条件的出处。</p>}
    <div className="grid gap-3 md:grid-cols-2">
      {data?.items.map(item=><Source {...props} key={item.fingerprint} item={item}/>)}
    </div>
    <Pager page={page} pages={data?.total_pages ?? 0} change={setPage}/>
  </section>;
}

function Source({access,item,run,path,refresh}:Props & {item:Evidence}){
  const {anchor:a}=item;
  const [lines,setLines]=useState<Schema['DocumentLineItem'][]>();
  const [reason,setReason]=useState('');
  const {request,send,error,setError,busy}=useMigration(access);
  async function read(){
    const doc=await request(signal=>fetchZoneADocumentDetail(access.projectId,a.doc_id,
      {versionId:a.version_id,sectionId:a.section_id,range:a},signal));
    if(!doc) return;
    const selected=doc.lines.filter(l=>l.line_no>=a.start_line && l.line_no<=a.end_line);
    if(doc.project_id!==access.projectId || doc.doc_id!==a.doc_id || doc.active_version.version_id!==a.version_id ||
      doc.active_version.parser_version!==a.parser_version || selected.length!==a.end_line-a.start_line+1 ||
      !selected.length || selected.some((line,i)=>line.line_no!==a.start_line+i || line.section_id!==a.section_id)){
      return setError('原文版本或位置不一致，请重新核对。');
    }
    setLines(selected);
  }
  async function exclude(){
    const result=await send<Pick<Run,'version'|'synthesis_run_id'>>(path+'/evidence/'+encodeURIComponent(item.fingerprint)+'/exclude',{
      expected_version:run.version,reason:reason.trim(),idempotency_key:crypto.randomUUID(),
    });
    if(result && result.synthesis_run_id!==run.synthesis_run_id) return setError('执行已变化，请刷新核对。');
    if(result) refresh();
  }
  const canExclude=item.required && run.phase==='blocked' && ['PENDING','VERIFIED','CONFLICTED','FAILED'].includes(item.status);
  return <article className="min-w-0 space-y-2 rounded-lg border border-[var(--line)] p-3">
    <h4 className="font-semibold">{states[item.status]} · {a.doc_id} · {a.version_id}</h4>
    <p>{a.section_id} · 第 {a.start_line}–{a.end_line} 行</p>
    {(!item.rules.length || item.status==='EXCLUDED')?<p>{item.reason}</p>:
      <StatementRoutes item={item} projectId={access.projectId}/>}
    {error && <Notice tone="danger">{error}</Notice>}
    <Button disabled={busy} aria-expanded={!!lines}
      onClick={()=>lines?setLines(undefined):void read()}>{lines?'收起原文':'核对原文'}</Button>
    {lines && <>
      <blockquote className="max-h-52 overflow-auto whitespace-pre-wrap bg-[var(--tint)] p-2">
        {lines.map(l=><p key={l.line_no}>{l.line_no} · <SourceLine text={l.text} range={a}/></p>)}
      </blockquote>
      {canExclude && <>
        <label className="block">排除理由
          <textarea className="wb-field min-h-9 py-2" value={reason} maxLength={512} disabled={busy}
            placeholder="核实此处不适用的原因，至少 4 字" onChange={e=>setReason(e.target.value)}/>
        </label>
        <Button disabled={busy || Array.from(reason.trim()).length<4} onClick={()=>void exclude()}>排除此条并记录</Button>
      </>}
    </>}
  </article>;
}
