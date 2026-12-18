import { expect, it } from 'vitest';
import { policyLabel } from './DocumentPolicy';

it.each([
  ['bootstrap', true, '冷启动 · 在线召回开启'],
  ['continuous', false, '持续治理 · 在线召回关闭'],
  ['continuous', true, '持续治理 · 在线召回开启'],
  ['frozen', false, '冻结归档 · 在线召回关闭'],
  [undefined, true, '策略未记录'],
  ['continuous', null, '策略未记录'],
  ['frozen', true, '策略状态冲突，请重新核对'],
  ['bootstrap', false, '策略状态冲突，请重新核对'],
  ['unknown', false, '策略未记录'],
] as const)('renders published policy %s with recall %s without inventing defaults', (mode, online, expected) => {
  expect(policyLabel(mode, online)).toBe(expected);
});
