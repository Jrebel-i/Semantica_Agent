import { Fragment, memo, type ReactNode } from 'react';
import { TableContainer } from './ui/TableContainer';
import {
  parseInlineMarkdown,
  parseMarkdownLines,
  type InlineToken,
  type MarkdownBlock,
  type MarkdownSourceLine,
} from './zoneAMarkdown';

const CONTROL_OR_SPACE = /[\s\u0000-\u001f\u007f]/;
const EXPLICIT_SCHEME_OR_PROTO_REL = /^(?:[a-z][a-z0-9+.-]*:|\/\/|\/\\)/i;

function isControlOrSpace(ch: string): boolean {
  const code = ch.charCodeAt(0);
  return code <= 0x20 || code === 0x7f || /\s/.test(ch);
}

function trimEdgeControlAndSpace(raw: string): string {
  let start = 0;
  let end = raw.length;
  while (start < end && isControlOrSpace(raw[start])) start += 1;
  while (end > start && isControlOrSpace(raw[end - 1])) end -= 1;
  return raw.slice(start, end);
}

type PlaceholderEntry =
  | { kind: 'safe-link'; label: string; href: string; external: boolean }
  | { kind: 'rejected-link'; label: string }
  | { kind: 'literal'; text: string };

function sanitizeHref(raw: string): { href: string; external: boolean } | null {
  const cleaned = trimEdgeControlAndSpace(raw);
  if (!cleaned || CONTROL_OR_SPACE.test(cleaned)) return null;
  const external = /^https?:\/\//i.test(cleaned);
  if (external || /^(?:#|\/(?![\\/]))/.test(cleaned)) {
    return { href: cleaned, external };
  }
  return null;
}

function pickUnusedChars(text: string): [string, string, string, string] {
  const picked: string[] = [];
  for (let code = 0xe000; code <= 0xf8ff && picked.length < 4; code += 1) {
    const ch = String.fromCharCode(code);
    if (!text.includes(ch)) picked.push(ch);
  }
  return [picked[0] ?? '\uE000', picked[1] ?? '\uE001', picked[2] ?? '\uE002', picked[3] ?? '\uE003'];
}

function protectIntrawordUnderscores(text: string, underscoreMarker: string): string {
  // Preserve semantic entity refs and Unicode/ASCII intraword underscores (e.g. metric:air__profit,
  // day_num, 销售__净额) without breaking standalone Markdown emphasis like __bold__.
  return text.replace(/(?<=[\p{L}\p{N}])_+(?=[\p{L}\p{N}])/gu, match =>
    underscoreMarker.repeat(match.length),
  );
}

function buildSameLineParenMap(text: string): Map<number, number> {
  const closeMap = new Map<number, number>();
  const stack: number[] = [];
  let inCode = false;
  for (let idx = 0; idx < text.length; idx += 1) {
    const ch = text[idx];
    if (ch === '\n') {
      stack.length = 0;
      inCode = false;
      continue;
    }
    if (ch === '`') {
      inCode = !inCode;
      continue;
    }
    if (inCode) continue;
    if (ch === '(') {
      stack.push(idx);
    } else if (ch === ')' && stack.length > 0) {
      const openIdx = stack.pop()!;
      closeMap.set(openIdx, idx);
    }
  }
  return closeMap;
}

/**
 * Single-pass O(n) link preprocessor outside inline code spans:
 * - Complete safe links -> placeholder rendered as <a> (preserves surrounding **bold** etc.)
 * - Complete dangerous/unsupported scheme links -> placeholder rendered as plain label text
 * - Unfinished links, unmatched '[', cross-line brackets, or non-URL math like [0,1](2,3) ->
 *   shielded via placeholder/bracketMarker so ZERO raw '[' remain outside inline code spans,
 *   preventing quadratic regex backtracking in parseInlineMarkdown.
 */
function preprocessLinks(
  text: string,
  openMarker: string,
  closeMarker: string,
  bracketMarker: string,
): { output: string; entries: PlaceholderEntry[] } {
  const entries: PlaceholderEntry[] = [];
  if (!text.includes('[')) return { output: text, entries };

  const closeParenMap = text.includes('](') ? buildSameLineParenMap(text) : null;
  const out: string[] = [];
  let cursor = 0;
  let i = 0;

  const emitPlaceholder = (entry: PlaceholderEntry) => {
    const id = entries.length;
    entries.push(entry);
    return `${openMarker}${id}${closeMarker}`;
  };

  while (i < text.length) {
    const ch = text[i];
    if (ch === '`') {
      let j = i + 1;
      while (j < text.length && text[j] !== '`' && text[j] !== '\n') j += 1;
      if (j > i + 1 && j < text.length && text[j] === '`') {
        const span = text.slice(i, j + 1);
        if (span.includes('[')) {
          out.push(text.slice(cursor, i), span.replaceAll('[', bracketMarker));
          cursor = j + 1;
        }
        i = j + 1;
        continue;
      }
      i += 1;
      continue;
    }
    if (ch === '[') {
      if (closeParenMap) {
        let j = i + 1;
        while (j < text.length && text[j] !== ']' && text[j] !== '[' && text[j] !== '\n' && text[j] !== '`') {
          j += 1;
        }
        if (j > i + 1 && j + 1 < text.length && text[j] === ']' && text[j + 1] === '(') {
          const foundClose = closeParenMap.get(j + 1) ?? -1;
          if (foundClose !== -1) {
            const rawMatch = text.slice(i, foundClose + 1);
            const label = text.slice(i + 1, j);
            const rawHref = text.slice(j + 2, foundClose);
            const cleanedHref = trimEdgeControlAndSpace(rawHref);
            const safe = sanitizeHref(rawHref);
            out.push(text.slice(cursor, i));
            if (safe) {
              out.push(emitPlaceholder({ kind: 'safe-link', label, href: safe.href, external: safe.external }));
            } else if (EXPLICIT_SCHEME_OR_PROTO_REL.test(cleanedHref)) {
              out.push(emitPlaceholder({ kind: 'rejected-link', label }));
            } else {
              // Ordinary parenthesized text such as [0,1](2,3): keep verbatim and shield from shared parser.
              out.push(emitPlaceholder({ kind: 'literal', text: rawMatch }));
            }
            i = foundClose + 1;
            cursor = i;
            continue;
          }
        }
      }
      // Unmatched '[' or unfinished '[label](': replace '[' with bracketMarker so the shared
      // inline regex never enters its link branch and stays strictly O(n).
      out.push(text.slice(cursor, i), bracketMarker);
      i += 1;
      cursor = i;
      continue;
    }
    i += 1;
  }

  if (cursor < text.length) out.push(text.slice(cursor));
  return { output: out.join(''), entries };
}

function restoreMarkers(text: string, underscoreMarker: string, bracketMarker: string): string {
  let restored = text;
  if (restored.includes(underscoreMarker)) restored = restored.replaceAll(underscoreMarker, '_');
  if (restored.includes(bracketMarker)) restored = restored.replaceAll(bracketMarker, '[');
  return restored;
}

function expandText(
  text: string,
  underscoreMarker: string,
  openMarker: string,
  closeMarker: string,
  bracketMarker: string,
  entries: readonly PlaceholderEntry[],
  keyPrefix: string,
): ReactNode[] {
  const restored = restoreMarkers(text, underscoreMarker, bracketMarker);
  if (!entries.length || !restored.includes(openMarker)) {
    return [<Fragment key={`${keyPrefix}-t`}>{restored}</Fragment>];
  }
  const nodes: ReactNode[] = [];
  let cursor = 0;
  let part = 0;
  while (cursor < restored.length) {
    const start = restored.indexOf(openMarker, cursor);
    if (start === -1) {
      nodes.push(<Fragment key={`${keyPrefix}-${part++}`}>{restored.slice(cursor)}</Fragment>);
      break;
    }
    if (start > cursor) {
      nodes.push(<Fragment key={`${keyPrefix}-${part++}`}>{restored.slice(cursor, start)}</Fragment>);
    }
    const end = restored.indexOf(closeMarker, start + 1);
    if (end === -1) {
      nodes.push(<Fragment key={`${keyPrefix}-${part++}`}>{restored.slice(start)}</Fragment>);
      break;
    }
    const id = Number(restored.slice(start + 1, end));
    const entry = Number.isInteger(id) ? entries[id] : undefined;
    const key = `${keyPrefix}-${part++}`;
    if (!entry) {
      nodes.push(<Fragment key={key}>{restored.slice(start, end + 1)}</Fragment>);
    } else if (entry.kind === 'safe-link') {
      nodes.push(
        <a
          key={key}
          href={entry.href}
          target={entry.external ? '_blank' : undefined}
          rel={entry.external ? 'noopener noreferrer' : undefined}
          className="text-[var(--accent)] underline underline-offset-2"
        >
          {entry.label}
        </a>,
      );
    } else if (entry.kind === 'rejected-link') {
      nodes.push(<Fragment key={key}>{entry.label}</Fragment>);
    } else {
      nodes.push(<Fragment key={key}>{entry.text}</Fragment>);
    }
    cursor = end + 1;
  }
  return nodes;
}

function renderInlineTokens(
  tokens: InlineToken[],
  underscoreMarker: string,
  openMarker: string,
  closeMarker: string,
  bracketMarker: string,
  entries: readonly PlaceholderEntry[],
  keyPrefix: string,
): ReactNode[] {
  return tokens.map((token, idx) => {
    const key = `${keyPrefix}-${idx}`;
    switch (token.kind) {
      case 'text':
        return (
          <Fragment key={key}>
            {expandText(token.text, underscoreMarker, openMarker, closeMarker, bracketMarker, entries, key)}
          </Fragment>
        );
      case 'code': {
        const rawCode = restoreMarkers(token.text, underscoreMarker, bracketMarker);
        return (
          <code key={key} className="rounded bg-[var(--rail)] px-1.5 py-0.5 text-sm text-[var(--accent)]">
            {rawCode}
          </code>
        );
      }
      case 'strong':
        return (
          <strong key={key}>
            {renderInlineTokens(token.children, underscoreMarker, openMarker, closeMarker, bracketMarker, entries, key)}
          </strong>
        );
      case 'em':
        return (
          <em key={key}>
            {renderInlineTokens(token.children, underscoreMarker, openMarker, closeMarker, bracketMarker, entries, key)}
          </em>
        );
      case 'del':
        return (
          <del key={key} className="text-[var(--muted)]">
            {renderInlineTokens(token.children, underscoreMarker, openMarker, closeMarker, bracketMarker, entries, key)}
          </del>
        );
      case 'link': {
        const label = restoreMarkers(token.label, underscoreMarker, bracketMarker);
        const safe = sanitizeHref(restoreMarkers(token.href, underscoreMarker, bracketMarker));
        if (!safe) return <Fragment key={key}>{label}</Fragment>;
        return (
          <a
            key={key}
            href={safe.href}
            target={safe.external ? '_blank' : undefined}
            rel={safe.external ? 'noopener noreferrer' : undefined}
            className="text-[var(--accent)] underline underline-offset-2"
          >
            {label}
          </a>
        );
      }
    }
  });
}

function renderInline(text: string): ReactNode {
  if (!text) return '';
  const [underscoreMarker, openMarker, closeMarker, bracketMarker] = pickUnusedChars(text);
  const { output, entries } = preprocessLinks(text, openMarker, closeMarker, bracketMarker);
  const protectedText = output.replace(/`[^`\n]+`|[^`]+/g, part =>
    part.startsWith('`') ? part : protectIntrawordUnderscores(part, underscoreMarker),
  );
  const nodes = renderInlineTokens(
    parseInlineMarkdown(protectedText),
    underscoreMarker,
    openMarker,
    closeMarker,
    bracketMarker,
    entries,
    'n',
  );
  return nodes.length === 1 ? nodes[0] : nodes;
}

