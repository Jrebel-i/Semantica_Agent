import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it } from 'vitest';
import { AssetImpacts } from './AssetImpacts';

afterEach(cleanup);

const categories = [
  ['b1_missing_column', 'B1 缺列'], ['b1_type_drift', 'B1 类型漂移'],
  ['b2_lineage_changed', 'B2 血缘变化'], ['b3_transform_changed', 'B3 加工变化'],
  ['grain_proof', 'D2 粒度证明失效'], ['join_proof', 'JOIN 证明失效'],
  ['business_conflict', '业务冲突'], ['source_withdrawn', 'A 区来源撤回'], ['unknown', '影响范围未知'],
];
const causes = categories.map(([cause_code]) => ({
  id: cause_code, cause_code, ref: 'metric:air__rate', definition_sha256: 'b'.repeat(64),
  reason: '待重验', trigger_evidence: '批次 1', recovery_basis: '批次 2',
}));

it('labels all nine causes and requires independent evidence even for a recovered status', async () => {
  const asset = { ref: causes[0].ref, status: 'recovered' as const, causes };
  const { rerender } = render(<AssetImpacts items={[asset]} />);
  expect(screen.getByRole('button')).toHaveTextContent('已按依据恢复');
  await userEvent.click(screen.getByRole('button'));
  for (const [, label] of categories) expect(screen.getByText(label)).toBeVisible();
  rerender(<AssetImpacts items={[{ ...asset, causes: [causes[0], { ...causes[4], recovery_basis: '  ' }] }]} />);
  expect(screen.queryByText(/已按依据恢复/)).toBeNull();
  expect(screen.getByText('仍有 1 项原因未解除，暂禁止恢复取数')).toBeVisible();
  expect(screen.getByRole('button')).toHaveTextContent('1 项未解除 / 共 2 项');
  expect(screen.getByText(/去确认 D2 粒度声明/)).toBeVisible();
  rerender(<AssetImpacts items={[{ ...asset, status: 'quarantine' }]} />);
  expect(screen.queryByText(/已按依据恢复/)).toBeNull();
  expect(screen.getByText(/暂禁止恢复取数/)).toBeVisible();
});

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
  const summary = screen.getByRole('button', { name: /metric:air__rate · 禁止取数 · 1 项未解除/ });
  summary.focus();
  await user.keyboard('{Enter}');
  expect(screen.getByText('已解除 · 缺列')).toBeVisible();
  expect(screen.getByText('恢复依据 · 批次 2 · 已审提交')).toBeVisible();
  expect(screen.getByText('未解除 · 退款例外未落实')).toBeVisible();
  expect(screen.getByText('触发依据 · 提案 3')).toBeVisible();
  rerender(<AssetImpacts items={[]} />);
  expect(screen.queryByText(/退款例外/)).toBeNull();
});
