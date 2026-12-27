import { Button } from './ui/Button';
import { useState } from 'react';

export interface UnifiedDiffViewProps {
  diffText: string;
  filePath?: string;
  compact?: boolean;
  maxHeightClass?: string;
  testId?: string;
  emptyText?: string;
}

type Line = {
  kind: 'add' | 'del' | 'context' | 'header' | 'meta';
  text: string;
  old?: number;
  next?: number;
};

function parseLines(text: string): Line[] {
  const lines = text.split(/\r\n?|\n/);
  if (lines.at(-1) === '') lines.pop();
  let old = 0, next = 0, remaining = 0;
  return lines.map(line => {
    const hunk = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(line);
    if (hunk) {
      old = Number(hunk[1]);
      next = Number(hunk[3]);
      remaining = Number(hunk[2] ?? 1) + Number(hunk[4] ?? 1);
      return { kind: 'header', text: line };
    }
    // Inside a hunk, even --- and +++ can be changed source lines.
    const numbered = remaining > 0;
    if (!numbered && /^(---|\+\+\+)(?:\s|$)/.test(line)) return { kind: 'header', text: line };
    if (line.startsWith('+') || line.startsWith('-')) {
      if (numbered) remaining--;
      return line[0] === '+'
        ? { kind: 'add', text: line.slice(1), next: numbered ? next++ : undefined }
        : { kind: 'del', text: line.slice(1), old: numbered ? old++ : undefined };
    }
    if (numbered && line.startsWith(' ')) {
      remaining -= 2;
      return { kind: 'context', text: line.slice(1), old: old++, next: next++ };
    }
    return { kind: 'meta', text: line };
  });
}

const styles = {
  add: 'bg-[var(--diff-add-bg)] text-[var(--diff-add-fg)]',
  del: 'bg-[var(--diff-del-bg)] text-[var(--diff-del-fg)]',
  context: '', header: 'bg-[var(--rail)] text-[var(--sub)]', meta: 'text-[var(--sub)]',
};

function DiffLine({ line }: { line: Line }) {
  return (
    <div className={`table-row ${styles[line.kind]}`}>
      <span className="table-cell min-w-[4ch] select-none px-2 text-right opacity-75">{line.old}</span>
      <span className="table-cell min-w-[4ch] select-none px-2 text-right opacity-75">{line.next}</span>
      <span className="table-cell select-none px-2 font-semibold">{line.kind === 'add' ? '+' : line.kind === 'del' ? '−' : ''}</span>
      <code className="table-cell w-full whitespace-pre pr-3">{line.text || '\n'}</code>
    </div>
  );
}

function Fold({ lines }: { lines: Line[] }) {
  const [open, setOpen] = useState(false);
  if (open) return lines.map((line, index) => <DiffLine key={index} line={line} />);
  return (
    <div className="table-row bg-[var(--tint2)]">
      <span className="table-cell" /><span className="table-cell" /><span className="table-cell" />
      <Button variant="ghost" className="font-sans text-[var(--accent)]" onClick={() => setOpen(true)}>
        展开 {lines.length} 行未变更上下文
      </Button>
    </div>
  );
}

function DiffRows({ text }: { text: string }) {
  const lines = parseLines(text);
  const rows = [];
  for (let i = 0; i < lines.length;) {
    const start = i;
    if (lines[i].kind === 'context') {
      while (lines[i]?.kind === 'context') i++;
    } else i++;
    const fold = i - start > 6;
    const visibleEnd = fold ? start + 3 : i;
    for (let j = start; j < visibleEnd; j++) rows.push(<DiffLine key={j} line={lines[j]} />);
    if (fold) {
      rows.push(<Fold key={visibleEnd} lines={lines.slice(visibleEnd, i - 3)} />);
      for (let j = i - 3; j < i; j++) rows.push(<DiffLine key={j} line={lines[j]} />);
    }
  }
  return rows;
}

export function UnifiedDiffView({ diffText, filePath, compact, maxHeightClass = 'max-h-96', testId, emptyText = '暂无文件差异' }: UnifiedDiffViewProps) {
  return (
    <div data-testid={testId} className="min-w-0 overflow-hidden rounded-lg border border-[var(--line)] bg-[var(--sheet)]">
      {filePath && <div className="bg-[var(--rail)] px-3 py-2 font-mono text-xs">{filePath}</div>}
      {diffText.trim() ? <div tabIndex={0} className={`overflow-auto ${maxHeightClass}`}>
        <div className={`table w-full font-mono leading-6 ${compact ? 'text-xs' : 'text-[13px]'}`}>
          <DiffRows key={diffText} text={diffText} />
        </div>
      </div> : <p className="wb-empty">{emptyText}</p>}
    </div>
  );
}