function trailingBackslashes(text: string): number {
  let count = 0;
  for (let i = text.length - 1; i >= 0 && text[i] === '\\'; i -= 1) count += 1;
  return count;
}

/**
 * Split a GFM table row preserving backslashes (e.g. C:\reports, \d+) while respecting
 * backslash parity before '|' (e.g. A\|B is escaped, A\\|B splits columns, A\\\|B is escaped).
 */
function splitChatTableRow(raw: string): string[] {
  let trimmed = raw.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|') && trailingBackslashes(trimmed.slice(0, -1)) % 2 === 0) {
    trimmed = trimmed.slice(0, -1);
  }
  const cells: string[] = [];
  let buf = '';
  let inCode = false;
  for (let i = 0; i < trimmed.length; i += 1) {
    const ch = trimmed[i];
    if (ch === '`') {
      inCode = !inCode;
      buf += ch;
      continue;
    }
    if (!inCode && ch === '|') {
      if (trailingBackslashes(buf) % 2 === 1) {
        buf = `${buf.slice(0, -1)}|`;
        continue;
      }
      cells.push(buf.trim());
      buf = '';
      continue;
    }
    buf += ch;
  }
  cells.push(buf.trim());
  return cells;
}

function orderedStart(lines: readonly MarkdownSourceLine[], lineNo: number): number | undefined {
  const raw = lines[lineNo - 1]?.text ?? '';
  const match = raw.match(/^\s*(\d+)[.)]\s+/);
  if (!match) return undefined;
  const value = Number.parseInt(match[1], 10);
  return Number.isFinite(value) && value !== 1 ? value : undefined;
}

