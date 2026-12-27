import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ReviewAuditDetails } from './ReviewAuditDetails';

const digest = '0123456789abcdef'.repeat(4);
const items = [
  { label: '冻结指纹', value: digest, testId: 'frozen-manifest' },
  { label: '提交版本', value: digest.slice(0, 40), testId: 'committed-git-sha', copyable: false },
];

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('默认折叠，展开和再次收起均保留完整冻结指纹与提交版本', () => {
  const view = render(<ReviewAuditDetails items={items} />);
  const summary = screen.getByText('技术与审计溯源').closest('summary')!;
  expect(summary).toHaveTextContent('提案编号、冻结快照与校验指纹');
  expect(summary.parentElement).not.toHaveAttribute('open');
  const fingerprint = screen.getByTestId('frozen-manifest');
  expect(fingerprint).toHaveTextContent(digest);
  expect(screen.getByTestId('committed-git-sha')).toHaveTextContent(digest.slice(0, 40));
  fireEvent.click(summary);
  expect(fingerprint).toBeVisible();
  expect(screen.getAllByRole('button')).toHaveLength(1);
  // Rerender from parent must not collapse an already-expanded details panel.
  view.rerender(<ReviewAuditDetails items={[...items]} />);
  expect(fingerprint).toBeVisible();
  fireEvent.click(summary);
  expect(screen.getByTestId('frozen-manifest')).toBe(fingerprint);
  expect(fingerprint).not.toBeVisible();
});

it('过滤空项，可显式展示占位且空值不可复制', () => {
  const empty = [{ label: '甲' }, { label: '乙', value: null }, { label: '丙', value: '  ' }, { label: '丁', value: '' }];
  const view = render(<ReviewAuditDetails items={empty} />);
  expect(view.container).toBeEmptyDOMElement();
  view.rerender(<ReviewAuditDetails items={[...empty, ...items]} />);
  expect(screen.queryByText('乙')).toBeNull();
  view.rerender(<ReviewAuditDetails defaultOpen title="交付记录" subtitle="版本信息" showEmpty items={empty} />);
  expect(screen.getByText('交付记录')).toBeVisible();
  expect(screen.getAllByText('—')).toHaveLength(4);
  expect(screen.queryByRole('button')).toBeNull();
});

it('复制完整值并短暂提示成功', async () => {
  vi.useFakeTimers();
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  render(<ReviewAuditDetails defaultOpen items={items} />);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '复制冻结指纹' })); });
  expect(writeText).toHaveBeenCalledWith(digest);
  expect(screen.getByText('已复制')).toBeVisible();
  act(() => vi.runOnlyPendingTimers());
  expect(screen.queryByText('已复制')).toBeNull();
});

it.each([undefined, { writeText: vi.fn().mockRejectedValue(new Error('拒绝访问')) }])('剪贴板缺失或拒绝时提示手动复制', async clipboard => {
  vi.stubGlobal('navigator', { clipboard });
  render(<ReviewAuditDetails defaultOpen items={items} />);
  fireEvent.click(screen.getByRole('button'));
  expect(await screen.findByText('请手动复制')).toBeVisible();
  expect(screen.getByText(digest)).toBeVisible();
});
