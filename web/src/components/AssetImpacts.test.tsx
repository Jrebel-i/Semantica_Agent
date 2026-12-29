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

const group = {
  cause_code: 'b1_missing_column',
  label: 'B1 缺列',
  severity: 'error',
  category: 'physical' as const,
  root_ref: 'table:hive.air_dw.orders',
  summary: 'hive.air_dw.orders · 缺列 refund_ticket_cnt，影响 2 项资产',
  affected_count: 2,
  affected_refs: [causes[0].ref, 'metric:air__net'],
};

const secondGroup = {
  cause_code: 'b1_missing_column',
  label: 'B1 缺列',
  severity: 'error',
  category: 'physical' as const,
  root_ref: 'table:hive.air_dw.orders',
  summary: 'hive.air_dw.orders · 缺列 order_channel，影响 1 项资产',
  affected_count: 1,
  affected_refs: ['metric:air__channel_sales'],
};

it('groups by default, expands root-cause groups independently, and switches to asset details', async () => {
  const user = userEvent.setup();
  const items = [{ ref: causes[0].ref, status: 'quarantine' as const, causes }];
  render(<AssetImpacts items={items} rootCauseGroups={[group, secondGroup]} />);
  expect(screen.getByText('根因故障 · 2')).toBeVisible();
  expect(screen.getAllByText('B1 缺列')).toHaveLength(2);
  expect(screen.getAllByText('table:hive.air_dw.orders')).toHaveLength(2);
  expect(screen.getByText(group.summary)).toBeVisible();
  expect(screen.getByText(secondGroup.summary)).toBeVisible();
  expect(screen.queryByText('metric:air__net')).toBeNull();
  const firstToggle = screen.getByRole('button', { name: /受影响资产数 · 2/ });
  const secondToggle = screen.getByRole('button', { name: /受影响资产数 · 1/ });
  await user.click(firstToggle);
  expect(firstToggle).toHaveAttribute('aria-expanded', 'true');
  expect(secondToggle).toHaveAttribute('aria-expanded', 'false');
  for (const ref of group.affected_refs) expect(screen.getByText(ref)).toBeVisible();
  expect(screen.queryByText('metric:air__channel_sales')).toBeNull();
  await user.click(secondToggle);
  expect(firstToggle).toHaveAttribute('aria-expanded', 'false');
  expect(secondToggle).toHaveAttribute('aria-expanded', 'true');
  expect(screen.getByText('metric:air__channel_sales')).toBeVisible();
  await user.click(screen.getByRole('button', { name: '按受影响资产明细' }));
  expect(screen.getByRole('button', { name: /metric:air__rate · 禁止取数/ })).toBeVisible();
  await user.click(screen.getByRole('button', { name: '按根因聚合' }));
  expect(screen.getByText('根因故障 · 2')).toBeVisible();
});

it('suppresses root causes when verification fails even without asset details', () => {
  const { rerender } = render(<AssetImpacts items={[]} rootCauseGroups={[group]} rootCauseCount={3} />);
  expect(screen.getByText('根因故障 · 3')).toBeVisible();
  rerender(<AssetImpacts items={[]} rootCauseGroups={[group]} verified={false} />);
  expect(screen.getByRole('alert')).toHaveTextContent('影响状态未知');
  expect(screen.queryByText('B1 缺列')).toBeNull();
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
