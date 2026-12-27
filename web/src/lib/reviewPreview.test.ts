import { afterEach, describe, expect, it, vi } from 'vitest';
import { previewBatchDecision, submitBatchDecision, type BatchPreviewResult, type BatchRequest } from './distillationApi';
import type { ApiResult } from './apiClient';
import {
  extractPreviewBlockers, fetchSignedDecisionPreview, isPreviewFresh, SIGNED_PREVIEW_TTL_MS,
  submitSignedDecision, validateSignedPreview,
} from './reviewPreview';

vi.mock('./distillationApi', () => ({ previewBatchDecision: vi.fn(), submitBatchDecision: vi.fn() }));
afterEach(() => { vi.resetAllMocks(); });

const row = { proposal_id: 'a', revision: 3, manifest_sha256: 'a'.repeat(64), evidence_sha256: 'b'.repeat(64) };
const item = { proposal_id: 'a', action: 'approve', comment: '', expected_revision: row.revision,
  expected_manifest_sha256: row.manifest_sha256, expected_evidence_sha256: row.evidence_sha256 } as const;
const preview: BatchPreviewResult = {
  preview_digest: 'signed', expires_at: 1234567890, mergeable_groups: [{ members: [row] }],
  standalone_evidence_only: [], reject_items: [], requires_disclosure: [], blocked_items: [], conflict_items: [],
};
const blocked: BatchPreviewResult = {
  ...preview, mergeable_groups: [], blocked_items: [{ ...row, revision: 4, code: 'REVIEW_CHANGED' }],
  conflict_items: [{ ...row, proposal_id: 'b', code: 'CONFLICT', paths: ['ontology/a.yaml'], refs: ['metric:gmv'], proposals: ['c'] }],
  requires_disclosure: [{ ...row, proposal_id: 'c' }],
};
const items = ['a', 'b', 'c'].map(proposal_id => ({ ...item, proposal_id }));
const params = { projectId: 'project', deliveryMode: 'approve_publish', items: [item] } as const;
function response<T>(data: T): ApiResult<T> {
  return { ok: true, kind: 'ok', httpStatus: 200, code: 'OK', message: '成功', requestId: 'req', data, fieldErrors: [] };
}

describe('签名校验', () => {
  it('按提案核对所有分组，与返回顺序无关', () => {
    const selection: BatchRequest['items'] = [items[1], { ...items[2], action: 'reject' }, item];
    expect(validateSignedPreview(selection, { ...preview, standalone_evidence_only: [{ ...row, proposal_id: 'b' }],
      reject_items: [{ ...row, proposal_id: 'c' }] })).toEqual({ ok: true });
    expect(extractPreviewBlockers(preview)).toEqual([]);
  });
  it.each([{ revision: 4 }, { manifest_sha256: 'different' }, { evidence_sha256: 'different' }, { proposal_id: 'other' }])('修订或摘要变化 %o', change => {
    expect(validateSignedPreview([item], { ...preview, mergeable_groups: [{ members: [{ ...row, ...change }] }] }).ok).toBe(false);
  });
  it('拒绝空签名、空选择、缺行、额外行、重复请求或重复响应', () => {
    expect(validateSignedPreview([item], { ...preview, preview_digest: ' ' }).ok).toBe(false);
    expect(validateSignedPreview([], { ...preview, mergeable_groups: [] }).ok).toBe(false);
    expect(validateSignedPreview([{ ...item, expected_evidence_sha256: '' }], {
      ...preview, mergeable_groups: [{ members: [{ ...row, evidence_sha256: '' }] }],
    }).ok).toBe(false);
    expect(validateSignedPreview(items, preview).ok).toBe(false);
    expect(validateSignedPreview([item], blocked).ok).toBe(false);
    expect(validateSignedPreview([item, item], { ...preview, reject_items: [{ ...row, proposal_id: 'b' }] }).ok).toBe(false);
    expect(validateSignedPreview(items.slice(0, 2), { ...preview, reject_items: [row] }).ok).toBe(false);
  });
  it('已变更的阻塞行仅核对 ID，冲突和披露仍须核对版本', () => {
    expect(validateSignedPreview(items, blocked)).toEqual({ ok: true });
    expect(validateSignedPreview(items, { ...blocked, requires_disclosure: [{ ...blocked.requires_disclosure[0], revision: 5 }] }).ok).toBe(false);
    expect(validateSignedPreview(items, { ...blocked, conflict_items: [{ ...blocked.conflict_items[0], evidence_sha256: 'stale' }] }).ok).toBe(false);
    expect(extractPreviewBlockers(blocked)).toMatchObject([
      { kind: 'blocked', proposalId: 'a', code: 'REVIEW_CHANGED', message: expect.stringContaining('变更') },
      { kind: 'conflict', proposalId: 'b', message: expect.stringContaining('ontology/a.yaml') },
      { kind: 'disclosure', proposalId: 'c', message: expect.stringContaining('披露') },
    ]);
  });
  it('安全窗口为 270 秒，拒绝边界、未来和无效时间', () => {
    expect(SIGNED_PREVIEW_TTL_MS).toBe(270_000);
    expect(isPreviewFresh(1000, 270999)).toBe(true);
    expect(isPreviewFresh(1000, 271000)).toBe(false);
    expect(isPreviewFresh(1000, 999)).toBe(false);
    expect(isPreviewFresh(NaN)).toBe(false);
  });
});

