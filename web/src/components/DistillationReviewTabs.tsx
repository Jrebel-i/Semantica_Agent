import type { ReactNode } from 'react';
import { VERDICT_OPTIONS, COMMIT_STATUS_LABELS, PENDING_STATUS_META, formatShortTime, labelOf } from '../lib/reviewLabels';
import { isVerifiableSource } from './ClaimGroupsBar';
import { EvidenceExcerptCard } from './EvidenceExcerptCard';
import { ReviewAuditDetails } from './ReviewAuditDetails';
import { ReviewMarkdownView } from './ReviewMarkdownView';
import { UnifiedDiffView } from './UnifiedDiffView';
import type { ApiResult } from '../lib/apiClient';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';
import { ReviewJoin } from './JoinEvidence';
import {
  AlertTriangle,
  CheckCircle2,
  FileCode2,
  GitCompareArrows,
  History,
  Link2,
} from 'lucide-react';
import type {
  DistillationProposalDetail,
  DistillationRevisionDetail,
  ProposalFileSnapshot,
} from '../lib/distillationApi';

export type ReviewTabKey = 'overview' | 'files' | 'evidence' | 'impact';

interface ConflictSide {
  source_ref?: string;
  doc_id?: string | null;
  version_id?: string | null;
  lines?: string | null;
  claim?: string;
  scope?: string;
  effective_window?: string;
}

export interface ConflictRecord {
  conflict_id?: string;
  target_ref?: string;
  scope?: string;
  effective_window?: string;
  side_a?: ConflictSide;
  side_b?: ConflictSide;
  status?: string;
  resolution_rationale?: string;
}

export interface PendingItemRecord {
  item_id?: string;
  target_ref?: string;
  description?: string;
  required?: boolean;
  status?: string;
  resolution_note?: string;
}

export interface FormEditBuffer {
  displayName: string;
  description: string;
}

