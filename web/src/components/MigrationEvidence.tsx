import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import {useEffect,useRef,useState,useSyncExternalStore} from 'react';
import {fetchZoneADocumentDetail} from '../lib/documentsApi';
import {SourceLine} from './DocumentBatchProgress';
import {StatementRoutes} from './MigrationReview';
import {Pager} from './MigrationProgress';
import {useUnsavedChanges} from './UnsavedChanges';
import {useMigration,type Access,type Run,type Schema} from './useMigration';

const states={PENDING:'未读',EXTRACTED:'已提取',VERIFIED:'已核实',MERGED:'已归并',
  CONFLICTED:'冲突',QUARANTINED:'已隔离',EXCLUDED:'已排除',FAILED:'失败'};
type Props={access:Access;run:Run;path:string;refresh:()=>void;disabled?:boolean};
type Evidence=Schema['SynthesisEvidenceItem'];

const EMPTY_DRAFTS: Record<string, string> = {};
const runDraftStore = new Map<string, Record<string, string>>();
const storeListeners = new Set<() => void>();

function scopeKey(projectId: string, runId: string) {
  return `${projectId}\0${runId}`;
}

function emitDraftChange() {
  for (const listener of storeListeners) listener();
}

function subscribeDrafts(listener: () => void) {
  storeListeners.add(listener);
  return () => {
    storeListeners.delete(listener);
  };
}

export function getRunDraftsSnapshot(projectId: string, runId: string): Record<string, string> {
  return runDraftStore.get(scopeKey(projectId, runId)) ?? EMPTY_DRAFTS;
}

function setEvidenceDraft(projectId: string, runId: string, fingerprint: string, value: string) {
  const key = scopeKey(projectId, runId);
  const current = runDraftStore.get(key) ?? EMPTY_DRAFTS;
  if (!value) {
    if (!(fingerprint in current)) return;
    const next = { ...current };
    delete next[fingerprint];
    if (Object.keys(next).length === 0) runDraftStore.delete(key);
    else runDraftStore.set(key, next);
  } else {
    runDraftStore.set(key, { ...current, [fingerprint]: value });
  }
  emitDraftChange();
}

export function hasDirtyEvidenceDrafts(projectId?: string, runId?: string): boolean {
  if (projectId !== undefined && runId !== undefined) {
    const drafts = runDraftStore.get(scopeKey(projectId, runId));
    return drafts ? Object.values(drafts).some((text) => text.trim().length > 0) : false;
  }
  const prefix = projectId !== undefined ? `${projectId}\0` : null;
  for (const [key, drafts] of runDraftStore.entries()) {
    if (prefix && !key.startsWith(prefix)) continue;
    if (Object.values(drafts).some((text) => text.trim().length > 0)) return true;
  }
  return false;
}

export function clearEvidenceDrafts(projectId?: string, runId?: string): void {
  if (projectId !== undefined && runId !== undefined) {
    if (runDraftStore.delete(scopeKey(projectId, runId))) emitDraftChange();
    return;
  }
  if (projectId !== undefined) {
    const prefix = `${projectId}\0`;
    let changed = false;
    for (const key of Array.from(runDraftStore.keys())) {
      if (key.startsWith(prefix)) {
        runDraftStore.delete(key);
        changed = true;
      }
    }
    if (changed) emitDraftChange();
    return;
  }
  if (runDraftStore.size > 0) {
    runDraftStore.clear();
    emitDraftChange();
  }
}

export function confirmDiscardEvidenceDrafts(message: string, projectId?: string, runId?: string): boolean {
  if (!hasDirtyEvidenceDrafts(projectId, runId)) return true;
  if (!window.confirm(message)) return false;
  clearEvidenceDrafts(projectId, runId);
  return true;
}

export function useHasDirtyEvidenceDrafts(projectId?: string, runId?: string): boolean {
  return useSyncExternalStore(
    subscribeDrafts,
    () => hasDirtyEvidenceDrafts(projectId, runId),
    () => false,
  );
}

