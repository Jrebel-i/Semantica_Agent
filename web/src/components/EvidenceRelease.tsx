import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ApiResult } from '../lib/apiClient';
import type { components } from '../api/schema.generated';
import { createDistillationProposal } from '../lib/distillationApi';
import { readPublishedModels, type PublishedCatalog } from '../lib/semanticsApi';

type Evidence = components['schemas']['PublishedEvidence'];
type Span = components['schemas']['SourceSpan'];
const control = 'min-w-0 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2';
const blank = (): Span => ({ doc_id: '', version_id: '', start_line: 1, end_line: 1 });

export function EvidenceChanges({ impact }: { impact: Record<string, unknown> }) {
  if (!impact?.evidence_only || !Array.isArray(impact.evidence_changes)) return null;
  return <section aria-label="仅证据变更" className="space-y-2 break-all rounded-xl bg-[var(--tint)] p-3 text-sm">
    <strong>仅证据变更 · 沿用原 Git 提交</strong>
    {impact.evidence_changes.map(row => <div key={row.entity_ref + row.section_anchor}>
      <p>{row.entity_ref} {row.section_anchor} · 原审批 {row.previous_proposal_id} rev {row.previous_revision}</p>
      <p>移除依据 · {row.removed.join('、') || '无'}</p>
      <p>新增依据 · {row.added.join('、') || '无'}</p>
    </div>)}
  </section>;
}

export function PublishedRevision({projectId,proposal,revision,onDenied}:{
  projectId:string;proposal:string;revision:number;onDenied?:(result:ApiResult<unknown>)=>void;
}) {
  const [catalog,setCatalog]=useState<PublishedCatalog>();
  const [message,setMessage]=useState('');
  const request=useRef<AbortController|null>(null);
  useLayoutEffect(()=>{
    setCatalog(undefined);
    setMessage('');
    return ()=>request.current?.abort();
  },[projectId,proposal,revision]);
  async function check(){
    request.current?.abort();
    request.current=new AbortController();
    const {signal}=request.current;
    setCatalog(undefined);
    setMessage('正在核对当前发布…');
    const result=await readPublishedModels(projectId,'',signal);
    if(signal.aborted) return;
    if(onDenied && [401,403].includes(result.httpStatus)) {
      setMessage('');
      return onDenied(result);
    }
    const current=result.data;
    if(!result.ok || !current) return setMessage('无法核对当前发布，请刷新项目权限和构建状态。');
    const entries=current.evidence_manifest.filter(row=>row.proposal_id===proposal && row.revision===revision);
    if(!entries.length) return setMessage(`当前发布 ${current.release_id} 未查到本次获批修订。`);
    setMessage('');
    setCatalog({...current,evidence_manifest:entries});
  }
  return <section className="space-y-2 text-xs">
    <button className={control} onClick={()=>void check()}>核对当前发布与获批修订</button>
    {message && <p role="status">{message}</p>}
    {catalog && <EvidenceList catalog={catalog}/>}
  </section>;
}

export function EvidenceList({ catalog }: { catalog: PublishedCatalog }) {
  return <section className="space-y-2 break-all text-xs">
    <strong>发布 {catalog.release_id} · 证据清单 {catalog.evidence_sha256}</strong>
    {catalog.evidence_manifest?.map(row => <div key={row.entity_ref + row.section_anchor}>
      <p>{row.entity_ref} {row.section_anchor} · {row.proposal_id} rev {row.revision}</p>
      <p>定义摘要 · {row.definition_sha256}</p>
      <p>来源摘要 · {row.source_evidence_sha256}</p>
    </div>)}
  </section>;
}

export function ReplaceEvidence({ projectId, release, row, base }: { projectId: string; release: string; row: Evidence; base: string }) {
  const [review, setReview] = useState({release, base});
  const [stale, setStale] = useState(false);
  const [spans, setSpans] = useState([blank()]);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  async function refresh() {
    request.current?.abort();
    request.current = new AbortController();
    const { signal } = request.current;
    setBusy(true);
    const res = await readPublishedModels(projectId, '', signal);
    if (signal.aborted) return;
    setBusy(false);
    if (!res.ok || !res.data) return setMessage(res.message);
    const next = res.data;
    const target = next.evidence_manifest.find(item => item.entity_ref === row.entity_ref && item.section_anchor === row.section_anchor);
    if (!next.evidence_base_sha256 || target?.definition_sha256 !== row.definition_sha256)
      return setMessage('定义或权限已变化，已保留输入。请重新核对当前发布。');
    setReview({release: next.release_id, base: next.evidence_base_sha256});
    setStale(false);
    setMessage('基准已刷新，请核对后重新送审。');
  }
  async function submit() {
    if (stale || busy || sent) return;
    request.current = new AbortController();
    const { signal } = request.current;
    setBusy(true);
    const res = await createDistillationProposal(projectId, {
      title: `更换依据 · ${row.entity_ref} ${row.section_anchor ?? ''}`.slice(0, 256),
      source: 'manual', summary: '', decision_rationale: '', evidence_release_id: review.release,
      evidence_base_sha256: review.base,
      ...(row.section_anchor ? { topic_bindings: [{ knowledge_ref: row.entity_ref, section_anchor: row.section_anchor,
        content_sha256: row.definition_sha256, source_evidence_refs: spans }] } : {
        evidence_items: spans.map(span => ({ ...span, source_type: 'zone_a' as const, target_ref: row.entity_ref, excerpt: '', scope: '' })),
      }),
    }, signal);
    if (signal.aborted) return;
    setBusy(false);
    if (!res.ok || !res.data) {
      setStale(res.httpStatus === 409 || res.httpStatus === 403);
      return setMessage(res.message);
    }
    setSent(true);
    setMessage((res.data.status === 'approved' ? '依据未变，沿用审批 ' : '已单独送审 ') + res.data.proposal_id);
  }
  return <details className="my-2 rounded-lg border border-[var(--line)] p-2 text-sm">
    <summary className="cursor-pointer">更换依据 {row.section_anchor}</summary>
    <form onSubmit={e => { e.preventDefault(); void submit(); }}>
      <p className="break-all text-xs">送审发布 {review.release} · 最新审批基准 {review.base}</p>
      <p>请填写替换后的全部来源。批准后沿用原提交构建。</p>
      <fieldset disabled={busy || sent} className="space-y-2">
        {spans.map((span, i) => <div className="grid gap-2 sm:grid-cols-2" key={i}>
          {(['doc_id', 'version_id', 'start_line', 'end_line'] as const).map((key, n) => <label key={key} className="grid">
            {['来源文档 ID', '来源版本', '起始行', '结束行'][n]}
            <input className={control} required value={span[key]} type={n < 2 ? 'text' : 'number'} min={key === 'end_line' ? span.start_line : 1}
              onChange={e => setSpans(spans.map((s, j) => i === j ? { ...s, [key]: n < 2 ? e.target.value : Number(e.target.value) } : s))} />
          </label>)}
          {spans.length > 1 && <button type="button" className={control} onClick={() => setSpans(spans.filter((_, j) => j !== i))}>移除来源</button>}
        </div>)}
        <button type="button" className={control} onClick={() => setSpans([...spans, blank()])}>添加来源</button>
        {stale && <button type="button" className={control} onClick={() => void refresh()}>刷新审批基准</button>}
        <button disabled={stale} className="ml-2 rounded-lg bg-[var(--primary)] p-2 text-white disabled:opacity-50">仅送审证据</button>
      </fieldset>
      <p role="status">{message}</p>
    </form>
  </details>;
}
