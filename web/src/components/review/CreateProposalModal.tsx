import { Button } from '../ui/Button';
import { TextField } from '../ui/FormControls';
import { field } from '../ReviewBatch';
import { useEffect, useId, useRef, useState } from 'react';
import type { components } from '../../api/schema.generated';
import { RequestGenerationGuard, type ApiResult } from '../../lib/apiClient';
import {
  createDistillationProposal,
  pendingProposalMessage,
  proposalReceiptPending,
  type DistillationProposalDetail,
} from '../../lib/distillationApi';
import ontologyTemplate from '../adp/ontology/air.ontology.yaml?raw';
import { useUnsavedChanges } from '../UnsavedChanges';
import { AccessibleModal } from '../AccessibleModal';
import { RequestStateView, toErrorState, type ErrorBannerState } from '../RequestStateView';

export function CreateProposalModal({
  project,
  submitting,
  setSubmitting,
  close,
  created,
  denied,
}: {
  project: components['schemas']['ProjectItem'];
  submitting: boolean;
  setSubmitting: (busy: boolean) => void;
  close: () => void;
  created: (row: DistillationProposalDetail) => void;
  denied: (response: ApiResult<unknown>) => void;
}) {
  const titleId = useId();
  const [actionError, setActionError] = useState<ErrorBannerState | null>(null);
  const request = useRef(new RequestGenerationGuard());
  useEffect(() => {
    const guard = request.current;
    return () => guard.abort();
  }, []);
  const createRequestId = useRef<string | null>(null);
  const [unassigned, setUnassigned] = useState(false);
  const [pendingMetric, setPendingMetric] = useState({
    ref: '',
    display_name: '',
    business_formula: '',
    pending_reason: '',
    dependencies: '',
    evidence: '',
  });
  const [newTitle, setNewTitle] = useState<string>('');
  const [newSummary, setNewSummary] = useState<string>('');
  const [newFilePath, setNewFilePath] = useState<string>('ontology/air.ontology.yaml');
  const [newOperation, setNewOperation] = useState<'create' | 'update'>('create');
  const [newYaml, setNewYaml] = useState(ontologyTemplate);
  const isDirty = unassigned || Object.values(pendingMetric).some(Boolean) || !!newTitle || !!newSummary ||
    newOperation !== 'create' || newFilePath !== 'ontology/air.ontology.yaml' || newYaml !== ontologyTemplate;
  useUnsavedChanges(isDirty);
  function closeCreate() {
    if (!submitting && (!isDirty || window.confirm('放弃未保存的提案内容？'))) close();
  }
  async function handleCreateProposal() {
    if (submitting) return;
    createRequestId.current ??= crypto.randomUUID();
    setSubmitting(true);
    setActionError(null);
    const { signal } = request.current.next();
    const { dependencies, evidence, ...metric } = pendingMetric;
    const res = await createDistillationProposal(
      project.project_id,
      unassigned
        ? {
            source: 'manual',
            title: newTitle.trim() || metric.display_name,
            summary: '待归属本体',
            decision_rationale: '',
            unassigned_metric: { ...metric, depends_on_metrics: dependencies.split(/[,，\s]+/).filter(Boolean) },
            evidence_items: [{ source_type: 'manual', excerpt: evidence, scope: '', target_ref: metric.ref }],
          }
        : {
            source: 'manual',
            title: newTitle.trim() || newFilePath.trim(),
            summary: newSummary.trim(),
            files: [
              {
                file_path: newFilePath.trim(),
                operation: newOperation,
                yaml_content: newYaml,
              },
            ],
            decision_rationale: '',
          },
      signal,
      createRequestId.current
    );
    if (signal.aborted) return;
    if (proposalReceiptPending(res, project.project_id)) {
      setSubmitting(false);
      setActionError(toErrorState({ ...res, code: 'PROPOSAL_PENDING', message: pendingProposalMessage }));
      return;
    }
    setSubmitting(false);
    if ([401, 403].includes(res.httpStatus)) return denied(res);
    if (!res.ok || !res.data) return setActionError(toErrorState(res));
    const row = res.data;
    const merged = row.impact_summary?.merged_sources;
    const manual = row.source === 'manual' || (row.source === 'migration' && (
      row.revision_sources?.some((source) => source.source_channel === 'manual') ||
      (Array.isArray(merged) && merged.includes('manual'))
    ));
    if (row.project_id !== project.project_id || !manual) {
      return setActionError({ kind: 'error', message: '返回的项目或来源与预期不符。', requestId: res.requestId });
    }
    created(res.data);
  }
  return (
    <AccessibleModal
      open
      title="新建知识变更提案"
      description="系统将校验文件、引用和依赖。审批通过并发布后，新口径才会用于问答。"
      onClose={closeCreate}
      testId="modal-create-distill-proposal"
    >
      <fieldset
        disabled={submitting}
        className="min-w-0 space-y-3 text-[12px]"
        onChangeCapture={() => {
          createRequestId.current = null;
          setActionError(null);
        }}
      >
        {actionError && <RequestStateView state={actionError} />}
        {project.type === 'warehouse' && (
          <>
            <p>
              这里只创建手工提案。请通过{' '}
              <a className="underline" href={`/p/${encodeURIComponent(project.project_id)}/distillation/alignment`}>
                B-C 对齐扫描
              </a>{' '}
              生成对齐提案。
            </p>
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={unassigned} onChange={(event) => setUnassigned(event.target.checked)} />
              登记待归属本体的指标
            </label>
          </>
        )}
        <div className="grid gap-2 grid-cols-2">
          {!unassigned && (
            <label>
              <span className="text-[var(--muted)]">操作类型</span>
              <select
                data-testid="create-proposal-op"
                value={newOperation}
                onChange={(e) => setNewOperation(e.target.value as 'create' | 'update')}
                className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
              >
                <option value="create">新增文件</option>
                <option value="update">修改文件</option>
              </select>
            </label>
          )}
        </div>
        <TextField
          id={titleId}
          label="提案标题"
          size="medium"
          data-testid="create-proposal-title"
          value={newTitle}
          onValue={setNewTitle}
          placeholder="例如：补充区域概念"
        />
        {!unassigned && (
          <>
            <TextField
              label="变更原因"
              id={titleId + '-summary'}
              value={newSummary}
              onValue={setNewSummary}
              placeholder="说明原口径的问题和调整依据"
            />
            <p className="leading-5 text-[var(--sub)]">
              手动变更无需模型起草。修改、废弃或删除已有指标时，可从
              <a
                className="mx-1 text-[var(--accent)] underline underline-offset-2"
                target="_blank"
                rel="noopener noreferrer"
                href={`/p/${encodeURIComponent(project.project_id)}/knowledge/semantics`}
              >
                语义资产（新窗口）
              </a>
              选择对应模型，编辑完整文件草稿后送审。
            </p>
          </>
        )}
        {unassigned ? (
          <>
            <p>仅保存审校提案。待归属本体并获批发布后，指标才可检索和解释。</p>
            {(
              [
                ['ref', '拟用指标标识'],
                ['display_name', '指标名称'],
                ['business_formula', '业务公式'],
                ['pending_reason', '待绑定原因'],
                ['dependencies', '直接依赖的指标标识（可选，逗号分隔）'],
                ['evidence', '口径证据'],
              ] as const
            ).map(([key, label]) => (
              <label className="block" key={key}>
                {label}
                <input
                  className={field}
                  value={pendingMetric[key]}
                  onChange={(e) => setPendingMetric({ ...pendingMetric, [key]: e.target.value })}
                />
              </label>
            ))}
          </>
        ) : (
          <>
            <label className="block">
              <span className="text-[var(--muted)]">C 区文件路径</span>
              <input
                data-testid="create-proposal-filepath"
                value={newFilePath}
                onChange={(e) => setNewFilePath(e.target.value)}
                className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 font-mono"
              />
            </label>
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
          </>
        )}
        <div className="flex justify-end gap-2 pt-2">
          <Button onClick={closeCreate}>取消</Button>
          <Button disabled={submitting} data-testid="btn-submit-create-proposal" onClick={() => void handleCreateProposal()} variant="primary">
            提交提案
          </Button>
        </div>
      </fieldset>
    </AccessibleModal>
  );
}
