import { expect, it } from 'vitest';
import type { DistillationProposalDetail as Detail } from './distillationApi';
import { detectBlockingGate, isVerifiableSource, remainingVerifications } from './reviewGates';

const detail = { source: 'manual', current_revision: 2, blocking_count: 0, evidence_refs: ['doc:1'] } as Detail;

it.each([
  [{ source_channel: 'correction' }, true],
  [{ source_channel: 'correction', requires_personal_verification: false }, false],
  [{ source_channel: 'gaps' }, false],
  [{ source_channel: 'gaps', requires_personal_verification: true }, true],
] as const)('按冻结来源的显式标志判断个人核验 %o', (source, expected) => {
  expect(isVerifiableSource(source)).toBe(expected);
});

it('个人核验只接受本版合法结论，服务端剩余数不能被本地结果抵消', () => {
  const source = { source_channel: 'correction', verification_revision: 2, verification_conclusion: 'accepted' };
  const current = { ...detail, revision_sources: [source] };
  expect(remainingVerifications(current)).toBe(0);
  const missing = { ...detail, revision_sources: [source, { ...source, verification_revision: 1 }, { ...source, verification_conclusion: 'invalid' }] };
  expect(remainingVerifications(missing)).toBe(2);
  expect(detectBlockingGate(missing).code).toBe('PERSONAL_VERIFICATION_REQUIRED');
  expect(remainingVerifications({ ...current, personal_verification: { required_count: 4, completed_count: 1, remaining_count: 3 } })).toBe(3);
});

it.each([
  [{ impact_summary: { review_only_blocker: true } }, 'DISTILL_REVIEW_ONLY_BLOCKED'],
  [{ synthesis_blocked: true }, 'SYNTHESIS_BLOCKED'],
  [{ join_reports: { order: { error: '关联证明失效' } } }, 'JOIN_REPORT_INVALID'],
  [{ conflicts: [{ status: 'resolved', resolution_rationale: ' ' }] }, 'DISTILL_CONFLICT_UNRESOLVED'],
  [{ conflicts: [{ status: 'open', resolution_rationale: '尚待确认' }] }, 'DISTILL_CONFLICT_UNRESOLVED'],
  [{ pending_items: [{ status: 'QUARANTINED' }] }, 'DISTILL_BLOCKING_ITEMS_UNRESOLVED'],
  [{ unresolved_ambiguities_count: 1 }, 'CLARIFICATION_REQUIRED'],
  [{ evidence_refs: [], source: 'conversation' }, 'DISTILL_EVIDENCE_REQUIRED'],
  [{ evidence_refs: [], revision_sources: [{ source_channel: 'coldstart' }] }, 'DISTILL_EVIDENCE_REQUIRED'],
  [{ blocking_count: 1 }, 'DISTILL_BLOCKING_ITEMS_UNRESOLVED'],
] as const)('阻止未完成修订 %o', (change, code) => {
  expect(detectBlockingGate({ ...detail, ...change } as Detail)).toMatchObject({ blocked: true, code });
});

it('已裁决冲突、已解决必要项和可选隔离来源不增加阻塞', () => {
  expect(detectBlockingGate({ ...detail, conflicts: [{ status: 'resolved', resolution_rationale: '已核实' }],
    pending_items: [{ status: 'RESOLVED' }, { required: false, status: 'QUARANTINED' }] }).blocked).toBe(false);
});
