import { Fragment, useMemo, type ReactNode } from 'react';
import { parseInlineMarkdown, parseMarkdownLines, type InlineToken, type MarkdownBlock } from './zoneAMarkdown';

interface ReviewMarkdownViewProps {
  text: string;
  compact?: boolean;
  className?: string;
  ariaLabel?: string;
}

function renderToken(token: InlineToken, key: number): ReactNode {
  switch (token.kind) {
    case 'text': return token.text;
    case 'code': return <code key={key}>{token.text}</code>;
    case 'strong': return <strong key={key}>{token.children.map(renderToken)}</strong>;
    case 'em': return <em key={key}>{token.children.map(renderToken)}</em>;
    case 'del': return <del key={key}>{token.children.map(renderToken)}</del>;
    case 'link': {
      // The shared parser checks protocols. Browsers also treat /\host as //host.
      if (token.href.startsWith('/\\')) return token.label;
      const external = /^https?:/i.test(token.href);
      return (
        <a key={key} href={token.href} target={external ? '_blank' : undefined}
          rel={external ? 'noopener noreferrer' : undefined}>{token.label}</a>
      );
    }
  }
}

function inline(text: string) {
  // Evidence excerpts can end mid-URL. Avoid backtracking in the shared link
  // pattern on an incomplete destination, preserving the source line verbatim.
  if (/\]\((?!(?:[^()\s]|\([^()\s]*\))+\))/.test(text)) return text;
  return parseInlineMarkdown(text).map(renderToken);
}

function renderBlock(block: MarkdownBlock, key: number) {
  switch (block.kind) {
    case 'heading': {
      const Heading = (['h1', 'h2', 'h3', 'h4', 'h5', 'h6'] as const)[block.level - 1];
      return <Heading key={key}>{inline(block.text)}</Heading>;
    }
    case 'hr': return <hr key={key} />;
    case 'paragraph':
      return (
        <p key={key}>
          {block.lines.map(({ lineNo, text }, index) => (
            <Fragment key={lineNo}>{index > 0 && <br />}{inline(text)}</Fragment>
          ))}
        </p>
      );
    case 'blockquote':
      return <blockquote key={key}>{block.lines.map(line => <p key={line.lineNo}>{inline(line.text)}</p>)}</blockquote>;
    case 'code':
      return <pre key={key}><code>{block.lines.map(line => line.text).join('\n')}</code></pre>;
    case 'list': {
      const List = block.ordered ? 'ol' : 'ul';
      return (
        <List key={key} className={block.ordered ? 'list-decimal pl-5' : 'list-disc pl-5'}>
          {block.items.map(item => (
            <li key={item.lineNo} style={{ marginInlineStart: `${Math.min(item.indent, 4)}em` }}>
              {item.checked !== undefined && <input type="checkbox" checked={item.checked} disabled className="mr-2" />}
              {inline(item.text)}
            </li>
          ))}
        </List>
      );
    }
    case 'table': {
      const cells = (values: string[], Cell: 'th' | 'td') => values.map((value, index) => (
        <Cell key={index} style={{ textAlign: block.alignments[index] ?? 'left' }}>{inline(value)}</Cell>
      ));
      return (
        <div key={key} className="overflow-x-auto rounded-lg border border-[var(--line)]">
          <table className="w-full">
            <thead><tr>{cells(block.headers, 'th')}</tr></thead>
            <tbody>{block.rows.map(row => <tr key={row.lineNo}>{cells(row.cells, 'td')}</tr>)}</tbody>
          </table>
        </div>
      );
    }
  }
}

export function ReviewMarkdownView({ text, compact = false, className = '', ariaLabel }: ReviewMarkdownViewProps) {
  const content = useMemo(() => {
    const lines = text.split(/\r\n?|\n/).map((text, index) => ({ text, line_no: index + 1 }));
    return parseMarkdownLines(lines).map(renderBlock);
  }, [text]);
  return (
    <div role={ariaLabel ? 'region' : undefined} aria-label={ariaLabel} className={`wb-review-markdown ${compact ? 'text-[13px] space-y-1' : 'text-sm space-y-3'} ${className}`}>
      {content}
    </div>
  );
}
