import { act, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { startTurn } from '../lib/chatRun';
import { ChatMarkdownView } from './ChatMarkdownView';
import { ChatTranscript } from './ChatTranscript';
import type { TextFeed } from './useChatRuns';

it('标题限制在 h3 到 h6，保留行内格式和分割线', () => {
  render(<ChatMarkdownView content={'# 概览\n## 收入\n### 口径\n###### 注释\n---\n**增长** *预计* ~~旧值~~ `sales`'} />);
  expect(screen.getAllByRole('heading').map(node => node.tagName)).toEqual(['H3', 'H4', 'H5', 'H6']);
  expect(screen.getByRole('separator')).toBeInTheDocument();
  expect(screen.getByText('增长').tagName).toBe('STRONG');
  expect(screen.getByText('预计').tagName).toBe('EM');
  expect(screen.getByText('旧值').tagName).toBe('DEL');
  expect(screen.getByText('sales').tagName).toBe('CODE');
});

it('列表与多行引用保留结构', () => {
  render(<ChatMarkdownView content={'- 订单\n- 退款\n1. 去重\n2. 汇总\n> 仅供参考\n> **未结算**'} />);
  expect(screen.getAllByRole('list').map(node => node.tagName)).toEqual(['UL', 'OL']);
  expect(screen.getAllByRole('listitem')).toHaveLength(4);
  expect(screen.getByText('未结算').closest('blockquote')?.textContent).toBe('仅供参考\n未结算');
});

it('围栏代码原样显示并可横向滚动，正文 HTML 不生成元素', () => {
  const code = 'SELECT ** FROM orders\n  WHERE id < 10';
  const { container } = render(<ChatMarkdownView content={'```sql\n' + code + '\n```\n<img src=x onerror=alert(1)>'} />);
  expect(container.querySelector('pre code')?.textContent).toBe(code);
  expect(container.querySelector('pre')).toHaveClass('overflow-x-auto');
  expect(container.querySelector('img')).toBeNull();
  expect(screen.getByText('<img src=x onerror=alert(1)>')).toBeInTheDocument();
});

it('GFM 表格在可横向滚动的容器中渲染，并完整保留反斜杠、转义竖线与连续反斜杠分列', () => {
  render(
    <ChatMarkdownView
      content={
        '| 路径 | 正则 | 转义 |\n| --- | ---: | --- |\n| C:\\reports | `\\d+` | a\\|b |\n| A\\\\|B | C\\\\\\|D |'
      }
    />,
  );
  expect(screen.getByRole('table').closest('[role="region"]')).toHaveClass('overflow-auto');
  expect(screen.getByRole('columnheader', { name: '正则' })).toBeInTheDocument();
  expect(screen.getByRole('cell', { name: 'C:\\reports' })).toBeInTheDocument();
  expect(screen.getByRole('cell', { name: '\\d+' })).toHaveStyle({ textAlign: 'right' });
  expect(screen.getByRole('cell', { name: 'a|b' })).toBeInTheDocument();
  expect(screen.getByRole('cell', { name: 'A\\\\' })).toBeInTheDocument();
  expect(screen.getByRole('cell', { name: 'B' })).toBeInTheDocument();
  expect(screen.getByRole('cell', { name: 'C\\\\|D' })).toBeInTheDocument();
});

it('业务标识符与非 ASCII 词内双下划线不被误解析，同时保留独立强调语法', () => {
  const { container } = render(
    <ChatMarkdownView
      content={'参考 metric:air__profit, metric:air__sales、销售__净额 和 销售__毛额 与 day_num，以及 __重点__ 和 **metric:air__gmv**'}
    />,
  );
  const p = container.querySelector('p');
  expect(p?.textContent).toBe(
    '参考 metric:air__profit, metric:air__sales、销售__净额 和 销售__毛额 与 day_num，以及 重点 和 metric:air__gmv',
  );
  expect(screen.getByText('重点').tagName).toBe('STRONG');
  expect(screen.getByText('metric:air__gmv').tagName).toBe('STRONG');
});

it('有序列表跨空行保留原始起始编号', () => {
  render(<ChatMarkdownView content={'1. 核对口径\n\n2. 确认执行'} />);
  const lists = screen.getAllByRole('list');
  expect(lists).toHaveLength(2);
  expect(lists[0]).not.toHaveAttribute('start');
  expect(lists[1]).toHaveAttribute('start', '2');
});

it('纯文本在同一段落保留换行', () => {
  render(<ChatMarkdownView content={'首行\r\n次行'} />);
  const paragraph = screen.getByText('首行 次行');
  expect(paragraph.tagName).toBe('P');
  expect(paragraph).toHaveClass('whitespace-pre-wrap');
  expect(paragraph.textContent).toBe('首行\n次行');
});

it.each(['', ' \t\n '])('空内容 %j 不生成节点', content => {
  expect(render(<ChatMarkdownView content={content} />).container).toBeEmptyDOMElement();
});

it.each(['javascript:alert(1)', ' \u0001JaVaScRiPt:alert(1)', 'data:text/html,x', 'vbscript:evil',
  'mailto:a@example.org', '//example.org', '/\\example.org', 'https:example.org'])('拒绝链接 %j，仅显示标签', href => {
  render(<ChatMarkdownView content={`[详情](${href})`} />);
  expect(screen.queryByRole('link')).toBeNull();
  expect(screen.getByText('详情')).toBeInTheDocument();
});

it.each(['https://example.org', 'HtTp://example.org', '/report', '#summary'])('允许链接 %j 并移除前导空白与控制字符', href => {
  render(<ChatMarkdownView content={`[详情]( \t\u0001${href})`} />);
  expect(screen.getByRole('link', { name: '详情' })).toHaveAttribute('href', href);
});

it('未闭合链接、普通括号数学表达式与粗体混排链接保持正确', () => {
  const partial = '[报告]( https://example.org/reports/2026/summary';
  const { rerender, container } = render(<ChatMarkdownView content={partial} />);
  expect(container.querySelector('p')?.textContent).toBe(partial);
  expect(screen.queryByRole('link')).toBeNull();
  rerender(<ChatMarkdownView content={`${partial})`} />);
  expect(screen.getByRole('link', { name: '报告' })).toHaveAttribute('href', 'https://example.org/reports/2026/summary');

  const literal = '区间 [0,1](2,3)\n区间 [0,1](\n下一行\nfoo]( bar)';
  rerender(<ChatMarkdownView content={literal} />);
  expect(container.querySelector('p')?.textContent).toBe(literal);
  expect(screen.queryByRole('link')).toBeNull();

  rerender(<ChatMarkdownView content={'**查看[报告](/report)**'} />);
  const strong = container.querySelector('strong');
  expect(strong?.textContent).toBe('查看报告');
  expect(strong?.querySelector('a')).toHaveAttribute('href', '/report');
});

it('大量连续未闭合链接、裸左方括号与长空白链接在线性时间内完成渲染且不改写原文', () => {
  const repeated = '[a]('.repeat(10000);
  const start = performance.now();
  const { container, rerender } = render(<ChatMarkdownView content={repeated} />);
  expect(container.querySelector('p')?.textContent).toBe(repeated);
  expect(screen.queryByRole('link')).toBeNull();
  const bareBrackets = '[a'.repeat(10000);
  rerender(<ChatMarkdownView content={bareBrackets} />);
  expect(container.querySelector('p')?.textContent).toBe(bareBrackets);
  const backtickBrackets = `\`\`x\`${'[a'.repeat(8000)}\``;
  rerender(<ChatMarkdownView content={backtickBrackets} />);
  expect(container.querySelector('p')?.textContent).toBe(`\`x${'[a'.repeat(8000)}\``);
  expect(container.querySelector('code')?.textContent).toBe('x');
  rerender(<ChatMarkdownView content={'`[a](/b)`'} />);
  expect(container.querySelector('code')?.textContent).toBe('[a](/b)');
  expect(screen.queryByRole('link')).toBeNull();
  const spaced = `[报告](/a${' '.repeat(4000)}b)`;
  rerender(<ChatMarkdownView content={spaced} />);
  expect(screen.queryByRole('link')).toBeNull();
  expect(performance.now() - start).toBeLessThan(2000);
});

const access = {
  receipts: { byMessage: new Map(), refresh: vi.fn(), error: '' },
  showEvidence: vi.fn(), warehouse: false, readOnly: true, bound: false, archived: true,
};

it('已完成的回答渲染 Markdown，提问仍按原文显示', () => {
  const turn = { ...startTurn('**销售额**'), answer: '# 本月销售额', status: 'completed' as const };
  render(<ChatTranscript {...access} turns={[turn]} />);
  expect(screen.getByText('**销售额**')).toBeInTheDocument();
  expect(screen.getByRole('heading', { level: 3 })).toHaveTextContent('本月销售额');
  expect(screen.getByRole('button', { name: /查看引用/ })).toBeInTheDocument();
});

it('流式回答从未闭合的标记更新为粗体，完成后保留格式', () => {
  const turn = { ...startTurn('销售趋势'), answer: '**增长' };
  const live: TextFeed = { latest: turn };
  const { rerender } = render(<ChatTranscript {...access} turns={[turn]} live={live} />);
  expect(screen.getByText('**增长')).toBeInTheDocument();
  const answer = '**增长 10%**';
  act(() => live.render?.(answer));
  expect(screen.getByText('增长 10%').tagName).toBe('STRONG');
  rerender(<ChatTranscript {...access} turns={[{ ...turn, answer, status: 'completed' }]} />);
  expect(screen.getByText('增长 10%').tagName).toBe('STRONG');
  expect(live.render).toBeUndefined();
});
