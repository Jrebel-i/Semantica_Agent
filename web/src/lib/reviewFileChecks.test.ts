import { expect, it } from 'vitest';
import type { DistillationProposalDetail as Detail } from './distillationApi';
import { fileKey, filesConfirmed, requiresFileReview } from './reviewFileChecks';

const file = { base_commit: null, structured_doc: {}, template_version: 1, yaml_content: '', diff_text: '' };
const detail = { files: [
  { ...file, layer: 'ontology', file_path: 'ontology/air.ontology.yaml', operation: 'update', yaml_content: 'display_name: 净售票额', content_sha256: '1'.repeat(64) },
  { ...file, layer: 'semantic', file_path: 'semantic_models/air_order.semantic_model.yaml', operation: 'delete', diff_text: '- metric: air__net_sales_amt', content_sha256: '2'.repeat(64) },
] } as Detail;
const [update, removed] = detail.files;
const keys = detail.files.map(fileKey);

it.each([{ evidence_only: true }, { impact_summary: { evidence_only: true } }, { commit_status: 'evidence_only' }] as const)(
  '仅证据修订无需核对未改动的原文件 %o', flags => {
    const evidence = { ...detail, ...flags };
    expect(requiresFileReview(evidence)).toBe(false);
    expect(filesConfirmed(evidence, [])).toBe(true);
  },
);

it('只接受与路径及指纹全集一致的确认，顺序不限', () => {
  expect(requiresFileReview(detail)).toBe(true);
  expect(keys[0]).toBe(JSON.stringify([update.file_path, update.content_sha256]));
  expect(filesConfirmed(detail, [...keys].reverse())).toBe(true);
  for (const checked of [undefined, [], [keys[0]], [...keys, keys[0]], [...keys, 'extra'], [keys[0], fileKey({ ...removed, content_sha256: 'old' })]]) {
    expect(filesConfirmed(detail, checked)).toBe(false);
  }
});

it.each([
  [], [update, update], [update, { ...removed, file_path: update.file_path }],
  [{ ...update, content_sha256: '' }], [{ ...update, content_sha256: ' ' }],
  [{ ...update, yaml_content: '' }], [{ ...update, yaml_content: ' ' }],
  [{ ...removed, diff_text: '' }], [{ ...removed, diff_text: '\n' }],
].map(files => ({ files })))('拒绝空清单、重复路径或缺失的核对内容 %#', ({ files }) => {
  expect(filesConfirmed({ ...detail, files }, files.map(fileKey))).toBe(false);
});
