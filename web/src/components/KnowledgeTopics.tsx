import { Panel } from './ui/Panel';
import { Notice } from './ui/Notice';
import { Button } from './ui/Button';
import { useLayoutEffect, useRef, useState } from 'react';
import type { components } from '../api/schema.generated';
import { apiRequest, type ApiResult } from '../lib/apiClient';
import type { ProposalFileSnapshot } from '../lib/distillationApi';

function inlineCode(text: string) {
  return text.split(/(`[^`]+`)/).map((part, i) => i % 2
    ? <code key={i} className="rounded bg-[var(--rail)] px-1.5 py-0.5 text-[13px]">{part.slice(1, -1)}</code>
    : part);
}

// Only React text nodes and fixed elements, including for unvalidated drafts.
export function TopicPreview({ text }: { text: string }) {
  const lines = text.split(/\r?\n/);
  const blocks = [];
  const bullet = /^ {0,3}[-+*]\s+/;
  const quote = /^ {0,3}> ?/;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (!line.trim()) continue;
    const heading = /^ {0,3}(#{1,6})\s+(.+)/.exec(line);
    if (heading) {
      const Heading = (['h1','h2','h3','h4','h5','h6'] as const)[heading[1].length - 1];
      const size = Heading === 'h1' ? 'text-[23px]' : Heading === 'h2' ? 'text-xl' : 'text-base';
      blocks.push(<Heading key={i} className={`pt-2 font-semibold ${size}`}>{inlineCode(heading[2])}</Heading>);
    } else if (bullet.test(line)) {
      const start = i;
      while (i + 1 < lines.length && bullet.test(lines[i + 1])) i++;
      blocks.push(
        <ul key={start} className="list-disc space-y-1 pl-6">
          {lines.slice(start, i + 1).map((item, index) => (
            <li key={index}>{inlineCode(item.replace(bullet, ''))}</li>
          ))}
        </ul>,
      );
    } else if (quote.test(line)) {
      blocks.push(<blockquote key={i} className="rounded-r-lg border-l-[3px] border-[var(--accent)] bg-[var(--tint2)] px-4 py-2.5">
        {inlineCode(line.replace(quote, ''))}
      </blockquote>);
    } else {
      blocks.push(<p key={i} className="whitespace-pre-wrap leading-[1.85]">{inlineCode(line)}</p>);
    }
  }
  return <Panel variant="section" aria-label="专题预览" className="min-w-0 space-y-4 text-[15px] leading-[1.85] [overflow-wrap:anywhere]">{blocks}</Panel>;
}

export type Row = components['schemas']['TopicComparison'];
export type Binding = components['schemas']['TopicBinding'];
type Span = components['schemas']['SourceSpan'];
const field = 'wb-field min-h-[36px] min-w-0';
const blank = (): Span => ({ doc_id: '', version_id: '', start_line: 1, end_line: 1 });

type Props = {
  onDenied?: (result: ApiResult<unknown>) => void;
  project: string; proposal: string; revision: number; files: ProposalFileSnapshot[];
  rows: Row[]; bindings: Binding[]; change: (rows: Binding[]) => void; disabled: boolean;
};

export function TopicReview({ project, proposal, revision, files, rows, bindings, change, disabled, onDenied }: Props) {
  const [comparison, setComparison] = useState<Row[]>();
  const [error, setError] = useState('');
  const request = useRef<AbortController | null>(null);
  useLayoutEffect(() => {
    setComparison(undefined);
    setError('');
    return () => request.current?.abort();
  }, [project, proposal, revision]);
  async function compare() {
    setError('');
    setComparison(undefined);
    request.current?.abort();
    request.current = new AbortController();
    const { signal } = request.current;
    const res = await apiRequest<Row[]>(`/api/v1/distillation/${encodeURIComponent(project)}/items/${encodeURIComponent(proposal)}/revisions/${revision}/topic-sources`, { method: 'GET', signal });
    if (signal.aborted) return;
    if (onDenied && [401, 403].includes(res.httpStatus)) return onDenied(res);
    if (!res.ok || !res.data) return setError(res.message);
    setComparison(res.data);
  }
  return <Panel className="space-y-3 text-sm [overflow-wrap:anywhere]">
    <Button onClick={compare}>按当前权限对照原文</Button>
    {error && <Notice tone="danger">{error}</Notice>}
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
            <Button variant="danger" onClick={() => edit(spans.filter((_,j)=>j!==i))}>移除本次输入</Button>
          </div>)}
          <Button onClick={() => edit([...(spans ?? []),blank()])}>{spans || row.needs_rebind ? '添加依据' : '替换本段依据'}</Button>
        </fieldset>}
      </div>;
    })}
  </Panel>;
}
