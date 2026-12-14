import { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  FileCode2,
  GitCompareArrows,
  History,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  XCircle,
} from 'lucide-react';
import type { components } from '../api/schema.generated';
import type { ApiResult } from '../lib/apiClient';
import {
  createDistillationProposal,
  decideDistillationItem,
  getDistillationItem,
  listDistillationItems,
  patchDistillationDraft,
  reopenDistillationItem,
  type DistillationProposalDetail,
  type DistillationProposalSummary,
} from '../lib/distillationApi';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView, type RequestViewState } from './RequestStateView';

type ProjectItem = components['schemas']['ProjectItem'];
type ErrorBannerState = Extract<RequestViewState, { kind: 'error' | 'forbidden' }>;

function toErrorState(res: ApiResult<unknown>): ErrorBannerState {
  if (res.kind === 'forbidden' || res.httpStatus === 403) {
    return {
      kind: 'forbidden',
      code: res.code,
      message: res.message,
      requestId: res.requestId,
    };
  }
  return {
    kind: 'error',
    code: res.code,
    message: res.message,
    requestId: res.requestId,
  };
}

interface DistillationReviewPanelProps {
  project: ProjectItem;
  subView: string | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const SOURCE_LABELS: Record<string, string> = {
  manual: '手工变更',
  b_zone_alignment: 'B 区对齐',
  conversation: '对话沉淀',
  coldstart: '冷启动',
  correction: '纠偏',
  gaps: '缺口',
};

const STATUS_LABELS: Record<string, string> = {
  pending_review: '待审校',
  approved: '已批准',
  rejected: '已驳回',
};

function defaultSourceForSubView(subView: string | null): string {
  if (subView === 'alignment') return 'b_zone_alignment';
  return '';
}

function getStructuredPrimaryFields(doc: Record<string, unknown>): {
  bucketKey: 'concepts' | 'datasets' | 'metrics' | null;
  displayName: string;
  description: string;
} {
  for (const key of ['concepts', 'datasets', 'metrics'] as const) {
    const arr = doc[key];
    if (Array.isArray(arr) && arr.length > 0 && typeof arr[0] === 'object' && arr[0] !== null) {
      const first = arr[0] as Record<string, unknown>;
      return {
        bucketKey: key,
        displayName: typeof first.display_name === 'string' ? first.display_name : '',
        description: typeof first.description === 'string' ? first.description : '',
      };
    }
  }
  return { bucketKey: null, displayName: '', description: '' };
}

export function DistillationReviewPanel({
  project,
  subView,
  onUnauthorized,
}: DistillationReviewPanelProps) {
  const [sourceFilter, setSourceFilter] = useState<string>(() => defaultSourceForSubView(subView));
  const [statusFilter, setStatusFilter] = useState<string>('');
  const [items, setItems] = useState<DistillationProposalSummary[]>([]);
  const [listLoading, setListLoading] = useState<boolean>(true);
  const [listError, setListError] = useState<ErrorBannerState | null>(null);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<DistillationProposalDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [actionError, setActionError] = useState<ErrorBannerState | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState<boolean>(false);

  const [selectedFileIndex, setSelectedFileIndex] = useState<number>(0);
  const [editMode, setEditMode] = useState<'yaml' | 'form'>('yaml');
  const [editedYamls, setEditedYamls] = useState<Record<string, string>>({});
  const [formDisplayName, setFormDisplayName] = useState<string>('');
  const [formDescription, setFormDescription] = useState<string>('');
  const [summaryNote, setSummaryNote] = useState<string>('');
  const [reviewComment, setReviewComment] = useState<string>('');
  const [clarificationDraft, setClarificationDraft] = useState<Record<string, string>>({});

  const [createOpen, setCreateOpen] = useState<boolean>(false);
  const [newSource, setNewSource] = useState<'manual' | 'b_zone_alignment'>('manual');
  const [newTitle, setNewTitle] = useState<string>('');
  const [newSummary, setNewSummary] = useState<string>('');
  const [newFilePath, setNewFilePath] = useState<string>('ontology/review_item.yaml');
  const [newOperation, setNewOperation] = useState<'create' | 'update'>('create');
  const [newYaml, setNewYaml] = useState<string>(
    [
      'layer: ontology',
      'template_version: 3',
      'concepts:',
      '  - ref: concept:demo__region',
      '    concept_type: ValueType',
      '    display_name: 销售区域',
      '    description: 待审校示例概念',
      '    extends: String',
      '    origin: manual',
    ].join('\n'),
  );
  const [newOldField, setNewOldField] = useState<string>('');
  const [newNewField, setNewNewField] = useState<string>('');

  useEffect(() => {
    setSourceFilter(defaultSourceForSubView(subView));
  }, [subView]);

  const syncDraftBuffers = useCallback((loaded: DistillationProposalDetail) => {
    const yamlMap: Record<string, string> = {};
    for (const f of loaded.files) {
      yamlMap[f.file_path] = f.yaml_content;
    }
    setEditedYamls(yamlMap);
    setSelectedFileIndex(0);
    setSummaryNote('');
    setClarificationDraft(loaded.clarifications ?? {});
    const firstFile = loaded.files[0];
    if (firstFile) {
      const fields = getStructuredPrimaryFields(firstFile.structured_doc);
      setFormDisplayName(fields.displayName);
      setFormDescription(fields.description);
    }
  }, []);

  const loadQueue = useCallback(
    async (preferProposalId?: string | null) => {
      setListLoading(true);
      setListError(null);
      const res = await listDistillationItems(project.project_id, {
        source: sourceFilter || undefined,
        status: statusFilter || undefined,
      });
      if (!res.ok || !res.data) {
        if (res.httpStatus === 401 && onUnauthorized) {
          onUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
        }
        setListError(toErrorState(res));
        setItems([]);
        setListLoading(false);
        return;
      }
      const nextItems = res.data.items ?? [];
      setItems(nextItems);
      setListLoading(false);

      const targetId =
        preferProposalId && nextItems.some((item) => item.proposal_id === preferProposalId)
          ? preferProposalId
          : selectedId && nextItems.some((item) => item.proposal_id === selectedId)
            ? selectedId
            : (nextItems[0]?.proposal_id ?? null);

      setSelectedId(targetId);
    },
    [onUnauthorized, project.project_id, selectedId, sourceFilter, statusFilter],
  );

  const loadDetail = useCallback(
    async (proposalId: string) => {
      setDetailLoading(true);
      setActionError(null);
      const res = await getDistillationItem(project.project_id, proposalId);
      setDetailLoading(false);
      if (!res.ok || !res.data) {
        if (res.httpStatus === 401 && onUnauthorized) {
          onUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
        }
        setActionError(toErrorState(res));
        return;
      }
      setDetail(res.data);
      syncDraftBuffers(res.data);
    },
    [onUnauthorized, project.project_id, syncDraftBuffers],
  );

  useEffect(() => {
    void loadQueue();
  }, [loadQueue]);

  useEffect(() => {
    if (selectedId) {
      void loadDetail(selectedId);
    } else {
      setDetail(null);
    }
  }, [selectedId, loadDetail]);

  const activeFile = detail?.files[selectedFileIndex] ?? detail?.files[0] ?? null;

  useEffect(() => {
    if (activeFile) {
      const fields = getStructuredPrimaryFields(activeFile.structured_doc);
      setFormDisplayName(fields.displayName);
      setFormDescription(fields.description);
    }
  }, [activeFile]);

  const handleSaveDraft = async () => {
    if (!detail) return;
    setSubmitting(true);
    setActionError(null);
    setActionNotice(null);

    const filePayloads = detail.files.map((f, idx) => {
      if (editMode === 'form' && idx === selectedFileIndex) {
        const cloned = structuredClone(f.structured_doc) as Record<string, unknown>;
        const primary = getStructuredPrimaryFields(cloned);
        if (primary.bucketKey && Array.isArray(cloned[primary.bucketKey])) {
          const list = cloned[primary.bucketKey] as Array<Record<string, unknown>>;
          if (list[0]) {
            list[0].display_name = formDisplayName;
            list[0].description = formDescription;
          }
        }
        return {
          file_path: f.file_path,
          operation: (f.operation === 'create' ? 'create' : 'update') as 'create' | 'update',
          structured_doc: cloned,
        };
      }
      return {
        file_path: f.file_path,
        operation: (f.operation === 'create' ? 'create' : 'update') as 'create' | 'update',
        yaml_content: editedYamls[f.file_path] ?? f.yaml_content,
      };
    });

    const cleanedClarifications = Object.fromEntries(
      Object.entries(clarificationDraft).filter(([, val]) => val.trim() !== ''),
    );

    const res = await patchDistillationDraft(project.project_id, detail.proposal_id, {
      expected_revision: detail.current_revision,
      summary_note: summaryNote || (editMode === 'form' ? 'Form revision update' : 'YAML revision update'),
      files: filePayloads,
      clarifications: cleanedClarifications,
    });
    setSubmitting(false);

    if (!res.ok || !res.data) {
      if (res.httpStatus === 401 && onUnauthorized) {
        onUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
      }
      setActionError(toErrorState(res));
      return;
    }
    setDetail(res.data);
    syncDraftBuffers(res.data);
    setActionNotice(`已保存 rev ${res.data.current_revision}（未执行任何 Git 写入）。`);
    await loadQueue(res.data.proposal_id);
  };

  const handleDecide = async (action: 'approve' | 'reject') => {
    if (!detail) return;
    setSubmitting(true);
    setActionError(null);
    setActionNotice(null);
    const res = await decideDistillationItem(project.project_id, detail.proposal_id, {
      action,
      expected_revision: detail.current_revision,
      expected_manifest_sha256: detail.manifest_sha256,
      comment: reviewComment.trim(),
    });
    setSubmitting(false);
    if (!res.ok || !res.data) {
      if (res.httpStatus === 401 && onUnauthorized) {
        onUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
      }
      setActionError(toErrorState(res));
      return;
    }
    setDetail(res.data);
    setReviewComment('');
    setActionNotice(
      action === 'approve'
        ? `已在 rev ${res.data.current_revision} 记录批准（不直接写入 Zone C 仓库）。`
        : `已在 rev ${res.data.current_revision} 记录驳回并保留全部证据与差异。`,
    );
    await loadQueue(res.data.proposal_id);
  };

  const handleReopen = async () => {
    if (!detail) return;
    setSubmitting(true);
    setActionError(null);
    setActionNotice(null);
    const res = await reopenDistillationItem(project.project_id, detail.proposal_id, {
      expected_revision: detail.current_revision,
      comment: reviewComment.trim() || '重开审校',
    });
    setSubmitting(false);
    if (!res.ok || !res.data) {
      if (res.httpStatus === 401 && onUnauthorized) {
        onUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
      }
      setActionError(toErrorState(res));
      return;
    }
    setDetail(res.data);
    syncDraftBuffers(res.data);
    setReviewComment('');
    setActionNotice(`已重开为 rev ${res.data.current_revision}（保留历史审校结论）。`);
    await loadQueue(res.data.proposal_id);
  };

  const handleCreateProposal = async () => {
    setSubmitting(true);
    setActionError(null);
    const fieldPairs =
      newOldField.trim() && newNewField.trim()
        ? [
            {
              old_field: newOldField.trim(),
              new_field: newNewField.trim(),
              target_asset: newFilePath.trim(),
              status: 'matched',
            },
          ]
        : [];
    const res = await createDistillationProposal(project.project_id, {
      source: newSource,
      title: newTitle.trim() || newFilePath.trim(),
      summary: newSummary.trim(),
      files: [
        {
          file_path: newFilePath.trim(),
          operation: newOperation,
          yaml_content: newYaml,
        },
      ],
      field_pairs: fieldPairs,
    });
    setSubmitting(false);
    if (!res.ok || !res.data) {
      if (res.httpStatus === 401 && onUnauthorized) {
        onUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
      }
      setActionError(toErrorState(res));
      return;
    }
    setCreateOpen(false);
    setNewTitle('');
    setNewSummary('');
    setDetail(res.data);
    syncDraftBuffers(res.data);
    setSelectedId(res.data.proposal_id);
    setActionNotice(`已登记审校提案 ${res.data.proposal_id}。`);
    await loadQueue(res.data.proposal_id);
  };

  return (
    <section
      data-testid="distillation-review-panel"
      className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <ShieldCheck className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="text-[16px] font-semibold">
              知识沉淀与手工变更审校队列 · {project.project_id}
            </h2>
          </div>
          <p className="mt-1 text-[12px] text-[var(--muted)]">
            S11 审校批准仅记录版本化签名与基线校验，不直接修改 Zone C 资产文件或执行 Git 提交。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid="btn-open-new-proposal"
            onClick={() => setCreateOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)]"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新建审校提案</span>
          </button>
          <button
            type="button"
            data-testid="btn-refresh-distill-queue"
            onClick={() => void loadQueue(selectedId)}
            className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>刷新</span>
          </button>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2 border-y border-[var(--line)] py-2.5 text-[12px]">
        <label className="flex items-center gap-1.5">
          <span className="text-[var(--muted)]">渠道</span>
          <select
            data-testid="select-distill-source-filter"
            value={sourceFilter}
            onChange={(e) => setSourceFilter(e.target.value)}
            className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2 py-1 text-[12px]"
          >
            <option value="">全部渠道</option>
            <option value="manual">手工变更 (manual)</option>
            {project.type !== 'knowledge_only' && (
              <option value="b_zone_alignment">B 区对齐 (b_zone_alignment)</option>
            )}
            <option value="conversation">对话沉淀</option>
            <option value="coldstart">冷启动</option>
            <option value="correction">纠偏</option>
            <option value="gaps">缺口</option>
          </select>
        </label>

        <label className="flex items-center gap-1.5">
          <span className="text-[var(--muted)]">状态</span>
          <select
            data-testid="select-distill-status-filter"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2 py-1 text-[12px]"
          >
            <option value="">全部状态</option>
            <option value="pending_review">待审校</option>
            <option value="approved">已批准</option>
            <option value="rejected">已驳回</option>
          </select>
        </label>
      </div>

      {listError ? (
        <RequestStateView
          state={
            listError.kind === 'error'
              ? { ...listError, onRetry: () => void loadQueue(selectedId) }
              : listError
          }
        />
      ) : (
        <div className="grid gap-4 lg:grid-cols-12">
          <div className="space-y-2 lg:col-span-4" data-testid="distill-queue-list">
            {listLoading ? (
              <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4 text-[13px] text-[var(--muted)]">
                正在加载审校队列…
              </div>
            ) : items.length === 0 ? (
              <div
                data-testid="distill-queue-empty"
                className="rounded-xl border border-dashed border-[var(--line)] bg-[var(--paper)] p-4 text-[13px] text-[var(--muted)]"
              >
                当前筛选条件下暂无审校记录。可在 Zone C 保存草案或点击“新建审校提案”。
              </div>
            ) : (
              items.map((item) => {
                const active = item.proposal_id === selectedId;
                return (
                  <button
                    key={item.proposal_id}
                    type="button"
                    data-testid={`distill-item-${item.proposal_id}`}
                    onClick={() => setSelectedId(item.proposal_id)}
                    className={`w-full rounded-xl border p-3 text-left transition-colors ${
                      active
                        ? 'border-[var(--accent)] bg-[var(--tint)]'
                        : 'border-[var(--line)] bg-[var(--paper)] hover:bg-[var(--hover)]'
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className="text-[13px] font-semibold text-[var(--ink)]">
                        {item.title}
                      </span>
                      <span
                        data-testid={`distill-status-${item.proposal_id}`}
                        className="shrink-0 rounded-full border border-[var(--line)] bg-[var(--sheet)] px-2 py-0.5 text-[11px] font-medium"
                      >
                        {STATUS_LABELS[item.status] ?? item.status}
                      </span>
                    </div>
                    <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--muted)]">
                      <span className="rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono">
                        {SOURCE_LABELS[item.source] ?? item.source}
                      </span>
                      <span className="font-mono">rev {item.current_revision}</span>
                      <span>{item.file_count} 文件</span>
                      {item.unresolved_ambiguities_count > 0 && (
                        <span className="rounded bg-amber-500/20 px-1.5 py-0.5 font-medium text-amber-800 dark:text-amber-200">
                          {item.unresolved_ambiguities_count} 项待澄清
                        </span>
                      )}
                    </div>
                  </button>
                );
              })
            )}
          </div>

          <div className="lg:col-span-8" data-testid="distill-detail-panel">
            {actionNotice && (
              <div
                data-testid="distill-action-notice"
                className="mb-3 flex items-center gap-2 rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-[12px] text-emerald-900 dark:text-emerald-200"
              >
                <CheckCircle2 className="h-4 w-4 shrink-0" />
                <span>{actionNotice}</span>
              </div>
            )}

            {actionError && (
              <div
                data-testid="distill-action-error"
                role="alert"
                className="mb-3 rounded-xl border border-red-500/40 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
              >
                <span className="font-mono font-semibold">{actionError.code}</span>:{' '}
                {actionError.message}
              </div>
            )}

            {detailLoading ? (
              <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-5 text-[13px] text-[var(--muted)]">
                正在读取修订明细与差异…
              </div>
            ) : !detail ? (
              <div className="rounded-xl border border-dashed border-[var(--line)] bg-[var(--paper)] p-5 text-[13px] text-[var(--muted)]">
                请从左侧选择一条审校提案查看多文件 Manifest、差异与决定历史。
              </div>
            ) : (
              <div className="space-y-4 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4">
                <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--line)] pb-3">
                  <div>
                    <h3 className="text-[15px] font-semibold">{detail.title}</h3>
                    <p className="mt-1 text-[12px] text-[var(--muted)]">
                      ID: <span className="font-mono">{detail.proposal_id}</span> · 渠道：
                      <span className="font-mono">{detail.source}</span> · 修订：
                      <span data-testid="detail-current-revision" className="font-mono font-semibold">
                        rev {detail.current_revision}
                      </span>{' '}
                      · 状态：
                      <span data-testid="detail-status" className="font-semibold">
                        {detail.status}
                      </span>
                    </p>
                  </div>
                  <div className="text-right font-mono text-[11px] text-[var(--muted)]">
                    <div data-testid="detail-manifest-sha">
                      manifest: {detail.manifest_sha256.slice(0, 16)}…
                    </div>
                    <div>提交人：{detail.created_by_username}</div>
                  </div>
                </div>

                {detail.affected_metrics.length > 0 && (
                  <div className="text-[12px]">
                    <span className="font-medium text-[var(--muted)]">受影响指标：</span>
                    <span className="font-mono">{detail.affected_metrics.join(', ')}</span>
                  </div>
                )}

                {detail.field_pairs.length > 0 && (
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
                          {detail.field_pairs.map((fp, idx) => (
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

                {detail.ambiguous_candidates.length > 0 && (
                  <div
                    data-testid="distill-ambiguity-box"
                    className="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-[12px]"
                  >
                    <div className="flex items-center gap-1.5 font-semibold text-amber-900 dark:text-amber-200">
                      <AlertTriangle className="h-4 w-4" />
                      <span>
                        对齐歧义澄清（待澄清：{detail.unresolved_ambiguities_count} 项；存在未澄清多候选时禁止批准）
                      </span>
                    </div>
                    {detail.ambiguous_candidates.map((amb) => {
                      const itemId = String(amb.item_id ?? '');
                      const candidates = Array.isArray(amb.candidates)
                        ? amb.candidates.map(String)
                        : [];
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
                            value={selectedVal}
                            onChange={(e) => {
                              const nextVal = e.target.value;
                              setClarificationDraft((prev) => {
                                const updated = { ...prev };
                                if (!nextVal) {
                                  delete updated[itemId];
                                } else {
                                  updated[itemId] = nextVal;
                                }
                                return updated;
                              });
                            }}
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

                <div className="space-y-2" data-testid="distill-draft-editor">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap gap-1.5">
                      {detail.files.map((f, idx) => (
                        <button
                          key={f.file_path}
                          type="button"
                          onClick={() => setSelectedFileIndex(idx)}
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
                        onClick={() => setEditMode('yaml')}
                        className={`rounded-md px-2 py-1 ${
                          editMode === 'yaml' ? 'bg-[var(--tint)] font-semibold' : ''
                        }`}
                      >
                        YAML 视图
                      </button>
                      <button
                        type="button"
                        data-testid="btn-mode-form"
                        onClick={() => setEditMode('form')}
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
                      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono text-[var(--muted)]">
                        <span>
                          layer={activeFile.layer} · op={activeFile.operation} · base_commit=
                          {activeFile.base_commit ?? 'NEW'}
                        </span>
                        <span>content_sha={activeFile.content_sha256.slice(0, 12)}…</span>
                      </div>

                      {editMode === 'yaml' ? (
                        <textarea
                          data-testid="textarea-distill-yaml"
                          rows={9}
                          value={editedYamls[activeFile.file_path] ?? activeFile.yaml_content}
                          onChange={(e) =>
                            setEditedYamls((prev) => ({
                              ...prev,
                              [activeFile.file_path]: e.target.value,
                            }))
                          }
                          className="w-full rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 font-mono text-[12px]"
                        />
                      ) : (
                        <div className="grid gap-2.5 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 sm:grid-cols-2">
                          <label className="text-[12px]">
                            <span className="text-[var(--muted)]">首项显示名称 (display_name)</span>
                            <input
                              data-testid="input-distill-form-display-name"
                              value={formDisplayName}
                              onChange={(e) => setFormDisplayName(e.target.value)}
                              className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
                            />
                          </label>
                          <label className="text-[12px]">
                            <span className="text-[var(--muted)]">首项业务描述 (description)</span>
                            <input
                              data-testid="input-distill-form-description"
                              value={formDescription}
                              onChange={(e) => setFormDescription(e.target.value)}
                              className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
                            />
                          </label>
                        </div>
                      )}

                      <div className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-2.5">
                        <div className="mb-1 flex items-center gap-1.5 text-[11px] font-medium text-[var(--muted)]">
                          <FileCode2 className="h-3.5 w-3.5" />
                          <span>结构化差异预览 (Unified Diff)</span>
                        </div>
                        <pre
                          data-testid="distill-file-diff"
                          className="max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-[var(--ink)]"
                        >
                          {activeFile.diff_text}
                        </pre>
                      </div>
                    </div>
                  )}

                  <div className="flex flex-wrap items-center gap-2">
                    <input
                      data-testid="input-distill-summary-note"
                      value={summaryNote}
                      onChange={(e) => setSummaryNote(e.target.value)}
                      placeholder="修订说明（保存新 revision 时记录）"
                      className="min-w-[220px] flex-1 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[12px]"
                    />
                    <button
                      type="button"
                      disabled={submitting}
                      data-testid="btn-distill-save-draft"
                      onClick={() => void handleSaveDraft()}
                      className="rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)] disabled:opacity-50"
                    >
                      保存新修订 (rev {detail.current_revision + 1})
                    </button>
                  </div>
                </div>

                <div className="space-y-2 border-t border-[var(--line)] pt-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <input
                      data-testid="distill-review-comment"
                      value={reviewComment}
                      onChange={(e) => setReviewComment(e.target.value)}
                      placeholder="审校意见 / 驳回理由 / 重开说明"
                      className="min-w-[240px] flex-1 rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[12px]"
                    />
                    {detail.status === 'pending_review' ? (
                      <>
                        <button
                          type="button"
                          disabled={submitting}
                          data-testid="btn-distill-approve"
                          onClick={() => void handleDecide('approve')}
                          className="inline-flex items-center gap-1 rounded-[9px] bg-[var(--primary)] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50"
                        >
                          <CheckCircle2 className="h-3.5 w-3.5" />
                          <span>批准当前修订</span>
                        </button>
                        <button
                          type="button"
                          disabled={submitting}
                          data-testid="btn-distill-reject"
                          onClick={() => void handleDecide('reject')}
                          className="inline-flex items-center gap-1 rounded-[9px] border border-red-500/40 bg-red-500/10 px-3 py-1.5 text-[12px] font-medium text-red-700 hover:bg-red-500/20 disabled:opacity-50 dark:text-red-300"
                        >
                          <XCircle className="h-3.5 w-3.5" />
                          <span>驳回</span>
                        </button>
                      </>
                    ) : (
                      <button
                        type="button"
                        disabled={submitting}
                        data-testid="btn-distill-reopen"
                        onClick={() => void handleReopen()}
                        className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)] disabled:opacity-50"
                      >
                        <RotateCcw className="h-3.5 w-3.5" />
                        <span>重开为 rev {detail.current_revision + 1}</span>
                      </button>
                    )}
                  </div>
                </div>

                <div className="border-t border-[var(--line)] pt-3" data-testid="distill-history">
                  <div className="mb-1.5 flex items-center gap-1.5 text-[12px] font-semibold">
                    <History className="h-3.5 w-3.5 text-[var(--accent)]" />
                    <span>
                      修订与审校决策历史 ({detail.revisions.length} 版本 / {detail.decisions.length}{' '}
                      决策)
                    </span>
                  </div>
                  <div className="space-y-1 text-[11px] font-mono text-[var(--muted)]">
                    {detail.decisions.map((dec) => (
                      <div key={dec.decision_id}>
                        [{dec.created_at}] rev {dec.revision} · {dec.action} by{' '}
                        {dec.reviewer_username}
                        {dec.comment ? ` — ${dec.comment}` : ''}
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      <AccessibleModal
        open={createOpen}
        title="新建手工或 B 区对齐审校提案"
        description="提交后会进行原子 3 层语义校验并生成 manifest_sha256，不会直接写入 Zone C。"
        onClose={() => setCreateOpen(false)}
        testId="modal-create-distill-proposal"
      >
        <div className="space-y-3 text-[12px]">
          <div className="grid gap-2 sm:grid-cols-2">
            <label>
              <span className="text-[var(--muted)]">渠道</span>
              <select
                data-testid="create-proposal-source"
                value={newSource}
                onChange={(e) => setNewSource(e.target.value as 'manual' | 'b_zone_alignment')}
                className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
              >
                <option value="manual">manual</option>
                {project.type !== 'knowledge_only' && (
                  <option value="b_zone_alignment">b_zone_alignment</option>
                )}
              </select>
            </label>
            <label>
              <span className="text-[var(--muted)]">操作类型</span>
              <select
                data-testid="create-proposal-op"
                value={newOperation}
                onChange={(e) => setNewOperation(e.target.value as 'create' | 'update')}
                className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
              >
                <option value="create">create</option>
                <option value="update">update</option>
              </select>
            </label>
          </div>
          <label className="block">
            <span className="text-[var(--muted)]">提案标题</span>
            <input
              data-testid="create-proposal-title"
              value={newTitle}
              onChange={(e) => setNewTitle(e.target.value)}
              placeholder="例如：补充区域概念或对齐 B 区字段变更"
              className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
            />
          </label>
          <label className="block">
            <span className="text-[var(--muted)]">Zone C 文件路径</span>
            <input
              data-testid="create-proposal-filepath"
              value={newFilePath}
              onChange={(e) => setNewFilePath(e.target.value)}
              className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 font-mono"
            />
          </label>
          {newSource === 'b_zone_alignment' && (
            <div className="grid gap-2 sm:grid-cols-2">
              <label>
                <span className="text-[var(--muted)]">旧字段（可选）</span>
                <input
                  data-testid="create-proposal-old-field"
                  value={newOldField}
                  onChange={(e) => setNewOldField(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 font-mono"
                />
              </label>
              <label>
                <span className="text-[var(--muted)]">新字段（可选）</span>
                <input
                  data-testid="create-proposal-new-field"
                  value={newNewField}
                  onChange={(e) => setNewNewField(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 font-mono"
                />
              </label>
            </div>
          )}
          <label className="block">
            <span className="text-[var(--muted)]">YAML 内容</span>
            <textarea
              data-testid="create-proposal-yaml"
              rows={7}
              value={newYaml}
              onChange={(e) => setNewYaml(e.target.value)}
              className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2 font-mono text-[12px]"
            />
          </label>
          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={() => setCreateOpen(false)}
              className="rounded-lg border border-[var(--line)] px-3 py-1.5"
            >
              取消
            </button>
            <button
              type="button"
              disabled={submitting}
              data-testid="btn-submit-create-proposal"
              onClick={() => void handleCreateProposal()}
              className="rounded-lg bg-[var(--primary)] px-3 py-1.5 font-medium text-white disabled:opacity-50"
            >
              提交提案
            </button>
          </div>
        </div>
      </AccessibleModal>
    </section>
  );
}