export function MigrationEvidence(props:Props){
  const {access,path,run}=props;
  const [status,setStatus]=useState('');
  const [page,setPage]=useState(1);
  const [data,setData]=useState<Schema['SynthesisEvidencePage']>();
  const {send,busy,error,setError}=useMigration(access);
  const drafts = useSyncExternalStore(
    subscribeDrafts,
    () => getRunDraftsSnapshot(access.projectId, run.synthesis_run_id),
    () => EMPTY_DRAFTS,
  );
  const hasDirtyDraft = Object.values(drafts).some((text) => text.trim().length > 0);
  useUnsavedChanges(hasDirtyDraft);
  const scopeRef = useRef({ page, status });
  function updateDraft(fingerprint:string,value:string){
    setEvidenceDraft(access.projectId, run.synthesis_run_id, fingerprint, value);
  }
  async function load(){
    const scopeChanged = scopeRef.current.page !== page || scopeRef.current.status !== status;
    scopeRef.current = { page, status };
    if (scopeChanged) setData(undefined);
    const query=new URLSearchParams({page:String(page),page_size:'10',expected_version:String(run.version)});
    if(status) query.set('status',status);
    const result=await send<Schema['SynthesisEvidencePage']>(path+'/evidence?'+query);
    if(result && result.version!==run.version) return setError('证据版本已变化，请刷新执行。');
    if (result && result.total_pages > 0 && page > result.total_pages) {
      setPage(result.total_pages);
      return;
    }
    if (result && result.total_pages === 0 && page > 1) {
      setPage(1);
      return;
    }
    setData(result);
  }
  useEffect(()=>{void load();},[page,status,run.version]);
  return <section className="min-w-0 space-y-3 tabular-nums [overflow-wrap:anywhere]">
    {!!run.coverage.by_status.PENDING && <p>未读依据须逐条回看原文。阅读本身不会改变核验状态。适用的出处需继续核验，不适用时请逐条说明排除理由。</p>}
    <label className="flex flex-wrap items-center gap-2">证据状态
      <select className="wb-field min-h-9 py-2" value={status} onChange={e=>{
        const next=e.target.value;
        if(next===status) return;
        setStatus(next);
        setPage(1);
      }}>
        <option value="">全部出处</option>
        {Object.entries(states).map(([value,name])=><option key={value} value={value}>{name}（{run.coverage.by_status[value] ?? 0}）</option>)}
      </select>
    </label>
    {busy && <Notice>正在读取证据…</Notice>}
    {error && <Notice tone="danger">{error} <Button onClick={()=>void load()}>重试</Button></Notice>}
    {data && !data.items.length && <p>没有符合条件的出处。</p>}
    <div className="grid min-w-0 grid-cols-1 gap-3">
      {data?.items.map(item=><Source {...props} key={item.fingerprint} item={item}
        reason={drafts[item.fingerprint] ?? ''} onReasonChange={value=>updateDraft(item.fingerprint,value)}/>)}
    </div>
    <Pager page={page} pages={data?.total_pages ?? 0} change={next=>{
      if(next===page) return;
      setPage(next);
    }}/>
  </section>;
}

function Source({access,item,run,path,refresh,disabled:parentDisabled,reason,onReasonChange}:Props & {item:Evidence;reason:string;onReasonChange:(value:string)=>void}){
  const {anchor:a}=item;
  const [lines,setLines]=useState<Schema['DocumentLineItem'][]>();
  const {request,send,error,setError,busy}=useMigration(access);
  const locked = busy || !!parentDisabled || run.baseline_stale;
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
    if(locked) return;
    const result=await send<Pick<Run,'version'|'synthesis_run_id'>>(path+'/evidence/'+encodeURIComponent(item.fingerprint)+'/exclude',{
      expected_version:run.version,reason:reason.trim(),idempotency_key:crypto.randomUUID(),
    });
    if(result && result.synthesis_run_id!==run.synthesis_run_id) return setError('执行已变化，请刷新核对。');
    if(result){
      onReasonChange('');
      refresh();
    }
  }
  const canExclude=item.required && run.phase==='blocked' && ['PENDING','VERIFIED','CONFLICTED','FAILED'].includes(item.status);
  return <article className="min-w-0 space-y-2 rounded-lg border border-[var(--line)] p-3">
    <h4 className="font-semibold">{states[item.status]} · {a.doc_id} · {a.version_id}</h4>
    <p>{a.section_id} · 第 {a.start_line}–{a.end_line} 行</p>
    {(!item.rules.length || item.status==='EXCLUDED')?<p>{item.reason}</p>:
      <StatementRoutes item={item} projectId={access.projectId}/>}
    {error && <Notice tone="danger">{error}</Notice>}
    <Button disabled={locked} aria-expanded={!!lines}
      onClick={()=>lines?setLines(undefined):void read()}>{lines?'收起原文':'核对原文'}</Button>
    {lines && <>
      <blockquote className="max-h-52 overflow-auto whitespace-pre-wrap bg-[var(--tint)] p-2">
        {lines.map(l=><p key={l.line_no}>{l.line_no} · <SourceLine text={l.text} range={a}/></p>)}
      </blockquote>
      {canExclude && <>
        <label className="block">排除理由
          <textarea className="wb-field min-h-9 py-2" value={reason} maxLength={512} disabled={locked}
            placeholder="核实此处不适用的原因，至少 4 字" onChange={e=>onReasonChange(e.target.value)}/>
        </label>
        <Button disabled={locked || Array.from(reason.trim()).length<4} onClick={()=>void exclude()}>排除此条并记录</Button>
      </>}
    </>}
  </article>;
}