function record(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function first(value: unknown) {
  return Array.isArray(value) ? record(value[0]) : undefined;
}

function firstDatasetMetric(datasets: unknown) {
  if (!Array.isArray(datasets)) return undefined;
  for (const item of datasets) {
    const metric = first(record(item)?.metrics);
    if (metric) return metric;
  }
  return undefined;
}

export function getStructuredPrimaryFields(doc: Record<string, unknown>) {
  const concept = first(doc.ontology);
  const entry = concept ?? firstDatasetMetric(doc.datasets) ?? first(doc.metrics);
  const labels = concept ? record(record(concept.annotations)?.semantica) : entry;
  return {
    entry, labels,
    displayName: typeof labels?.display_name === 'string' ? labels.display_name : '',
    description: typeof entry?.description === 'string' ? entry.description : '',
  };
}

export function remainingVerifications(detail: DistillationProposalDetail) {
  const missing = detail.revision_sources?.filter(source => isVerifiableSource(source) &&
    (source.verification_revision !== detail.current_revision || !VERDICT_OPTIONS.some(option => option.value === String(source.verification_conclusion ?? '').trim())));
  return Math.max(detail.personal_verification?.remaining_count ?? 0, missing?.length ?? 0);
}

export function detectBlockingGate(detail: DistillationProposalDetail): {
  blocked: boolean;
  code: string;
  message: string;
} {
  if (detail.synthesis_blocked) return {
    blocked: true, code: 'SYNTHESIS_BLOCKED', message: '跨篇依据尚未核实或版本已变化，请核对迁移任务和归并预览。',
  };
  const issue = Object.values(detail.join_reports ?? {}).find(report => report.error);
  if (issue) return {blocked: true, code: 'JOIN_REPORT_INVALID', message: String(issue.error)};
  const conflicts = (detail.conflicts ?? []) as ConflictRecord[];
  const pendingItems = (detail.pending_items ?? []) as PendingItemRecord[];
  const openConflict = conflicts.some(
    (c) => c.status !== 'resolved' || !String(c.resolution_rationale ?? '').trim(),
  );
  if (openConflict) {
    return {
      blocked: true,
      code: 'DISTILL_CONFLICT_UNRESOLVED',
      message: '存在未裁决或缺少裁决理由的证据冲突，请先完成裁决。',
    };
  }
  const unresolvedPending = pendingItems.some(
    (item) => (item.required ?? true) && item.status !== 'RESOLVED',
  );
  if (unresolvedPending) {
    return {
      blocked: true,
      code: 'DISTILL_BLOCKING_ITEMS_UNRESOLVED',
      message: '存在未解决的必要核验项，暂不允许批准当前修订。',
    };
  }
  if ((detail.unresolved_ambiguities_count ?? 0) > 0) {
    return {
      blocked: true,
      code: 'CLARIFICATION_REQUIRED',
      message: '存在未澄清的对齐歧义候选字段，请先选择唯一候选并保存修订。',
    };
  }
  const evidenceRequiredSources = new Set(['conversation', 'coldstart', 'correction', 'gaps']);
  if (
    (evidenceRequiredSources.has(detail.source) || detail.revision_sources?.some(s=>evidenceRequiredSources.has(String(s.source_channel)))) &&
    (detail.evidence_refs ?? []).length === 0 &&
    (detail.evidence_items ?? []).length === 0
  ) {
    return {
      blocked: true,
      code: 'DISTILL_EVIDENCE_REQUIRED',
      message: '自动生成的沉淀提案必须具备可追溯原文或日志证据后方可批准。',
    };
  }
  if (remainingVerifications(detail)) return { blocked:true, code:'PERSONAL_VERIFICATION_REQUIRED', message:'请先保存当前修订的个人核验结论。' };
  if (detail.blocking_count > 0) return {
    blocked:true, code:'DISTILL_BLOCKING_ITEMS_UNRESOLVED', message:'存在未决事项，请核对本次修订的证据与影响范围。',
  };
  return { blocked: false, code: '', message: '' };
}

export function FrozenEvidence({ item, testId }: { item: Record<string, unknown>; testId?: string }) {
  return <EvidenceExcerptCard compact testId={testId}
    excerpt={String(item.excerpt ?? '')} sourceType={String(item.source_type ?? '')}
    docId={String(item.doc_id ?? '')} targetRef={String(item.target_ref ?? '')}
    versionId={String(item.version_id ?? '')}
    startLine={typeof item.start_line === 'number' ? item.start_line : undefined}
    endLine={typeof item.end_line === 'number' ? item.end_line : undefined}
    scope={String(item.scope ?? '')} effectiveFrom={String(item.effective_from ?? '')}
    effectiveTo={String(item.effective_to ?? '')} />;
}

export function OverviewTab({
  detail,
  activeView,
  isKnowledgeOnly,
  onJumpToBlockers,
  onJumpToFiles,
  onCommitApproved,
  onReconcileCommit,
  refreshProofs,
  onProofDenied,
  submitting = false,
  onInspectRevision,
  onReturnToCurrent,
  semanticsSlot,
  hideHistoricalBanner = false,
}: {
  detail: DistillationProposalDetail;
  activeView: DistillationProposalDetail | DistillationRevisionDetail;
  isKnowledgeOnly: boolean;
  onJumpToBlockers: () => void;
  onJumpToFiles?: () => void;
  onCommitApproved?: () => void;
  onReconcileCommit?: () => void;
  refreshProofs?: () => void;
  onProofDenied: (result: ApiResult<boolean>) => void;
  submitting?: boolean;
  onInspectRevision: (rev: number) => void;
  onReturnToCurrent: () => void;
  semanticsSlot?: ReactNode;
  hideHistoricalBanner?: boolean;
}) {
  const isHistorical = 'revision_id' in activeView;
  const displayRevision = isHistorical ? activeView.revision : detail.current_revision;
  const evidence = activeView.evidence_items ?? [];
  const preview = detail.source === 'b_zone_alignment'
    ? evidence.filter(item => item.source_type !== 'zone_b') : evidence;
  const gate = detectBlockingGate(detail);
  const affectedMetrics = isHistorical
    ? (Array.isArray(activeView.impact_summary?.affected_metrics)
        ? activeView.impact_summary.affected_metrics.map(String)
        : [])
    : detail.affected_metrics;
  const historicalNote = isHistorical ? activeView.summary_note?.trim() : '';

  return (
    <div data-testid="review-tab-panel-overview" className="space-y-4 text-sm leading-relaxed">
      {isHistorical && !hideHistoricalBanner && (
        <div
          data-testid="historical-revision-banner"
          className="flex flex-wrap items-center justify-between gap-2 wb-note wb-note-amber text-[var(--warning)]"
        >
          <span>
            正在只读回溯历史版本 <strong className="font-mono">rev {displayRevision}</strong>（展示该版冻结的证据与基线）
          </span>
          <button
            type="button"
            data-testid="btn-return-current-revision"
            onClick={onReturnToCurrent}
            className="wb-btn wb-btn-border"
          >
            返回最新修订 rev {detail.current_revision}
          </button>
        </div>
      )}

      {!isHistorical && detail.summary?.trim() && (
        <section className="wb-card space-y-2 border-l-4 border-l-[var(--accent)] bg-[var(--paper)] p-4">
          <h4 className="font-semibold text-[var(--accent)]">变更背景</h4>
          <ReviewMarkdownView text={detail.summary} />
        </section>
      )}
      {isHistorical && (
        <section className="wb-card space-y-2 border-l-4 border-l-[var(--line)] bg-[var(--paper)] p-4">
          <h4 className="font-semibold text-[var(--sub)]">第 {displayRevision} 次修订说明</h4>
          {historicalNote ? (
            <ReviewMarkdownView text={historicalNote} />
          ) : (
            <p className="text-[var(--muted)]">历史修订未单独冻结提案摘要，当前仅展示该版本冻结的快照、文件与证据。</p>
          )}
        </section>
      )}
      {semanticsSlot}

      {!isHistorical && Object.entries(detail.join_reports ?? {}).map(([name, proof]) => (
        <ReviewJoin key={JSON.stringify([detail.project_id, detail.proposal_id, displayRevision, name])}
          detail={detail} name={name} proof={proof} refresh={refreshProofs} onDenied={onProofDenied} />
      ))}
      {gate.blocked && !isHistorical && (
        <Notice tone="warning">
        <div data-testid="overview-blocking-alert" className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-start gap-2">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <div>
              <div className="font-semibold">
                整份修订存在阻塞项{detail.blocking_count > 0 && `（${detail.blocking_count} 项）`}，暂不可批准
              </div>
              <p className="mt-1 text-[13px] text-[var(--sub)]">{gate.message}</p>
            </div>
          </div>
          <button
            type="button"
            data-testid="btn-jump-to-blockers"
            onClick={onJumpToBlockers}
            className="wb-btn wb-btn-border"
          >
            定位阻塞项
          </button>
        </div>
        </Notice>
      )}

      {affectedMetrics.length > 0 && (
        <section className="flex flex-wrap items-center gap-2">
          <h4 className="font-semibold">受影响指标</h4>
          {affectedMetrics.map(metric => (
            <span key={metric} className="wb-chip min-w-0 whitespace-normal">{metric}</span>
          ))}
        </section>
      )}

      {(preview.length > 0 || evidence.length > 2) && (
        <section className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h4 className="font-semibold">关键依据</h4>
            {evidence.length > 2 && <button type="button" className="wb-btn" onClick={onJumpToBlockers}>
              查看全部 {evidence.length} 条证据
            </button>}
          </div>
          {preview.slice(0, 2).map((item, i) => <FrozenEvidence key={String(item.evidence_id ?? i)} item={item} />)}
        </section>
      )}

      {!isHistorical && detail.commit_status !== 'evidence_only' &&
        (detail.status === 'approved' ||
          Boolean(detail.commit_status) ||
          Boolean(detail.committed_sha)) && (
          <div
            data-testid="commit-status-card"
            className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4"
          >
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0 flex-[1_1_16rem] space-y-2">
                <div className="flex flex-wrap items-center gap-2 font-semibold text-[var(--ink)]">
                  <span>Git 原子提交与构建状态</span>
                  <span data-testid="commit-status-value">
                    <StatusBadge tone={detail.commit_status === 'committed' ? 'green' : detail.commit_status === 'conflict' ? 'danger' : 'amber'}>
                      {labelOf(COMMIT_STATUS_LABELS, detail.commit_status ?? 'not_committed')}
                    </StatusBadge>
                  </span>
                </div>
                <Notice tone={detail.commit_status === 'conflict' || detail.commit_status === 'needs_reconcile' ? 'warning' : 'info'}>
                  {detail.commit_status === 'committed'
                    ? `已提交至 Git。${detail.build_job_id?'已登记构建任务，请核对发布进度。':'构建是否排队尚未确认。'}`
                    : detail.commit_status === 'conflict'
                      ? '基线已在提交前推进，旧批准已作废并完整保留当前人工草稿。'
                      : detail.commit_status === 'needs_reconcile'
                        ? '检测到 Git 与关系库状态不一致，需核验提交历史与摘要后再补记或重审。'
                        : detail.commit_status === 'failed' ? '提交失败，请核验 Git 记录。'
                        : detail.status === 'approved' ? '已批准并冻结清单，待提交至 Git。' : '批准后可提交至 Git。'}
                </Notice>
              </div>
              <div className="flex flex-wrap gap-2">
                {!detail.delivery?.group_id && detail.status === 'approved' &&
                  detail.commit_status !== 'committed' &&
                  detail.commit_status !== 'needs_reconcile' &&
                  onCommitApproved && (
                    <button
                      type="button"
                      disabled={submitting}
                      data-testid="btn-commit-approved-revision"
                      onClick={onCommitApproved}
                      className="wb-btn wb-btn-primary"
                    >
                      原子提交至 Git
                    </button>
                  )}
                {!detail.delivery?.group_id && (detail.commit_status === 'needs_reconcile' ||
                  detail.commit_status === 'failed') &&
                  onReconcileCommit && (
                    <button
                      type="button"
                      disabled={submitting}
                      data-testid="btn-reconcile-commit"
                      onClick={onReconcileCommit}
                      className="wb-btn wb-btn-border"
                    >
                      核验 Git 并恢复补记
                    </button>
                  )}
              </div>
            </div>

            <ReviewAuditDetails title="提交与构建溯源" subtitle="" showEmpty items={[
              { label: 'Git 提交', value: detail.committed_sha, testId: 'committed-git-sha' },
              { label: '构建任务', value: detail.build_job_id, testId: 'commit-build-job-id' },
            ]} />

            {detail.commit_status === 'conflict' && (
              <div
                data-testid="commit-conflict-banner"
                className="space-y-1.5 wb-note wb-note-bad text-[var(--danger)]"
              >
                <div className="font-semibold">
                  冲突状态 ({detail.commit_error_code ?? 'BASE_COMMIT_STALE'}):{' '}
                  {detail.commit_error_message ?? '基线已变化，请核对差异后重新审校。'}
                </div>
                {onJumpToFiles && (
                  <button
                    type="button"
                    data-testid="btn-rebase-preserve-draft"
                    onClick={onJumpToFiles}
                    className="wb-btn wb-btn-border whitespace-normal"
                  >
                    保留人工草稿去文件页重审
                  </button>
                )}
              </div>
            )}
          </div>
        )}

      <div className="space-y-1.5 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
        <div className="flex items-center gap-1.5 font-semibold">
          <History className="h-3.5 w-3.5 text-[var(--accent)]" />
          <span>版本修订历史（点击可回看该版冻结证据）</span>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {detail.revisions.map((r) => {
            return (
              <button
                key={r.revision_id}
                type="button"
                data-testid={`btn-inspect-rev-${r.revision}`}
                onClick={() =>
                  r.revision === detail.current_revision
                    ? onReturnToCurrent()
                    : onInspectRevision(r.revision)
                }
                className={`wb-btn max-w-full whitespace-normal border px-2.5 py-1 text-xs ${
                  displayRevision === r.revision
                    ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                    : 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)] hover:bg-[var(--hover)]'
                }`}
              >
                第 {r.revision} 次修订 · {r.summary_note || '修订记录'}
              </button>
            );
          })}
        </div>
      </div>

      <ReviewAuditDetails title="冻结基线与快照溯源" subtitle="" showEmpty items={[
        { label: 'C 区基准', value: activeView.base_c_commit ?? '未冻结', testId: 'frozen-base-c-commit' },
        { label: '清单版本', value: activeView.manifest_version ?? 'v1' },
        { label: '清单指纹', value: activeView.manifest_sha256 },
        { label: 'A 区快照', value: activeView.a_snapshot_ref ?? 'a_snap_empty', testId: 'frozen-a-snapshot' },
        ...(isKnowledgeOnly ? [] : [{ label: 'B 区快照', value: activeView.b_snapshot_ref ?? 'b_snap_empty', testId: 'frozen-b-snapshot' }]),
        { label: '证据指纹', value: activeView.evidence_sha256 || '待补全', testId: 'frozen-evidence-sha' },
      ]} />
    </div>
  );
}

export function FilesDiffTab({
  evidenceOnly = false,
  files,
  selectedFileIndex,
  onSelectFileIndex,
  editMode,
  onChangeEditMode,
  editedYamls,
  onChangeYaml,
  formBuffers,
  onChangeFormField,
  summaryNote,
  onChangeSummaryNote,
  onSaveDraft,
  nextRevision,
  submitting,
  readOnly,
}: {
  evidenceOnly?: boolean;
  files: ProposalFileSnapshot[];
  selectedFileIndex: number;
  onSelectFileIndex: (idx: number) => void;
  editMode: 'yaml' | 'form';
  onChangeEditMode: (mode: 'yaml' | 'form') => void;
  editedYamls: Record<string, string>;
  onChangeYaml: (path: string, val: string) => void;
  formBuffers: Record<string, FormEditBuffer>;
  onChangeFormField: (path: string, patch: Partial<FormEditBuffer>) => void;
  summaryNote: string;
  onChangeSummaryNote: (val: string) => void;
  onSaveDraft: () => void;
  nextRevision: number;
  submitting: boolean;
  readOnly: boolean;
}) {
  const activeFile = files[selectedFileIndex] ?? files[0] ?? null;
  const activeForm = activeFile ? formBuffers[activeFile.file_path] : undefined;
  const fallbackFields = activeFile
    ? getStructuredPrimaryFields(activeFile.structured_doc)
    : getStructuredPrimaryFields({});

  if (!activeFile) {
    return (
      <div data-testid="distill-draft-editor" className="space-y-2.5">
        <p className="wb-empty">当前修订未包含文件变更。</p>
      </div>
    );
  }

  return (
    <div data-testid="distill-draft-editor" className="space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap gap-1.5">
          {files.map((f, idx) => (
            <button
              key={f.file_path}
              type="button"
              data-testid={`btn-select-file-${f.file_path}`}
              onClick={() => onSelectFileIndex(idx)}
              className={`wb-btn max-w-full whitespace-normal border px-2.5 py-1 text-xs ${
                idx === selectedFileIndex
                  ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                  : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)]'
              }`}
            >
              {f.file_path}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-1 rounded-lg border border-[var(--line)] bg-[var(--sheet)] p-0.5 text-[11px]">
          <button
            type="button"
            data-testid="btn-mode-yaml"
            onClick={() => onChangeEditMode('yaml')}
            className={`wb-btn px-2 py-1 ${
              editMode === 'yaml' ? 'bg-[var(--tint)] font-semibold' : ''
            }`}
          >
            {activeFile?.layer==='knowledge'?'Markdown 视图':'YAML 视图'}
          </button>
          <button
            type="button"
            data-testid="btn-mode-form"
            disabled={!fallbackFields.labels}
            onClick={() => onChangeEditMode('form')}
            className={`wb-btn px-2 py-1 ${
              editMode === 'form' ? 'bg-[var(--tint)] font-semibold' : ''
            }`}
          >
            表单视图
          </button>
        </div>
      </div>

      {activeFile && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span className="wb-chip">{labelOf({ ontology: '本体', mapping: '映射', semantic: '语义模型', knowledge: '知识专题' }, activeFile.layer, '其他文件')}</span>
            {evidenceOnly ? '仅证据修订 · 文件内容未变' :
              labelOf({ create: '新增', update: '修订', delete: '删除' }, activeFile.operation)}
          </div>

          {editMode === 'yaml' || !fallbackFields.labels ? (
            <textarea
              aria-label={`文件内容 ${activeFile.file_path}`}
              data-testid="textarea-distill-yaml"
              rows={9}
              readOnly={readOnly || activeFile.operation === 'delete'}
              value={editedYamls[activeFile.file_path] ?? activeFile.yaml_content}
              onChange={(e) => onChangeYaml(activeFile.file_path, e.target.value)}
              className="w-full rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 font-mono text-[12px]"
            />
          ) : (
            <div className="grid gap-2.5 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 min-[721px]:grid-cols-2 [&_label]:min-w-0">
              <label className="text-[12px]">
                <span className="text-[var(--muted)]">首项显示名称</span>
                <input
                  data-testid="input-distill-form-display-name"
                  readOnly={readOnly || activeFile.operation === 'delete'}
                  value={activeForm?.displayName ?? fallbackFields.displayName}
                  onChange={(e) =>
                    onChangeFormField(activeFile.file_path, { displayName: e.target.value })
                  }
                  className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
                />
              </label>
              <label className="text-[12px]">
                <span className="text-[var(--muted)]">首项业务描述</span>
                <input
                  data-testid="input-distill-form-description"
                  readOnly={readOnly || activeFile.operation === 'delete'}
                  value={activeForm?.description ?? fallbackFields.description}
                  onChange={(e) =>
                    onChangeFormField(activeFile.file_path, { description: e.target.value })
                  }
                  className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
                />
              </label>
            </div>
          )}

          {!evidenceOnly && <div className="min-w-0 space-y-3">
            <h4 className="flex items-center gap-2 text-base font-semibold">
              <FileCode2 size={17} />
              <span>文件差异预览</span>
            </h4>
            <UnifiedDiffView testId="distill-file-diff" diffText={activeFile.diff_text} maxHeightClass="max-h-[50vh]" />
          </div>}
          <ReviewAuditDetails key={activeFile.file_path} title="文件溯源" subtitle="" items={[
            { label: '文件基准', value: activeFile.base_commit },
            { label: '内容指纹', value: activeFile.content_sha256 },
          ]} />
        </div>
      )}

      {!readOnly && (
        <div className="flex flex-wrap items-center gap-2">
          <input
            data-testid="input-distill-summary-note"
            value={summaryNote}
            onChange={(e) => onChangeSummaryNote(e.target.value)}
            placeholder="修订说明（保存时记录）"
            className="min-w-0 flex-[1_1_14rem] rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[12px]"
          />
          <button
            type="button"
            disabled={submitting}
            data-testid="btn-distill-save-draft"
            onClick={onSaveDraft}
            className="wb-btn wb-btn-primary"
          >
            保存第 {nextRevision} 次修订
          </button>
        </div>
      )}
    </div>
  );
}

export function EvidenceConflictsTab({
  evidenceRefs,
  evidenceItems,
  conflicts,
  pendingItems,
  ambiguities,
  clarificationDraft,
  onChangeClarification,
  onChangeConflict,
  onChangePendingItem,
  rationaleDraft,
  onChangeRationale,
  onSaveEvidenceRevision,
  nextRevision,
  submitting,
  readOnly,
}: {
  evidenceRefs: string[];
  evidenceItems: Array<Record<string, unknown>>;
  conflicts: ConflictRecord[];
  pendingItems: PendingItemRecord[];
  ambiguities: Array<Record<string, unknown>>;
  clarificationDraft: Record<string, string>;
  onChangeClarification: (itemId: string, val: string) => void;
  onChangeConflict: (conflictId: string, patch: Partial<ConflictRecord>) => void;
  onChangePendingItem: (itemId: string, patch: Partial<PendingItemRecord>) => void;
  rationaleDraft: string;
  onChangeRationale: (val: string) => void;
  onSaveEvidenceRevision: () => void;
  nextRevision: number;
  submitting: boolean;
  readOnly: boolean;
}) {
  return (
    <div data-testid="review-tab-panel-evidence" className="space-y-4 text-sm leading-relaxed [&_select]:max-w-full">
      {/* Frozen Evidence Anchors */}
      <section className="space-y-2">
        <div className="flex items-center gap-1.5 font-semibold">
          <Link2 className="h-3.5 w-3.5 text-[var(--accent)]" />
          <span>冻结证据锚点 ({evidenceItems.length} 条锚点 / {evidenceRefs.length} 条引用)</span>
        </div>
        {evidenceItems.length === 0 && evidenceRefs.length === 0 ? (
          <p className="text-[11px] text-[var(--muted)]">暂无附加证据锚点。</p>
        ) : (
          <div className="space-y-2">
            {evidenceItems.map((ev, idx) => (
              <FrozenEvidence key={String(ev.evidence_id ?? idx)} item={ev}
                testId={`evidence-anchor-${String(ev.evidence_id ?? idx)}`} />
            ))}
            {evidenceRefs.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {evidenceRefs.map((ref) => (
                  <span
                    key={ref}
                    className="rounded-md bg-[var(--rail)] px-2 py-0.5 font-mono text-[11px] text-[var(--muted)]"
                  >
                    {ref}
                  </span>
                ))}
              </div>
            )}
          </div>
        )}
      </section>

      {/* Side-by-Side Conflicts */}
      {conflicts.length > 0 && (
        <div
          data-testid="distill-conflicts-section"
          className="space-y-2.5 wb-note wb-note-amber p-3"
        >
          <div className="flex items-center gap-1.5 font-semibold text-[var(--warning)]">
            <AlertTriangle className="h-4 w-4" />
            <span>同范围冲突并列裁决（解决全部冲突后方可批准）</span>
          </div>
          {conflicts.map((cnf, idx) => {
            const cid = String(cnf.conflict_id ?? `cnf_${idx}`);
            const resolved =
              cnf.status === 'resolved' && String(cnf.resolution_rationale ?? '').trim() !== '';
            return (
              <div
                key={cid}
                data-testid={`conflict-card-${cid}`}
                className="space-y-2.5 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold">
                    {cnf.target_ref || `冲突 ${idx + 1}`} · 范围：{cnf.scope || '通用'} · 时间：
                    {cnf.effective_window || '同一时期'}
                  </span>
                  <span
                    data-testid={`conflict-status-${cid}`}
                    className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                      resolved
                        ? 'bg-[var(--tint)] text-[var(--accent)]'
                        : 'bg-[var(--rose)] text-[var(--danger)]'
                    }`}
                  >
                    {resolved ? '已裁决' : '未裁决（阻塞批准）'}
                  </span>
                </div>

                <div className="grid gap-2.5 min-[721px]:grid-cols-2">
                  {[
                    { label: '来源 A', side: cnf.side_a },
                    { label: '来源 B', side: cnf.side_b },
                  ].map(({ label, side }) => (
                    <div
                      key={label}
                      className="min-w-0 space-y-2 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-3"
                    >
                      <div className="text-xs text-[var(--sub)]">
                        <strong className="text-[var(--ink)]">{label}</strong> · {side?.source_ref || side?.doc_id || '未注明'}
                        {side?.version_id ? `@${side.version_id}` : ''}
                        {side?.lines ? ` (${side.lines})` : ''}
                      </div>
                      <ReviewMarkdownView compact text={side?.claim ?? ''} />
                      <div className="text-[11px] text-[var(--muted)]">
                        适用范围：{side?.scope || '-'} · 有效期：{side?.effective_window || '-'}
                      </div>
                    </div>
                  ))}
                </div>

                {!readOnly && (
                  <div className="flex flex-wrap items-center gap-2">
                    <input
                      data-testid={`input-conflict-rationale-${cid}`}
                      value={cnf.resolution_rationale ?? ''}
                      onChange={(e) =>
                        onChangeConflict(cid, {
                          resolution_rationale: e.target.value,
                        })
                      }
                      placeholder="填写人工裁决依据（例如采纳财务口径并限定适用范围）"
                      className="min-w-0 flex-[1_1_14rem] rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
                    />
                    <select
                      aria-label={`冲突 ${idx + 1} 的裁决状态`}
                      data-testid={`select-conflict-status-${cid}`}
                      value={cnf.status ?? 'open'}
                      onChange={(e) => onChangeConflict(cid, { status: e.target.value })}
                      className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
                    >
                      <option value="open">未裁决</option>
                      <option value="resolved">已裁决</option>
                    </select>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Required Pending Verification Items */}
      {pendingItems.length > 0 && (
        <div
          data-testid="distill-pending-items-section"
          className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3"
        >
          <h4 className="text-base font-semibold">{pendingItems.some(item => item.status === 'QUARANTINED') ? '待核验项与隔离来源' : '待核验必要项（任一阻塞状态禁止批准）'}</h4>
          {pendingItems.map((item, idx) => {
            const iid = String(item.item_id ?? `pnd_${idx}`);
            const status = item.status ?? 'UNRESOLVED';
            const st = Object.hasOwn(PENDING_STATUS_META, status)
              ? PENDING_STATUS_META[status as keyof typeof PENDING_STATUS_META]
              : { label: '状态待确认', hint: '请核对来源后再处理。', tone: 'neutral' as const };
            return (
              <div
                key={iid}
                data-testid={`pending-item-${iid}`}
                className="space-y-1.5 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-medium">
                    {item.target_ref ? `[${item.target_ref}] ` : ''}
                    {item.description}
                  </span>
                  <StatusBadge tone={st.tone}>{st.label}</StatusBadge>
                </div>
                <p className="text-[11px] text-[var(--muted)]">下一步：{st.hint}</p>
                {!readOnly && item.status !== 'QUARANTINED' && (
                  <div className="flex flex-wrap items-center gap-2">
                    <input
                      data-testid={`input-pending-note-${iid}`}
                      value={item.resolution_note ?? ''}
                      onChange={(e) =>
                        onChangePendingItem(iid, { resolution_note: e.target.value })
                      }
                      placeholder="核对备注"
                      className="min-w-0 flex-[1_1_11rem] rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[12px]"
                    />
                    <select
                      aria-label={`核验项 ${idx + 1} 的状态`}
                      data-testid={`select-pending-status-${iid}`}
                      value={item.status ?? 'UNRESOLVED'}
                      onChange={(e) => onChangePendingItem(iid, { status: e.target.value })}
                      className="rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1 text-[12px]"
                    >
                      {(['UNRESOLVED', 'CONFLICTED', 'BUDGET_EXHAUSTED', 'SOURCE_UNAVAILABLE', 'RESOLVED'] as const).map(value => (
                        <option key={value} value={value}>{PENDING_STATUS_META[value].label}</option>
                      ))}
                    </select>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Alignment Ambiguities */}
      {ambiguities.length > 0 && (
        <div
          data-testid="distill-ambiguity-box"
          className="space-y-2 wb-note wb-note-amber p-3 text-[12px]"
        >
          <div className="flex items-center gap-1.5 font-semibold text-[var(--warning)]">
            <AlertTriangle className="h-4 w-4" />
            <span>对齐歧义澄清（存在未澄清多候选时禁止批准）</span>
          </div>
          {ambiguities.map((amb) => {
            const itemId = String(amb.item_id ?? '');
            const candidates = Array.isArray(amb.candidates) ? amb.candidates.map(String) : [];
            const selectedVal =
              clarificationDraft[itemId] ??
              (typeof amb.selected_candidate === 'string' ? amb.selected_candidate : '');
            return (
              <div
                key={itemId}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-2"
              >
                <span className="font-mono">
                  {String(amb.old_field ?? itemId)} ({itemId})
                </span>
                <select
                  data-testid={`clarify-select-${itemId}`}
                  disabled={readOnly}
                  value={selectedVal}
                  onChange={(e) => onChangeClarification(itemId, e.target.value)}
                  className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2 py-1 font-mono text-[12px]"
                >
                  <option value="">-- 请选择唯一候选字段 --</option>
                  {candidates.map((cand) => (
                    <option key={cand} value={cand}>
                      {cand}
                    </option>
                  ))}
                </select>
              </div>
            );
          })}
        </div>
      )}

      {!readOnly && (
        <div className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
          <label className="block text-[12px]">
            <span className="font-medium text-[var(--muted)]">
              证据采信与审校结论依据（仅更新证据/裁决亦会生成新修订）
            </span>
            <input
              data-testid="input-evidence-rationale"
              value={rationaleDraft}
              onChange={(e) => onChangeRationale(e.target.value)}
              placeholder="记录本次采信证据或裁决理由…"
              className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
            />
          </label>
          <div className="flex justify-end">
            <button
              type="button"
              disabled={submitting}
              data-testid="btn-save-evidence-revision"
              onClick={onSaveEvidenceRevision}
              className="wb-btn wb-btn-primary whitespace-normal"
            >
              <CheckCircle2 className="h-3.5 w-3.5" />
              <span>保存证据与裁决为第 {nextRevision} 次修订</span>
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

export function ImpactHistoryTab({
  detail,
  activeView,
  impactOnly,
}: {
  impactOnly?: boolean;
  detail: DistillationProposalDetail;
  activeView: DistillationProposalDetail | DistillationRevisionDetail;
}) {
  const impact = activeView.impact_summary ?? {};
  const reverseDeps = Array.isArray(impact.reverse_dependencies)
    ? (impact.reverse_dependencies as Array<Record<string, unknown>>)
    : [];
  const uneditedFiles = Array.isArray(impact.unedited_checked_files)
    ? (impact.unedited_checked_files as string[])
    : [];
  const fieldPairs = activeView.field_pairs ?? [];

  return (
    <div data-testid="review-tab-panel-impact" className="space-y-4 text-sm leading-relaxed">
      {reverseDeps.length > 0 && (
        <div data-testid="distill-reverse-deps" className="space-y-1.5">
          <h4 className="text-base font-semibold">反向引用影响清单 ({reverseDeps.length} 项)</h4>
          <div className="overflow-x-auto rounded-lg border border-[var(--line)] bg-[var(--sheet)]">
            <table className="w-full text-left text-[12px]">
              <thead className="border-b border-[var(--line)] text-[var(--muted)]">
                <tr>
                  <th className="px-2.5 py-1.5">变更来源</th>
                  <th className="px-2.5 py-1.5">受影响下游</th>
                  <th className="px-2.5 py-1.5">所在文件</th>
                  <th className="px-2.5 py-1.5">关系</th>
                </tr>
              </thead>
              <tbody>
                {reverseDeps.map((dep, idx) => (
                  <tr key={idx} className="border-t border-[var(--line)] font-mono">
                    <td className="px-2.5 py-1.5">{String(dep.source_ref ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(dep.dependent_ref ?? dep.ref ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(dep.dependent_file_path ?? dep.file_path ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(dep.relationship ?? dep.relation ?? '')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {uneditedFiles.length > 0 && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
          <span className="text-[var(--muted)]">已同步重验的未改动下游文件：</span>
          <span className="font-mono">{uneditedFiles.join(', ')}</span>
        </div>
      )}

      {fieldPairs.length > 0 && (
        <div data-testid="distill-field-pairs" className="space-y-1.5">
          <div className="flex items-center gap-1.5 text-[12px] font-semibold">
            <GitCompareArrows className="h-3.5 w-3.5 text-[var(--accent)]" />
            <span>新旧字段对照</span>
          </div>
          <div className="overflow-x-auto rounded-lg border border-[var(--line)] bg-[var(--sheet)]">
            <table className="w-full text-left text-[12px]">
              <thead className="border-b border-[var(--line)] text-[var(--muted)]">
                <tr>
                  <th className="px-2.5 py-1.5">旧字段</th>
                  <th className="px-2.5 py-1.5">新字段</th>
                  <th className="px-2.5 py-1.5">目标资产</th>
                  <th className="px-2.5 py-1.5">状态</th>
                </tr>
              </thead>
              <tbody>
                {fieldPairs.map((fp, idx) => (
                  <tr key={idx} className="border-t border-[var(--line)] font-mono">
                    <td className="px-2.5 py-1.5">{String(fp.old_field ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(fp.new_field ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(fp.target_asset ?? '')}</td>
                    <td className="px-2.5 py-1.5">{labelOf({ matched: '已匹配', ambiguous: '待澄清' }, fp.status, String(fp.status ?? ''))}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {!impactOnly && <DecisionHistory detail={detail} />}
    </div>
  );
}

export function DecisionHistory({detail}: {detail: DistillationProposalDetail}) {
  return <div className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3" data-testid="distill-history">
        <div className="mb-1.5 flex items-center gap-1.5 font-semibold">
          <History className="h-3.5 w-3.5 text-[var(--accent)]" />
          <span>
            审校决策台账 ({detail.revisions.length} 版本 / {detail.decisions.length} 决策)
          </span>
        </div>
        <div className="space-y-3 text-[13px] text-[var(--sub)]">
          {detail.decisions.length === 0 ? <p>尚无批准、驳回或重开记录。</p> : detail.decisions.map(dec => (
            <div key={dec.decision_id} className="border-l-2 border-[var(--line)] pl-3">
              <div className="flex flex-wrap items-center gap-2">
                <strong className="text-[var(--ink)]">{labelOf({ approve: '批准', reject: '驳回', reopen: '重开' }, dec.action, '其他操作')}</strong>
                <span>第 {dec.revision} 次修订 · {dec.reviewer_username}</span>
                <time dateTime={dec.created_at}>{formatShortTime(dec.created_at)}</time>
              </div>
              {dec.comment && <p className="mt-1 whitespace-pre-wrap text-[var(--ink)]">{dec.comment}</p>}
            </div>
          ))}
        </div>
      </div>;
}
