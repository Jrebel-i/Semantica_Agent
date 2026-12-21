export interface MarkdownSourceLine {
  line_no: number;
  text: string;
}

export type InlineToken =
  | { kind: 'text'; text: string }
  | { kind: 'code'; text: string }
  | { kind: 'strong'; children: InlineToken[] }
  | { kind: 'em'; children: InlineToken[] }
  | { kind: 'del'; children: InlineToken[] }
  | { kind: 'link'; label: string; href: string };

export interface LineText {
  lineNo: number;
  text: string;
}

export type MarkdownBlock =
  | { kind: 'heading'; level: 1 | 2 | 3 | 4 | 5 | 6; text: string; lineNo: number }
  | { kind: 'code'; lang: string; lines: LineText[]; startLine: number; endLine: number }
  | { kind: 'hr'; lineNo: number }
  | { kind: 'blockquote'; lines: LineText[]; startLine: number; endLine: number }
  | {
      kind: 'list';
      ordered: boolean;
      items: Array<{
        lineNo: number;
        text: string;
        indent: number;
        checked?: boolean;
      }>;
      startLine: number;
      endLine: number;
    }
  | {
      kind: 'table';
      headers: string[];
      alignments: Array<'left' | 'center' | 'right'>;
      headerLineNo: number;
      separatorLineNo: number;
      rows: Array<{ lineNo: number; cells: string[] }>;
      startLine: number;
      endLine: number;
    }
  | { kind: 'paragraph'; lines: LineText[]; startLine: number; endLine: number };