describe('签名预览请求和裁决', () => {
  const input = { ...params, items: [item] };
  it('冻结选择，提交复用 V2 签名和幂等键', async () => {
    const signal = new AbortController().signal;
    vi.mocked(previewBatchDecision).mockResolvedValue(response(preview));
    const selection = [{ ...item }];
    const pending = fetchSignedDecisionPreview({ ...params, items: selection, signal });
    selection[0].expected_revision++;
    const result = await pending;
    const body = { protocol_version: 2, delivery_mode: params.deliveryMode, items: [item] };
    expect(previewBatchDecision).toHaveBeenCalledWith('project', body, signal);
    expect(result).toMatchObject({ ok: true, aborted: false, preview, blockers: [], requestId: 'req', httpStatus: 200,
      signedRequest: { ...body, preview_digest: preview.preview_digest, idempotency_key: expect.stringMatching(/^[\da-f-]{36}$/) } });
    expect(isPreviewFresh(result.fetchedAt)).toBe(true);
    if (!result.signedRequest) throw new Error('缺少签名请求');
    vi.mocked(submitBatchDecision).mockResolvedValue(response({ items: [] }));
    const submitted = await submitSignedDecision({ projectId: 'project', request: result.signedRequest, signal });
    expect(submitBatchDecision).toHaveBeenCalledWith('project', result.signedRequest, signal);
    expect(submitted).toMatchObject({ ok: true, data: { items: [] }, aborted: false });
  });
  it('预览可展示阻塞原因，不能直接提交', async () => {
    vi.mocked(previewBatchDecision).mockResolvedValue(response(blocked));
    const result = await fetchSignedDecisionPreview({ ...params, items });
    expect(result).toMatchObject({ ok: true, signedRequest: null, blockers: extractPreviewBlockers(blocked) });
  });
  it('不匹配、权限失败和迟到响应均不产生签名请求', async () => {
    vi.mocked(previewBatchDecision).mockResolvedValueOnce(response(blocked))
      .mockResolvedValueOnce({ ...response(preview), httpStatus: 403, ok: false, data: null, message: '无权限' })
      .mockResolvedValueOnce(response(preview));
    expect(await fetchSignedDecisionPreview(input)).toMatchObject({ ok: false, signedRequest: null, message: expect.stringContaining('不符') });
    expect(await fetchSignedDecisionPreview(input)).toMatchObject({ ok: false, httpStatus: 403, message: '无权限', requestId: 'req' });
    const controller = new AbortController();
    const pending = fetchSignedDecisionPreview({ ...input, signal: controller.signal });
    controller.abort();
    expect(await pending).toMatchObject({ ok: false, aborted: true, signedRequest: null });
  });
  it('提交失败保留 HTTP 状态和请求编号', async () => {
    vi.mocked(submitBatchDecision).mockResolvedValue({ ...response({ items: [] }), data: null, ok: false, httpStatus: 409 });
    expect(await submitSignedDecision({ projectId: 'project', request: { protocol_version: 2, items: [item], preview_digest: 'signed' } }))
      .toMatchObject({ ok: false, httpStatus: 409, requestId: 'req' });
  });
});
