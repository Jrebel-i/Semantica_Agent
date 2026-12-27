import { describe, expect, it } from 'vitest';
import type { ProposalFileSnapshot } from './distillationApi';
import {
  buildPatchFilesPayload, computeLineDiff, createEmptyDraft, getEffectiveFieldText,
  getEffectiveFilePreview, setFieldEdit, setFileSourceEdit, undoFieldEdit, undoFileEdit,
} from './reviewDraft';

const path = 'semantic_models/air_order.semantic_model.yaml';
const topic = 'knowledge/order.md';
const ref = 'metric:air_order.gmv';
const second = 'metric:air_order.count';
const sha = 'a'.repeat(64);
const metrics = [
  { ref, display_name: '机票成交金额', expression: { sql: 'SUM(pay_amount)' } },
  { ref: second, display_name: '订单量', expression: { sql: 'COUNT(*)' } },
];
const model: ProposalFileSnapshot = {
  file_path: path, layer: 'semantic', operation: 'update', content_sha256: sha, template_version: 1,
  base_commit: null, diff_text: '', yaml_content: 'name: air_order', structured_doc: { name: 'air_order', datasets: [{ metrics }] },
};
const knowledge = { ...model, file_path: topic, layer: 'knowledge', operation: 'create', yaml_content: '# 订单', structured_doc: { ref: 'knowledge:order' } };
const removed = { ...model, file_path: 'ontology/old.yaml', operation: 'delete' };
const detail = { files: [model, knowledge, removed] };
const edit = { path, ref, key: 'display_name', sha, text: '成交额' };
const initial = setFieldEdit(createEmptyDraft(), edit);
const expression = { ...edit, key: 'expression', text: '{"sql":"SUM(amount)"}' };

