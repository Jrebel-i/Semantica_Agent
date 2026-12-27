import { previewBatchDecision, submitBatchDecision, type BatchPreviewResult, type BatchRequest } from './distillationApi';
import { labelOf } from './reviewLabels';

export const SIGNED_PREVIEW_TTL_MS = 270_000;
export function isPreviewFresh(fetchedAt: number, now = Date.now()): boolean {
  const elapsed = now - fetchedAt;
  return elapsed >= 0 && elapsed < SIGNED_PREVIEW_TTL_MS;
}

export function validateSignedPreview(items: BatchRequest['items'], preview: BatchPreviewResult):
  { ok: true } | { ok: false; reason: string } {
  const invalid = { ok: false, reason: '预览与所选修订不符，请重新核对。' } as const;
  if (typeof preview?.preview_digest !== 'string' || !preview.preview_digest.trim())
    return { ok: false, reason: '缺少预览签名，请重新预览。' };
  const buckets = [preview.standalone_evidence_only, preview.reject_items, preview.requires_disclosure,
    preview.blocked_items, preview.conflict_items];
  if (!items.length || !buckets.every(Array.isArray) || !Array.isArray(preview.mergeable_groups) ||
      preview.mergeable_groups.some(group => !Array.isArray(group?.members))) return invalid;
  const rows = [...preview.mergeable_groups.flatMap(group => group.members), ...buckets.flat()];
  const expected = new Map(items.map(item => [item.proposal_id, item]));
  if (rows.length !== items.length || expected.size !== items.length) return invalid;
  // REVIEW_CHANGED may carry the newer revision. Blocked rows are display-only and never signed for submission.
  const blocked = new Set(preview.blocked_items.map(row => row?.proposal_id));
  for (const row of rows) {
    const item = expected.get(row?.proposal_id);
    if (!item || !row?.proposal_id) return invalid;
    if (!blocked.has(row.proposal_id) && (!Number.isInteger(row.revision) || !row.manifest_sha256 || !row.evidence_sha256 ||
        row.revision !== item.expected_revision || row.manifest_sha256 !== item.expected_manifest_sha256 ||
        row.evidence_sha256 !== item.expected_evidence_sha256)) return invalid;
    expected.delete(row.proposal_id);
  }
  return { ok: true };
}

type Blocker = { kind: 'blocked' | 'conflict' | 'disclosure'; proposalId: string; code?: string; message: string };
const messages = {
  REVIEW_CHANGED: '审校内容已变更，请刷新后重新核对。',
  PROPOSAL_HELD_BY_COMMIT_GROUP: '提案已由提交组持有，请等待提交完成。',
  CASE_PROPOSAL_CHANGED: '事项已关联其他提案，请刷新后核对。',
  DISTILL_PROPOSAL_NOT_FOUND: '提案不存在，请刷新列表。',
  REJECTION_REASON_REQUIRED: '请填写驳回理由。',
  DISTILL_EVIDENCE_REQUIRED: '请补充可追溯的证据。',
  DISTILL_BLOCKING_ITEMS_UNRESOLVED: '请先完成必要核验项。',
  DISTILL_CONFLICT_UNRESOLVED: '请先裁决证据冲突。',
  CLARIFICATION_REQUIRED: '请先完成澄清。',
  NO_CHANGE: '没有可提交的变更。',
};
export function extractPreviewBlockers(preview: BatchPreviewResult): Blocker[] {
  const result: Blocker[] = [];
  for (const row of preview.blocked_items) result.push({
    kind: 'blocked', proposalId: row.proposal_id, code: row.code,
    message: labelOf(messages, row.code, '该提案暂不可提交，请核对阻塞项。'),
  });
  for (const row of preview.conflict_items) {
    const targets = [...row.paths, ...row.refs].join('、');
    result.push({ kind: 'conflict', proposalId: row.proposal_id, code: row.code,
      message: `提案变更存在冲突，请核对${targets || '相关文件和引用'}。` });
  }
  for (const row of preview.requires_disclosure) result.push({
    kind: 'disclosure', proposalId: row.proposal_id, message: '请先确认知识专题的披露范围。',
  });
  return result;
}

type PreviewResponse = {
  httpStatus: number; message: string; requestId: string | null; aborted: boolean;
  blockers: Blocker[]; fetchedAt: number;
} & (
  | { ok: true; preview: BatchPreviewResult; signedRequest: BatchRequest | null }
  | { ok: false; preview: null; signedRequest: null }
);
export async function fetchSignedDecisionPreview({ projectId, deliveryMode, items, signal }: {
  projectId: string; deliveryMode: NonNullable<BatchRequest['delivery_mode']>; items: BatchRequest['items']; signal?: AbortSignal;
}): Promise<PreviewResponse> {
  const body: BatchRequest = { protocol_version: 2, delivery_mode: deliveryMode, items: structuredClone(items) };
  const response = await previewBatchDecision(projectId, body, signal);
  const { httpStatus, requestId, message, data: preview } = response;
  const aborted = !!(signal?.aborted || response.aborted);
  const meta = { httpStatus, requestId, message, aborted, fetchedAt: Date.now() };
  const failure: PreviewResponse = { ...meta, ok: false, preview: null, signedRequest: null, blockers: [] };
  if (aborted || !response.ok || !preview) return failure;
  const validation = validateSignedPreview(body.items, preview);
  if (!validation.ok) return { ...failure, message: validation.reason };
  const blockers = extractPreviewBlockers(preview);
  const signedRequest = blockers.length ? null : {
    ...body, preview_digest: preview.preview_digest, idempotency_key: crypto.randomUUID(),
  };
  return { ...meta, ok: true, preview, signedRequest, blockers };
}

export async function submitSignedDecision({ projectId, request, signal }: {
  projectId: string; request: BatchRequest; signal?: AbortSignal;
}) {
  const response = await submitBatchDecision(projectId, request, signal);
  const aborted = !!(response.aborted || signal?.aborted);
  return { ...response, ok: !aborted && response.ok && !!response.data, aborted };
}
