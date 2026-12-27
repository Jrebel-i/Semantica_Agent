import { afterEach, describe, expect, it, vi } from 'vitest';
import { previewBatchDecision, submitBatchDecision, type BatchPreviewResult, type BatchRequest } from './distillationApi';
import type { ApiResult } from './apiClient';
import {
  extractPreviewBlockers, fetchSignedDecisionPreview, isPreviewFresh, isValidSignedRequest,
  SIGNED_PREVIEW_TTL_MS, submitSignedDecision, validateSignedPreview, type SignedBatchRequest,
} from './reviewPreview';

vi.mock('./distillationApi', () => ({ previewBatchDecision: vi.fn(), submitBatchDecision: vi.fn() }));
afterEach(() => { vi.resetAllMocks(); });

const futureEpochSec = () => Math.floor(Date.now() / 1000) + 300;
const row = { proposal_id: 'a', revision: 3, manifest_sha256: 'a'.repeat(64), evidence_sha256: 'b'.repeat(64) };
const item = { proposal_id: 'a', action: 'approve', comment: '', expected_revision: row.revision,
  expected_manifest_sha256: row.manifest_sha256, expected_evidence_sha256: row.evidence_sha256 } as const;
const makePreview = (overrides: Partial<BatchPreviewResult> = {}): BatchPreviewResult => ({
  preview_digest: 'signed', expires_at: futureEpochSec(), mergeable_groups: [{ members: [row] }],
  standalone_evidence_only: [], reject_items: [], requires_disclosure: [], blocked_items: [], conflict_items: [],
  ...overrides,
});
const makeBlocked = (): BatchPreviewResult => makePreview({
  mergeable_groups: [],
  blocked_items: [{ ...row, revision: 4, code: 'REVIEW_CHANGED' }],
  conflict_items: [{ ...row, proposal_id: 'b', code: 'CONFLICT', paths: ['ontology/a.yaml'], refs: ['metric:gmv'], proposals: ['c'] }],
  requires_disclosure: [{ ...row, proposal_id: 'c' }],
});
const items = ['a', 'b', 'c'].map(proposal_id => ({ ...item, proposal_id }));
const params = { projectId: 'project', deliveryMode: 'approve_publish', items: [item] } as const;
function response<T>(data: T): ApiResult<T> {
  return { ok: true, kind: 'ok', httpStatus: 200, code: 'OK', message: '成功', requestId: 'req', data, fieldErrors: [] };
}

describe('签名校验', () => {
  it('按提案核对所有分组，与返回顺序无关', () => {
    const preview = makePreview();
    const selection: BatchRequest['items'] = [items[1], { ...items[2], action: 'reject' }, item];
    expect(validateSignedPreview(selection, { ...preview, standalone_evidence_only: [{ ...row, proposal_id: 'b' }],
      reject_items: [{ ...row, proposal_id: 'c' }] })).toEqual({ ok: true });
    expect(extractPreviewBlockers(preview)).toEqual([]);
  });
  it.each([{ revision: 4 }, { manifest_sha256: 'different' }, { evidence_sha256: 'different' }, { proposal_id: 'other' }])('修订或摘要变化 %o', change => {
    const preview = makePreview();
    expect(validateSignedPreview([item], { ...preview, mergeable_groups: [{ members: [{ ...row, ...change }] }] }).ok).toBe(false);
  });
  it('拒绝空签名、空选择、缺行、额外行、重复请求或重复响应', () => {
    const preview = makePreview();
    const blocked = makeBlocked();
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
    const blocked = makeBlocked();
    expect(validateSignedPreview(items, blocked)).toEqual({ ok: true });
    expect(validateSignedPreview(items, { ...blocked, requires_disclosure: [{ ...blocked.requires_disclosure[0], revision: 5 }] }).ok).toBe(false);
    expect(validateSignedPreview(items, { ...blocked, conflict_items: [{ ...blocked.conflict_items[0], evidence_sha256: 'stale' }] }).ok).toBe(false);
    expect(extractPreviewBlockers(blocked)).toMatchObject([
      { kind: 'blocked', proposalId: 'a', code: 'REVIEW_CHANGED', message: expect.stringContaining('变更') },
      { kind: 'conflict', proposalId: 'b', message: expect.stringContaining('ontology/a.yaml') },
      { kind: 'disclosure', proposalId: 'c', message: expect.stringContaining('披露') },
    ]);
  });
  it('N5：同时核对 270 秒本地窗口与服务端 expires_at 截止时间', () => {
    expect(SIGNED_PREVIEW_TTL_MS).toBe(270_000);
    expect(isPreviewFresh(1000, 270999)).toBe(true);
    expect(isPreviewFresh(1000, 271000)).toBe(false);
    expect(isPreviewFresh(1000, 999)).toBe(false);
    expect(isPreviewFresh(NaN)).toBe(false);
    // Server expires_at in epoch seconds (15s safety buffer); invalid values (0, NaN, null) must be rejected
    expect(isPreviewFresh(1_000_000, 1_010_000, 1026)).toBe(true);
    expect(isPreviewFresh(1_000_000, 1_010_000, 1025)).toBe(false);
    expect(isPreviewFresh(1_000_000, 1_010_000, 0)).toBe(false);
    expect(isPreviewFresh(1_000_000, 1_010_000, -10)).toBe(false);
    expect(isPreviewFresh(1_000_000, 1_010_000, null)).toBe(false);
    expect(isPreviewFresh(1_000_000, 1_010_000, NaN)).toBe(false);
  });
});