describe('统一草稿', () => {
  it('累积同文件多个指标和字段，保持快照及旧草稿不变', () => {
    let draft = setFieldEdit(initial, { ...edit, ref: second, text: '订单数' });
    draft = setFieldEdit(draft, expression);
    draft = setFieldEdit(draft, { ...edit, text: '支付额' });
    const expected = { name: 'air_order', datasets: [{ metrics: [
      { ...metrics[0], display_name: '支付额', expression: { sql: 'SUM(amount)' } }, { ...metrics[1], display_name: '订单数' },
    ] }] };
    expect(getEffectiveFieldText(detail, initial, path, ref, edit.key)).toBe('成交额');
    expect(getEffectiveFieldText(detail, {}, path, ref, edit.key)).toBe('机票成交金额');
    expect(JSON.parse(getEffectiveFilePreview(detail, draft, path).content)).toEqual(expected);
    expect(buildPatchFilesPayload(detail, draft)).toEqual({ ok: true, files: [
      { file_path: path, operation: 'update', structured_doc: expected },
      { file_path: topic, operation: 'create', yaml_content: '# 订单' }, { file_path: removed.file_path, operation: 'delete' },
    ] });
  });
  it('跨文件保留源码和字段，支持分层撤销', () => {
    const draft = setFileSourceEdit(setFieldEdit(initial, expression), topic, '# 新订单', sha);
    const dirty = (state: typeof draft) => [path, topic].filter(file => getEffectiveFilePreview(detail, state, file).dirty);
    expect(dirty(draft)).toEqual([path, topic]);
    const partial = undoFieldEdit(draft, path, ref, 'expression');
    expect(getEffectiveFieldText(detail, partial, path, ref, edit.key)).toBe('成交额');
    expect(JSON.parse(getEffectiveFieldText(detail, partial, path, ref, 'expression'))).toEqual(metrics[0].expression);
    expect(dirty(undoFieldEdit(partial, path, ref, edit.key))).toEqual([topic]);
    expect(dirty(undoFileEdit(draft, topic))).toEqual([path]);
    expect(dirty(createEmptyDraft())).toEqual([]);
  });
  it('B2：源码草稿强制绑定基准 SHA，缺失/空值/旧 SHA 及连续编辑篡改 SHA 均拒绝覆盖快照', () => {
    const staleSource = setFileSourceEdit(createEmptyDraft(), path, 'name: edited_from_sha_a', sha);
    const newerDetail = { files: [{ ...model, content_sha256: 'b'.repeat(64) }, knowledge, removed] };
    expect(getEffectiveFilePreview(newerDetail, staleSource, path).parseError).toContain('摘要不匹配');
    expect(buildPatchFilesPayload(newerDetail, staleSource)).toMatchObject({ ok: false, error: expect.stringContaining('摘要不匹配') });
    expect(buildPatchFilesPayload(detail, setFileSourceEdit(createEmptyDraft(), path, 'name: x', '')).ok).toBe(false);
    expect(buildPatchFilesPayload(detail, { [path]: { fieldEdits: {}, rawContent: 'name: x', baseSha: undefined as unknown as string } }).ok).toBe(false);
    // Consecutive edit with mismatched / empty / undefined SHA must NOT reuse prior valid baseSha
    expect(buildPatchFilesPayload(detail, setFileSourceEdit(staleSource, path, 'name: edited_b', 'b'.repeat(64))).ok).toBe(false);
    expect(buildPatchFilesPayload(detail, setFileSourceEdit(staleSource, path, 'name: edited_empty', '')).ok).toBe(false);
    expect(buildPatchFilesPayload(detail, setFileSourceEdit(staleSource, path, 'name: edited_undef', undefined as unknown as string)).ok).toBe(false);
    expect(buildPatchFilesPayload(detail, setFileSourceEdit(staleSource, path, 'name: edited_again', sha)).ok).toBe(true);
    expect(buildPatchFilesPayload(detail, staleSource).ok).toBe(true);
  });
  it('不将还原原值的输入计为修改', () => {
    const same = setFieldEdit(initial, { ...edit, text: '机票成交金额' });
    expect(getEffectiveFilePreview(detail, same, path)).toMatchObject({ content: model.yaml_content, dirty: false });
    expect(getEffectiveFilePreview(detail, setFileSourceEdit(same, topic, knowledge.yaml_content, sha), topic).dirty).toBe(false);
  });
  it('保留原始 YAML 和空字符串，知识专题按 ref 精确编辑 Markdown', () => {
    const raw = 'name: air_order\n# 保留注释\n';
    const source = setFileSourceEdit(initial, path, raw, sha);
    expect(getEffectiveFilePreview(detail, source, path)).toMatchObject({ content: raw, dirty: true });
    const markdown = { filePath: topic, ref: 'knowledge:order', key: 'markdown', sha, text: '' };
    expect(getEffectiveFieldText(detail, source, topic, markdown.ref, markdown.key)).toBe('# 订单');
    const result = buildPatchFilesPayload(detail, setFieldEdit(source, markdown));
    expect(result).toMatchObject({ ok: true, files: [{ yaml_content: raw }, { yaml_content: '' }, { operation: 'delete' }] });
    expect(buildPatchFilesPayload(detail, setFieldEdit(source, { ...markdown, ref: 'unknown' })).ok).toBe(false);
  });
  it('源码切回字段时沿用新内容，无法合并时保留两份输入并拒绝提交', () => {
    const raw = getEffectiveFilePreview(detail, initial, path).content;
    const mixed = setFieldEdit(setFileSourceEdit(initial, path, raw, sha), expression);
    expect(getEffectiveFilePreview(detail, mixed, path).content).toContain('成交额');
    expect(getEffectiveFilePreview(detail, mixed, path).content).toContain('SUM(amount)');
    const yaml = setFieldEdit(setFileSourceEdit({}, path, 'name: edited', sha), edit);
    expect(getEffectiveFilePreview(detail, yaml, path).content).toContain('name: edited');
    expect(getEffectiveFieldText(detail, yaml, path, ref, edit.key)).toBe(edit.text);
    expect(buildPatchFilesPayload(detail, yaml).ok).toBe(false);
  });
  it.each([{ sha: '' }, { sha: 'stale' }, { ref: 'other' }, { key: '__proto__' }, { path: 'missing' }, { path: removed.file_path }])('拒绝无效定位 %o', fields => {
    const draft = setFieldEdit({}, { ...edit, ...fields });
    expect(buildPatchFilesPayload(detail, draft)).toMatchObject({ ok: false, error: expect.any(String) });
    expect(getEffectiveFilePreview(detail, draft, fields.path ?? path).parseError).toBeTruthy();
  });
  it('字段的基准摘要过期时保留输入并指出出错文件，禁止提交', () => {
    const stale = setFieldEdit(createEmptyDraft(), { ...edit, sha: 'stale' });
    expect(getEffectiveFieldText(detail, stale, path, ref, edit.key)).toBe(edit.text);
    expect(buildPatchFilesPayload(detail, stale)).toMatchObject({ ok: false, error: expect.stringContaining(path) });
    expect(getEffectiveFilePreview(detail, stale, path).parseError).toContain('摘要');
  });
  it('拒绝重复路径、重复指标和已删除文件的源码覆盖', () => {
    expect(buildPatchFilesPayload({ files: [model, model] }, initial).ok).toBe(false);
    expect(buildPatchFilesPayload({ files: [{ ...model, structured_doc: { metrics: [metrics[0], metrics[0]] } }] }, initial).ok).toBe(false);
    expect(buildPatchFilesPayload(detail, setFileSourceEdit({}, removed.file_path, 'restore', sha)).ok).toBe(false);
  });
  it('非法 JSON 保留输入和其他修改，修正后可提交', () => {
    const text = '{"sql":';
    const draft = setFieldEdit(initial, { ...expression, text });
    const preview = getEffectiveFilePreview(detail, draft, path);
    expect(preview.parseError).toContain('JSON');
    expect(preview.content).toContain(text);
    expect(preview.content).toContain('成交额');
    expect(getEffectiveFieldText(detail, draft, path, ref, 'expression')).toBe(text);
    expect(buildPatchFilesPayload(detail, draft)).toMatchObject({ ok: false, error: expect.stringContaining('JSON') });
    expect(buildPatchFilesPayload(detail, setFieldEdit(draft, expression)).ok).toBe(true);
  });
  it('复用关联键的复合校验和写入', () => {
    const join = { ref: 'join:air_order.city', from_columns: ['city'], to_columns: ['id'] };
    const input = { files: [{ ...model, structured_doc: { relationships: [join] } }] };
    const change = { ...edit, ref: join.ref, key: 'join_keys', text: '[{"from":"code","to":"city_code"}]' };
    const result = buildPatchFilesPayload(input, setFieldEdit({}, change));
    expect(result).toMatchObject({ ok: true, files: [{ structured_doc: { relationships: [{ from_columns: ['code'], to_columns: ['city_code'] }] } }] });
    expect(buildPatchFilesPayload(input, setFieldEdit({}, { ...change, text: '[]' })).ok).toBe(false);
  });
});

