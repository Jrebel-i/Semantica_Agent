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

export interface ConflictRecord {
  conflict_id?: string;
  target_ref?: string;
  scope?: string;
  effective_window?: string;
  side_a?: {
    source_ref?: string;
    doc_id?: string | null;
    version_id?: string | null;
    lines?: string | null;
    claim?: string;
    scope?: string;
    effective_window?: string;
  };
  side_b?: {
    source_ref?: string;
    doc_id?: string | null;
    version_id?: string | null;
    lines?: string | null;
    claim?: string;
    scope?: string;
    effective_window?: string;
  };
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
      message: '存在未裁决或缺少裁决理由的证据冲突，请先在「证据」页签完成裁决。',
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
    evidenceRequiredSources.has(detail.source) &&
    (detail.evidence_refs ?? []).length === 0 &&
    (detail.evidence_items ?? []).length === 0
  ) {
    return {
      blocked: true,
      code: 'DISTILL_EVIDENCE_REQUIRED',
      message: '自动生成的沉淀提案必须具备可追溯原文或日志证据后方可批准。',
    };
  }
  if (detail.blocking_count > 0) return {
    blocked:true, code:'DISTILL_BLOCKING_ITEMS_UNRESOLVED', message:'存在未决事项，请核对本次修订的证据与影响范围。',
  };
  return { blocked: false, code: '', message: '' };
}

