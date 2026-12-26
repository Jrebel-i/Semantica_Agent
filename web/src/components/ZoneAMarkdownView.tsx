import { Fragment, useMemo, type ReactNode, type RefObject } from 'react';
import {
  parseInlineMarkdown,
  parseMarkdownLines,
  type InlineToken,
  type MarkdownBlock,
  type MarkdownSourceLine,
} from './zoneAMarkdown';

interface HighlightRange {
  start_line: number;
  end_line: number;
}

interface ZoneAMarkdownViewProps {
  articleRef?: RefObject<HTMLElement | null>;
  lines: readonly MarkdownSourceLine[];
  activeRange?: HighlightRange | null;
  firstHighlightedRef?: RefObject<HTMLDivElement | null>;
}

function renderInlineTokens(tokens: InlineToken[]): ReactNode[] {
  return tokens.map((token, idx) => {
    switch (token.kind) {
      case 'text':
        return <Fragment key={idx}>{token.text}</Fragment>;
      case 'code':
        return (
          <code
            key={idx}
            className="rounded-[5px] border border-[var(--line)]/70 bg-[var(--rail)] px-1.5 py-[1px] font-mono text-[13px] text-[var(--accent)]"
          >
            {token.text}
          </code>
        );
      case 'strong':
        return (
          <strong key={idx} className="font-semibold text-[var(--ink)]">
            {renderInlineTokens(token.children)}
          </strong>
        );
      case 'em':
        return (
          <em key={idx} className="italic">
            {renderInlineTokens(token.children)}
          </em>
        );
      case 'del':
        return (
          <del key={idx} className="text-[var(--muted)] line-through">
            {renderInlineTokens(token.children)}
          </del>
        );
      case 'link':
        return (
          <a
            key={idx}
            href={token.href}
            target={token.href.startsWith('#') || token.href.startsWith('/') ? undefined : '_blank'}
            rel={token.href.startsWith('#') || token.href.startsWith('/') ? undefined : 'noopener noreferrer'}
            className="font-medium text-[var(--accent)] underline decoration-[var(--accent)]/40 underline-offset-2 hover:decoration-[var(--accent)]"
          >
            {token.label}
          </a>
        );
    }
  });
}

function renderInline(text: string): ReactNode[] {
  return renderInlineTokens(parseInlineMarkdown(text));
}

function isLineHighlighted(lineNo: number, range?: HighlightRange | null): boolean {
  return Boolean(range && lineNo >= range.start_line && lineNo <= range.end_line);
}

function isRangeOverlap(startLine: number, endLine: number, range?: HighlightRange | null): boolean {
  return Boolean(range && endLine >= range.start_line && startLine <= range.end_line);
}

const HEADING_CLASSES: Record<1 | 2 | 3 | 4 | 5 | 6, string> = {
  1: 'mt-1 mb-2 text-[21px] font-semibold tracking-tight text-[var(--ink)]',
  2: 'mt-5 mb-1.5 text-[17px] font-semibold tracking-tight text-[var(--ink)]',
  3: 'mt-4 mb-1 text-[15.5px] font-semibold text-[var(--ink)]',
  4: 'mt-3 mb-1 text-[14.5px] font-semibold text-[var(--ink)]',
  5: 'mt-2.5 mb-1 text-[14px] font-semibold text-[var(--sub)]',
  6: 'mt-2 mb-1 text-[13.5px] font-semibold text-[var(--sub)]',
};

const ALIGN_CLASSES: Record<'left' | 'center' | 'right', string> = {
  left: 'text-left',
  center: 'text-center',
  right: 'text-right',
};

