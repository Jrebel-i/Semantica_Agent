import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it } from 'vitest';
import { AssetImpacts } from './AssetImpacts';

afterEach(cleanup);

it('warns when the current manifest cannot be verified even with an empty impact list', () => {
  render(<AssetImpacts items={[]} verified={false} />);
  expect(screen.getByRole('alert')).toHaveTextContent('当前发布清单摘要无法核验，影响状态未知');
});

it('keeps the remaining cause visible after a reviewed column repair', async () => {
  const upstream = { ref: 'metric:air__profit', definition_sha256: 'a'.repeat(64) };
  const { rerender } = render(<AssetImpacts items={[{
    ref: 'metric:air__rate', status: 'quarantine', causes: [
      { ...upstream, id: 'a', reason: '缺列', cause_code: 'physical', trigger_evidence: '批次 1', recovery_basis: '批次 2 · 已审提交' },
      { ...upstream, id: 'b', reason: '退款例外未落实', cause_code: 'missing_exception', trigger_evidence: '提案 3', recovery_basis: null },
    ],
  }]} />);
  const user = userEvent.setup();
  const summary = screen.getByText(/metric:air__rate · 禁止取数 · 1 项未解除/);
  summary.focus();
  await user.keyboard('{Enter}');
  expect(screen.getByText('已解除 · 缺列')).toBeVisible();
  expect(screen.getByText('恢复依据 · 批次 2 · 已审提交')).toBeVisible();
  expect(screen.getByText('未解除 · 退款例外未落实')).toBeVisible();
  expect(screen.getByText('触发依据 · 提案 3')).toBeVisible();
  rerender(<AssetImpacts items={[]} />);
  expect(screen.queryByText(/退款例外/)).toBeNull();
});
