import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import { SemanticChangeCard } from './SemanticChangeCard';

const diff = { kind: 'concept', change: 'modified', display_name: '机票订单' };

it.each([
  [{ risk_flags: ['removed_required_filters', 'formula_changed'] }, '高风险 · 移除必要筛选、公式变更'],
  [{ risk_level: 'L3' }, '高风险'],
])('labels business risk for %j', (risk, expected) => {
  render(<SemanticChangeCard diff={{ ...diff, ...risk }} />);
  for (const label of ['概念', '修订', '机票订单', expected]) expect(screen.getByText(label)).toBeVisible();
});

it('distinguishes failed, unverified and inapplicable checks and shows the explanation', () => {
  render(<SemanticChangeCard diff={{ equivalence_checks: {
    formula: { status: 'verified', passed: true, detail: '公式一致' }, unit: false,
    required_filters: { status: 'unverified', note: '待业务确认' }, exceptions: { status: 'not_applicable' },
  } }} />);
  for (const label of ['等价性核验', '计算公式', '通过', '公式一致', '单位', '未通过', '必要筛选', '未核验', '待业务确认', '不适用']) {
    expect(screen.getByText(label)).toBeVisible();
  }
});

it('renders both topic paragraphs and folds the fingerprints', () => {
  const before = 'a'.repeat(64), after = 'b'.repeat(64);
  render(<SemanticChangeCard diff={{ topic_sections: [{
    before_section: { text: '## 原定义', heading_path: ['口径'], content_sha256: before },
    after_section: '**新定义**', before_content_sha256: before, after_content_sha256: after,
  }] }} />);
  expect(screen.getByRole('heading', { name: '原定义' })).toBeVisible();
  expect(screen.getByText('新定义').closest('strong')).toBeVisible();
  expect(screen.getByText(before)).not.toBeVisible();
  expect(screen.getByText(after)).not.toBeVisible();
  fireEvent.click(screen.getByText('段落溯源'));
  expect(screen.getByText(after)).toBeVisible();
});
