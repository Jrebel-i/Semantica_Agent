import { useReviewQueue } from './review/useReviewQueue';
import { deliveryProblem, DeliveryRecovery } from './review/DeliveryRecovery';
import { useEmbeddedDraft } from './review/useEmbeddedDraft';
import { CreateProposalModal } from './review/CreateProposalModal';
import { ProposalActionBar } from './review/ProposalActionBar';
import { useProposalDraft } from './review/useProposalDraft';
import { ReviewSummary, ReviewOverview, ReviewSources, STAGES, useReviewSummary, dispatchReviewSummaryRefresh } from './ReviewOverview';
import { MigrationRun } from './MigrationRun';
import { InteractionTraceViewer } from './InteractionTraceViewer';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { formatShortTime, labelOf, VERDICT_OPTIONS, waitingLabels } from '../lib/reviewLabels';
import {
  resolvePrimaryStatus,
  resolveSourcePresentation,
  formatProposerText,
  formatReviewerText,
  getLayerSummary,
  summarizeBusinessRisks,
  resolveApproveAction,
} from '../lib/reviewPresentation';
import { buildPatchFilesPayload } from '../lib/reviewDraft';
import { submitSignedDecision, type SignedBatchRequest } from '../lib/reviewPreview';
import { ReviewJoin } from './JoinEvidence';
import { ReviewProposalQueue } from './ReviewProposalQueue';
import { ProposalHeaderCard } from './ProposalHeaderCard';
import { ProposalChangesView } from './ProposalChangesView';
import { ProposalRequirements } from './ProposalRequirements';
import { SignedProposalCheck } from './SignedProposalCheck';
import { EvidenceExcerptCard } from './EvidenceExcerptCard';
import { ReviewAuditDetails } from './ReviewAuditDetails';
import { EvolutionInboxQueue, rowKey } from './EvolutionInboxQueue';
import { ClaimGroupsBar } from './ClaimGroupsBar';
import { filesConfirmed, isEvidenceOnly } from '../lib/reviewFileChecks';
import { CaseVerificationCard, EvolutionFunnelPanel } from './EvolutionFunnelPanel';
import { EvolutionGovernancePanel } from './EvolutionGovernancePanel';
import { PromotionPlannerPanel } from './PromotionPlannerPanel';
import { StatusBadge } from './ui/StatusBadge';
import { EvidenceChanges, PublishedRevision } from './EvidenceRelease';
import { AlignmentWorkspace } from './review/AlignmentWorkspace';
import { WorkbenchHeader } from './review/WorkbenchHeader';
import { ReviewRegenerate } from './ReviewRegenerate';
import { ReviewWorkspace, emptySide, disclosureReady, missingApprovalPermission, useReview, field } from './ReviewBatch';
import { FeedbackPanel } from './FeedbackPanel';
import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { AlertTriangle, ArrowLeft, FileSearch } from 'lucide-react';
import type { components } from '../api/schema.generated';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import {
  decideDistillationItem,
  getDistillationItem,
  getEvolutionCase,
  reconcileCommitGroup,
  type EvolutionCase,
  type ResolutionOp,
  patchDistillationDraft,
  reopenDistillationItem,
  type DistillationProposalDetail,
  type EvidenceConflictInput,
  type PendingVerificationItemInput,
} from '../lib/distillationApi';
import { TopicReview, type Row as TopicRow } from './KnowledgeTopics';
import { AssignOntology, JointRevision, ScenarioDelivery } from './ScenarioReview';
import { commitApprovedRevision, reconcileZoneCCommit, type BatchChange } from '../lib/semanticsApi';
import { AccessibleModal } from './AccessibleModal';
import { FrozenEvidence, QuarantinedSources } from './ReviewEvidence';
import { DecisionHistory, ReviewImpact, ProposalContext } from './ReviewImpact';
import { isVerifiableSource, detectBlockingGate, remainingVerifications, type ConflictRecord, type PendingItemRecord } from '../lib/reviewGates';
import { RequestStateView, toErrorState } from './RequestStateView';

type ProjectItem = components['schemas']['ProjectItem'];

