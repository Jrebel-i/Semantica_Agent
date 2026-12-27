import { render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import { ReviewMarkdownView } from './ReviewMarkdownView';

it('审阅标题、段落、行内格式、两类列表、引用、表格与多行代码', () => {
  const text = [
    '## 出票规则', '核对 **订单**、*航段*、~~旧规则~~ 与 `order_id`。', '',
    '- 有效订单', '- 已出票', '1. 排除测试单', '2. 汇总', '> 仅限国内航线', '',
    '| 指标 | 数值 |', '| --- | ---: |', '| **出票量** | 30 |', '',
    '```sql', 'select *', 'from orders', '```',
  ].join('\r\n');
  const { container } = render(<ReviewMarkdownView text={text} ariaLabel="变更摘要" compact className="summary" />);
  expect(screen.getByRole('region', { name: '变更摘要' })).toHaveClass('summary');
  expect(screen.getByRole('heading', { level: 2 })).toHaveTextContent('出票规则');
  expect(container.querySelector('p strong')).toHaveTextContent('订单');
  expect(container.querySelector('em')).toHaveTextContent('航段');
  expect(container.querySelector('del')).toHaveTextContent('旧规则');
  expect(container.querySelector('p code')).toHaveTextContent('order_id');
  expect(container.querySelectorAll('ul li')).toHaveLength(2);
  expect(container.querySelector('ol li')).toHaveTextContent('排除测试单');
  expect(container.querySelector('blockquote')).toHaveTextContent('仅限国内航线');
  expect(screen.getByRole('columnheader', { name: '指标' })).toBeVisible();
  expect(screen.getByRole('cell', { name: '出票量' })).toBeVisible();
  expect(container.querySelector('pre code')?.textContent).toBe('select *\nfrom orders');
});

it.each(['http://example.org', 'https://example.org/docs', 'mailto:a@example.org', '/docs', '#rule'])('保留安全链接 %s', href => {
  render(<ReviewMarkdownView text={`[依据](${href})`} />);
  expect(screen.getByRole('link', { name: '依据' })).toHaveAttribute('href', href);
});

it.each(['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html,body', 'file:///tmp', '//example.org', '/\\example.org', 'relative'])('危险或不支持的链接 %s 仅显示文字', href => {
  render(<ReviewMarkdownView text={`**[依据](${href})**`} />);
  expect(screen.queryByRole('link')).toBeNull();
  expect(screen.getByText('依据')).toBeVisible();
});

it('证据在链接中截断时保留原文', () => {
  const text = '[依据](https://example.org/review/unfinished';
  render(<ReviewMarkdownView text={text} />);
  expect(screen.getByText(text)).toBeVisible();
  expect(screen.queryByRole('link')).toBeNull();
});

it('原始 HTML 标签保留为文本，不能创建元素或绑定事件', () => {
  const text = '<img src=x onerror=alert(1)><script>alert(1)</script><a href="javascript:alert(1)">打开</a>';
  const { container } = render(<ReviewMarkdownView text={text} />);
  expect(container.querySelector('img,script,a')).toBeNull();
  expect(screen.getByText(text)).toBeVisible();
});