describe('签名预览请求和裁决', () => {
  const input = { ...params, items: [item] };
  it('冻结选择，提交复用同一 V2 签名和幂等键', async () => {
    const preview = makePreview();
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
    expect(isPreviewFresh(result.fetchedAt, Date.now(), result.expiresAt)).toBe(true);
    if (!result.signedRequest) throw new Error('缺少签名请求');
    const originalKey = result.signedRequest.idempotency_key;
    vi.mocked(submitBatchDecision)
      .mockResolvedValueOnce({ ...response({ items: [] }), data: null, ok: false, httpStatus: 503, message: '暂时不可用' })
      .mockResolvedValueOnce(response({ items: [] }));
    const firstAttempt = await submitSignedDecision({ projectId: 'project', request: result.signedRequest, signal });
    expect(firstAttempt).toMatchObject({ ok: false, httpStatus: 503 });
    const retried = await submitSignedDecision({ projectId: 'project', request: result.signedRequest, signal });
    expect(retried).toMatchObject({ ok: true, data: { items: [] }, aborted: false });
    expect(vi.mocked(submitBatchDecision).mock.calls[0][1].idempotency_key).toBe(originalKey);
    expect(vi.mocked(submitBatchDecision).mock.calls[1][1].idempotency_key).toBe(originalKey);
  });
  it('预览已过期或存在阻塞原因时不能直接提交', async () => {
    vi.mocked(previewBatchDecision).mockResolvedValueOnce(response(makePreview({ expires_at: 1234567890 })))
      .mockResolvedValueOnce(response(makeBlocked()));
    expect(await fetchSignedDecisionPreview(input)).toMatchObject({ ok: false, signedRequest: null, message: expect.stringContaining('过期') });
    const result = await fetchSignedDecisionPreview({ ...params, items });
    expect(result).toMatchObject({ ok: true, signedRequest: null, blockers: extractPreviewBlockers(makeBlocked()) });
  });
  it('不匹配、401/403 和迟到响应均不产生签名请求', async () => {
    const preview = makePreview();
    vi.mocked(previewBatchDecision)
      .mockResolvedValueOnce(response(makeBlocked()))
      .mockResolvedValueOnce({ ...response(preview), httpStatus: 401, ok: false, data: null, message: '未登录' })
      .mockResolvedValueOnce({ ...response(preview), httpStatus: 403, ok: false, data: null, message: '无权限' })
      .mockResolvedValueOnce(response(preview));
    expect(await fetchSignedDecisionPreview(input)).toMatchObject({ ok: false, signedRequest: null, message: expect.stringContaining('不符') });
    expect(await fetchSignedDecisionPreview(input)).toMatchObject({ ok: false, httpStatus: 401, signedRequest: null });
    expect(await fetchSignedDecisionPreview(input)).toMatchObject({ ok: false, httpStatus: 403, message: '无权限', requestId: 'req' });
    const controller = new AbortController();
    const pending = fetchSignedDecisionPreview({ ...input, signal: controller.signal });
    controller.abort();
    expect(await pending).toMatchObject({ ok: false, aborted: true, signedRequest: null });
  });
  it('B3：拒绝未签名、V1 或缺失幂等键的请求且绝不调用后端 API', async () => {
    const invalidCases = [
      { protocol_version: 1, delivery_mode: 'approve_publish', preview_digest: 'signed', idempotency_key: 'k1', items: [item] },
      { protocol_version: 2, delivery_mode: 'approve_publish', preview_digest: ' ', idempotency_key: 'k1', items: [item] },
      { protocol_version: 2, delivery_mode: 'approve_publish', preview_digest: 'signed', idempotency_key: '', items: [item] },
      { protocol_version: 2, preview_digest: 'signed', idempotency_key: 'k1', items: [item] },
      { protocol_version: 2, delivery_mode: 'approve_publish', preview_digest: 'signed', idempotency_key: 'k1', items: [] },
    ];
    for (const bad of invalidCases) {
      expect(isValidSignedRequest(bad)).toBe(false);
      const res = await submitSignedDecision({ projectId: 'project', request: bad as unknown as SignedBatchRequest });
      expect(res).toMatchObject({ ok: false, code: 'INVALID_SIGNED_REQUEST' });
    }
    expect(submitBatchDecision).not.toHaveBeenCalled();
  });
  it('提交失败保留 401/403/409 状态与中断标记', async () => {
    const validReq: SignedBatchRequest = {
      protocol_version: 2, delivery_mode: 'approve_publish', preview_digest: 'signed', idempotency_key: 'key-1', items: [item],
    };
    for (const httpStatus of [401, 403, 409]) {
      vi.mocked(submitBatchDecision).mockResolvedValueOnce({ ...response({ items: [] }), data: null, ok: false, httpStatus });
      expect(await submitSignedDecision({ projectId: 'project', request: validReq })).toMatchObject({ ok: false, httpStatus, requestId: 'req' });
    }
    const controller = new AbortController();
    vi.mocked(submitBatchDecision).mockResolvedValueOnce(response({ items: [] }));
    const pending = submitSignedDecision({ projectId: 'project', request: validReq, signal: controller.signal });
    controller.abort();
    expect(await pending).toMatchObject({ ok: false, aborted: true });
  });
});