const PENDING_STATUS_HINT: Record<string, { label: string; hint: string; cls: string }> = {
  RESOLVED: {
    label: '已解决 (RESOLVED)',
    hint: '已核对原文或绑定证明',
    cls: 'bg-[var(--tint)] text-[var(--accent)]',
  },
  CONFLICTED: {
    label: '存在冲突 (CONFLICTED)',
    hint: '同范围证据矛盾，请在冲突区并列核对后裁决',
    cls: 'bg-red-500/15 text-red-800 dark:text-red-200',
  },
  UNRESOLVED: {
    label: '待补充 (UNRESOLVED)',
    hint: '当前检查范围内尚缺依据，请补充证据或人工说明',
    cls: 'bg-amber-500/15 text-amber-900 dark:text-amber-200',
  },
  BUDGET_EXHAUSTED: {
    label: '预算耗尽 (BUDGET_EXHAUSTED)',
    hint: '后台检索达到轮次/时间上限，可缩小范围重试或人工核对',
    cls: 'bg-amber-500/15 text-amber-900 dark:text-amber-200',
  },
  QUARANTINED: {
    label: '已隔离',
    hint: '该来源未入稿。核对隔离清单后可人工批准已核验内容。',
    cls: 'bg-amber-500/15 text-amber-900',
  },
  SOURCE_UNAVAILABLE: {
    label: '来源不可用 (SOURCE_UNAVAILABLE)',
    hint: '关联版本、索引或权限暂不可用，请修复来源后重试',
    cls: 'bg-red-500/15 text-red-800 dark:text-red-200',
  },
};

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
}) {
  const isHistorical = 'revision_id' in activeView;
  const displayRevision = isHistorical ? activeView.revision : detail.current_revision;
  const gate = detectBlockingGate(detail);

  return (
    <div data-testid="review-tab-panel-overview" className="space-y-4 text-sm leading-relaxed">
      <h4 className="text-base font-semibold">修订概览</h4>
      {isHistorical && (
        <div
          data-testid="historical-revision-banner"
          className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-amber-900 dark:text-amber-200"
        >
          <span>
            正在只读回溯历史版本 <strong className="font-mono">rev {displayRevision}</strong>（展示该版冻结的证据与基线）
          </span>
          <button
            type="button"
            data-testid="btn-return-current-revision"
            onClick={onReturnToCurrent}
            className="rounded-lg border border-amber-500/40 bg-[var(--sheet)] px-2.5 py-1 text-[11px] font-medium hover:bg-[var(--hover)]"
          >
            返回最新修订 rev {detail.current_revision}
          </button>
        </div>
      )}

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
                整份修订存在阻塞项（{detail.blocking_count ?? 1} 项），暂不可批准
              </div>
              <p className="mt-1 text-[13px] text-[var(--sub)]">{gate.message}</p>
            </div>
          </div>
          <button
            type="button"
            data-testid="btn-jump-to-blockers"
            onClick={onJumpToBlockers}
            className="rounded-lg border border-amber-500/40 bg-[var(--sheet)] px-2.5 py-1 text-[11px] font-medium hover:bg-[var(--hover)]"
          >
            定位阻塞项
          </button>
        </div>
        </Notice>
      )}

      <div className="grid gap-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4 text-[13px] sm:grid-cols-2">
        <div className="space-y-0.5">
          <div className="text-[11px] text-[var(--muted)]">整树 C 基准 (base_c_commit)</div>
          <div data-testid="frozen-base-c-commit" className="font-mono text-xs text-[var(--ink)]">
            {activeView.base_c_commit ?? '未冻结'}
          </div>
        </div>
        <div className="space-y-0.5">
          <div className="text-[11px] text-[var(--muted)]">清单版本与摘要</div>
          <div className="font-mono text-xs text-[var(--ink)]">
            {activeView.manifest_version ?? 'v1'} · {activeView.manifest_sha256.slice(0, 14)}…
          </div>
        </div>
        <div className="space-y-0.5">
          <div className="text-[11px] text-[var(--muted)]">A 区冻结快照</div>
          <div data-testid="frozen-a-snapshot" className="font-mono text-xs text-[var(--ink)]">
            {activeView.a_snapshot_ref ?? 'a_snap_empty'}
          </div>
        </div>
        {!isKnowledgeOnly && (
          <div className="space-y-0.5">
            <div className="text-[11px] text-[var(--muted)]">B 区冻结快照</div>
            <div data-testid="frozen-b-snapshot" className="font-mono text-xs text-[var(--ink)]">
              {activeView.b_snapshot_ref ?? 'b_snap_empty'}
            </div>
          </div>
        )}
        <div className="space-y-0.5 sm:col-span-2">
          <div className="text-[11px] text-[var(--muted)]">证据摘要 (evidence_sha256)</div>
          <div data-testid="frozen-evidence-sha" className="font-mono text-xs text-[var(--ink)]">
            {activeView.evidence_sha256 ? `${activeView.evidence_sha256.slice(0, 20)}…` : '待补全'}
          </div>
        </div>
      </div>

      {detail.affected_metrics.length > 0 && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
          <span className="font-medium text-[var(--muted)]">受影响指标：</span>
          <span className="font-mono">{detail.affected_metrics.join(', ')}</span>
        </div>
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
              <div className="min-w-0 flex-1 space-y-2">
                <div className="flex flex-wrap items-center gap-2 font-semibold text-[var(--ink)]">
                  <span>Git 原子提交与构建状态</span>
                  <span data-testid="commit-status-value" className="font-mono">
                    <StatusBadge tone={detail.commit_status === 'committed' ? 'green' : detail.commit_status === 'conflict' ? 'danger' : 'amber'}>
                      {detail.commit_status ?? 'not_committed'}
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
                        : '已批准并冻结清单，待提交至 Git。'}
                </Notice>
              </div>
              <div className="flex flex-wrap gap-2">
                {detail.status === 'approved' &&
                  detail.commit_status !== 'committed' &&
                  detail.commit_status !== 'needs_reconcile' &&
                  onCommitApproved && (
                    <button
                      type="button"
                      disabled={submitting}
                      data-testid="btn-commit-approved-revision"
                      onClick={onCommitApproved}
                      className="rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50"
                    >
                      原子提交至 Git
                    </button>
                  )}
                {(detail.commit_status === 'needs_reconcile' ||
                  detail.commit_status === 'failed') &&
                  onReconcileCommit && (
                    <button
                      type="button"
                      disabled={submitting}
                      data-testid="btn-reconcile-commit"
                      onClick={onReconcileCommit}
                      className="rounded-[9px] border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-[12px] font-medium text-amber-900 hover:bg-amber-500/20 disabled:opacity-50 dark:text-amber-200"
                    >
                      核验 Git 并恢复补记
                    </button>
                  )}
              </div>
            </div>

            {(detail.committed_sha || detail.build_job_id) && (
              <div className="flex flex-wrap gap-4 font-mono text-[11px] text-[var(--muted)]">
                {detail.committed_sha && (
                  <span>
                    commit_sha:{' '}
                    <strong data-testid="committed-git-sha" className="text-[var(--ink)]">
                      {detail.committed_sha}
                    </strong>
                  </span>
                )}
                {detail.build_job_id && (
                  <span>
                    build_job_id:{' '}
                    <strong data-testid="commit-build-job-id" className="text-[var(--ink)]">
                      {detail.build_job_id}
                    </strong>
                  </span>
                )}
              </div>
            )}

            {detail.commit_status === 'conflict' && (
              <div
                data-testid="commit-conflict-banner"
                className="space-y-1.5 rounded-lg border border-red-500/40 bg-red-500/10 p-2.5 text-[11px] text-red-900 dark:text-red-200"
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
                    className="rounded-md border border-red-500/40 bg-[var(--sheet)] px-2.5 py-1 text-[11px] font-medium hover:bg-[var(--hover)]"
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
            const selectedRev = 'revision_id' in activeView ? activeView.revision : detail.current_revision;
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
                className={`rounded-lg border px-2.5 py-1 font-mono text-[11px] ${
                  selectedRev === r.revision
                    ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                    : 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)] hover:bg-[var(--hover)]'
                }`}
              >
                rev {r.revision} · {r.summary_note || 'revision'}
              </button>
            );
          })}
        </div>
      </div>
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
              className={`rounded-lg border px-2.5 py-1 font-mono text-[11px] ${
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
            className={`rounded-md px-2 py-1 ${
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
            className={`rounded-md px-2 py-1 ${
              editMode === 'form' ? 'bg-[var(--tint)] font-semibold' : ''
            }`}
          >
            表单视图
          </button>
        </div>
      </div>

      {activeFile && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[11px] text-[var(--muted)]">
            <span>
              {evidenceOnly ? '仅证据修订 · 文件内容未变' :
                `层级 ${activeFile.layer} · 操作 ${activeFile.operation} · 基准 ${activeFile.base_commit ?? '新增'}`}
            </span>
            <span>content_sha={activeFile.content_sha256.slice(0, 12)}…</span>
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
            <div className="grid gap-2.5 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 sm:grid-cols-2">
              <label className="text-[12px]">
                <span className="text-[var(--muted)]">首项显示名称 (display_name)</span>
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
                <span className="text-[var(--muted)]">首项业务描述 (description)</span>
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
              <span>结构化差异预览 (Unified Diff)</span>
            </h4>
            <pre
              data-testid="distill-file-diff"
              tabIndex={0}
              className="max-h-[50vh] overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--rail)] py-3 font-mono text-[13px] leading-6"
            >
              {activeFile.diff_text.split(/(?<=\n)/).map((line, i) => (
                <span key={i} className={`block px-4 ${line.startsWith('+') ? 'bg-[var(--tint)] text-[var(--accent)]' : line.startsWith('-') ? 'bg-[var(--rose)] text-[var(--danger)]' : ''}`}>{line}</span>
              ))}
            </pre>
          </div>}
        </div>
      )}

      {!readOnly && (
        <div className="flex flex-wrap items-center gap-2">
          <input
            data-testid="input-distill-summary-note"
            value={summaryNote}
            onChange={(e) => onChangeSummaryNote(e.target.value)}
            placeholder="修订说明（保存新 revision 时记录）"
            className="min-w-[220px] flex-1 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[12px]"
          />
          <button
            type="button"
            disabled={submitting}
            data-testid="btn-distill-save-draft"
            onClick={onSaveDraft}
            className="rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)] disabled:opacity-50"
          >
            保存新修订 (rev {nextRevision})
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
    <div data-testid="review-tab-panel-evidence" className="space-y-4 text-sm leading-relaxed">
      {/* Frozen Evidence Anchors */}
      <div className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
        <div className="flex items-center gap-1.5 font-semibold">
          <Link2 className="h-3.5 w-3.5 text-[var(--accent)]" />
          <span>冻结证据锚点 ({evidenceItems.length} 条锚点 / {evidenceRefs.length} 条引用)</span>
        </div>
        {evidenceItems.length === 0 && evidenceRefs.length === 0 ? (
          <p className="text-[11px] text-[var(--muted)]">暂无附加证据锚点。</p>
        ) : (
          <div className="space-y-2">
            {evidenceItems.map((ev, idx) => (
              <div
                key={String(ev.evidence_id ?? idx)}
                data-testid={`evidence-anchor-${String(ev.evidence_id ?? idx)}`}
                className="space-y-1 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[11px]">
                  <span className="font-semibold text-[var(--ink)]">
                    {String(ev.doc_id ?? ev.source_type ?? 'source')}
                    {ev.version_id ? `@${String(ev.version_id)}` : ''}
                    {ev.start_line ? ` L${String(ev.start_line)}-${String(ev.end_line ?? ev.start_line)}` : ''}
                  </span>
                  <span className="text-[var(--muted)]">
                    {ev.scope ? `范围: ${String(ev.scope)}` : ''}
                    {ev.effective_from || ev.effective_to
                      ? ` · 有效期: ${String(ev.effective_from ?? '?')}~${String(ev.effective_to ?? '长期')}`
                      : ''}
                  </span>
                </div>
                {typeof ev.excerpt === 'string' && ev.excerpt.length > 0 && (
                  <p className="text-[12px] text-[var(--ink)]">{ev.excerpt}</p>
                )}
              </div>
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
      </div>

      {/* Side-by-Side Conflicts */}
      {conflicts.length > 0 && (
        <div
          data-testid="distill-conflicts-section"
          className="space-y-2.5 rounded-xl border border-red-500/30 bg-red-500/5 p-3"
        >
          <div className="flex items-center gap-1.5 font-semibold text-red-900 dark:text-red-200">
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
                  <span className="font-mono font-semibold">
                    {cnf.target_ref || cid} · 范围：{cnf.scope || '通用'} · 时间：
                    {cnf.effective_window || '同一时期'}
                  </span>
                  <span
                    data-testid={`conflict-status-${cid}`}
                    className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                      resolved
                        ? 'bg-[var(--tint)] text-[var(--accent)]'
                        : 'bg-red-500/15 text-red-800 dark:text-red-200'
                    }`}
                  >
                    {resolved ? '已裁决' : '未裁决（阻塞批准）'}
                  </span>
                </div>

                <div className="grid gap-2.5 md:grid-cols-2">
                  {[
                    { label: '来源 A', side: cnf.side_a },
                    { label: '来源 B', side: cnf.side_b },
                  ].map(({ label, side }) => (
                    <div
                      key={label}
                      className="space-y-1 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2.5"
                    >
                      <div className="font-mono text-[11px] text-[var(--muted)]">
                        {label} · {side?.source_ref ?? ''}
                        {side?.version_id ? `@${side.version_id}` : ''}
                        {side?.lines ? ` (${side.lines})` : ''}
                      </div>
                      <p className="text-[12px] text-[var(--ink)]">{side?.claim ?? ''}</p>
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
                      placeholder="填写人工裁决依据（例如采纳财务口径并限定 scope）"
                      className="min-w-[220px] flex-1 rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
                    />
                    <select
                      data-testid={`select-conflict-status-${cid}`}
                      value={cnf.status ?? 'open'}
                      onChange={(e) => onChangeConflict(cid, { status: e.target.value })}
                      className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
                    >
                      <option value="open">未裁决 (open)</option>
                      <option value="resolved">已裁决 (resolved)</option>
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
            const st = PENDING_STATUS_HINT[String(item.status ?? 'UNRESOLVED')] ?? {
              label: String(item.status ?? 'UNRESOLVED'),
              hint: '需人工核对后标记为 RESOLVED',
              cls: 'bg-amber-500/15 text-amber-900',
            };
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
                  <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${st.cls}`}>
                    {st.label}
                  </span>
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
                      className="min-w-[180px] flex-1 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[12px]"
                    />
                    <select
                      data-testid={`select-pending-status-${iid}`}
                      value={item.status ?? 'UNRESOLVED'}
                      onChange={(e) => onChangePendingItem(iid, { status: e.target.value })}
                      className="rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2 py-1 text-[12px]"
                    >
                      <option value="UNRESOLVED">UNRESOLVED</option>
                      <option value="CONFLICTED">CONFLICTED</option>
                      <option value="BUDGET_EXHAUSTED">BUDGET_EXHAUSTED</option>
                      <option value="SOURCE_UNAVAILABLE">SOURCE_UNAVAILABLE</option>
                      <option value="RESOLVED">RESOLVED</option>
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
          className="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-[12px]"
        >
          <div className="flex items-center gap-1.5 font-semibold text-amber-900 dark:text-amber-200">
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
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/30 bg-[var(--sheet)] px-2.5 py-2"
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
              className="inline-flex items-center gap-1 rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50"
            >
              <CheckCircle2 className="h-3.5 w-3.5" />
              <span>保存证据与裁决为 rev {nextRevision}</span>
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
}: {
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
                    <td className="px-2.5 py-1.5">{String(dep.dependent_ref ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(dep.dependent_file_path ?? '')}</td>
                    <td className="px-2.5 py-1.5">{String(dep.relationship ?? '')}</td>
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
            <span>新旧字段对照 (Field Pairs)</span>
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
                    <td className="px-2.5 py-1.5">{String(fp.status ?? '')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3" data-testid="distill-history">
        <div className="mb-1.5 flex items-center gap-1.5 font-semibold">
          <History className="h-3.5 w-3.5 text-[var(--accent)]" />
          <span>
            审校决策台账 ({detail.revisions.length} 版本 / {detail.decisions.length} 决策)
          </span>
        </div>
        <div className="space-y-1 font-mono text-[11px] text-[var(--muted)]">
          {detail.decisions.length === 0 ? (
            <div>尚无批准、驳回或重开记录。</div>
          ) : (
            detail.decisions.map((dec) => (
              <div key={dec.decision_id}>
                [{dec.created_at}] rev {dec.revision} · {dec.action} by {dec.reviewer_username}
                {dec.comment ? ` — ${dec.comment}` : ''}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