const HEADING_RE = /^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$/;
const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})\s*([^\s`~]*)\s*$/;
const HR_RE = /^ {0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$/;
const QUOTE_RE = /^ {0,3}>\s?(.*)$/;
const UL_RE = /^(\s*)[-+*]\s+(.*)$/;
const OL_RE = /^(\s*)\d+[.)]\s+(.*)$/;
const TASK_RE = /^\[( |x|X)\]\s+(.*)$/;
const TABLE_SEP_RE = /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/;

export function isMarkdownDocument(fileFormat?: string | null, filename?: string | null): boolean {
  if (fileFormat?.toLowerCase() === 'markdown') return true;
  if (filename && /\.(?:md|markdown)$/i.test(filename.trim())) return true;
  return false;
}

export function isSafeMarkdownUrl(rawUrl: string): boolean {
  const trimmed = rawUrl.trim();
  if (!trimmed) return false;
  // Disallow control characters and protocol-relative URLs
  if (/[\u0000-\u001f\u007f]/.test(trimmed) || trimmed.startsWith('//')) return false;
  if (trimmed.startsWith('#') || trimmed.startsWith('/')) return true;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'mailto:';
  } catch {
    return false;
  }
}

function splitTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '');
  const cells: string[] = [];
  let current = '';
  let escaped = false;
  for (const ch of trimmed) {
    if (escaped) {
      current += ch;
      escaped = false;
    } else if (ch === '\\') {
      escaped = true;
    } else if (ch === '|') {
      cells.push(current.trim());
      current = '';
    } else {
      current += ch;
    }
  }
  cells.push(current.trim());
  return cells;
}

function parseTableAlignments(line: string): Array<'left' | 'center' | 'right'> {
  return splitTableRow(line).map((cell) => {
    const trimmed = cell.trim();
    const left = trimmed.startsWith(':');
    const right = trimmed.endsWith(':');
    if (left && right) return 'center';
    if (right) return 'right';
    return 'left';
  });
}

function isTableHeader(lines: readonly MarkdownSourceLine[], idx: number): boolean {
  if (idx + 1 >= lines.length) return false;
  const header = lines[idx].text;
  const sep = lines[idx + 1].text;
  if (!header.includes('|')) return false;
  if (!TABLE_SEP_RE.test(sep)) return false;
  return splitTableRow(header).length >= 2 && splitTableRow(sep).length >= 2;
}

function startsSpecialBlock(lines: readonly MarkdownSourceLine[], idx: number): boolean {
  const text = lines[idx].text;
  return (
    !text.trim() ||
    HEADING_RE.test(text) ||
    FENCE_OPEN_RE.test(text) ||
    HR_RE.test(text) ||
    QUOTE_RE.test(text) ||
    UL_RE.test(text) ||
    OL_RE.test(text) ||
    isTableHeader(lines, idx)
  );
}

export function parseMarkdownLines(lines: readonly MarkdownSourceLine[]): MarkdownBlock[] {
  const blocks: MarkdownBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const current = lines[i];
    const text = current.text;

    if (!text.trim()) {
      i += 1;
      continue;
    }

    // 1. Fenced code block
    const fenceMatch = FENCE_OPEN_RE.exec(text);
    if (fenceMatch) {
      const fenceChar = fenceMatch[1][0];
      const fenceLen = fenceMatch[1].length;
      const lang = fenceMatch[2] || '';
      const startLine = current.line_no;
      const codeLines: LineText[] = [];
      i += 1;
      const closeRe = new RegExp(`^ {0,3}${fenceChar}{${fenceLen},}\\s*$`);
      let endLine = startLine;
      while (i < lines.length) {
        if (closeRe.test(lines[i].text)) {
          endLine = lines[i].line_no;
          i += 1;
          break;
        }
        codeLines.push({ lineNo: lines[i].line_no, text: lines[i].text });
        endLine = lines[i].line_no;
        i += 1;
      }
      blocks.push({ kind: 'code', lang, lines: codeLines, startLine, endLine });
      continue;
    }

    // 2. ATX Heading
    const headingMatch = HEADING_RE.exec(text);
    if (headingMatch) {
      const level = Math.min(6, Math.max(1, headingMatch[1].length)) as 1 | 2 | 3 | 4 | 5 | 6;
      blocks.push({ kind: 'heading', level, text: headingMatch[2], lineNo: current.line_no });
      i += 1;
      continue;
    }

    // 3. Horizontal Rule
    if (HR_RE.test(text)) {
      blocks.push({ kind: 'hr', lineNo: current.line_no });
      i += 1;
      continue;
    }

    // 4. GFM Table
    if (isTableHeader(lines, i)) {
      const headers = splitTableRow(text);
      const alignments = parseTableAlignments(lines[i + 1].text);
      const headerLineNo = current.line_no;
      const separatorLineNo = lines[i + 1].line_no;
      const rows: Array<{ lineNo: number; cells: string[] }> = [];
      let endLine = separatorLineNo;
      i += 2;
      while (i < lines.length) {
        const rowText = lines[i].text;
        if (!rowText.trim() || !rowText.includes('|')) break;
        const cells = splitTableRow(rowText);
        rows.push({ lineNo: lines[i].line_no, cells });
        endLine = lines[i].line_no;
        i += 1;
      }
      blocks.push({
        kind: 'table',
        headers,
        alignments,
        headerLineNo,
        separatorLineNo,
        rows,
        startLine: headerLineNo,
        endLine,
      });
      continue;
    }

    // 5. Blockquote
    if (QUOTE_RE.test(text)) {
      const quoteLines: LineText[] = [];
      const startLine = current.line_no;
      let endLine = startLine;
      while (i < lines.length) {
        const qm = QUOTE_RE.exec(lines[i].text);
        if (!qm) break;
        quoteLines.push({ lineNo: lines[i].line_no, text: qm[1] });
        endLine = lines[i].line_no;
        i += 1;
      }
      blocks.push({ kind: 'blockquote', lines: quoteLines, startLine, endLine });
      continue;
    }

    // 6. Unordered or Ordered List
    const ulFirst = UL_RE.exec(text);
    const olFirst = !ulFirst ? OL_RE.exec(text) : null;
    if (ulFirst || olFirst) {
      const ordered = Boolean(olFirst);
      const matcher = ordered ? OL_RE : UL_RE;
      const startLine = current.line_no;
      let endLine = startLine;
      const items: Array<{ lineNo: number; text: string; indent: number; checked?: boolean }> = [];
      while (i < lines.length) {
        const lm = matcher.exec(lines[i].text);
        if (!lm) break;
        const indent = Math.floor(lm[1].replace(/\t/g, '  ').length / 2);
        let itemText = lm[2];
        let checked: boolean | undefined;
        if (!ordered) {
          const tm = TASK_RE.exec(itemText);
          if (tm) {
            checked = tm[1].toLowerCase() === 'x';
            itemText = tm[2];
          }
        }
        items.push({ lineNo: lines[i].line_no, text: itemText, indent, checked });
        endLine = lines[i].line_no;
        i += 1;
      }
      blocks.push({ kind: 'list', ordered, items, startLine, endLine });
      continue;
    }

    // 7. Paragraph
    const startLine = current.line_no;
    let endLine = startLine;
    const paraLines: LineText[] = [];
    while (i < lines.length) {
      if (i > 0 && paraLines.length > 0 && startsSpecialBlock(lines, i)) break;
      paraLines.push({ lineNo: lines[i].line_no, text: lines[i].text });
      endLine = lines[i].line_no;
      i += 1;
    }
    blocks.push({ kind: 'paragraph', lines: paraLines, startLine, endLine });
  }

  return blocks;
}

const INLINE_PATTERN =
  '(`[^`\\n]+`)|(\\[([^\\]\\n]+)\\]\\(((?:[^()\\s]+|\\([^()\\s]*\\))+)\\))|(\\*\\*([^\\n]+?)\\*\\*)|(__([^\\n]+?)__)|(~~([^~\\n]+?)~~)|(\\*([^*\\n]+?)\\*)';

export function parseInlineMarkdown(input: string, depth = 0): InlineToken[] {
  if (!input) return [];
  if (depth > 3) return [{ kind: 'text', text: input }];

  const re = new RegExp(INLINE_PATTERN, 'g');
  const tokens: InlineToken[] = [];
  let lastIndex = 0;
  let match: RegExpExecArray | null;

  while ((match = re.exec(input)) !== null) {
    if (match.index > lastIndex) {
      tokens.push({ kind: 'text', text: input.slice(lastIndex, match.index) });
    }
    if (match[1]) {
      tokens.push({ kind: 'code', text: match[1].slice(1, -1) });
    } else if (match[2]) {
      const label = match[3];
      const href = match[4];
      if (isSafeMarkdownUrl(href)) {
        tokens.push({ kind: 'link', label, href });
      } else {
        tokens.push({ kind: 'text', text: label });
      }
    } else if (match[5] || match[7]) {
      const inner = match[6] ?? match[8] ?? '';
      tokens.push({ kind: 'strong', children: parseInlineMarkdown(inner, depth + 1) });
    } else if (match[9]) {
      tokens.push({ kind: 'del', children: parseInlineMarkdown(match[10], depth + 1) });
    } else if (match[11]) {
      tokens.push({ kind: 'em', children: parseInlineMarkdown(match[12], depth + 1) });
    }
    if (re.lastIndex === match.index) {
      re.lastIndex += 1;
    }
    lastIndex = re.lastIndex;
  }

  if (lastIndex < input.length) {
    tokens.push({ kind: 'text', text: input.slice(lastIndex) });
  }
  return tokens;
}
