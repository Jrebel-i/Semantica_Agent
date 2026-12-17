import { useEffect, useRef, useState } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest } from '../lib/apiClient';
import type { ProposalFileSnapshot } from '../lib/distillationApi';

// Render text nodes only. Even an unvalidated draft cannot create HTML, links or subrequests.
export function TopicPreview({ text }: { text: string }) {
  return <article aria-label="专题预览" className="space-y-2 rounded-xl bg-[var(--sheet)] p-3 text-sm [overflow-wrap:anywhere]">
    {text.split(/\r?\n/).map((line, i) => {
      const heading = /^ {0,3}(#{1,6})\s+(.+)/.exec(line);
      if (heading) return <div key={i} role="heading" aria-level={heading[1].length}
        className={heading[1].length === 1 ? 'text-lg font-semibold' : 'pt-2 font-semibold'}>{heading[2]}</div>;
      return <div key={i} className="whitespace-pre-wrap">{line}</div>;
    })}
  </article>;
}

export type Row = components['schemas']['TopicComparison'];
export type Binding = components['schemas']['TopicBinding'];
type Span = components['schemas']['SourceSpan'];
const field = 'rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2 min-w-0';
const blank = (): Span => ({ doc_id: '', version_id: '', start_line: 1, end_line: 1 });

type Props = {
  project: string; proposal: string; revision: number; files: ProposalFileSnapshot[];
  rows: Row[]; bindings: Binding[]; change: (rows: Binding[]) => void; disabled: boolean;
};

export function TopicReview({ project, proposal, revision, files, rows, bindings, change, disabled }: Props) {
  const [comparison, setComparison] = useState<Row[]>();
  const [error, setError] = useState('');
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  async function compare() {
    setError('');
    setComparison(undefined);
    request.current?.abort();
    request.current = new AbortController();
    const { signal } = request.current;
    const res = await apiRequest<Row[]>(`/api/v1/distillation/${encodeURIComponent(project)}/items/${encodeURIComponent(proposal)}/revisions/${revision}/topic-sources`, { method: 'GET', signal });
    if (signal.aborted) return;
    if (!res.ok || !res.data) return setError(res.message);
    setComparison(res.data);
  }
  return <section className="space-y-3 rounded-xl border border-[var(--line)] p-3 text-sm">
    <button className={field} onClick={compare}>按当前权限对照原文</button>
    {error && <p role="alert">{error}</p>}
    {rows.map(row => {
      const { knowledge_ref, section_anchor, content_sha256, start_line, end_line } = row;
      const same = (entry: Binding | Row) => entry.knowledge_ref === knowledge_ref && entry.section_anchor === section_anchor;
      const text = files.find(f => f.structured_doc?.ref === knowledge_ref)?.yaml_content ?? '';
      const spans = bindings.find(same)?.source_evidence_refs;
      function edit(next: Span[]) {
        const others = bindings.filter(b => !same(b));
        change(next.length ? [...others, { knowledge_ref, section_anchor, content_sha256, source_evidence_refs: next }] : others);
      }
      return <div key={knowledge_ref + section_anchor} className="space-y-2 border-t border-[var(--line)] pt-2">
        <p className="font-semibold">{row.heading_path.join(' / ')} · {section_anchor} · 第 {start_line}–{end_line} 行</p>
        <div className="grid gap-2 md:grid-cols-2">
          <TopicPreview text={text.split(/\r?\n/).slice(start_line-1,end_line).join('\n')} />
          <div>{row.needs_rebind ? '需重绑证据并复核' : `已绑定 ${row.source_evidence_refs.length} 处依据`}
            {comparison?.find(same)?.source_evidence_refs.map((s,i) => <blockquote key={i} className="break-all border-l-2 pl-2">
              <small>{s.doc_id} · {s.version_id} · {s.section_id} · L{s.start_line}–{s.end_line}</small>
              <p className="whitespace-pre-wrap">{s.excerpt}</p>
            </blockquote>)}
          </div>
        </div>
        {!disabled && <fieldset className="space-y-2">
          {spans?.map((span, i) => <div key={i} className="grid gap-2 sm:grid-cols-2">
            {(['doc_id','version_id','start_line','end_line'] as const).map((key,n) => <label key={key} className="grid">
              {['来源文档 ID','来源版本','起始行','结束行'][n]}
              <input className={field} type={n<2?'text':'number'} min={1} value={span[key]}
                onChange={e => edit(spans.map((s,j) => j===i ? {...s,[key]: n<2 ? e.target.value : Number(e.target.value)} : s))} />
            </label>)}
            <button className={field} onClick={() => edit(spans.filter((_,j)=>j!==i))}>移除本次输入</button>
          </div>)}
          <button className={field} onClick={() => edit([...(spans ?? []),blank()])}>{spans || row.needs_rebind ? '添加依据' : '替换本段依据'}</button>
        </fieldset>}
      </div>;
    })}
  </section>;
}