function renderBlock(block: MarkdownBlock, lines: readonly MarkdownSourceLine[]) {
  switch (block.kind) {
    case 'heading': {
      const Heading = (['h3', 'h4', 'h5', 'h6', 'h6', 'h6'] as const)[block.level - 1];
      const size = block.level === 1 ? 'text-xl' : block.level === 2 ? 'text-lg' : 'text-base';
      return <Heading key={block.lineNo} className={`${size} font-semibold text-[var(--ink)]`}>{renderInline(block.text)}</Heading>;
    }
    case 'hr':
      return <hr key={block.lineNo} className="border-[var(--line)]" />;
    case 'paragraph':
    case 'blockquote': {
      const body = renderInline(block.lines.map(line => line.text).join('\n'));
      return block.kind === 'paragraph'
        ? <p key={block.startLine} className="whitespace-pre-wrap">{body}</p>
        : <blockquote key={block.startLine} className="whitespace-pre-wrap border-l-4 border-[var(--accent)] pl-3 text-[var(--sub)]">{body}</blockquote>;
    }
    case 'code':
      return <pre key={block.startLine} className="overflow-x-auto rounded-xl border border-[var(--line)] bg-[var(--rail)] p-3 text-sm">
        <code>{block.lines.map(line => line.text).join('\n')}</code>
      </pre>;
    case 'list': {
      const List = block.ordered ? 'ol' : 'ul';
      const start = block.ordered && block.items.length > 0 ? orderedStart(lines, block.items[0].lineNo) : undefined;
      return <List key={block.startLine} start={start} className={`space-y-1 pl-6 ${block.ordered ? 'list-decimal' : 'list-disc'}`}>
        {block.items.map(item => <li key={item.lineNo} style={{ marginLeft: Math.min(item.indent, 4) * 18 }}>
          {item.checked !== undefined && <input type="checkbox" disabled checked={item.checked} className="mr-2" />}
          {renderInline(item.text)}
        </li>)}
      </List>;
    }
    case 'table': {
      const headerRaw = lines[block.startLine - 1]?.text;
      const headers = headerRaw ? splitChatTableRow(headerRaw) : block.headers;
      const cells = (Cell: 'th' | 'td', values: string[]) => headers.map((_, i) => (
        <Cell key={i} style={{ textAlign: block.alignments[i] ?? 'left' }}>{renderInline(values[i] ?? '')}</Cell>
      ));
      return <TableContainer key={block.startLine} aria-label="回答表格">
        <table className="whitespace-nowrap">
          <thead><tr>{cells('th', headers)}</tr></thead>
          <tbody>{block.rows.map(row => {
            const raw = lines[row.lineNo - 1]?.text;
            const values = raw ? splitChatTableRow(raw) : row.cells;
            return <tr key={row.lineNo}>{cells('td', values)}</tr>;
          })}</tbody>
        </table>
      </TableContainer>;
    }
  }
}

export const ChatMarkdownView = memo(function ChatMarkdownView({ content }: { content: string }) {
  if (!content.trim()) return null;
  const lines = content.split(/\r\n?|\n/).map((text, i) => ({ line_no: i + 1, text }));
  return <div className="min-w-0 space-y-3 text-base leading-7 text-[var(--ink)] [overflow-wrap:anywhere]">
    {parseMarkdownLines(lines).map(block => renderBlock(block, lines))}
  </div>;
});