export function ZoneAMarkdownView({
  lines,
  activeRange,
  firstHighlightedRef,
  articleRef,
}: ZoneAMarkdownViewProps) {
  const blocks = useMemo(() => parseMarkdownLines(lines), [lines]);

  const anchorRefFor = (startLine: number, endLine: number) =>
    activeRange && activeRange.start_line >= startLine && activeRange.start_line <= endLine
      ? firstHighlightedRef
      : undefined;

  const renderBlock = (block: MarkdownBlock, idx: number) => {
    switch (block.kind) {
      case 'heading': {
        const hl = isLineHighlighted(block.lineNo, activeRange);
        const Tag = (['h1', 'h2', 'h3', 'h4', 'h5', 'h6'] as const)[block.level - 1];
        return (
          <div
            key={`h-${block.lineNo}-${idx}`}
            ref={anchorRefFor(block.lineNo, block.lineNo)}
            data-testid={`doc-line-${block.lineNo}`}
            data-highlighted={hl ? 'true' : 'false'}
            className={
              hl
                ? 'rounded-lg bg-[var(--tint)] px-2.5 py-1 ring-1 ring-[var(--accent)]/20'
                : undefined
            }
          >
            <Tag className={HEADING_CLASSES[block.level]}>{renderInline(block.text)}</Tag>
          </div>
        );
      }

      case 'hr':
        return (
          <div
            key={`hr-${block.lineNo}-${idx}`}
            data-testid={`doc-line-${block.lineNo}`}
            data-highlighted={isLineHighlighted(block.lineNo, activeRange) ? 'true' : 'false'}
          >
            <hr className="my-4 border-[var(--line)]" />
          </div>
        );

      case 'blockquote': {
        const hl = isRangeOverlap(block.startLine, block.endLine, activeRange);
        return (
          <div
            key={`bq-${block.startLine}-${idx}`}
            ref={anchorRefFor(block.startLine, block.endLine)}
            className={`my-3 rounded-r-[9px] border-l-[3px] border-[var(--accent)] bg-[var(--tint2)] px-4 py-2.5 text-[14.5px] leading-[1.85] text-[var(--ink)] ${
              hl ? 'ring-1 ring-[var(--accent)]/35' : ''
            }`}
          >
            {block.lines.map((ln) => {
              const lineHl = isLineHighlighted(ln.lineNo, activeRange);
              return (
                <p
                  key={ln.lineNo}
                  data-testid={`doc-line-${ln.lineNo}`}
                  data-highlighted={lineHl ? 'true' : 'false'}
                  className={lineHl ? 'rounded bg-[var(--tint)] px-1' : undefined}
                >
                  {renderInline(ln.text)}
                </p>
              );
            })}
          </div>
        );
      }

      case 'code': {
        const hl = isRangeOverlap(block.startLine, block.endLine, activeRange);
        return (
          <div
            key={`code-${block.startLine}-${idx}`}
            ref={anchorRefFor(block.startLine, block.endLine)}
            data-testid={`doc-line-${block.startLine}`}
            data-highlighted={hl ? 'true' : 'false'}
            className={`my-3 overflow-hidden rounded-[10px] border border-[var(--line)] bg-[var(--rail)] ${
              hl ? 'ring-1 ring-[var(--accent)]' : ''
            }`}
          >
            {block.lang && (
              <div className="border-b border-[var(--line)] px-3.5 py-1 font-mono text-[11px] uppercase tracking-wide text-[var(--muted)]">
                {block.lang}
              </div>
            )}
            <pre className="overflow-x-auto px-4 py-3 font-mono text-[13px] leading-[1.7] text-[var(--ink)]">
              <code>
                {block.lines.map((ln, lineIdx) => {
                  const lineHl = isLineHighlighted(ln.lineNo, activeRange);
                  return (
                    <span
                      key={ln.lineNo}
                      data-testid={`doc-line-${ln.lineNo}`}
                      data-highlighted={lineHl ? 'true' : 'false'}
                      className={lineHl ? 'block rounded bg-[var(--tint)] px-1 -mx-1' : 'block'}
                    >
                      {ln.text}
                      {lineIdx < block.lines.length - 1 ? '\n' : ''}
                    </span>
                  );
                })}
              </code>
            </pre>
          </div>
        );
      }

      case 'list': {
        const ListTag = block.ordered ? 'ol' : 'ul';
        return (
          <div
            key={`list-${block.startLine}-${idx}`}
            ref={anchorRefFor(block.startLine, block.endLine)}
            className="my-2.5"
          >
            <ListTag
              className={`space-y-1.5 pl-5 text-[15px] leading-[1.8] text-[var(--ink)] ${
                block.ordered ? 'list-decimal' : 'list-disc'
              } marker:text-[var(--muted)]`}
            >
              {block.items.map((item) => {
                const hl = isLineHighlighted(item.lineNo, activeRange);
                const indentPx = Math.min(item.indent, 4) * 18;
                return (
                  <li
                    key={item.lineNo}
                    data-testid={`doc-line-${item.lineNo}`}
                    data-highlighted={hl ? 'true' : 'false'}
                    style={indentPx > 0 ? { marginLeft: `${indentPx}px` } : undefined}
                    className={`[overflow-wrap:anywhere] ${
                      hl ? 'rounded bg-[var(--tint)] px-1.5 py-0.5' : ''
                    } ${item.checked !== undefined ? 'list-none -ml-4 flex items-start gap-2' : ''}`}
                  >
                    {item.checked !== undefined && (
                      <input
                        type="checkbox"
                        checked={item.checked}
                        readOnly
                        tabIndex={-1}
                        aria-hidden="true"
                        className="mt-1.5 h-3.5 w-3.5 shrink-0 accent-[var(--primary)]"
                      />
                    )}
                    <span className="min-w-0 flex-1">{renderInline(item.text)}</span>
                  </li>
                );
              })}
            </ListTag>
          </div>
        );
      }

      case 'table': {
        const hl = isRangeOverlap(block.startLine, block.endLine, activeRange);
        return (
          <div
            key={`tbl-${block.startLine}-${idx}`}
            ref={anchorRefFor(block.startLine, block.endLine)}
            className={`my-3.5 overflow-x-auto rounded-[10px] border border-[var(--line)] ${
              hl ? 'ring-1 ring-[var(--accent)]' : ''
            }`}
          >
            <table className="w-full border-collapse text-[13.5px]">
              <thead>
                <tr
                  data-testid={`doc-line-${block.headerLineNo}`}
                  data-highlighted={isLineHighlighted(block.headerLineNo, activeRange) ? 'true' : 'false'}
                  className="border-b border-[var(--line)] bg-[var(--rail)]"
                >
                  {block.headers.map((header, cellIdx) => (
                    <th
                      key={cellIdx}
                      className={`px-3.5 py-2 font-medium text-[var(--sub)] ${
                        ALIGN_CLASSES[block.alignments[cellIdx] ?? 'left']
                      }`}
                    >
                      {renderInline(header)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--line)] bg-[var(--sheet)]">
                {block.rows.map((row) => {
                  const rowHl = isLineHighlighted(row.lineNo, activeRange);
                  return (
                    <tr
                      key={row.lineNo}
                      data-testid={`doc-line-${row.lineNo}`}
                      data-highlighted={rowHl ? 'true' : 'false'}
                      className={rowHl ? 'bg-[var(--tint)]' : 'hover:bg-[var(--tint2)]/60'}
                    >
                      {block.headers.map((_, cellIdx) => (
                        <td
                          key={cellIdx}
                          className={`px-3.5 py-2 text-[var(--ink)] ${
                            ALIGN_CLASSES[block.alignments[cellIdx] ?? 'left']
                          }`}
                        >
                          {renderInline(row.cells[cellIdx] ?? '')}
                        </td>
                      ))}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        );
      }

      case 'paragraph': {
        return (
          <div
            key={`p-${block.startLine}-${idx}`}
            data-paragraph={articleRef ? '' : undefined}
            ref={anchorRefFor(block.startLine, block.endLine)}
            className="my-2.5 text-[15px] leading-[1.88] text-[var(--ink)] [overflow-wrap:anywhere]"
          >
            {block.lines.map((ln, lineIdx) => {
              const hl = isLineHighlighted(ln.lineNo, activeRange);
              return (
                <Fragment key={ln.lineNo}>
                  <span
                    data-testid={`doc-line-${ln.lineNo}`}
                    data-highlighted={hl ? 'true' : 'false'}
                    className={hl ? 'rounded bg-[var(--tint)] px-1 py-0.5' : undefined}
                  >
                    {renderInline(ln.text)}
                  </span>
                  {lineIdx < block.lines.length - 1 && <br />}
                </Fragment>
              );
            })}
          </div>
        );
      }
    }
  };

  return (
    <article
      ref={articleRef}
      data-testid="zone-a-markdown-article"
      className="min-w-0 max-w-[820px] pb-12"
    >
      {blocks.map(renderBlock)}
    </article>
  );
}
