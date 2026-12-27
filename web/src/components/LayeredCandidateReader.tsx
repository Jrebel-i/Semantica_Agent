import { useState } from 'react';
import type { DistillationProposalDetail as Detail } from '../lib/distillationApi';
import { AccessibleModal } from './AccessibleModal';

export const fileKey = (file:Detail['files'][number]) => JSON.stringify([file.file_path,file.content_sha256]);
export function requiresFileReview(detail:Detail) {
  return detail.files.length>0 && !detail.impact_summary?.evidence_only && detail.commit_status!=='evidence_only';
}
export function filesConfirmed(detail:Detail,confirmed?:string[]) {
  if(!requiresFileReview(detail)) return true;
  const keys=new Set(confirmed);
  return keys.size===detail.files.length && confirmed?.length===keys.size &&
    new Set(detail.files.map(f=>f.file_path)).size===keys.size &&
    detail.files.every(f=>!!f.content_sha256 && !!(f.operation==='delete'?f.diff_text:f.yaml_content) && keys.has(fileKey(f)));
}
export function LayeredCandidateReader({detail,close,confirm,disabled,canPublish,handoff,allowBatch}:{
  handoff:(keys:string[])=>void; allowBatch:boolean;
  detail:Detail; close:()=>void; confirm:(publish:boolean,keys:string[])=>void; disabled:boolean; canPublish:boolean;
}) {
  const [checked,setChecked]=useState(new Set<string>());
  const keys=detail.files.map(fileKey);
  const complete=requiresFileReview(detail) && filesConfirmed(detail,[...checked]);
  return <AccessibleModal open title="核对完整候选" onClose={close} maxWidthClass="max-w-4xl">
    <p>{detail.title} · rev {detail.current_revision} · 请按文件逐一确认</p>
    {detail.files.map(f=>{
      const key=fileKey(f);
      const content=f.operation==='delete'?f.diff_text:f.yaml_content;
      return <section key={key} className="my-4 space-y-2 border-t border-[var(--line)] pt-3 text-sm [overflow-wrap:anywhere]">
        <h3 className="font-semibold">{f.layer} · {f.operation} · {f.file_path}</h3>
        {f.operation!=='delete' && <details><summary>查看差异</summary><pre className="overflow-auto">{f.diff_text}</pre></details>}
        <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all bg-[var(--paper)] p-3">{content}</pre>
        <small className="block">SHA-256 · {f.content_sha256}</small>
        <label><input type="checkbox" checked={checked.has(key)} disabled={!content || !f.content_sha256} onChange={e=>{
          const next=new Set(checked);
          if(e.target.checked) next.add(key); else next.delete(key);
          setChecked(next);
        }}/> 已核对 {f.file_path}</label>
      </section>;
    })}
    <div className="sticky bottom-0 flex flex-wrap gap-2 bg-[var(--sheet)] py-3 pb-[max(12px,env(safe-area-inset-bottom))]">
      <button className="wb-btn wb-btn-primary" data-review-confirm disabled={disabled || !complete || !canPublish} onClick={()=>confirm(true,keys)}>批准并发布</button>
      <button className="wb-btn wb-btn-border" disabled={!complete || disabled} onClick={()=>handoff(keys)}>仅批准，等待提交</button>
      <button className="wb-btn wb-btn-border" disabled={!complete || !allowBatch} onClick={()=>confirm(false,keys)}>加入批量预览</button>
      {!canPublish && <small>发布需要知识资产与构建权限。</small>}
    </div>
  </AccessibleModal>;
}
