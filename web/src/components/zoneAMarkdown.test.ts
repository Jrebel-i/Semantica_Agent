import { describe, expect, it } from 'vitest';
import {
  isMarkdownDocument,
  isSafeMarkdownUrl,
  parseInlineMarkdown,
  parseMarkdownLines,
} from './zoneAMarkdown';

function toLines(text: string) {
  return text.split('\n').map((line, index) => ({
    line_no: index + 1,
    text: line,
  }));
}

describe('zoneAMarkdown pure parser', () => {
  it.each([
    ['markdown', 'doc.txt', true],
    ['text', 'variant_001.md', true],
    ['text', 'SPEC.MARKDOWN', true],
    ['pdf', 'report.pdf', false],
    ['docx', 'guide.docx', false],
    [null, null, false],
  ])('isMarkdownDocument(%j, %j) -> %s', (fmt, name, expected) => {
    expect(isMarkdownDocument(fmt, name)).toBe(expected);
  });

  it.each([
    ['https://example.com/docs', true],
    ['http://internal.local/guide', true],
    ['mailto:ops@example.com', true],
    ['/p/air_dw/knowledge/documents', true],
    ['#section-1', true],
    ['javascript:alert(1)', false],
    ['JAVASCRIPT:void(0)', false],
    ['data:text/html,<script>alert(1)</script>', false],
    ['vbscript:msgbox(1)', false],
    ['//evil.example/phish', false],
    ['', false],
  ])('isSafeMarkdownUrl(%j) -> %s', (url, expected) => {
    expect(isSafeMarkdownUrl(url)).toBe(expected);
  });

  it('parses headings, lists, task lists, blockquotes, fenced code, tables, and paragraphs with accurate line numbers', () => {
    const md = [
      '# 口径变体：美元GMV',
      '',
      '## 身份',
      '- fingerprint: `fp_cbf69831`',
      '  - 子项说明',
      '- [x] 已完成口径核对',
      '',
      '> 跨月退款按退款完成日单独核算。',
      '',
      '```sql',
      'SELECT SUM(amount) FROM air_orders',
      'WHERE is_test = 0;',
      '```',
      '',
      '| 字段 | 含义 | 类型 |',
      '| :--- | :---: | ---: |',
      '| order_id | 订单号 | STRING |',
      '| amount | 原交易额 | DECIMAL |',
      '',
      '---',
      '普通段落第一行',
      '普通段落第二行',
    ].join('\n');

    const blocks = parseMarkdownLines(toLines(md));
    expect(blocks.map((b) => b.kind)).toEqual([
      'heading',
      'heading',
      'list',
      'blockquote',
      'code',
      'table',
      'hr',
      'paragraph',
    ]);

    expect(blocks[0]).toEqual({ kind: 'heading', level: 1, text: '口径变体：美元GMV', lineNo: 1 });
    expect(blocks[1]).toEqual({ kind: 'heading', level: 2, text: '身份', lineNo: 3 });

    const list = blocks[2];
    expect(list.kind).toBe('list');
    if (list.kind === 'list') {
      expect(list.ordered).toBe(false);
      expect(list.items).toEqual([
        { lineNo: 4, text: 'fingerprint: `fp_cbf69831`', indent: 0, checked: undefined },
        { lineNo: 5, text: '子项说明', indent: 1, checked: undefined },
        { lineNo: 6, text: '已完成口径核对', indent: 0, checked: true },
      ]);
    }

    const code = blocks[4];
    expect(code.kind).toBe('code');
    if (code.kind === 'code') {
      expect(code.lang).toBe('sql');
      expect(code.startLine).toBe(10);
      expect(code.endLine).toBe(13);
      expect(code.lines.map((l) => l.lineNo)).toEqual([11, 12]);
    }

    const table = blocks[5];
    expect(table.kind).toBe('table');
    if (table.kind === 'table') {
      expect(table.headers).toEqual(['字段', '含义', '类型']);
      expect(table.alignments).toEqual(['left', 'center', 'right']);
      expect(table.rows).toHaveLength(2);
      expect(table.rows[0]).toEqual({ lineNo: 17, cells: ['order_id', '订单号', 'STRING'] });
    }

    const para = blocks[7];
    expect(para.kind).toBe('paragraph');
    if (para.kind === 'paragraph') {
      expect(para.lines.map((l) => l.lineNo)).toEqual([21, 22]);
    }
  });

  it('parses inline formatting safely and strips unsafe link protocols to plain text', () => {
    const tokens = parseInlineMarkdown(
      '字段 `amount` 表示 **原交易额**，详见 [文档](https://example.com) 或 [危险](javascript:alert(1)) 与 ~~旧口径~~。',
    );
    expect(tokens).toEqual([
      { kind: 'text', text: '字段 ' },
      { kind: 'code', text: 'amount' },
      { kind: 'text', text: ' 表示 ' },
      { kind: 'strong', children: [{ kind: 'text', text: '原交易额' }] },
      { kind: 'text', text: '，详见 ' },
      { kind: 'link', label: '文档', href: 'https://example.com' },
      { kind: 'text', text: ' 或 ' },
      { kind: 'text', text: '危险' },
      { kind: 'text', text: ' 与 ' },
      { kind: 'del', children: [{ kind: 'text', text: '旧口径' }] },
      { kind: 'text', text: '。' },
    ]);

    // Recursive nested inline formatting must never share regex state across frames
    expect(parseInlineMarkdown('**含 `code` 与 *斜体* 的粗体** 后续')).toEqual([
      {
        kind: 'strong',
        children: [
          { kind: 'text', text: '含 ' },
          { kind: 'code', text: 'code' },
          { kind: 'text', text: ' 与 ' },
          { kind: 'em', children: [{ kind: 'text', text: '斜体' }] },
          { kind: 'text', text: ' 的粗体' },
        ],
      },
      { kind: 'text', text: ' 后续' },
    ]);
  });

  it('handles unclosed code fences gracefully without dropping lines', () => {
    const blocks = parseMarkdownLines(toLines('```yaml\nkey: value\ncount: 2'));
    expect(blocks).toHaveLength(1);
    expect(blocks[0]).toEqual({
      kind: 'code',
      lang: 'yaml',
      startLine: 1,
      endLine: 3,
      lines: [
        { lineNo: 2, text: 'key: value' },
        { lineNo: 3, text: 'count: 2' },
      ],
    });
  });
});
