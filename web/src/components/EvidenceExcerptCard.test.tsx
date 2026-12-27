import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import { EvidenceExcerptCard, parseExcerpt } from './EvidenceExcerptCard';

it('shows business fields from a Zone C object and keeps the exact excerpt for audit', () => {
  const raw = '  ' + JSON.stringify({
    name: 'gmv', display_name: '机票成交金额', description: '汇总符合统计范围的订单支付金额，单位为元。',
    expression: { sql: 'SUM(pay_amount)' }, dataset: 'orders', scope: '国内', filters: ['有效出票'],
    effective_from: '2025-01-01', fields: [{ name: 'pay_amount' }],
  });
  render(<EvidenceExcerptCard sourceType="zone_c" excerpt={raw} />);
  for (const label of ['C 区语义', '机票成交金额', '业务描述', '所属数据集', 'orders', '国内', '2025-01-01', 'pay_amount']) {
    expect(screen.getByText(label)).toBeVisible();
  }
  expect(screen.getByText('SUM(pay_amount)').closest('code')).toBeVisible();
  expect(screen.getByText('有效出票').closest('li')).toBeVisible();
  const summary = screen.getByText('查看原始结构');
  expect(summary.closest('details')).not.toHaveAttribute('open');
  fireEvent.click(summary);
  expect(summary.closest('details')!.querySelector('pre')!.textContent).toBe(raw);
});

it.each([
  '{"description":',
  '{"expression":"price * quantity * rate',
  '[{"expression":"price * quantity * rate',
  '[{"description":"[依据](https://example.org)","expression":"price * quantity * rate',
  '[1,2]',
])('falls back to verbatim preformatted text for %s', excerpt => {
  const { container } = render(<EvidenceExcerptCard excerpt={excerpt} />);
  const pre = container.querySelector('pre');
  expect(pre).not.toBeNull();
  expect(pre!.textContent).toBe(excerpt);
  expect(container.querySelector('em,strong')).toBeNull();
  expect(screen.queryByText('查看原始结构')).toBeNull();
});

it('falls back to readable markdown text for plain excerpt', () => {
  render(<EvidenceExcerptCard excerpt="普通摘录" />);
  expect(screen.getByText('普通摘录')).toBeVisible();
  expect(screen.queryByText('查看原始结构')).toBeNull();
});

it.each([
  ['{"a":1}', 'json'],
  ['{"expression":"price * quantity * rate', 'raw_json'],
  ['[{"expression":"price * quantity * rate', 'raw_json'],
  ['[{"description":"[依据](https://example.org)","expression":"price * quantity * rate', 'raw_json'],
  ['[1, 2]', 'raw_json'],
  ['[依据](https://example.org)', 'markdown'],
  ['[1](https://example.org)', 'markdown'],
  ['[1] 脚注说明', 'markdown'],
  ['**普通文本**', 'markdown'],
] as const)('parseExcerpt classifies %s as %s', (input, expected) => {
  expect(parseExcerpt(input).kind).toBe(expected);
});

it('renders markdown through the safe review reader', () => {
  render(<EvidenceExcerptCard compact excerpt={'## 范围\n\n- `订单`\n\n> 仅出票\n\n|分类|金额|\n|---|---|\n|国内|100|\n\n[危险](javascript:alert(1))'} />);
  expect(screen.getByRole('heading', { name: '范围' })).toBeVisible();
  expect(screen.getByRole('listitem').querySelector('code')).toHaveTextContent('订单');
  expect(screen.getByText('仅出票').closest('blockquote')).toBeVisible();
  expect(screen.getByRole('table')).toHaveTextContent('国内');
  expect(screen.queryByRole('link')).toBeNull();
});

it.each([['zone_a', '知识文档'], ['zone_b', '数仓元数据'], ['policy', '业务制度']])('retains provenance for %s', (sourceType, label) => {
  const props = { sourceType, title: '出票规范', docId: 'doc-1', versionId: 'v2', targetRef: 'metric:gmv',
    startLine: 2, endLine: 9, scope: '航旅', effectiveFrom: '2025', effectiveTo: '2026' };
  const { rerender } = render(<EvidenceExcerptCard {...props} />);
  expect(screen.getByText(label)).toBeVisible();
  expect(screen.getByText('出票规范')).toBeVisible();
  expect(screen.getByText(/适用范围.*航旅/)).toBeVisible();
  expect(screen.getByText(/有效期.*2025.*2026/)).toBeVisible();
  expect(screen.getByText('doc-1')).not.toBeVisible();
  rerender(<EvidenceExcerptCard {...props} showTechnicalHeader />);
  expect(screen.getByText(/doc-1.*metric:gmv.*v2.*2–9/)).toBeVisible();
});
