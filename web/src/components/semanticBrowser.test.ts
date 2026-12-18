import { createHash } from 'node:crypto';
import { expect, it } from 'vitest';
import contract from '../generated/ossieContract.generated.json';
import { back, descend, fileFolder, groupPaths, initialView, sections } from './semanticBrowser';

it.each([
  ['ontology/air.ontology.yaml', 'ontology'],
  ['semantic_models/order.semantic_model.yaml', 'semantic_models'],
  ['mappings/air.mapping.yaml', 'mappings'],
  ['knowledge/air/order.md', 'knowledge'],
  ['ontology/../other', null],
  ['other/air.ontology.yaml', null],
  ['contract/x', null],
])('resolves the owning folder for %s', (path, folder) => expect(fileFolder(path!)).toBe(folder));

it.each([
  [
    'bad path',
    'path=ontology/../air.yaml&entity_ref=concept:air__order',
    false,
    null,
    { tab: 'ontology', path: '', entry: '' },
  ],
  ['wrong suffix', 'path=ontology/air.mapping.yaml', false, null, { path: '', tab: 'ontology' }],
  [
    'nested model',
    'path=semantic_models/sub/air.semantic_model.yaml',
    false,
    null,
    { path: '', tab: 'ontology' },
  ],
  ['invalid topic', 'path=knowledge/air.md', false, null, { path: '', tab: 'ontology' }],
  ['empty component', 'path=knowledge//a.md', false, null, { path: '', tab: 'ontology' }],
  ['unsupported tab', 'tab=other&page=-5', false, null, { tab: 'ontology', page: 1 }],
  [
    'restricted mapping',
    'tab=mappings&path=mappings/air.mapping.yaml&entity_ref=binding:air__id',
    true,
    null,
    { tab: 'ontology', entry: '', path: '', ledger: false },
  ],
  ['restricted model', 'tab=semantic_models', true, null, { tab: 'ontology' }],
  [
    'restricted legacy',
    'tab=mapping&batch_id=b&entity_ref=field:a',
    true,
    null,
    { tab: 'ontology', batch: '', entry: '', ledger: false },
  ],
  ['legacy bare', '', false, 'mapping', { tab: 'mappings', ledger: false }],
  ['legacy commit', 'commit_sha=c1', false, 'mapping', { tab: 'mappings', commit: 'c1', ledger: false }],
  ['legacy batch', 'batch_id=b1', false, 'mapping', { tab: 'mappings', batch: 'b1', ledger: false }],
  [
    'legacy pair',
    'batch_id=b1&commit_sha=c1',
    false,
    'mapping',
    { tab: 'mappings', batch: 'b1', commit: 'c1', ledger: false },
  ],
  [
    'legacy entity',
    'entity_ref=binding:air__order',
    false,
    'mapping',
    { ledger: true, entry: 'binding:air__order' },
  ],
  [
    'legacy versioned entity',
    'commit_sha=c1&batch_id=b1&entity_ref=metric:air__gmv',
    false,
    'mapping',
    { ledger: true, commit: 'c1', batch: 'b1' },
  ],
  [
    'scenario pin',
    'commit_sha=c1&a_snapshot_ref=a1&entity_ref=scenario:air__adp',
    false,
    null,
    { tab: 'scenarios', snapshot: 'a1', commit: 'c1', ledger: false },
  ],
  [
    'path before tab',
    'tab=mapping&path=ontology/air.ontology.yaml&entity_ref=scenario:air__adp',
    false,
    null,
    { tab: 'ontology', ledger: false },
  ],
  ['explicit tab before route', 'tab=contract', false, 'mapping', { tab: 'contract', ledger: false }],
  [
    'scenario with unrelated ref',
    'tab=scenarios&entity_ref=metric:air__gmv',
    false,
    null,
    { tab: 'scenarios', entry: '' },
  ],
] as const)('initialView resolves %s', (_, query, restricted, route, expected) => {
  expect(initialView(new URLSearchParams(query), restricted, route)).toMatchObject(expected);
});

it('restores each level with its own search, page, scroll and focus', () => {
  const list = {
    ...initialView(new URLSearchParams('page=3'), false),
    filter: 'air',
    search: '成交额',
    binding: 'bound',
  };
  const file = { ...list, path: 'ontology/air.ontology.yaml' };
  const one = descend({ current: list, stack: [] }, file, 'file', [200, 70]);
  const two = descend(one, { ...file, entry: 'concept:air__order', page: 1 }, 'order', [100]);
  expect(back(two)).toMatchObject({ current: file, restore: { focus: 'order', offsets: [100] } });
  const root = back(back(two));
  expect(root).toMatchObject({ current: list, restore: { focus: 'file', offsets: [200, 70] } });
  expect(back(root)).toBe(root);
});

it('groups by complete path even when basenames and titles repeat', () => {
  const a = { file_path: 'knowledge/air/order.md' },
    b = { file_path: 'knowledge/shop/order.md' };
  expect(groupPaths([a, b, a])).toEqual([
    [a.file_path, [a, a]],
    [b.file_path, [b]],
  ]);
  expect(groupPaths([])).toEqual([]);
});

it('keeps relations under their concept and omits empty sections', () => {
  const concept = { concept: 'Order', relationships: [{ name: 'code' }] };
  expect(sections({ ontology: [concept], metrics: [] })).toMatchObject([
    { label: '概念定义', rows: [{ value: concept }] },
  ]);
});

it('pins the schema bytes used by offline downloads', () => {
  expect(contract.revision).toBe('f215e7758e62353d44f76c88f92343f33fbce4eb');
  expect(
    Object.values(contract.schemas).map((s) => createHash('sha256').update(s.text).digest('hex')),
  ).toEqual([
    '4e4732da74596b03a8ecc10f01fb98c612ce5c75c0e050619b16283c27689923',
    '32f10006a1ecfe6024ac152c3eeac31828f5d289d41153a4e1348db5bbd1b4f4',
    'dfeb28d3be05d1bd0645dfdd42924155c17c3b5ab6ad10ae297e6e8c8f7909bd',
  ]);
});
