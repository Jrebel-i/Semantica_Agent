import { Button } from './ui/Button';
import {MigrationReview} from './MigrationReview';
import {KnowledgeMigration} from './KnowledgeMigration';
import {useEffect,useRef,useState} from 'react';
import type {components} from '../api/schema.generated';
import {apiRequest,RequestGenerationGuard,type ApiResult} from '../lib/apiClient';
import type {DistillationProposalDetail as Detail} from '../lib/distillationApi';
import {AccessibleModal} from './AccessibleModal';
import {field,SavedFiles} from './ReviewBatch';

type Preview=components['schemas']['Preview'];
type Props={
  onSelectFile?:(path:string)=>void;
  platformAdmin?:boolean;
  detail:Detail;canGenerate:boolean;canMigrate?:boolean;blocked:boolean;busy:boolean;
  onSave:(data:Detail)=>void;onBusy:(value:boolean)=>void;onDenied:(result:ApiResult<unknown>)=>void;
};
export function ReviewRegenerate({detail:d,onSelectFile,platformAdmin,canGenerate,canMigrate,blocked,busy,onSave,onBusy,onDenied}:Props){
  const eligible=canGenerate && ['correction','gaps','conversation','coldstart'].includes(d.source);
  const canLink=canMigrate && (eligible || d.source==='b_zone_alignment');
  const canRead=eligible || canLink || (canMigrate && d.source==='migration');
  const path='/api/v1/distillation/'+encodeURIComponent(d.project_id)+'/items/'+encodeURIComponent(d.proposal_id);
  const [preview,setPreview]=useState<Preview|null>(null);
  const [pending,setPending]=useState(false);
  const [hint,setHint]=useState('');
  const [error,setError]=useState('');
  const [reset,setReset]=useState(false);
  const guard=useRef(new RequestGenerationGuard());
  const expected_revision=d.current_revision;
  async function generate(create=false){
    const {signal}=guard.current.next();
    setPending(true);
    setError('');
    if(create) setPreview(null);
    const res=await apiRequest<Preview>(path+'/re-reason',{signal,cache:'no-store',
      ...(create?{method:'POST',body:{expected_revision,expert_hint:hint.trim()}}:{})});
    if(signal.aborted) return;
    setPending(false);
    if([401,403].includes(res.httpStatus)) return onDenied(res);
    if(!res.ok){
      setPreview(null);
      return setError('未能读取重生成预览，人工稿未更改。');
    }
    setPreview(res.data?.revision===expected_revision?res.data:null);
    if(res.data && res.data.revision!==expected_revision) setError('预览对应其他修订，请重新生成。');
  }
  useEffect(()=>{
    const requests=guard.current;
    if(canRead) void generate();
    return ()=>requests.abort();
  },[canRead,path,expected_revision]);
  useEffect(()=>{
    if(preview?.status!=='queued' || pending || busy) return;
    const timer=window.setTimeout(()=>void generate(),2000);
    return ()=>window.clearTimeout(timer);
  },[preview,pending,busy]);
  async function save(id?:string){
    const {signal}=guard.current.next();
    setReset(false);
    setError('');
    onBusy(true);
    const res=await apiRequest<Detail>(path+(id?'/draft':'/reset-draft'),{signal,method:id?'PATCH':'POST',
      body:id?{preview_id:id,expected_revision}:{expected_revision}});
    if(signal.aborted) return;
    onBusy(false);
    if([401,403].includes(res.httpStatus)) return onDenied(res);
    const row=res.data;
    if(!res.ok || !row || row.project_id!==d.project_id || row.proposal_id!==d.proposal_id ||
      row.source!==d.source || row.current_revision<=expected_revision || row.status!=='pending_review'){
      setPreview(null);
      return setError('未能确认新修订，请核对服务器版本。人工稿已保留。');
    }
    onSave(row);
  }
  const synthesis=preview?.preview_id?.startsWith('synth_');
  const draft=preview?.status==='ready'?preview.draft:null;
  return <div className="space-y-2 text-xs">
    <div className="flex flex-wrap items-center gap-2">
      {canLink && <KnowledgeMigration onAccessLost={onDenied} platformAdmin={platformAdmin} projectId={d.project_id} proposal={d} disabled={busy || pending || blocked}
        onReview={()=>void generate()}/>}
      {canRead && <Button disabled={busy || pending} onClick={()=>void generate()}>刷新预览</Button>}
      {eligible && !synthesis && <>
        <input className={field+' flex-1'} value={hint} aria-label="重生成提示" placeholder="重生成提示（选填）"
          maxLength={400} disabled={busy || pending} onChange={e=>setHint(e.target.value)}/>
        <Button disabled={busy || pending || preview?.status==='queued'} onClick={()=>void generate(true)}>重生成预览</Button>
      </>}
      <Button disabled={busy || pending || blocked} onClick={()=>setReset(true)}>恢复初稿</Button>
    </div>
    {canMigrate && (canLink || d.source==='migration') && <MigrationReview access={{projectId:d.project_id,onDenied}} proposal={d.proposal_id} revision={expected_revision} files={d.files} onSelectFile={onSelectFile}/>}
    {error && <p role="alert">{error}</p>}
    {preview?.status==='queued' && <p role="status">正在重生成，已有修订保持不变。</p>}
    {preview?.status==='failed' && <p role="alert">重生成失败 · {preview.error_code}，人工稿未更改。</p>}
    {draft && <div className="space-y-2 rounded-xl bg-[var(--tint)] p-3">
      <div className="grid gap-3 grid-cols-2">
        <section className="min-w-0"><h4>已保存 rev {expected_revision}</h4>
          <p>{d.title} · {d.summary}</p><SavedFiles detail={d}/><p>{d.evidence_refs?.join('、')}</p>
          {d.evidence_items?.map((item,i)=><p key={i}>{anchor(item)}</p>)}
        </section>
        <section className="min-w-0"><h4>{synthesis?'跨篇归并预览':'重生成预览'} · 尚未保存</h4>
          <p>{draft.title} · {draft.summary}</p>
          {draft.files?.map(f=><div key={f.file_path}>
            <p>{f.operation} · {f.file_path}</p>
            <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all bg-[var(--sheet)] p-2">{f.yaml_content}</pre>
          </div>)}
          <p>{draft.evidence_refs?.join('、')}</p>
          {draft.evidence_items?.map((item,i)=><blockquote key={i}>{anchor(item)} {item.target_ref} · {item.excerpt}</blockquote>)}
          <p>冲突 {(draft.conflicts ?? d.conflicts)?.length ?? 0} · 待核实 {(draft.pending_items ?? d.pending_items)?.length ?? 0}</p>
        </section>
      </div>
      <Button disabled={blocked || busy || pending || !preview?.preview_id ||
        draft.expected_revision!==expected_revision || !draft.files?.length}
        onClick={()=>void save(preview?.preview_id)}>采纳为新修订</Button>
      <p>采纳会替换已保存内容，保留历史并重新审校。</p>
    </div>}
    <AccessibleModal open={reset} onClose={()=>setReset(false)} title="恢复初稿">
      <p>将用最初的提案替换当前 rev {expected_revision}，生成待审修订并保留历史。</p>
      <Button disabled={blocked || busy} onClick={()=>void save()}>确认恢复为新修订</Button>
    </AccessibleModal>
  </div>;
}

function anchor(item:Record<string,unknown>){
  if(!item.doc_id) return '';
  return String(item.doc_id)+' · '+String(item.version_id)+(item.start_line?' · '+item.start_line+'–'+item.end_line:'');
}
