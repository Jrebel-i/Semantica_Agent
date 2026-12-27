import type { DistillationProposalDetail as Detail, PatchDraftRequest } from '../lib/distillationApi';
import { locateSemanticField } from './SemanticFile';
import { records } from './semanticBrowser';
import { SemanticChangeCard } from './SemanticChangeCard';

export type FieldDraft = { path:string; ref:string; key:string; sha:string; text:string };
const text = (v:unknown) => typeof v==='string' ? v : JSON.stringify(v,null,2) ?? '—';

function locate(detail:Detail, draft:FieldDraft) {
  const matches=detail.files.filter(f=>f.file_path===draft.path);
  const file=matches[0];
  if(matches.length!==1 || !draft.sha || file.content_sha256!==draft.sha || file.operation==='delete') return;
  const doc=structuredClone(file.structured_doc);
  if(file.layer==='knowledge' && file.structured_doc.ref===draft.ref && draft.key==='markdown')
    return {doc,owner:{markdown:file.yaml_content} as Record<string,unknown>,key:'markdown',apply:undefined};
  const target=locateSemanticField(doc,draft.ref,draft.key,detail.files.filter(f=>f.layer==='ontology' && f.operation!=='delete').map(f=>f.structured_doc));
  if(target) return {doc,...target};
}
export function targetedFiles(detail:Detail,draft:FieldDraft):PatchDraftRequest['files'] {
  const target=locate(detail,draft);
  if(!target) return;
  const {owner,key,doc}=target;
  try {
    const value=typeof owner[key]==='string'?draft.text:JSON.parse(draft.text);
    if(target.apply){if(!target.apply(value)) return;}
    else owner[key]=value;
  } catch { return; }
  return detail.files.map(f=>({file_path:f.file_path,operation:f.operation==='create'?'create':f.operation==='delete'?'delete':'update',
    ...(f.file_path===draft.path?f.layer==='knowledge'?{yaml_content:draft.text}:{structured_doc:doc}:f.operation==='delete'?{}:{yaml_content:f.yaml_content})}));
}

export function TargetedFieldEditor({detail,draft,change,save,disabled,busy}:{
  detail:Detail; draft?:FieldDraft; change:(value?:FieldDraft)=>void; save:()=>void; disabled:boolean; busy:boolean;
}) {
  const facts=detail.semantic_diff_facts;
  const target=draft && locate(detail,draft);
  return <section aria-label="业务语义差异" className="space-y-3 text-sm [overflow-wrap:anywhere]">
    {detail.semantic_diff_status==='unavailable' && <p role="alert">业务差异暂不可用，请核对完整文件。</p>}
    {detail.semantic_diff_status==='empty' && <p>未发现业务语义变化</p>}
    {facts?.risk_policy_version!=null && <small>风险策略 {String(facts.risk_policy_version)}</small>}
    {detail.semantic_diffs?.map((diff,i)=>{
      const fact=records(facts?.items).find(f=>f.ref===diff.ref && f.file_path===diff.file_path);
      return <SemanticChangeCard key={i} diff={diff} fact={fact} disabled={disabled || busy || !!draft}
        onEdit={row => {
          const next = { path: String(diff.file_path), ref: String(diff.ref), key: String(row.field), sha: String(diff.file_sha256 ?? ''), text: '' };
          const found = locate(detail, next);
          change({ ...next, text: found ? text(found.owner[found.key]) : '' });
        }} />;
    })}
    {draft && <div className="wb-card space-y-3 bg-[var(--paper)] p-4">
      <h4 className="font-semibold">编辑目标字段 · {draft.key}</h4>
      <p className="font-mono text-xs text-[var(--sub)]">{draft.path} · {draft.ref}</p>
      {target ? <>
        <textarea autoFocus className="w-full rounded-lg border border-[var(--line)] bg-[var(--sheet)] p-3" rows={4}
          aria-label="目标字段" disabled={busy} value={draft.text} onChange={e => change({ ...draft, text: e.target.value })} />
        {typeof target.owner[target.key] !== 'string' && <p>请用 JSON 填写结构化字段。</p>}
      </> : <p role="alert" className="wb-note wb-note-amber">摘要不匹配或字段无法唯一定位，请重新核对文件。</p>}
      <div className="flex flex-wrap gap-2">
        {target && <button type="button" className="wb-btn wb-btn-primary" disabled={busy || disabled || !targetedFiles(detail, draft)} onClick={save}>保存目标字段</button>}
        <button type="button" className="wb-btn wb-btn-border" disabled={busy} onClick={() => change()}>取消字段编辑</button>
      </div>
    </div>}
  </section>;
}
