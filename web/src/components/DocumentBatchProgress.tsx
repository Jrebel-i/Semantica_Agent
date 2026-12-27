import { Button } from './ui/Button';
import { Notice } from './ui/Notice';
import type { components } from '../api/schema.generated';

type Batch = components['schemas']['BatchProgress'];
export type SourceRange = Pick<Batch, 'start_line' | 'end_line' | 'start_offset' | 'end_offset'>;

const stages: Record<string, string> = {
  pending: '等待生成',
  generating: '生成中',
  generated: '等待核验',
  verifying: '核验中',
  verified: '已核验',
  generate_failed: '生成失败',
  verify_failed: '核验失败',
  verify_warning: '核验警告',
};

const contextKinds: Record<string, string> = {
  breadcrumb: '章节',
  table_header: '表头',
  premise: '前提',
};

export function DocumentBatchProgress({
  batches, onJump,
}: {
  batches: Batch[];
  onJump: (range: SourceRange) => void;
}) {
  const failed = batches.filter(batch => batch.stage === 'generate_failed' || batch.stage === 'verify_failed').length;
  const verified = batches.filter((batch) => batch.stage === 'verified').length;
  return (
    <section aria-label="分片进度" className="space-y-1">
      {failed > 0 && <Notice tone="danger" role="status">失败分片 {failed} 片 · 点击分片回看原文，重试时从可复用的检查点继续。</Notice>}
      <div className="flex flex-wrap items-center gap-3">
        <span role="status">已核验 {verified} / {batches.length} 片</span>
        <progress
          aria-label="已核验分片"
          className="h-1 flex-1 accent-[var(--primary)]"
          max={batches.length}
          value={verified}
        />
      </div>
      <div className="max-h-36 divide-y divide-[var(--line)] overflow-auto">
        {batches.map((batch) => (
          <div key={batch.number} className="flex flex-wrap items-center gap-x-3 py-1">
            <Button
              size="sm" variant={batch.stage.endsWith('_failed') ? 'danger' : 'secondary'}
              onClick={() => onJump(batch)}
              className={`max-w-full whitespace-normal text-left ${batch.stage === 'verify_warning' ? 'bg-[var(--warm)] text-[var(--warning)]' : ''}`}
            >
              第 {batch.number} 片 · {stages[batch.stage] ?? batch.stage} · L{batch.start_line}
              {batch.end_line !== batch.start_line && `–${batch.end_line}`}
              {batch.start_offset != null && ` · 字符 ${batch.start_offset + 1}–${batch.end_offset}`}
              {batch.page_number != null && ` · 第 ${batch.page_number} 页`}
              {batch.paragraph_index != null && ` · 段落 ${batch.paragraph_index}`}
            </Button>
            {batch.context.map((source, index) =>
              typeof source.line_no === 'number' && (
                <Button
                  key={index}
                  type="button"
                  onClick={() => onJump({
                    start_line: Number(source.line_no), end_line: Number(source.line_no),
                    start_offset: typeof source.start_offset === 'number' ? source.start_offset : null,
                    end_offset: typeof source.end_offset === 'number' ? source.end_offset : null,
                  })}
                  size="sm" variant="ghost"
                >
                  {contextKinds[String(source.kind)] ?? '上下文'} L{source.line_no}
                </Button>
              ),
            )}
          </div>
        ))}
      </div>
    </section>
  );
}

export function SourceLine({ text, range }: { text: string; range?: SourceRange | null }) {
  if (range?.start_offset == null || range.end_offset == null) return text;
  // Backend offsets count Unicode code points rather than UTF-16 units.
  const characters = Array.from(text);
  return (
    <>
      {characters.slice(0, range.start_offset).join('')}
      <mark className="rounded bg-[var(--warm)] text-[var(--warning)]">{characters.slice(range.start_offset, range.end_offset).join('')}</mark>
      {characters.slice(range.end_offset).join('')}
    </>
  );
}