describe('行级差异', () => {
  it('保留共同子序列并分别计算行号', () => {
    expect(computeLineDiff('a\nb\nc\nd', 'a\nc\nx\nd')).toEqual([
      { type: 'context', oldLine: 1, newLine: 1, text: 'a' }, { type: 'del', oldLine: 2, text: 'b' },
      { type: 'context', oldLine: 3, newLine: 2, text: 'c' }, { type: 'add', newLine: 3, text: 'x' },
      { type: 'context', oldLine: 4, newLine: 4, text: 'd' },
    ]);
  });
  it('空文件、换行符与长文件', () => {
    expect(computeLineDiff('', '')).toEqual([]);
    expect(computeLineDiff('', 'a')).toEqual([{ type: 'add', newLine: 1, text: 'a' }]);
    expect(computeLineDiff('a\r\nb', 'a\nb').every(line => line.type === 'context')).toBe(true);
    const lines = Array.from({ length: 5000 }, (_, i) => String(i));
    const updated = [...lines];
    updated[850] = 'new';
    const diff = computeLineDiff(lines.join('\n'), updated.join('\n'));
    expect(diff.filter(line => line.type !== 'context')).toEqual([{ type: 'del', text: '850', oldLine: 851 }, { type: 'add', text: 'new', newLine: 851 }]);
  });
});
