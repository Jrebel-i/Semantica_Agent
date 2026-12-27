import type { DistillationProposalDetail as Detail, PatchDraftRequest } from '../lib/distillationApi';
import { locateSemanticField } from './SemanticFile';
import { object, records } from './semanticBrowser';

export type FieldDraft = { path:string; ref:string; key:string; sha:string; text:string };
const kinds:Record<string,string> = {concept:'概念',rule:'规则',scenario:'场景',metric:'指标',pending_metric:'待绑定指标',dataset_field:'数据集与字段',dataset:'数据集',field:'字段',binding:'映射',mapping:'映射',segment:'切片',join:'表关联',knowledge:'知识专题',evidence_only:'仅证据'};
const changes:Record<string,string> = {added:'新增',removed:'移除',modified:'修订',promoted:'转正',evidence_only:'更新证据'};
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
      const flags=[...new Set([diff.risk_flags,fact?.risk_flags].flatMap(value=>Array.isArray(value)?value.map(String):[]))];
      return <article key={i} className="border-b border-[var(--line)] pb-3">
        <h4 className="font-semibold">{kinds[String(diff.kind)] ?? String(diff.kind)} · {changes[String(diff.change)]} · {String(diff.display_name ?? diff.summary ?? diff.ref)}</h4>
        <small>{String(diff.file_path)} · {String(diff.ref)}</small>
        {(flags.length>0 || diff.risk_level==='L3') && <p className="font-semibold text-[var(--warning)]">高风险 · {flags.map(flag=>flag==='removed_required_filters'?'移除必要筛选':flag).join('、')}</p>}
        {diff.equivalence_checks!=null && <pre className="whitespace-pre-wrap">等价性核验 {text(diff.equivalence_checks)}</pre>}
        {records(diff.topic_sections).map((section,j)=><pre key={j} className="max-h-52 overflow-auto whitespace-pre-wrap">原段落 {text(section.before_section)} · {text(section.before_content_sha256)}{'\n'}新段落 {text(section.after_section)} · {text(section.after_content_sha256)}</pre>)}
        {records(diff.field_diffs).map((row,j)=>{
          const anchor=object(row.editor_target);
          const valid=typeof diff.ref==='string' && typeof diff.file_path==='string' && typeof row.field==='string' && ['ref','file_path','file_sha256'].every(k=>anchor[k]===undefined || anchor[k]===diff[k]) && (anchor.field===undefined || anchor.field===row.field);
          return <button className="mt-2 block w-full rounded-lg bg-[var(--tint2)] p-2 text-left" key={j} disabled={disabled || busy || !!draft || !valid}
            onClick={()=>{
              const next={path:String(diff.file_path),ref:String(diff.ref),key:String(row.field),sha:String(diff.file_sha256 ?? ''),text:''};
              const found=locate(detail,next);
              change({...next,text:found?text(found.owner[found.key]):''});
            }}><strong>{String(row.label ?? row.field)}</strong> · {text(row.before)} → {text(row.after)}</button>;
        })}
      </article>;
    })}
    {draft && <div className="space-y-2">
      <p>{draft.path} · {draft.ref} · {draft.key}</p>
      {target ? <><textarea autoFocus className="w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2" rows={4} aria-label="目标字段" disabled={busy} value={draft.text} onChange={e=>change({...draft,text:e.target.value})}/>
        {typeof target.owner[target.key]!=='string' && <p>请用 JSON 填写结构化字段。</p>}
        <button className="wb-btn wb-btn-primary" disabled={busy || disabled || !targetedFiles(detail,draft)} onClick={save}>保存目标字段</button></> :
        <p role="alert">摘要不匹配或字段无法唯一定位，请重新核对文件。</p>}
      <button disabled={busy} onClick={()=>change()}>取消字段编辑</button>
    </div>}
  </section>;
}