interface DistillationReviewPanelProps {
  project: ProjectItem;
  subView: string | null;
  currentUserId?: string;
  platformAdmin?: boolean;
  canRetryFeedback?: boolean;
  canAlign?: boolean;
  alignmentSearch?: string;
  canReadBuilds?: boolean;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function DistillationReviewPanel(props: DistillationReviewPanelProps) {
  const shared = useContext(ReviewSummary);
  const standalone = useReviewSummary(
    !shared && props.project.status === 'active' && (props.subView ?? 'all') === 'all' ? props.project.project_id : undefined,
    props.currentUserId ?? ''
  );
  return (
    <ReviewWorkspace
      key={[
        props.project.project_id,
        props.project.status,
        props.project.type,
        props.currentUserId ?? '',
        props.canRetryFeedback,
        props.canAlign,
        props.canReadBuilds,
      ].join(':')}
      canReadBuilds={!!props.canReadBuilds}
      canAlign={!!props.canAlign}
      projectId={props.project.project_id}
      onUnauthorized={props.onUnauthorized}
    >
      <ReviewSummary.Provider value={shared ?? standalone}>
        <Channel key={`${props.subView}:${window.location.search}`} {...props} />
      </ReviewSummary.Provider>
    </ReviewWorkspace>
  );
}

function Channel(props: DistillationReviewPanelProps) {
  const channel = props.subView;
  if (channel === 'alignment') {
    if (props.project.type !== 'warehouse') return <p role="alert">纯知识项目不支持 B-C 对齐。</p>;
    if (props.canAlign)
      return (
        <AlignmentWorkspace
          key={`${props.alignmentSearch}:${props.canReadBuilds}`}
          search={props.alignmentSearch}
          canReadBuilds={props.canReadBuilds}
          projectId={props.project.project_id}
          readOnly={props.project.status !== 'active'}
          onUnauthorized={props.onUnauthorized}
          render={(id) => <ProposalReviewPanel {...props} fixedId={id} />}
        />
      );
  }
  if (channel === 'coldstart' && props.project.type !== 'warehouse') return <p role="alert">纯知识项目不支持历史 SQL 扫描。</p>;
  if (channel !== 'gaps' && channel !== 'correction' && channel !== 'conversation' && channel !== 'coldstart')
    return <ProposalReviewPanel {...props} />;
  return (
    <FeedbackPanel
      key={props.project.project_id + ':' + channel}
      project={props.project}
      channel={channel}
      canRetry={!!props.canRetryFeedback}
      onDone={() => dispatchReviewSummaryRefresh(props.project.project_id)}
      canReadKnowledge={!!props.canAlign}
      canReadBuilds={!!props.canReadBuilds}
      promotionSlot={
        channel === 'coldstart' ? <PromotionPlannerPanel project={props.project} onUnauthorized={props.onUnauthorized} /> : undefined
      }
      onUnauthorized={props.onUnauthorized}
      renderProposal={(id, onDenied) => <ProposalReviewPanel key={id} {...props} fixedId={id} onDenied={onDenied} />}
    />
  );
}

function ProposalReviewPanel({
  fixedId,
  currentUserId,
  canReadBuilds,
  canRetryFeedback,
  platformAdmin,
  canAlign,
  onDenied,
  project,
  subView,
  onUnauthorized,
}: DistillationReviewPanelProps & { fixedId?: string; onDenied?: () => void }) {
  const { selected, choose, drafts, saveDraft, deny, sideDrafts, saveSide } = useReview();
  const panel = useRef<HTMLElement>(null);
  // ReviewWorkspace clears all cached drafts, queues and selections and unmounts this panel on denial.
  const denyReview = useCallback(
    (result: Pick<ApiResult<unknown>, 'httpStatus' | 'code' | 'message' | 'requestId' | 'kind'>) => {
      deny();
      onDenied?.();
      if (result.httpStatus === 401) {
        const { code, message, requestId } = result;
        onUnauthorized?.({ code, message, requestId });
      }
    },
    [deny, onDenied, onUnauthorized]
  );
  const {
    tab,
    toggleHistory: switchQueue,
    historyFallback,
    rowButtons,
    row,
    selectRow: selectInboxRow,
    selectProposal,
    selectedId,
    hasSelection,
    detailPanelRef,
    inbox,
    expired,
    appliedFilter,
    inboxFilter,
    changeFilter,
    openInbox: showInbox,
    restoredWork,
    items,
    page,
    total,
    setPage,
    historyFilters,
    changeHistory,
    focus,
    setFocus,
    listError,
    listLoading,
    loadQueue,
    refreshList,
    workDone,
    reconcileRow,
    setCurrentRow,
    verifiedCase,
    verificationDrafts,
    setVerificationDrafts,
    verificationNotice,
    setVerificationNotice,
  } = useReviewQueue(project, subView, fixedId, denyReview);
  const {
    detail, setDetail, detailLoading, loadDetail, older, setOlder, syncDraftBuffers,
    inspectedRevision, handleInspectRevision, returnToCurrent,
    actionError, setActionError, actionNotice, setActionNotice, conflictStale, setConflictStale,
    assist, setAssist, moreEvidence, setMoreEvidence, rejecting, setRejecting, checking, setChecking, batchCheck, openCheck,
    jointExtras, setJointExtras, jointPath, setJointPath, jointDirty, target, reviewDraft, overlays, effectiveFiles, fileDirty, fileHandlers,
    conflictsDraft, setConflictsDraft, pendingDraft, setPendingDraft, rationaleDraft, setRationaleDraft,
    topicBindings, setTopicBindings, disclosed, setDisclosed, summaryNote, setSummaryNote,
    rejectReason, setRejectReason, clarificationDraft, setClarificationDraft, blockingDirty, dirty,
  } = useProposalDraft(project.project_id, selectedId, fixedId, subView, denyReview);
  const summary = useContext(ReviewSummary);
  const [batchMode, setBatchMode] = useState(false);
  const changes = useRef<HTMLDivElement>(null);
  const evidence = useRef<HTMLDetailsElement>(null);
  const tools = useRef<HTMLDetailsElement>(null);
  function jump(element: HTMLElement | null) {
    element?.focus({ preventScroll: true });
    element?.scrollIntoView?.({ block: 'start' });
  }
  const [tool, setTool] = useState<'治理策略' | '演进漏斗' | '交互记录' | null>(null);
  const [governanceOpened, setGovernanceOpened] = useState(false);
  const [funnelRevision, setFunnelRevision] = useState(0);
  const [submitting, setSubmitting] = useState<boolean>(false);


  const embedded = useEmbeddedDraft(project.project_id, row);
  function selectRow(next?: typeof row) {
    if ((next && row && rowKey(next) === rowKey(row)) || embedded.canLeave()) selectInboxRow(next);
  }
  function toggleHistory() {
    if (embedded.canLeave()) switchQueue();
  }
  function openInbox(filter: Parameters<typeof showInbox>[0]) {
    if (embedded.canLeave()) showInbox(filter);
  }
  const [createOpen, setCreateOpen] = useState(false);

  const patchGuardRef = useRef(new RequestGenerationGuard());

  useEffect(() => {
    const pGuard = patchGuardRef.current;
    return () => {
      pGuard.abort();
    };
  }, []);

  // Invalidate both in-flight reads and writes before a new selection can paint, including A → B → A.
  useLayoutEffect(() => {
    setSubmitting(false);
    const patch = patchGuardRef.current;
    return () => patch.abort();
  }, [project.project_id, selectedId, detail?.current_revision]);
  function refreshQueue(reloadDetail = false) {
    refreshList();
    if (reloadDetail && selectedId) void loadDetail(selectedId);
  }

  function beginReviewAction() {
    setSubmitting(true);
    setActionError(null);
    setActionNotice(null);
  }

  function acceptRevision(
    signal: AbortSignal,
    res: ApiResult<DistillationProposalDetail>,
    conflict?: 'draft' | 'decision'
  ): res is ApiResult<DistillationProposalDetail> & { data: DistillationProposalDetail } {
    if (signal.aborted) return false;
    setSubmitting(false);
    if (res.ok && res.data) {
      const row = res.data;
      if (
        row.project_id === project.project_id &&
        detail &&
        row.source === detail.source &&
        row.proposal_id === selectedId &&
        row.current_revision === detail.current_revision + (conflict === 'decision' ? 0 : 1)
      )
        return true;
      setActionError({ kind: 'error', code: 'REVISION_CONFLICT', message: '返回的项目、提案或修订与预期不符。', requestId: null });
      return false;
    }
    if (res.httpStatus === 401 || res.httpStatus === 403) {
      denyReview(res);
    } else {
      setActionError(toErrorState(res));
      if (res.httpStatus === 409) {
        setConflictStale(true);
      }
    }
    return false;
  }

  function saved(next: DistillationProposalDetail) {
    choose(next.proposal_id);
    saveDraft(next.proposal_id);
    setDetail(next);
    syncDraftBuffers(next);
    setActionNotice(`已保存 rev ${next.current_revision}（未执行任何 Git 写入）。`);
    refreshQueue();
  }
  async function submitPatchDraft(includeFileEdits: boolean, joint?: BatchChange[], digest?: string, check = false) {
    if (
      !detail ||
      !writable ||
      (jointDirty && (!joint || !digest || !!jointPath.trim())) ||
      target ||
      sideDirty ||
      (restrictedDraft && (includeFileEdits || evidenceOnly || joint || topicBindings.length))
    )
      return;
    const payload = buildPatchFilesPayload(detail, reviewDraft);
    if (!payload.ok) return setActionError({ kind: 'error', message: payload.error });
    beginReviewAction();
    const { signal } = patchGuardRef.current.next();
    if (Object.values(reviewDraft).some((file) => Object.keys(file.fieldEdits).length)) {
      const live = await getDistillationItem(project.project_id, detail.proposal_id, signal);
      if (signal.aborted) return;
      if ([401, 403].includes(live.httpStatus)) return denyReview(live);
      const fresh = live.data;
      if (
        !live.ok ||
        !fresh ||
        fresh.project_id !== detail.project_id ||
        fresh.proposal_id !== detail.proposal_id ||
        fresh.current_revision !== detail.current_revision ||
        fresh.manifest_sha256 !== detail.manifest_sha256 ||
        fresh.status !== 'pending_review' ||
        fresh.evidence_sha256 !== detail.evidence_sha256 ||
        fresh.files.length !== detail.files.length ||
        detail.files.some(
          (file) => !fresh.files.some((next) => next.file_path === file.file_path && next.content_sha256 === file.content_sha256)
        ) ||
        !buildPatchFilesPayload(fresh, reviewDraft).ok
      ) {
        setSubmitting(false);
        setConflictStale(true);
        return setActionError({
          kind: 'error',
          code: 'FIELD_STALE',
          message: '文件摘要、修订或目标字段无法核对，请刷新。',
          requestId: live.requestId,
        });
      }
    }
    const cleanedClarifications = Object.fromEntries(Object.entries(clarificationDraft).filter(([, val]) => val.trim() !== ''));

    const res = await patchDistillationDraft(
      project.project_id,
      detail.proposal_id,
      {
        expected_revision: detail.current_revision,
        summary_note: summaryNote || (includeFileEdits ? '修改候选文件' : '更新证据与裁决'),
        files: joint ?? (includeFileEdits ? payload.files : undefined),
        ...(topicBindings.length ? { topic_bindings: topicBindings } : {}),
        preview_manifest_sha256: digest,
        conflicts: conflictsDraft as EvidenceConflictInput[],
        pending_items: pendingDraft as PendingVerificationItemInput[],
        clarifications: cleanedClarifications,
        decision_rationale: rationaleDraft,
      },
      signal
    );
    if (!acceptRevision(signal, res, 'draft')) return;
    saved(res.data);
    if (check && !detectBlockingGate(res.data).blocked && disclosureReady(res.data, false) && !missingApprovalPermission(res.data, !!canAlign))
      setChecking(true);
  }
  const previewFailure = useCallback(
    (httpStatus: number, code: string, message: string, requestId: string | null) => {
      setChecking(false);
      if (httpStatus === 409) {
        setConflictStale(true);
        setActionError({ kind: 'error', message, requestId, code });
      } else denyReview({ httpStatus, message, requestId, kind: httpStatus === 401 ? 'unauthorized' : 'forbidden', code });
    },
    [denyReview]
  );
  async function approve(request: SignedBatchRequest) {
    if (!detail || !canApprove || submitting) return;
    beginReviewAction();
    const { signal } = patchGuardRef.current.next();
    const result = await submitSignedDecision({ projectId: project.project_id, request, signal });
    if (signal.aborted || result.aborted) return;
    setSubmitting(false);
    if ([401, 403].includes(result.httpStatus)) return denyReview(result);
    const outcome = result.data?.items?.[0];
    if (!result.ok || result.data?.items?.length !== 1 || outcome?.proposal_id !== detail.proposal_id || outcome.ok !== true) {
      const code = outcome?.code ?? result.code;
      const stale = result.httpStatus === 409 || ['REVISION_CONFLICT', 'REVIEW_CHANGED', 'PREVIEW_STALE'].includes(code);
      setConflictStale(stale);
      if (stale) setChecking(false);
      return setActionError({
        kind: 'error',
        code,
        message: outcome?.message || result.message || '未确认审批结果，请刷新核对。',
        requestId: result.requestId,
      });
    }
    choose(detail.proposal_id);
    saveDraft(detail.proposal_id);
    refreshQueue();
    void loadDetail(
      detail.proposal_id,
      evidenceOnly ? '仅证据修订已批准，沿用原 Git 提交。请核对构建与发布进度。' : `已批准修订 ${detail.current_revision}，请核对交付进度。`
    );
  }
  async function reject() {
    if (!detail || !writable || dirty || sideDirty || !rejecting || !rejectReason.trim()) return;
    beginReviewAction();
    const { signal } = patchGuardRef.current.next();
    const res = await decideDistillationItem(
      project.project_id,
      detail.proposal_id,
      {
        action: 'reject',
        expected_revision: detail.current_revision,
        expected_manifest_sha256: detail.manifest_sha256,
        expected_evidence_sha256: detail.evidence_sha256 ?? null,
        comment: rejectReason.trim(),
      },
      signal
    );
    if (!acceptRevision(signal, res, 'decision')) return;
    if (res.data.status !== 'rejected') return setActionError({ kind: 'error', message: '未确认驳回结果，请刷新核对。' });
    saved(res.data);
    setActionNotice(`已在 rev ${res.data.current_revision} 记录驳回并保留全部证据与差异。`);
  }
  const handleCommit = async (action: 'commit' | 'reconcile') => {
    if (!detail || submitting || (detail.delivery?.group_id && !(action === 'commit' && problem === 'failed'))) return;
    beginReviewAction();
    const { signal } = patchGuardRef.current.next();
    const revision = { proposal_id: detail.proposal_id, revision: detail.current_revision };
    const res =
      action === 'reconcile'
        ? await reconcileZoneCCommit(project.project_id, revision, signal)
        : await commitApprovedRevision(
            project.project_id,
            {
              ...revision,
              expected_manifest_sha256: detail.manifest_sha256,
              commit_message: detail.title,
            },
            signal
          );
    if (signal.aborted) return;
    setSubmitting(false);
    const data = res.ok && res.data;
    if (!data) {
      if ([401, 403].includes(res.httpStatus)) return denyReview(res);
      setActionError(toErrorState(res));
    }

    // Refresh the server status without discarding local YAML or form buffers.
    const latest = await getDistillationItem(project.project_id, detail.proposal_id, signal);
    if (signal.aborted) return;
    if ([401, 403].includes(latest.httpStatus)) return denyReview(latest);
    if (
      latest.ok &&
      latest.data?.project_id === project.project_id &&
      latest.data.proposal_id === detail.proposal_id &&
      latest.data.current_revision === detail.current_revision
    )
      setDetail(latest.data);
    if (data) {
      setActionNotice(
        action === 'reconcile'
          ? '已完成 Git 核验补记，等待构建发布。'
          : data.idempotent_replay
            ? '该修订已提交至 Git，无需重复提交。'
            : `已原子提交至 Git。${data.build_job_id ? '已登记构建任务。' : '构建状态待核对。'}`
      );
    }
    if (data || action === 'commit') refreshQueue();
  };

  const handleReopen = async () => {
    if (!detail || !canReopen) return;
    beginReviewAction();
    const { signal } = patchGuardRef.current.next();
    const res = await reopenDistillationItem(
      project.project_id,
      detail.proposal_id,
      {
        expected_revision: detail.current_revision,
        comment: detail.status === 'rejected' ? '重新提交审校' : '重开审校',
      },
      signal
    );
    if (!acceptRevision(signal, res)) return;
    if (
      res.data.project_id !== project.project_id ||
      res.data.proposal_id !== detail.proposal_id ||
      res.data.source !== detail.source ||
      res.data.current_revision !== detail.current_revision + 1 ||
      res.data.status !== 'pending_review'
    ) {
      setActionError({ kind: 'error', code: 'REVISION_CONFLICT', message: '返回的修订与预期不符，请刷新核对。', requestId: null });
      return;
    }
    choose(detail.proposal_id);
    setDetail(res.data);
    syncDraftBuffers(res.data);
    requestAnimationFrame(() => jump(changes.current));
    setActionNotice(`已重开为 rev ${res.data.current_revision}（保留历史审校结论）。`);
    refreshQueue();
  };

  const assetsRequired = detail ? missingApprovalPermission(detail, !!canAlign) : '';
  const scopedDetail = detail?.project_id === project.project_id && detail.proposal_id === selectedId ? detail : null;
  const scopedInspected =
    scopedDetail && inspectedRevision?.proposal_id === selectedId && inspectedRevision.project_id === project.project_id
      ? inspectedRevision
      : null;
  const activeView = scopedInspected ?? scopedDetail;
  const isHistoricalView = scopedInspected !== null;
  const evidenceOnly = scopedInspected ? !!scopedInspected.impact_summary?.evidence_only : !!scopedDetail && isEvidenceOnly(scopedDetail);
  const restrictedDraft = !canAlign && (detail?.source === 'manual' || evidenceOnly);
  const hasTopic = activeView?.files.some((f) => f.layer === 'knowledge');
  const topicRows = (activeView?.impact_summary?.topic_evidence ?? []) as TopicRow[];

  const selectedCase = !!(row?.case_id || row?.work_id) && !row.proposal_id;
  const writable =
    scopedDetail?.status === 'pending_review' && !isHistoricalView && !older && !conflictStale && project.status === 'active' && !submitting;
  const related = scopedDetail?.related_cases ?? [];
  const linkedCase = row?.case_id ? row : related[0];
  const caseId = linkedCase?.case_id;
  const sources = scopedDetail?.revision_sources?.filter(isVerifiableSource) ?? [];
  const [caseData, setCaseData] = useState<EvolutionCase>();
  const loadCase = !!caseId && !isHistoricalView && !!(sources.length || scopedDetail?.conflicts?.length);
  useLayoutEffect(() => {
    setCaseData(undefined);
    if (!caseId || !loadCase) return;
    const controller = new AbortController();
    void getEvolutionCase(project.project_id, caseId, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      if ([401, 403].includes(result.httpStatus)) return denyReview(result);
      if (
        result.ok &&
        result.data?.case_id === caseId &&
        result.data.proposal_id === selectedId &&
        result.data.generation === linkedCase?.generation
      )
        setCaseData(result.data);
    });
    return () => controller.abort();
  }, [loadCase, caseId, selectedId, linkedCase?.generation, scopedDetail?.current_revision, project.project_id, denyReview]);
  const personalSources = sources
    .filter((source) => source.source_id)
    .map((source) => ({
      source_id: String(source.source_id),
      source_channel: String(source.source_channel ?? ''),
      source_kind: String(source.source_kind ?? ''),
      savedVerdict: typeof source.verification_conclusion === 'string' ? source.verification_conclusion : null,
      savedRevision: typeof source.verification_revision === 'number' ? source.verification_revision : null,
      claim: caseData?.claim_groups?.find((group) => group.signal_ids.includes(String(source.signal_id)))?.claim,
      summary: caseData?.signals?.find((signal) => signal.signal_id === source.signal_id)?.summary,
    }));
  const sideScope = selectedId ? `proposal:${selectedId}` : `case:${caseId}`;
  const sideVersion = JSON.stringify([
    caseId,
    linkedCase?.generation,
    scopedDetail?.current_revision,
    scopedDetail?.manifest_sha256,
    scopedDetail?.evidence_sha256,
  ]);
  const sideKey = JSON.stringify([sideScope, sideVersion]);
  const storedSide = sideDrafts.get(sideScope);
  const staleSide = storedSide && storedSide.version !== sideVersion ? storedSide.draft : undefined;
  const sideDraft = storedSide && storedSide.version === sideVersion ? storedSide.draft : emptySide;
  const sideDirty = !!storedSide;
  const canSaveDraft = writable && !target && !sideDirty && !jointDirty;
  const approvalBlocked =
    !writable ||
    dirty ||
    sideDirty ||
    !!assetsRequired ||
    !scopedDetail ||
    !disclosureReady(scopedDetail, disclosed) ||
    !scopedDetail?.manifest_sha256 ||
    !scopedDetail.evidence_sha256 ||
    detectBlockingGate(scopedDetail).blocked;
  const approveResolution = resolveApproveAction({ canAlign: !!canAlign, canReadBuilds: !!canReadBuilds, evidenceOnly });
  const canApprove = !rejecting && !approvalBlocked && approveResolution.enabled && (evidenceOnly || !!detail?.files.length);
  const pending = !!scopedDetail && !isHistoricalView && project.status === 'active' && scopedDetail.status === 'pending_review';
  const canBatch = pending && !dirty && !sideDirty && !older && !conflictStale && !!detail?.manifest_sha256 && !!detail.evidence_sha256;
  useLayoutEffect(() => {
    if (dirty || sideDirty || conflictStale || (hasTopic && !disclosed)) setChecking(false);
  }, [dirty, sideDirty, conflictStale, hasTopic, disclosed]);
  const batchVisible = batchMode || selected.size > 0;
  const reviewed = selectedId ? selected.get(selectedId) : undefined;
  const approveComment = reviewed?.comment ?? '';
  useLayoutEffect(() => {
    if (!scopedDetail || !reviewed) return;
    const prior = reviewed.detail;
    if (
      !canBatch ||
      prior.current_revision !== scopedDetail.current_revision ||
      prior.manifest_sha256 !== scopedDetail.manifest_sha256 ||
      prior.evidence_sha256 !== scopedDetail.evidence_sha256 ||
      !filesConfirmed(scopedDetail, reviewed.confirmed) ||
      (reviewed.disclosed &&
        (!disclosureReady(scopedDetail, disclosed) ||
          JSON.stringify(prior.impact_summary?.topic_evidence) !== JSON.stringify(scopedDetail.impact_summary?.topic_evidence))) ||
      detectBlockingGate(prior).code !== detectBlockingGate(scopedDetail).code
    )
      choose(prior.proposal_id);
  }, [reviewed, scopedDetail, canBatch, disclosed, choose]);
  async function saveChange(op: ResolutionOp | ResolutionOp[]) {
    if (!scopedDetail || !writable || dirty || staleSide || (restrictedDraft && evidenceOnly)) return;
    const { signal } = patchGuardRef.current.next();
    beginReviewAction();
    const result = await patchDistillationDraft(
      project.project_id,
      scopedDetail.proposal_id,
      {
        expected_revision: scopedDetail.current_revision,
        summary_note: '逐项裁决',
        resolution_ops: Array.isArray(op) ? op : [op],
      },
      signal
    );
    if (!acceptRevision(signal, result, 'draft')) return;
    saveSide(sideScope);
    saved(result.data);
  }
  function saveVerdicts() {
    if (!scopedDetail) return;
    const ops: ResolutionOp[] = [];
    const conclusions = personalSources.map((source) => ({
      id: source.source_id,
      value:
        sideDraft.conclusions[source.source_id] ??
        (source.savedRevision === scopedDetail?.current_revision ? source.savedVerdict?.trim() : null),
    }));
    for (const { value: conclusion } of VERDICT_OPTIONS) {
      const refs = conclusions.filter((item) => item.value === conclusion).map((item) => item.id);
      if (refs.length) ops.push({ op: 'verify_correction', conclusion, source_refs: refs });
    }
    if (!ops.length) return;
    if (sideDraft.note.trim()) {
      const combined = [scopedDetail.decision_rationale?.trim(), sideDraft.note.trim()].filter(Boolean).join('\n');
      ops.push({ op: 'record_rationale', rationale: combined });
    }
    void saveChange(ops);
  }
  async function reconcileGroup(group: string) {
    if (!scopedDetail || submitting || project.status !== 'active' || group !== scopedDetail.delivery?.group_id) return;
    beginReviewAction();
    const { signal } = patchGuardRef.current.next();
    const result = await reconcileCommitGroup(project.project_id, group, signal);
    if (signal.aborted) return;
    if ([401, 403].includes(result.httpStatus)) return denyReview(result);
    setSubmitting(false);
    if (!result.ok || !result.data) return setActionError(toErrorState(result));
    refreshQueue();
    void loadDetail(scopedDetail.proposal_id);
  }
  useLayoutEffect(() => {
    function shortcut(e: KeyboardEvent) {
      const root = panel.current;
      if (!root || root.closest('[hidden],[inert],[aria-hidden="true"]') || root.checkVisibility?.({ visibilityProperty: true }) === false)
        return;
      if (
        e.defaultPrevented ||
        e.repeat ||
        e.isComposing ||
        e.keyCode === 229 ||
        e.altKey ||
        e.metaKey ||
        e.shiftKey ||
        submitting ||
        (e.target instanceof Element && e.target.closest('input,textarea,select,[contenteditable]:not([contenteditable="false"])'))
      )
        return;
      const modal = document.querySelector('[role="dialog"],[role="alertdialog"],dialog[open]');
      if (modal || root.closest('fieldset:disabled')) return;
      const k = e.key.toLowerCase();
      if (e.ctrlKey) {
        if (k === 's' && writable) {
          e.preventDefault();
          if (dirty) void submitPatchDraft(fileDirty);
        }
        return;
      }
      if (k === 'v' && canApprove) openCheck();
      if (fixedId || listLoading || (k !== 'j' && k !== 'k')) return;
      if (tab === 'inbox' && inbox && !expired) {
        const index = row ? inbox.items.findIndex((item) => rowKey(item) === rowKey(row)) : -1;
        const next = inbox.items[index < 0 ? (k === 'j' ? 0 : inbox.items.length - 1) : index + (k === 'j' ? 1 : -1)];
        if (next) selectRow(next);
      } else if (tab !== 'inbox') {
        const index = items.findIndex((item) => item.proposal_id === selectedId);
        const next = items[index < 0 ? (k === 'j' ? 0 : items.length - 1) : index + (k === 'j' ? 1 : -1)];
        if (next) selectProposal(next.proposal_id);
      }
    }
    document.addEventListener('keydown', shortcut);
    return () => document.removeEventListener('keydown', shortcut);
  });
  const nextInbox =
    tab === 'inbox' && inbox?.items.find((item) => item.proposal_id && item.proposal_id !== selectedId && item.stage === 'approval');
  const nextPending = tab === 'all' && items.find((item) => item.proposal_id !== selectedId && item.status === 'pending_review');
  const dirtyIds = new Set(drafts.keys());
  for (const scope of sideDrafts.keys()) if (scope.startsWith('proposal:')) dirtyIds.add(scope.slice('proposal:'.length));
  if (selectedId && scopedDetail && !older) {
    if (dirty || rejectReason || sideDirty) dirtyIds.add(selectedId);
    else dirtyIds.delete(selectedId);
  }
  const gate = scopedDetail && detectBlockingGate(scopedDetail);
  const status = resolvePrimaryStatus(scopedDetail ?? {}, {
    blockingCode: gate?.code,
    unverifiedCount: scopedDetail ? remainingVerifications(scopedDetail) : 0,
    hasUnassignedMetric: !!scopedDetail?.impact_summary?.unassigned_metric,
    needsDisclosure: !!hasTopic && !disclosed,
  });
  const source = resolveSourcePresentation(scopedDetail ?? {});
  const delivery = scopedDetail?.delivery;
  const waitingReason = (delivery ?? scopedDetail?.delivery_summary)?.waiting_reason;
  const group = delivery?.group_id;
  const problem = scopedDetail && deliveryProblem(scopedDetail, row?.delivery_problem);
  const reopenableStatus = scopedDetail?.status === 'rejected' || (scopedDetail?.status === 'approved' && !evidenceOnly);
  const canReopen =
    reopenableStatus && !isHistoricalView && project.status === 'active' && !older && !dirty && !sideDirty && !conflictStale && !submitting;
  const revision = scopedInspected?.revision ?? scopedDetail?.current_revision;
  const accordion =
    'min-w-0 space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] px-4 py-3 text-sm [&>summary]:cursor-pointer [&>summary]:font-medium [&>summary]:marker:text-[var(--accent)]';
  const metrics = scopedInspected ? scopedInspected.impact_summary?.affected_metrics : scopedDetail?.affected_metrics;
  const verificationStatus = (value: string) => ['PUBLISHED_UNVERIFIED', 'COMMITTED', 'VERIFIED_RESOLVED'].includes(value);
  const verifiable = row?.case_id && verificationStatus(row.status) ? row : related.find((item) => verificationStatus(item.status));
  const verification = !isHistoricalView && verifiable?.case_id && (
    <CaseVerificationCard
      projectId={project.project_id}
      caseId={verifiable.case_id}
      status={verifiable.status}
      proposalId={selectedId}
      currentUserId={currentUserId}
      draft={verificationDrafts.get(verifiable.case_id)}
      changeDraft={(draft) =>
        setVerificationDrafts((previous) => {
          const next = new Map(previous);
          if (draft) next.set(verifiable.case_id!, draft);
          else next.delete(verifiable.case_id!);
          return next;
        })
      }
      readOnly={project.status !== 'active'}
      onDenied={denyReview}
      onUnauthorized={onUnauthorized}
      onVerified={(record, source = 'direct') => {
        verifiedCase.current = record.case_id;
        const regressed = record.status === 'REGRESSED';
        const priority = verifiable.priority === 'P0' ? 'P0' : 'P1';
        if (source === 'external_change') {
          const actorText = record.verified_by_user_id ? `（提交人 ${record.verified_by_user_id}）` : '';
          setVerificationNotice(
            `未确认本次提交生效；回读发现事项已产生复发回退记录${actorText}，已同步重新打开事项（优先级 ${priority}），请核对最新记录。`
          );
        } else {
          const prefix = source === 'confirmed' ? '回读确认提交已生效：' : '';
          setVerificationNotice(regressed ? `${prefix}已重新打开事项，优先级 ${priority}` : `${prefix}复验通过`);
        }
        setFunnelRevision((value) => value + 1);
        if (tab === 'inbox' && row) {
          if (regressed) {
            reconcileRow({
              ...row,
              status: 'NEEDS_REVIEW',
              proposal_id: null,
              priority,
              generation: row.generation == null ? null : row.generation + 1,
              next_action: 'triage',
              requires_action: true,
            });
          } else setCurrentRow({ ...row, status: record.status });
          refreshQueue(!regressed);
        } else refreshQueue(true);
      }}
    />
  );
  const listFailure = listError && (
    <RequestStateView state={listError.kind === 'error' ? { ...listError, onRetry: () => refreshQueue() } : listError} />
  );
  return (
    <section ref={panel} data-testid="distillation-review-panel" className="w-full min-w-0 space-y-3">
      {!fixedId && (
        <>
          <WorkbenchHeader
            project={project}
            history={tab === 'all'}
            toggleHistory={toggleHistory}
            submitting={submitting}
            refreshQueue={refreshQueue}
            canAlign={canAlign}
            create={() => {
              if (!embedded.canLeave()) return;
              if (selectedCase) selectInboxRow();
              setCreateOpen(true);
            }}
            tool={tool}
            setTool={setTool}
            setGovernanceOpened={setGovernanceOpened}
            canRetryFeedback={canRetryFeedback}
            batchMode={batchMode}
            setBatchMode={setBatchMode}
            pending={pending}
            assist={assist}
            setAssist={setAssist}
            showTools={() => jump(tools.current)}
            focus={focus}
            setFocus={setFocus}
          />
          {!focus && (
            <ReviewOverview
              disabled={submitting}
              active={tab === 'inbox' ? appliedFilter : undefined}
              matched={listLoading ? undefined : inbox?.matched_total}
              change={openInbox}
            />
          )}
          {historyFallback && (
            <Notice tone="warning" action={<Button onClick={toggleHistory}>重试待办</Button>}>
              {historyFallback}
            </Notice>
          )}
          {governanceOpened && (
            <div hidden={tool !== '治理策略'}>
              <EvolutionGovernancePanel project={project} canAlign={!!canAlign} onUnauthorized={onUnauthorized} onDenied={denyReview} />
            </div>
          )}
          {tool === '交互记录' && (
            <AccessibleModal open title="完整交互" onClose={() => setTool(null)}>
              <div className="[&_details>summary]:hidden">
                <InteractionTraceViewer projectId={project.project_id} initiallyOpen />
              </div>
            </AccessibleModal>
          )}
          {tool === '演进漏斗' && (
            <EvolutionFunnelPanel
              projectId={project.project_id}
              revision={funnelRevision}
              onUnauthorized={onUnauthorized}
              onDenied={denyReview}
            />
          )}
          {batchMode && !selected.size && <Notice>批量审校模式 · 逐文件核对后可加入批量审校。</Notice>}
        </>
      )}
      {verificationNotice && <p role="status">{verificationNotice}</p>}
      <div
        className={`grid min-w-0 items-start gap-4 [overflow-wrap:anywhere] ${focus || fixedId ? 'grid-cols-1' : 'grid-cols-[clamp(324px,34%,408px)_minmax(0,1fr)]'}`}
      >
        {!fixedId && (
          <div className="sticky top-0 max-h-[calc(100dvh-160px)] min-w-0 overflow-auto overscroll-contain p-1" hidden={focus}>
            {tab === 'inbox' ? (
              <>
                {listFailure}
                {!inbox && listLoading && <p className="wb-empty">正在读取待办…</p>}
                {inbox && (
                  <EvolutionInboxQueue
                    buttons={rowButtons.current}
                    data={inbox}
                    filter={inboxFilter}
                    current={row && rowKey(row)}
                    warehouse={project.type === 'warehouse'}
                    select={selectRow}
                    expired={expired}
                    dirtyIds={dirtyIds}
                    selectedBatchIds={new Set(selected.keys())}
                    refresh={() => refreshQueue(true)}
                    busy={listLoading || submitting}
                    change={changeFilter}
                  />
                )}
              </>
            ) : (
              <ReviewProposalQueue
                items={items}
                selectedId={selectedId}
                onSelect={selectProposal}
                itemButtonRefs={rowButtons.current}
                dirtyIds={dirtyIds}
                selectedBatchIds={new Set(selected.keys())}
                disabled={submitting}
                filters={historyFilters}
                onFiltersChange={changeHistory}
                page={page}
                total={total}
                onPageChange={setPage}
                warehouse={project.type === 'warehouse'}
                loading={listLoading}
                error={listFailure}
                presentItem={(item) => {
                  const primary = resolvePrimaryStatus(item);
                  return {
                    statusLabel: primary.label,
                    statusTone: primary.tone,
                    sourceLabel: resolveSourcePresentation(item).primaryLabel,
                    layers: getLayerSummary(item),
                    proposerText: formatProposerText(item),
                    reviewerText: formatReviewerText(item),
                    updatedAtText: formatShortTime(item.updated_at),
                    evidenceOnly: item.evidence_only,
                  };
                }}
              />
            )}
          </div>
        )}
        <div
          ref={detailPanelRef}
          tabIndex={-1}
          className="min-w-0 space-y-3 text-sm focus:outline-none"
          onChangeCapture={selectedCase && (row.work_kind === 'migration' || row.work_kind === 'feedback') ? embedded.track : undefined}
          data-testid={selectedCase ? 'distill-case-panel' : 'distill-detail-panel'}
        >
          {listError && (focus || hasSelection) && (
            <Notice role="alert" tone="warning">
              {listError.message} {listError.requestId && `request_id ${listError.requestId}`}
            </Notice>
          )}
          {!fixedId && (selectedId || selectedCase) && (
            <Button variant="ghost" size="sm" disabled={submitting} onClick={() => (row ? selectRow() : selectProposal())}>
              <ArrowLeft size={15} />
              返回审校列表
            </Button>
          )}
          {selectedCase ? (
            <>
              <div className="flex flex-wrap items-center gap-2">
                <h3 className="text-lg font-semibold">{row.title}</h3>
                {row.stage && <StatusBadge tone={STAGES[row.stage].tone}>{STAGES[row.stage].title}</StatusBadge>}
              </div>
              {row.work_kind === 'feedback' && row.work_id && row.feedback_channel && (
                <FeedbackPanel
                  key={row.work_id}
                  initialItemId={row.work_id}
                  channel={row.feedback_channel}
                  project={project}
                  canRetry={!!canRetryFeedback}
                  onUnauthorized={onUnauthorized}
                  canReadKnowledge={canAlign}
                  canReadBuilds={canReadBuilds}
                  onDone={workDone}
                />
              )}
              {row.work_kind === 'migration' && row.work_id && (
                <MigrationRun
                  key={row.work_id}
                  access={{ projectId: project.project_id, onDenied: denyReview, onUnauthorized }}
                  id={row.work_id}
                  onResolved={workDone}
                  workbench
                  onChange={(id) => {
                    restoredWork.current = id;
                    openInbox({ source: 'migration', keyword: id });
                  }}
                />
              )}
              {row.work_kind === 'alignment' && row.work_id && project.type === 'warehouse' && (
                <div className="space-y-3">
                  {canAlign && (
                    <AlignmentWorkspace
                      key={rowKey(row)}
                      projectId={project.project_id}
                      search={new URLSearchParams({ reconcile_side: row.alignment_side ?? 'c_head', alignment_id: row.work_id }).toString()}
                      canReadBuilds={canReadBuilds}
                      readOnly={project.status !== 'active'}
                      onUnauthorized={onUnauthorized}
                      onAlignmentChanged={() => refreshQueue()}
                      render={(id) =>
                        id && (
                          <ProposalReviewPanel
                            key={id}
                            project={project}
                            fixedId={id}
                            subView="alignment"
                            canAlign={canAlign}
                            canReadBuilds={canReadBuilds}
                            currentUserId={currentUserId}
                            canRetryFeedback={canRetryFeedback}
                            platformAdmin={platformAdmin}
                            onUnauthorized={onUnauthorized}
                          />
                        )
                      }
                    />
                  )}
                  <Button onClick={workDone}>返回队列并刷新</Button>
                  <p className="leading-6 text-[var(--sub)]">
                    {row.alignment_side === 'c_live' ? '线上版本' : '已提交版本'}的物理引用与最新 B
                    区存在差异。请查看前后字段和影响范围，确认修复方案。
                  </p>
                  <a
                    className="wb-btn min-h-9"
                    href={`/p/${encodeURIComponent(project.project_id)}/distillation/alignment?reconcile_side=${row.alignment_side ?? 'c_head'}&alignment_id=${encodeURIComponent(row.work_id)}`}
                  >
                    核对 B-C 差异
                  </a>
                </div>
              )}
              {!row.work_kind && <p>此事项暂无提案，可直接处置。</p>}
              {verification}
              {row.case_id && (
                <ClaimGroupsBar
                  key={sideKey}
                  row={row}
                  detail={scopedDetail}
                  draft={sideDraft}
                  staleDraft={staleSide}
                  restoreStale={() => {
                    if (staleSide) saveSide(sideScope, sideVersion, { ...staleSide, conclusions: {} });
                  }}
                  discardStale={() => saveSide(sideScope)}
                  change={(patch) => {
                    if (staleSide) return;
                    saveSide(sideScope, sideVersion, { ...sideDraft, ...patch });
                  }}
                  reset={() => {
                    if (staleSide) return;
                    saveSide(sideScope);
                  }}
                  projectId={project.project_id}
                  disabled={!!staleSide || project.status !== 'active'}
                  denied={denyReview}
                  done={() => {
                    saveSide(sideScope);
                    selectRow();
                    refreshQueue();
                  }}
                  resolve={(op) => void saveChange(op)}
                />
              )}
            </>
          ) : !selectedId ? (
            <>
              {summary?.counts ? (
                <ReviewSources change={openInbox} disabled={submitting} warehouse={project.type === 'warehouse'} />
              ) : (
                <EmptyState icon={<FileSearch size={22} />} title="请从左侧队列选择提案或线索。" />
              )}
              {summary && project.status === 'active' && (
                <div className="flex flex-wrap gap-x-5 gap-y-1 text-[var(--accent)]">
                  {canAlign && (
                    <a
                      className="inline-flex min-h-11 items-center gap-2 px-1 font-medium hover:underline"
                      href={`/p/${encodeURIComponent(project.project_id)}/knowledge/semantics`}
                    >
                      <FileSearch aria-hidden size={16} />
                      修改现有模型文件
                    </a>
                  )}
                  {canRetryFeedback && (
                    <a
                      className="inline-flex min-h-11 items-center gap-2 px-1 font-medium hover:underline"
                      href={`/p/${encodeURIComponent(project.project_id)}/distillation/conversation`}
                    >
                      从完整问答和 SQL 提取知识
                    </a>
                  )}
                </div>
              )}
            </>
          ) : (
            <>
              {actionNotice && (
                <div data-testid="distill-action-notice" role="status" className="wb-note flex flex-wrap items-center justify-between gap-2">
                  {actionNotice}
                  {(nextInbox || nextPending) && (
                    <Button
                      disabled={submitting}
                      onClick={() => (nextInbox ? selectRow(nextInbox) : nextPending && selectProposal(nextPending.proposal_id))}
                    >
                      下一条待审批
                    </Button>
                  )}
                </div>
              )}
              {actionError && (
                <div
                  data-testid="distill-action-error"
                  role="alert"
                  className="wb-note wb-note-bad mb-3 flex flex-wrap items-center justify-between gap-2 text-sm text-[var(--danger)]"
                >
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                    <span>
                      <span className="font-mono font-semibold">{actionError.code}</span>: {actionError.message}
                      {actionError.requestId && <span>request_id {actionError.requestId}</span>}
                    </span>
                  </div>
                  {conflictStale && detail && detail.project_id === project.project_id && (
                    <Button
                      data-testid="btn-reload-latest-revision"
                      onClick={() => void loadDetail(detail.proposal_id)}
                      className="whitespace-normal"
                    >
                      重载最新修订并核对本地输入
                    </Button>
                  )}
                </div>
              )}

              {detailLoading ? (
                <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-5 text-[13px] text-[var(--muted)]">
                  正在读取修订明细与冻结证据…
                </div>
              ) : !detail || detail.project_id !== project.project_id || !activeView ? (
                <Button onClick={() => void loadDetail(selectedId)}>{fixedId ? '重新加载关联提案' : '重新加载提案'}</Button>
              ) : (
                <div className="min-w-0 space-y-4 [&_:focus]:scroll-mb-52" key={JSON.stringify([selectedId, revision])}>
                  {!isHistoricalView && detail.status !== 'pending_review' && dirty && <p role="status">存在未保存修改，请核对后再重开。</p>}
                  {older && (
                    <div role="alert" className="wb-note wb-note-amber space-y-2 text-sm">
                      <p>服务器修订已变化，已保留旧版人工稿（rev {older.detail.current_revision}）。请核对差异并复制需要保留的内容。</p>
                      <details>
                        <summary className="cursor-pointer">核对旧版人工稿</summary>
                        <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all">
                          {JSON.stringify({ ...older, detail: undefined }, null, 2)}
                        </pre>
                      </details>
                      <Button
                        variant="danger"
                        className="whitespace-normal"
                        onClick={() => {
                          saveDraft(detail.proposal_id);
                          setOlder(null);
                          setRejectReason('');
                        }}
                      >
                        舍弃旧版人工稿，使用当前修订
                      </Button>
                    </div>
                  )}
                  {selected.get(detail.proposal_id)?.error && (
                    <Button disabled={submitting} onClick={() => void loadDetail(detail.proposal_id)}>
                      核对最新修订
                    </Button>
                  )}
                  {assetsRequired && <p className="text-sm text-[var(--warning)]">{assetsRequired}</p>}
                  {restrictedDraft && <p className="text-sm text-[var(--sub)]">文件仅供核对。修改手工文件或仅证据修订需要知识资产权限。</p>}
                  {!isHistoricalView && detail.commit_status === 'conflict' && (
                    <div data-testid="commit-conflict-banner" className="wb-note wb-note-bad">
                      {detail.commit_error_code ?? 'BASE_COMMIT_STALE'} · {detail.commit_error_message ?? '基线已变化，请核对差异后重新审校。'}
                      <Button data-testid="btn-rebase-preserve-draft" onClick={() => jump(changes.current)}>
                        保留人工草稿，核对变更
                      </Button>
                    </div>
                  )}
                  <ProposalHeaderCard
                    title={detail.title}
                    statusLabel={status.label}
                    statusTone={status.tone}
                    statusHint={isHistoricalView ? undefined : gate?.message || (detail.status === 'approved' ? undefined : status.hint)}
                    sourceLabel={source.primaryLabel}
                    extraSources={source.allLabels.slice(1)}
                    proposerText={formatProposerText(detail)}
                    reviewerText={formatReviewerText(detail, { canApprove: pending && !assetsRequired })}
                    revisionText={`第 ${revision} 次修订`}
                    updatedAtText={formatShortTime(scopedInspected?.created_at ?? detail.updated_at)}
                    busy={submitting}
                    isHistorical={isHistoricalView}
                    inspectedRevision={scopedInspected?.revision}
                    currentRevision={detail.current_revision}
                    onReturnToCurrent={returnToCurrent}
                    rejectedInfo={
                      !isHistoricalView && detail.status === 'rejected'
                        ? {
                            reviewer: detail.rejected_by_username || '审校人',
                            at: formatShortTime(detail.rejected_at),
                            reason: detail.rejected_reason ?? undefined,
                          }
                        : null
                    }
                    canReopen={canReopen}
                    onReopenAndEdit={handleReopen}
                    deliveryStep={
                      !isHistoricalView && detail.status === 'approved'
                        ? {
                            stage: delivery?.effective
                              ? 'effective'
                              : delivery?.state === 'failed'
                                ? 'failed'
                                : delivery?.state === 'running'
                                  ? 'building'
                                  : (status.step ?? 'approved'),
                            releaseVersion: delivery?.current_release ?? detail.delivery_summary?.current_release,
                            summaryText: status.hint || delivery?.failure || status.label,
                            waitingLabel: waitingReason ? labelOf(waitingLabels, waitingReason, '等待原因未知') : undefined,
                            eligibilityNotice: status.eligibilityNotice,
                            needsReconcile: false,
                            canCommit:
                              !problem &&
                              !!canAlign &&
                              project.status === 'active' &&
                              !group &&
                              !evidenceOnly &&
                              !['committed', 'needs_reconcile', 'committing', 'conflict'].includes(detail.commit_status ?? '') &&
                              !delivery?.effective,
                            onCommit: () => void handleCommit('commit'),
                          }
                        : null
                    }
                    summaryText={scopedInspected ? scopedInspected.summary_note : detail.summary}
                    keyEvidence={activeView.evidence_items?.[0]}
                    totalEvidenceCount={(activeView.evidence_items?.length ?? 0) + (activeView.evidence_refs?.length ?? 0)}
                    onJumpToMoreEvidence={() => {
                      setMoreEvidence(true);
                      jump(evidence.current);
                    }}
                    risks={summarizeBusinessRisks(activeView)}
                  />
                  {!isHistoricalView && (
                    <DeliveryRecovery
                      detail={detail}
                      problem={problem}
                      resubmit={() => void handleCommit('commit')}
                      reopen={canReopen ? handleReopen : undefined}
                      busy={submitting}
                      canCommit={!!canAlign && project.status === 'active' && (!evidenceOnly || (!!group && problem === 'needs_reconcile'))}
                      canBuild={!!canReadBuilds && project.status === 'active'}
                      denied={denyReview}
                      reconcile={() => (group ? void reconcileGroup(group) : void handleCommit('reconcile'))}
                      refresh={() => refreshQueue()}
                    />
                  )}
                  <ProposalContext impact={activeView.impact_summary} />
                  {!isHistoricalView && !!detail.impact_summary?.unassigned_metric && (
                    <AssignOntology
                      key={detail.proposal_id + detail.current_revision}
                      detail={detail}
                      busy={!canAlign || !writable || dirty || sideDirty}
                      onDenied={denyReview}
                      refresh={() => void loadDetail(detail.proposal_id)}
                    />
                  )}
                  {!isHistoricalView &&
                    Object.entries(detail.join_reports ?? {}).map(([name, proof]) => (
                      <ReviewJoin
                        key={name}
                        detail={detail}
                        name={name}
                        proof={proof}
                        refresh={() => void loadDetail(detail.proposal_id)}
                        onDenied={(result) => {
                          denyReview(result);
                          if (result.httpStatus === 403) void loadQueue();
                        }}
                      />
                    ))}
                  {verification}
                  {evidenceOnly && <EvidenceChanges impact={activeView.impact_summary ?? {}} />}
                  {!isHistoricalView && canAlign && detail.status === 'approved' && (detail.source !== 'manual' || evidenceOnly) && (
                    <PublishedRevision
                      onDenied={denyReview}
                      key={[detail.project_id, detail.proposal_id, detail.current_revision, detail.delivery?.current_release].join('/')}
                      projectId={detail.project_id}
                      proposal={detail.proposal_id}
                      revision={detail.current_revision}
                    />
                  )}
                  {!isHistoricalView && delivery && (
                    <details
                      className={accordion}
                      open={
                        !!delivery.failure ||
                        delivery.state === 'failed' ||
                        !!detail.impact_summary?.promotions ||
                        (Array.isArray(detail.impact_summary?.changed_keys) &&
                          detail.impact_summary.changed_keys.some((change) => ['scenario', 'pending_metric'].includes(change.kind)))
                      }
                    >
                      <summary>交付详情</summary>
                      <ScenarioDelivery detail={detail} refresh={() => void loadDetail(detail.proposal_id)} />
                    </details>
                  )}
                  {!isHistoricalView &&
                    !!detail.conflicts?.length &&
                    caseData?.claim_groups?.map((claim, index) => (
                      <section key={index} className={accordion}>
                        <p>{claim.claim}</p>
                        <small>
                          独立 {claim.unique_reporters} 人 · 触发 {claim.trigger_count} 次
                        </small>
                        {claim.signal_ids.map((id) => (
                          <p key={id}>
                            {claim.authority_signal_ids?.includes(id) ? '权威制度' : '普通意见'} ·{' '}
                            {caseData.signals.find((signal) => signal.signal_id === id)?.summary}
                          </p>
                        ))}
                      </section>
                    ))}
                  {hasTopic && topicRows.length > 0 && (
                    <>
                      <TopicReview
                        onDenied={denyReview}
                        key={[project.project_id, detail.proposal_id, activeView.evidence_sha256].join('/')}
                        project={project.project_id}
                        proposal={detail.proposal_id}
                        revision={scopedInspected?.revision ?? detail.current_revision}
                        files={activeView.files}
                        rows={topicRows}
                        bindings={topicBindings}
                        change={(bindings) => {
                          setDisclosed(false);
                          choose(detail.proposal_id);
                          setTopicBindings(bindings);
                        }}
                        disabled={
                          sideDirty ||
                          !!target ||
                          !canAlign ||
                          project.status !== 'active' ||
                          isHistoricalView ||
                          submitting ||
                          detail.status !== 'pending_review' ||
                          !!older ||
                          fileDirty
                        }
                      />
                      {canAlign && !!topicBindings.length && !isHistoricalView && (
                        <Button disabled={!canSaveDraft || fileDirty} onClick={() => void submitPatchDraft(false)}>
                          保存专题依据并重新审校
                        </Button>
                      )}
                    </>
                  )}
                  {!isHistoricalView && staleSide && (
                    <div className="wb-note wb-note-amber" role="alert">
                      事项版本或修订已更新，已保留旧版核验草稿。请核对后恢复或舍弃。
                      <details>
                        <summary>核对旧版核验草稿</summary>
                        <pre>{JSON.stringify(staleSide, null, 2)}</pre>
                      </details>
                      <Button
                        variant="ghost"
                        onClick={() => {
                          const conclusions = Object.fromEntries(
                            Object.entries(staleSide.conclusions).filter(([id]) => personalSources.some((source) => source.source_id === id))
                          );
                          saveSide(sideScope, sideVersion, { ...staleSide, conclusions });
                        }}
                      >
                        恢复到当前版本
                      </Button>
                      <Button variant="ghost" onClick={() => saveSide(sideScope)}>
                        舍弃旧版核验草稿
                      </Button>
                    </div>
                  )}
                  <ProposalRequirements
                    proposalId={selectedId}
                    currentRevision={revision!}
                    personalSources={isHistoricalView ? [] : personalSources}
                    verdictsDisabled={dirty}
                    staleVerdictNotice={dirty ? '请先保存或撤销当前修改，再核验个人来源。' : undefined}
                    verdictDrafts={sideDraft.conclusions}
                    verdictNote={sideDraft.note}
                    onChangeVerdictNote={(note) => saveSide(sideScope, sideVersion, { ...sideDraft, note })}
                    onChangeVerdict={(id, value) =>
                      saveSide(sideScope, sideVersion, { ...sideDraft, conclusions: { ...sideDraft.conclusions, [id]: value } })
                    }
                    onSaveVerdicts={saveVerdicts}
                    onResetVerdicts={() => saveSide(sideScope)}
                    conflicts={isHistoricalView ? ((activeView.conflicts ?? []) as ConflictRecord[]) : conflictsDraft}
                    onQuickResolveConflict={
                      !dirty && !sideDirty
                        ? (id, chosen_side, resolution_rationale) =>
                            void saveChange({ op: 'resolve_conflict', conflict_id: id, chosen_side, resolution_rationale })
                        : undefined
                    }
                    onChangeConflict={
                      sideDirty
                        ? undefined
                        : (id, patch) =>
                            setConflictsDraft((rows) =>
                              rows.map((item, index) => ((item.conflict_id ?? `cnf_${index}`) === id ? { ...item, ...patch } : item))
                            )
                    }
                    pendingItems={isHistoricalView ? ((activeView.pending_items ?? []) as PendingItemRecord[]) : pendingDraft}
                    onChangePendingItem={
                      sideDirty
                        ? undefined
                        : (id, patch) =>
                            setPendingDraft((rows) =>
                              rows.map((item, index) => ((item.item_id ?? `pnd_${index}`) === id ? { ...item, ...patch } : item))
                            )
                    }
                    ambiguities={activeView.ambiguous_candidates ?? []}
                    clarificationDraft={scopedInspected ? (scopedInspected.clarifications ?? {}) : clarificationDraft}
                    onChangeClarification={
                      sideDirty ? undefined : (id, value) => setClarificationDraft((values) => ({ ...values, [id]: value }))
                    }
                    hasBlockingDraftChanges={blockingDirty}
                    onSaveBlockingDraft={canSaveDraft ? () => void submitPatchDraft(fileDirty) : undefined}
                    requiresDisclosure={pending && hasTopic}
                    disclosed={disclosed}
                    onChangeDisclosed={setDisclosed}
                    readOnly={!writable || !!staleSide || (evidenceOnly && !canAlign)}
                    busy={submitting}
                  />
                  {checking && canBatch && (canApprove || submitting || batchCheck) && (
                    <SignedProposalCheck
                      key={JSON.stringify([detail.manifest_sha256, detail.evidence_sha256, approveComment, disclosed])}
                      detail={detail}
                      resolution={approveResolution}
                      evidenceOnly={evidenceOnly}
                      disclosed={!!hasTopic && disclosed}
                      comment={approveComment.trim()}
                      submitting={submitting}
                      batchOnly={batchCheck}
                      close={() => setChecking(false)}
                      confirm={approve}
                      onFailure={previewFailure}
                      add={
                        selected.size >= 50 && !reviewed
                          ? undefined
                          : (confirmed) => {
                              choose(selectedId, {
                                detail,
                                confirmed,
                                comment: rejecting ? rejectReason : approveComment,
                                disclosed,
                              });
                              setChecking(false);
                            }
                      }
                    />
                  )}
                  <div ref={changes} tabIndex={-1} aria-label="提案变更" className="min-w-0 space-y-3">
                    {detail.source === 'b_zone_alignment' && (
                      <section className="min-w-0 space-y-2">
                        <h4 className="font-semibold">B 区证据</h4>
                        {activeView.evidence_items
                          ?.filter((item) => item.source_type === 'zone_b')
                          .map((item, i) => (
                            <EvidenceExcerptCard
                              key={String(item.evidence_id ?? i)}
                              compact
                              sourceType="zone_b"
                              excerpt={String(item.excerpt ?? '')}
                              versionId={String(item.version_id ?? '')}
                              targetRef={String(item.target_ref ?? '')}
                              docId={String(item.doc_id ?? '')}
                              scope={String(item.scope ?? '')}
                            />
                          ))}
                      </section>
                    )}
                    <ProposalChangesView
                      detail={
                        scopedInspected
                          ? {
                              ...detail,
                              ...scopedInspected,
                              semantic_diffs: scopedInspected.semantic_diffs,
                              semantic_diff_facts: scopedInspected.semantic_diff_facts,
                              evidence_only: evidenceOnly,
                              commit_status: null,
                            }
                          : detail
                      }
                      files={activeView.files}
                      evidenceOnly={evidenceOnly}
                      readOnly={
                        isHistoricalView || !!older || restrictedDraft || project.status !== 'active' || detail.status !== 'pending_review'
                      }
                      busy={submitting || sideDirty || conflictStale || !!topicBindings.length}
                      draftOverlays={isHistoricalView ? undefined : overlays}
                      activeFieldEdit={isHistoricalView ? undefined : target}
                      {...fileHandlers}
                    />
                    {canAlign &&
                      !evidenceOnly &&
                      !isHistoricalView &&
                      !older &&
                      project.status === 'active' &&
                      detail.source === 'manual' &&
                      detail.status === 'pending_review' && (
                        <details className={accordion}>
                          <summary>联合修改其他关联文件</summary>
                          <JointRevision
                            detail={detail}
                            onDenied={denyReview}
                            busy={!writable || sideDirty || !!target}
                            extra={jointExtras}
                            onChangeExtra={setJointExtras}
                            draftPath={jointPath}
                            onChangeDraftPath={setJointPath}
                            edits={effectiveFiles}
                            submit={(files, digest) => void submitPatchDraft(true, files, digest)}
                          />
                        </details>
                      )}
                  </div>
                  <details
                    className={accordion}
                    ref={evidence}
                    tabIndex={-1}
                    open={moreEvidence}
                    onToggle={(event) => setMoreEvidence(event.currentTarget.open)}
                  >
                    <summary>更多依据</summary>
                    <QuarantinedSources items={activeView.pending_items} />
                    {activeView.evidence_items?.map((item, index) => (
                      <FrozenEvidence key={index} item={item} testId={`evidence-anchor-${item.evidence_id ?? index}`} />
                    ))}
                    {activeView.evidence_refs?.map((ref, index) => (
                      <p key={index}>{ref}</p>
                    ))}
                    <label className="block">
                      审校依据
                      <textarea
                        className={`${field} block w-full`}
                        data-testid="input-evidence-rationale"
                        value={scopedInspected ? (scopedInspected.decision_rationale ?? '') : rationaleDraft}
                        disabled={!writable || sideDirty || (evidenceOnly && !canAlign)}
                        onChange={(event) => setRationaleDraft(event.target.value)}
                      />
                    </label>
                  </details>
                  <details className={accordion}>
                    <summary>影响范围与下游依赖</summary>
                    {Array.isArray(metrics) && !!metrics.length && <p>受影响指标 · {metrics.map(String).join('、')}</p>}
                    <ReviewImpact activeView={activeView} />
                  </details>
                  <details className={accordion}>
                    <summary>修订与审批记录</summary>
                    {detail.revisions.map((item) => (
                      <Button
                        key={item.revision}
                        disabled={submitting}
                        data-testid={`btn-inspect-rev-${item.revision}`}
                        onClick={() =>
                          item.revision === detail.current_revision ? returnToCurrent() : void handleInspectRevision(item.revision)
                        }
                      >
                        第 {item.revision} 次修订 · {item.summary_note}
                      </Button>
                    ))}
                    <DecisionHistory detail={detail} />
                  </details>
                  {pending && (
                    <details
                      className={accordion}
                      ref={tools}
                      tabIndex={-1}
                      open={assist}
                      onToggle={(event) => setAssist(event.currentTarget.open)}
                    >
                      <summary>修订辅助工具</summary>
                      <ReviewRegenerate
                        platformAdmin={platformAdmin}
                        key={detail.proposal_id + ':' + detail.current_revision}
                        detail={detail}
                        canGenerate={!!canRetryFeedback}
                        canMigrate={!!canRetryFeedback && !!canAlign && (detail.source !== 'b_zone_alignment' || project.type === 'warehouse')}
                        blocked={restrictedDraft || dirty || sideDirty || !!older}
                        busy={submitting}
                        onDenied={denyReview}
                        onBusy={setSubmitting}
                        onSave={(row) => {
                          choose(row.proposal_id);
                          saveDraft(row.proposal_id);
                          setDetail(row);
                          syncDraftBuffers(row);
                          setActionNotice('已保存待审修订 rev ' + row.current_revision + '，请重新核对。');
                          refreshQueue();
                        }}
                      />
                    </details>
                  )}
                  <ReviewAuditDetails
                    title="技术与审计标识"
                    subtitle=""
                    showEmpty
                    items={[
                      { label: '提案编号', value: detail.proposal_id },
                      { label: '当前最新修订', value: `rev ${detail.current_revision}`, testId: 'detail-current-revision' },
                      ...(isHistoricalView ? [{ label: '当前回溯修订', value: `rev ${scopedInspected!.revision}` }] : []),
                      { label: '原始状态码', value: detail.status, testId: 'detail-status' },
                      {
                        label: isHistoricalView ? `rev ${scopedInspected!.revision} 清单指纹 (SHA-256)` : '清单指纹 (SHA-256)',
                        value: activeView.manifest_sha256,
                        testId: 'detail-manifest-sha',
                      },
                      { label: 'C 区基准', value: activeView.base_c_commit ?? '未冻结', testId: 'frozen-base-c-commit' },
                      { label: '清单版本', value: activeView.manifest_version ?? 'v1' },
                      { label: 'A 区快照', value: activeView.a_snapshot_ref ?? 'a_snap_empty', testId: 'frozen-a-snapshot' },
                      ...(project.type === 'knowledge_only'
                        ? []
                        : [{ label: 'B 区快照', value: activeView.b_snapshot_ref ?? 'b_snap_empty', testId: 'frozen-b-snapshot' }]),
                      { label: '证据指纹', value: activeView.evidence_sha256 || '待补全', testId: 'frozen-evidence-sha' },
                      ...(!isHistoricalView
                        ? [
                            { label: 'Git 提交', value: detail.committed_sha, testId: 'committed-git-sha' },
                            { label: '构建任务', value: detail.build_job_id, testId: 'commit-build-job-id' },
                          ]
                        : []),
                    ]}
                  />
                  {!isHistoricalView && project.status === 'active' && (dirty || pending || reopenableStatus) && (
                    <ProposalActionBar
                      dirty={dirty}
                      pending={pending}
                      rejected={detail.status === 'rejected'}
                      submitting={submitting}
                      summaryNote={summaryNote}
                      setSummaryNote={setSummaryNote}
                      jointDirty={jointDirty}
                      reset={() => syncDraftBuffers(detail)}
                      canSaveDraft={canSaveDraft}
                      save={(check) => void submitPatchDraft(fileDirty, undefined, undefined, check)}
                      batchVisible={batchVisible}
                      canBatch={canBatch}
                      reviewed={!!reviewed}
                      toggleBatch={() => (reviewed ? choose(selectedId) : openCheck(!canApprove || rejecting))}
                      canDecide={writable && !sideDirty}
                      rejecting={rejecting}
                      toggleReject={() => {
                        if (rejecting) {
                          setRejectReason('');
                          if (reviewed) choose(selectedId, { ...reviewed, comment: '' });
                        }
                        setRejecting(!rejecting);
                        setChecking(false);
                      }}
                      rejectReason={rejectReason}
                      setRejectReason={(value) => {
                        setRejectReason(value);
                        if (reviewed) choose(selectedId, { ...reviewed, comment: value });
                      }}
                      reject={reject}
                      canEdit={!restrictedDraft && !evidenceOnly}
                      edit={() => {
                        setChecking(false);
                        jump(changes.current);
                      }}
                      canApprove={canApprove}
                      approveLabel={approveResolution.primaryLabel ?? '批准'}
                      openCheck={() => openCheck()}
                      canReopen={canReopen}
                      handleReopen={handleReopen}
                    />
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </div>
      {createOpen && canAlign && (
        <CreateProposalModal
          project={project}
          submitting={submitting}
          setSubmitting={setSubmitting}
          close={() => setCreateOpen(false)}
          denied={denyReview}
          created={(next) => {
            setCreateOpen(false);
            selectProposal(next.proposal_id);
            setDetail(next);
            syncDraftBuffers(next);
            setActionNotice('已登记审校提案。');
            refreshQueue();
          }}
        />
      )}
    </section>
  );
}
