import { Notice } from './ui/Notice';
import { Button } from './ui/Button';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { previewBatchDecision, submitBatchDecision, type BatchRequest, type BatchPreviewResult } from '../lib/distillationApi';
import type { ApiResult } from '../lib/apiClient';
import { AccessibleModal } from './AccessibleModal';

type Mode = NonNullable<BatchRequest['delivery_mode']>;
const modes: Record<Mode,string> = {
  approve_handoff: '批准并移交', approve_commit: '批准并提交', approve_publish: '批准并发布', none: '仅驳回，不交付',
};
export function BatchPreviewDrawer({projectId,items,initialMode,close,done,denied,children,canCommit,canPublish,needsPublish=false}: {
  canCommit:boolean;canPublish:boolean;needsPublish?:boolean;
  children?:ReactNode;
  projectId:string; items:BatchRequest['items']; initialMode:Mode; close:()=>void;
  done:(result: NonNullable<Awaited<ReturnType<typeof submitBatchDecision>>['data']>)=>void;
  denied:(result:ApiResult<unknown>)=>void;
}) {
  const [mode,setMode]=useState(initialMode);
  const [preview,setPreview]=useState<BatchPreviewResult>();
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const [attempt,retry]=useState(0);
  const controller=useRef<AbortController | null>(null);
  const payload = JSON.stringify({protocol_version:2, delivery_mode:mode, items} satisfies BatchRequest);
  const approved=items.some(item=>item.action==='approve');
  const allowed=(id:string)=>!approved?id==='none':id==='approve_publish'?canCommit && canPublish:
    !needsPublish && (id==='approve_handoff' || (id==='approve_commit' && canCommit));
  const valid=items.length>0 && allowed(mode);
  const [request,setRequest]=useState<BatchRequest>();
  const isCurrent=request?.delivery_mode===mode && JSON.stringify(request.items)===JSON.stringify(items);
  const ready=valid && isCurrent && !!preview?.preview_digest && !preview.blocked_items.length && !preview.conflict_items.length && !preview.requires_disclosure.length;
  useEffect(()=>{
    const abort=new AbortController();
    controller.current=abort;
    setRequest(undefined);
    setError('');setPreview(undefined);
    if(!valid) return setError('当前交付方式不可用，请返回核对权限和所选修订。');
    const body:BatchRequest=JSON.parse(payload);
    void previewBatchDecision(projectId,body,abort.signal).then(result=>{
      if(abort.signal.aborted) return;
      if([401,403].includes(result.httpStatus)) return denied(result);
      const data=result.data;
      if(!result.ok || !data?.preview_digest) return setError(`${result.message} · ${result.requestId ?? '预览失败'}`);
      const rows=[...data.mergeable_groups.flatMap(group=>group.members),...data.standalone_evidence_only,
        ...data.reject_items,...data.requires_disclosure,...data.blocked_items,...data.conflict_items];
      if(rows.length!==body.items.length || new Set(rows.map(r=>r.proposal_id)).size!==rows.length ||
        !body.items.every(item=>rows.some(row=>row.proposal_id===item.proposal_id && (data.blocked_items.some(block=>block.proposal_id===row.proposal_id) ||
          (row.revision===item.expected_revision && row.manifest_sha256===item.expected_manifest_sha256 && row.evidence_sha256===item.expected_evidence_sha256)))))
        return setError('预览与所选修订不符，请重新核对。');
      setRequest({...body,preview_digest:data.preview_digest,idempotency_key:crypto.randomUUID()});
      setPreview(data);
    });
    return ()=>abort.abort();
  },[projectId,payload,attempt,valid]);
  const confirm=useRef<HTMLButtonElement>(null);
  useEffect(()=>{
    function shortcut(event:KeyboardEvent){
      const button=confirm.current;
      if(!button || button.disabled || event.defaultPrevented || event.repeat || event.isComposing || event.keyCode===229 ||
        event.altKey || event.shiftKey || event.metaKey || !event.ctrlKey || event.key!=='Enter' ||
        button.closest('[hidden],[inert],[aria-hidden="true"]') || button.checkVisibility?.({visibilityProperty:true})===false ||
        (event.target instanceof Element && event.target.closest('input,select,textarea,[contenteditable]')) ||
        !Array.from(document.querySelectorAll('[role="dialog"]')).at(-1)?.contains(button)) return;
      event.preventDefault();button.click();
    }
    document.addEventListener('keydown',shortcut);
    return ()=>document.removeEventListener('keydown',shortcut);
  },[]);
  async function submit(){
    const signal=controller.current?.signal;
    if(!signal || signal.aborted || !request || !ready || busy) return;
    setBusy(true);
    const result=await submitBatchDecision(projectId,request,signal);
    if(signal.aborted) return;
    setBusy(false);
    if([401,403].includes(result.httpStatus)) return denied(result);
    if(!result.ok || !result.data) {
      if(result.httpStatus===409) setPreview(undefined);
      return setError(`${result.message} · ${result.requestId ?? '提交未确认'}`);
    }
    done(result.data);
  }
  return <AccessibleModal open title="批量预览" maxWidthClass="ml-auto max-w-xl" onClose={()=>{if(!busy) close();}}>
    <div className="space-y-4 text-sm [overflow-wrap:anywhere]">
      <label>交付方式 <select disabled={busy} className="wb-field mt-1 min-h-9" value={mode} onChange={e=>{setPreview(undefined);setMode(e.target.value as Mode);}}>
        {Object.entries(modes).map(([id,label])=><option key={id} value={id} disabled={!allowed(id)}>{label}</option>)}
      </select></label>
      {error && <Notice tone="danger" action={<Button size="sm" disabled={busy} onClick={()=>retry(n=>n+1)}>重新预览</Button>}>{error}</Notice>}
      {!preview && !error && <p role="status">正在核对所选修订…</p>}
      {preview && <>
        <h3>可合并提交组 · {preview.mergeable_groups.length}</h3>
        {preview.mergeable_groups.map((g,i)=><p key={i}>组 {i+1} · {g.members.map(r=>`${r.proposal_id} rev ${r.revision}`).join('、')}</p>)}
        {([['独立证据修订',preview.standalone_evidence_only],['需确认披露',preview.requires_disclosure],['阻塞',preview.blocked_items],
          ['冲突',preview.conflict_items],['驳回',preview.reject_items]] as const).map(([label,rows])=><section key={label} className="border-t border-[var(--line)] pt-2">
          <h3>{label} · {rows.length}</h3>{rows.map(r=><p key={r.proposal_id}>{r.proposal_id} rev {r.revision} {'code' in r && String(r.code)} {'message' in r && String(r.message)} {'paths' in r && JSON.stringify([r.paths,r.refs,r.proposals])}</p>)}
        </section>)}
        {children}
        {!ready && <p>请返回处理披露、阻塞或冲突后重新预览。</p>}
        <Button variant="primary" disabled={!ready || busy} ref={confirm} onClick={()=>void submit()}>确认{modes[mode]} {items.length} 项</Button>
      </>}
    </div>
  </AccessibleModal>;
}
