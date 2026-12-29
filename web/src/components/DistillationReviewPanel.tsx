import { ReviewSummary, ReviewOverview, ReviewSources, STAGES } from './ReviewOverview';
import { MigrationRun } from './MigrationRun';
import { InteractionTraceViewer } from './InteractionTraceViewer';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { TextField } from './ui/FormControls';
import { IconButton } from './ui/IconButton';
import { Notice } from './ui/Notice';
import { Toolbar } from './ui/Toolbar';
import { formatShortTime, labelOf, SOURCE_CHANNEL_LABELS, VERDICT_OPTIONS, waitingLabels } from '../lib/reviewLabels';
import {
  resolvePrimaryStatus,
  resolveSourcePresentation,
  formatProposerText,
  formatReviewerText,
  getLayerSummary,
  summarizeBusinessRisks,
  resolveApproveAction,
} from '../lib/reviewPresentation';
import {
  createEmptyDraft,
  setFieldEdit,
  undoFieldEdit,
  setFileSourceEdit,
  undoFileEdit,
  buildPatchFilesPayload,
  getEffectiveFilePreview,
  getEffectiveFieldText,
  computeLineDiff,
} from '../lib/reviewDraft';
import { submitSignedDecision, type SignedBatchRequest } from '../lib/reviewPreview';
import { locateSemanticField } from './SemanticFile';
import { ReviewJoin } from './JoinEvidence';
import { ReviewProposalQueue, type ReviewQueueTab } from './ReviewProposalQueue';
import { ProposalHeaderCard } from './ProposalHeaderCard';
import { ProposalChangesView, fieldOverrideKey, type ActiveFieldEdit, type FileDraftOverlay } from './ProposalChangesView';
import { ProposalRequirements } from './ProposalRequirements';
import { SignedProposalCheck } from './SignedProposalCheck';
import { EvidenceExcerptCard } from './EvidenceExcerptCard';
import { ReviewAuditDetails } from './ReviewAuditDetails';
import { EvolutionInboxQueue, rowKey, type QueueFilter } from './EvolutionInboxQueue';
import { ClaimGroupsBar } from './ClaimGroupsBar';
import { filesConfirmed, isEvidenceOnly } from '../lib/reviewFileChecks';
import { CaseVerificationCard, EvolutionFunnelPanel, type VerificationDraft } from './EvolutionFunnelPanel';
import { EvolutionGovernancePanel } from './EvolutionGovernancePanel';
import { PromotionPlannerPanel } from './PromotionPlannerPanel';
import { StatusBadge } from './ui/StatusBadge';
import { useUnsavedChanges } from './UnsavedChanges';
import { EvidenceChanges, PublishedRevision } from './EvidenceRelease';
import { AlignmentReview } from './AlignmentReview';
import { ReviewRegenerate } from './ReviewRegenerate';
import { ReviewWorkspace, emptySide, disclosureReady, missingApprovalPermission, useReview, field, type Draft } from './ReviewBatch';
import { FeedbackPanel } from './FeedbackPanel';
import { useCallback, useContext, useEffect, useId, useMemo, useLayoutEffect, useRef, useState } from 'react';
import { AlertTriangle, ArrowLeft, Ellipsis, FileSearch, Plus, RefreshCw } from 'lucide-react';
import type { components } from '../api/schema.generated';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import {
  createDistillationProposal,
  pendingProposalMessage,
  proposalReceiptPending,
  decideDistillationItem,
  getDistillationItem,
  getEvolutionCase,
  getEvolutionInbox,
  reconcileCommitGroup,
  type EvolutionCase,
  type InboxPage,
  type InboxRow,
  type ResolutionOp,
  getDistillationRevision,
  listDistillationItems,
  patchDistillationDraft,
  reopenDistillationItem,
  type DistillationProposalDetail,
  type DistillationProposalSummary,
  type DistillationRevisionDetail,
  type EvidenceConflictInput,
  type PendingVerificationItemInput,
} from '../lib/distillationApi';
import { TopicReview, type Binding, type Row as TopicRow } from './KnowledgeTopics';
import ontologyTemplate from './adp/ontology/air.ontology.yaml?raw';
import { AssignOntology, JointRevision, ScenarioDelivery } from './ScenarioReview';
import { commitApprovedRevision, reconcileZoneCCommit, type BatchChange } from '../lib/semanticsApi';
import { AccessibleModal } from './AccessibleModal';
import { FrozenEvidence, QuarantinedSources } from './ReviewEvidence';
import { DecisionHistory, ReviewImpact, ProposalContext } from './ReviewImpact';
import {
  isVerifiableSource,
  detectBlockingGate,
  remainingVerifications,
  type ConflictRecord,
  type PendingItemRecord,
} from '../lib/reviewGates';
import { RequestStateView, toErrorState, type ErrorBannerState } from './RequestStateView';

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

function defaultSourceForSubView(subView: string | null): string {
  if (subView === 'alignment') return 'b_zone_alignment';
  return '';
}

export function DistillationReviewPanel(props: DistillationReviewPanelProps) {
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
      <Channel key={`${props.subView}:${window.location.search}`} {...props} />
    </ReviewWorkspace>
  );
}

function Channel(props: DistillationReviewPanelProps) {
  const channel = props.subView;
  if (channel === 'alignment') {
    if (props.project.type !== 'warehouse') return <p role="alert">纯知识项目不支持 B-C 对齐。</p>;
    if (props.canAlign)
      return (
        <AlignmentReview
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
  const { refreshed, selected, choose, drafts, saveDraft, queues, inboxFilters, deny, sideDrafts, saveSide } = useReview();
  const panel = useRef<HTMLElement>(null);
  const titleId = useId();
  const rowButtons = useRef(new Map<string, HTMLButtonElement>());
  const key = subView || 'all';
  const deepId =
    key === 'all' && window.location.pathname === '/p/' + encodeURIComponent(project.project_id) + '/distillation/all'
      ? new URLSearchParams(window.location.search).get('proposal')
      : null;
  const summary = useContext(ReviewSummary);
  const deepLink = key === 'all' && !fixedId ? new URLSearchParams(window.location.search) : null;
  const migration = deepLink?.get('migration');
  const showInbox = !!migration || deepLink?.get('view') === 'actionable' ||
    (!!summary && !!deepLink && !deepId && !queues.has(key));
  const restoredWork = useRef(migration);
  const cached = deepId || showInbox ? undefined : queues.get(key);
  const [tab, setTab] = useState<ReviewQueueTab>(showInbox ? 'clues' : cached?.tab ?? 'pending');
  const [pendingTotal, setPendingTotal] = useState<number | null>(null);
  const [menu, setMenu] = useState(false);
  const [batchMode, setBatchMode] = useState(false);
  const [assist, setAssist] = useState(false);
  const [moreEvidence, setMoreEvidence] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const [checking, setChecking] = useState(false);
  const [batchCheck, setBatchCheck] = useState(false);
  function openCheck(forBatch = false) {
    setBatchCheck(forBatch);
    setChecking(true);
  }
  const [target, setTarget] = useState<ActiveFieldEdit>();
  const [reviewDraft, setReviewDraft] = useState(createEmptyDraft);
  const [jointExtras, setJointExtras] = useState<BatchChange[]>([]);
  const [jointPath, setJointPath] = useState('');
  const jointDirty = jointExtras.length > 0 || !!jointPath.trim();
  const changes = useRef<HTMLDivElement>(null);
  const evidence = useRef<HTMLDetailsElement>(null);
  const tools = useRef<HTMLDetailsElement>(null);
  const restoredCase = useRef(cached?.caseId);
  function jump(element: HTMLElement | null) {
    element?.focus({ preventScroll: true });
    element?.scrollIntoView?.({ block: 'start' });
  }
  const [tool, setTool] = useState<'治理策略' | '演进漏斗' | '交互记录' | null>(null);
  const [inbox, setInbox] = useState<InboxPage>();
  const [inboxFilter, setInboxFilter] = useState<QueueFilter>(() => {
    if (migration) return {source:'migration', keyword:migration};
    if (showInbox) return { view: 'actionable' };
    return deepId ? {} : (inboxFilters.get(key) ?? {});
  });
  const [expired, setExpired] = useState(false);
  const [focus, setFocus] = useState(false);
  const [currentRow, setCurrentRow] = useState<InboxRow>();
  const [governanceOpened, setGovernanceOpened] = useState(false);
  const [verificationDrafts, setVerificationDrafts] = useState(new Map<string, VerificationDraft>());
  const [verificationNotice, setVerificationNotice] = useState('');
  const [funnelRevision, setFunnelRevision] = useState(0);
  const activeRow = useRef<InboxRow | undefined>(undefined);
  const verifiedCase = useRef<string | null>(null);
  const selectionSeq = useRef(0);
  useUnsavedChanges(verificationDrafts.size > 0);

  const snapshot = useRef<string | undefined>(undefined);
  const restoredId = useRef(cached?.id);
  const [older, setOlder] = useState<Draft | null>(null);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const [page, setPage] = useState(cached?.page ?? 1);
  const [total, setTotal] = useState(0);
  const initialSearch = cached?.search ?? '';
  const [search, setSearch] = useState(initialSearch);
  const [layer, setLayer] = useState(cached?.layer ?? '');
  const [sourceFilter, setSourceFilter] = useState<string>(() => cached?.sourceFilter ?? defaultSourceForSubView(subView));
  const [statusFilter, setStatusFilter] = useState(cached?.statusFilter ?? '');
  const [items, setItems] = useState<DistillationProposalSummary[]>([]);
  const [listLoading, setListLoading] = useState<boolean>(true);
  const [listError, setListError] = useState<ErrorBannerState | null>(null);

  const [selection, setSelection] = useState<{ projectId: string; proposalId: string } | null>(
    deepId ? { projectId: project.project_id, proposalId: deepId } : null
  );
  const selectedId = fixedId ?? (selection?.projectId === project.project_id ? selection.proposalId : null);
  const [mobileShowDetail, setMobileShowDetail] = useState<boolean>(!!deepId);

  const detailPanelRef = useRef<HTMLDivElement>(null);
  const returning = useRef<string | null>(null);
  useEffect(() => {
    if (mobileShowDetail) detailPanelRef.current?.focus({ preventScroll: true });
  }, [mobileShowDetail]);
  useEffect(() => {
    if (!mobileShowDetail && returning.current && !listLoading) {
      rowButtons.current.get(returning.current)?.focus();
      returning.current = null;
    }
  }, [mobileShowDetail, selectedId, listLoading]);
  const [detail, setDetail] = useState<DistillationProposalDetail | null>(null);
  const [inspectedRevision, setInspectedRevision] = useState<DistillationRevisionDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [actionError, setActionError] = useState<ErrorBannerState | null>(null);
  const [conflictStale, setConflictStale] = useState<boolean>(false);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState<boolean>(false);

  const [conflictsDraft, setConflictsDraft] = useState<ConflictRecord[]>([]);
  const [pendingDraft, setPendingDraft] = useState<PendingItemRecord[]>([]);
  const [rationaleDraft, setRationaleDraft] = useState<string>('');
  const [topicBindings, setTopicBindings] = useState<Binding[]>([]);
  const [disclosed, setDisclosed] = useState(false);
  const [summaryNote, setSummaryNote] = useState<string>('');
  const [reviewComment, setReviewComment] = useState<string>('');
  const [clarificationDraft, setClarificationDraft] = useState<Record<string, string>>({});

  const [createOpen, setCreateOpen] = useState<boolean>(false);
  const createRequestId = useRef<string | null>(null);
  function closeCreate() {
    if (submitting) return;
    createRequestId.current = null;
    setCreateOpen(false);
    setActionError(null);
  }
  const [newSource, setNewSource] = useState<'manual' | 'b_zone_alignment' | 'unassigned'>(canAlign ? 'manual' : 'b_zone_alignment');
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
  const [newOldField, setNewOldField] = useState<string>('');
  const [newNewField, setNewNewField] = useState<string>('');

  const queueGuardRef = useRef(new RequestGenerationGuard());
  const patchGuardRef = useRef(new RequestGenerationGuard());
  const detailGuardRef = useRef(new RequestGenerationGuard());
  useEffect(() => {
    if (!fixedId && !listLoading)
      queues.set(key, {
        tab,
        caseId: currentRow?.case_id ?? undefined,
        page,
        search,
        layer,
        sourceFilter,
        statusFilter,
        id: selectedId ?? undefined,
      });
  }, [tab, currentRow, fixedId, listLoading, queues, key, page, search, layer, sourceFilter, statusFilter, selectedId]);

  useEffect(() => {
    const qGuard = queueGuardRef.current;
    const pGuard = patchGuardRef.current;
    const dGuard = detailGuardRef.current;
    return () => {
      qGuard.abort();
      pGuard.abort();
      dGuard.abort();
    };
  }, []);

  // Invalidate both in-flight reads and writes before a new selection can paint, including A → B → A.
  useLayoutEffect(() => {
    setSubmitting(false);
    const patch = patchGuardRef.current;
    return () => patch.abort();
  }, [project.project_id, selectedId, detail?.current_revision]);
  useLayoutEffect(() => {
    const read = detailGuardRef.current;
    return () => read.abort();
  }, [project.project_id, selectedId]);

  const denyReview = useCallback(
    (result: Pick<ApiResult<unknown>, 'httpStatus' | 'code' | 'message' | 'requestId' | 'kind'>) => {
      patchGuardRef.current.abort();
      detailGuardRef.current.abort();
      queueGuardRef.current.abort();
      setSubmitting(false);
      setListLoading(false);
      setDetailLoading(false);
      setDetail(null);
      setInspectedRevision(null);
      setSelection(null);
      setCurrentRow(undefined);
      activeRow.current = undefined;
      verifiedCase.current = null;
      selectionSeq.current += 1;
      setTool(null);
      setGovernanceOpened(false);
      setVerificationDrafts(new Map());
      setVerificationNotice('');
      setItems([]);
      setReviewDraft(createEmptyDraft());
      setJointExtras([]);
      setJointPath('');
      setReviewComment('');
      setSummaryNote('');
      setConflictsDraft([]);
      setPendingDraft([]);
      setRationaleDraft('');
      setClarificationDraft({});
      setActionNotice(null);
      setActionError(null);
      setListError({ kind: 'forbidden', code: result.code, message: result.message, requestId: result.requestId });
      drafts.clear();
      deny();
      onDenied?.();
      if (result.httpStatus === 401) {
        const { code, message, requestId } = result;
        onUnauthorized?.({ code, message, requestId });
      }
    },
    [onUnauthorized, onDenied, drafts, deny]
  );

  const returnToCurrent = useCallback(() => {
    detailGuardRef.current.abort();
    setInspectedRevision(null);
  }, []);

  const syncDraftBuffers = useCallback((loaded: DistillationProposalDetail) => {
    setTarget(undefined);
    setChecking(false);
    setBatchCheck(false);
    setRejecting(false);
    setMoreEvidence(false);
    setAssist(!!loaded.synthesis_blocked || loaded.source === 'migration');
    setOlder(null);
    setTopicBindings([]);
    setDisclosed(false);
    setReviewDraft(createEmptyDraft());
    setJointExtras([]);
    setJointPath('');
    setSummaryNote('');
    setReviewComment('');
    setClarificationDraft(loaded.clarifications ?? {});
    setConflictsDraft((loaded.conflicts ?? []) as ConflictRecord[]);
    setPendingDraft((loaded.pending_items ?? []) as PendingItemRecord[]);
    setRationaleDraft(loaded.decision_rationale ?? '');
    returnToCurrent();
    setConflictStale(false);
  }, [returnToCurrent]);

  const queryRef = useRef({ sourceFilter, statusFilter, layer, page, search });
  queryRef.current = { sourceFilter, statusFilter, layer, page, search };

  // rowKey prefers case_id. A case survives replacement or removal of its proposal.
  const reconcileRow = useCallback(
    (updated: InboxRow, expected?: InboxRow) => {
      const current = activeRow.current ?? expected;
      if (!current || rowKey(updated) !== rowKey(current)) return;
      if (current.generation != null && updated.generation != null && updated.generation < current.generation) return;
      activeRow.current = updated;
      setCurrentRow(updated);
      if (current.proposal_id === updated.proposal_id) return;
      if (updated.case_id) {
        setVerificationDrafts((previous) => {
          if (!previous.has(updated.case_id!)) return previous;
          const next = new Map(previous);
          next.delete(updated.case_id!);
          return next;
        });
      }
      if (current.proposal_id) choose(current.proposal_id);
      detailGuardRef.current.abort();
      setDetail(null);
      setInspectedRevision(null);
      setSelection(updated.proposal_id ? { projectId: project.project_id, proposalId: updated.proposal_id } : null);
      setFocus(false);
    },
    [choose, project.project_id]
  );

  const loadQueue = useCallback(async () => {
    if (fixedId) return;
    const { generation, signal } = queueGuardRef.current.next();
    const activeQuery = queryRef.current;
    setListLoading(true);
    setListError(null);
    if (tab === 'clues') {
      const { preset, ...filters } = inboxFilter;
      const result = await getEvolutionInbox(
        project.project_id,
        {
          ...filters,
          page_size: 20,
          page: snapshot.current ? (filters.page ?? 1) : 1,
          snapshot_id: snapshot.current,
        },
        signal
      );
      if (signal.aborted || !queueGuardRef.current.isCurrent(generation)) return;
      if ([401, 403].includes(result.httpStatus)) return denyReview(result);
      if (result.httpStatus === 409) {
        setExpired(true);
        setListLoading(false);
        if (!snapshot.current) setListError(toErrorState(result));
        return;
      }
      if (result.ok && typeof result.data?.snapshot_id === 'string' && result.data.snapshot_id.trim() && Array.isArray(result.data.items)) {
        const data = result.data;

        snapshot.current = data.snapshot_id;
        const rows = [...new Map(data.items.filter((row) => row.case_id || row.proposal_id || row.work_id).map((row) => [rowKey(row), row])).values()];
        const active = activeRow.current;
        const startSeq = selectionSeq.current;
        const match = active && rows.find((item) => rowKey(item) === rowKey(active));
        if (!match && active) setCurrentRow((current) => current ?? active);
        setInbox({ ...data, items: rows });
        setExpired(false);
        setListLoading(false);
        inboxFilters.set(key, { ...inboxFilter, page: 1 });
        // Prune stale verification drafts for any returned case that is no longer verifiable or switched proposals.
        setVerificationDrafts((previous) => {
          if (!previous.size) return previous;
          let changed = false;
          const next = new Map(previous);
          for (const item of rows) {
            if (!item.case_id) continue;
            const saved = next.get(item.case_id);
            if (!saved) continue;
            const verifiable = ['PUBLISHED_UNVERIFIED', 'COMMITTED', 'VERIFIED_RESOLVED'].includes(item.status);
            if (!verifiable || (saved.proposalId ?? null) !== (item.proposal_id ?? null)) {
              next.delete(item.case_id);
              changed = true;
            }
          }
          return changed ? next : previous;
        });
        const prior = restoredId.current;
        restoredId.current = undefined;
        const restored = rows.find((item) =>
          restoredWork.current ? item.work_id === restoredWork.current :
          restoredCase.current ? item.case_id === restoredCase.current : prior && item.proposal_id === prior
        );
        restoredWork.current = null;
        restoredCase.current = undefined;
        if (restored && !active) {
          setCurrentRow(restored);
          setMobileShowDetail(true);
          if (restored.proposal_id) setSelection({ projectId: project.project_id, proposalId: restored.proposal_id });
        }
        if (match) reconcileRow(match);
        // An open case (verified locally or mutated externally) can leave the active filter while its detail remains open.
        const wasVerified = !!verifiedCase.current;
        const caseId = verifiedCase.current ?? (!match ? (active?.case_id ?? null) : null);
        if (caseId && !rows.some((item) => item.case_id === caseId)) {
          const latest = await getEvolutionCase(project.project_id, caseId, signal);
          if (!queueGuardRef.current.isCurrent(generation) || latest.aborted) return;
          if (selectionSeq.current !== startSeq) {
            verifiedCase.current = null;
            return;
          }
          if ([401, 403].includes(latest.httpStatus)) return denyReview(latest);
          const updated = latest.data;
          if (latest.ok && updated?.case_id === caseId) {
            reconcileRow(updated, active);
          } else if (wasVerified || latest.httpStatus === 0 || latest.httpStatus >= 500) {
            setListError({
              kind: 'error',
              message: wasVerified ? '无法核对复验后的事项，请刷新列表。' : '当前打开事项的最新状态尚未确认，请刷新列表后再操作。',
              requestId: latest.requestId,
            });
          }
        }
        verifiedCase.current = null;
        return;
      }
      setListError(result.ok ? { kind: 'error', message: '事项列表缺少有效快照，请重试。' } : toErrorState(result));
      setListLoading(false);
      return;
    }
    const res = await listDistillationItems(
      project.project_id,
      {
        source: activeQuery.sourceFilter || undefined,
        status: tab === 'pending' ? 'pending_review' : activeQuery.statusFilter || undefined,
        layer: activeQuery.layer,
        page: activeQuery.page,
        keyword: activeQuery.search,
      },
      signal
    );
    if (!queueGuardRef.current.isCurrent(generation) || res.aborted) {
      return;
    }
    if (!res.ok || !res.data) {
      if (res.httpStatus === 401 || res.httpStatus === 403) return denyReview(res);
      setListError(toErrorState(res));
      setItems([]);
      setListLoading(false);
      return;
    }
    const nextItems = (res.data.items ?? []).filter((row) => row.project_id === project.project_id);
    const count = res.data.total ?? nextItems.length;
    setTotal(count);
    if (tab === 'pending') setPendingTotal(count);
    if (activeQuery.page > 1 && !nextItems.length && count <= (activeQuery.page - 1) * 20) {
      setPage(Math.max(1, Math.ceil(count / 20)));
      return;
    }
    setItems(nextItems);
    setListLoading(false);

    const prior = restoredId.current;
    restoredId.current = undefined;
    setSelection((current) => {
      if (current) return current;
      const id = prior;
      return id && nextItems.some((item) => item.proposal_id === id) ? { projectId: project.project_id, proposalId: id } : null;
    });
  }, [
    denyReview,
    reconcileRow,
    fixedId,
    project.project_id,
    sourceFilter,
    statusFilter,
    layer,
    page,
    search,
    inboxFilter,
    deepId,
    key,
    inboxFilters,
    tab,
  ]);

  const loadDetail = useCallback(
    async (proposalId: string, notice: string | null = null) => {
      setChecking(false);
      const { generation, signal } = detailGuardRef.current.next();
      setDetailLoading(true);
      setDetail(null);
      setActionNotice(notice);
      setReviewComment('');
      setActionError(null);
      setConflictStale(false);
      const res = await getDistillationItem(project.project_id, proposalId, signal);
      if (!detailGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      setDetailLoading(false);
      if (!res.ok || !res.data) {
        if (res.httpStatus === 401 || res.httpStatus === 403) return denyReview(res);
        setActionError(toErrorState(res));
        return;
      }
      const channel = subView === 'alignment' ? 'b_zone_alignment' : subView;
      if (
        res.data.proposal_id !== proposalId ||
        res.data.project_id !== project.project_id ||
        (fixedId && res.data.source !== channel && !res.data.revision_sources?.some((s) => s.source_channel === channel))
      ) {
        setDetail(null);
        setActionError(toErrorState({ ...res, code: 'PROPOSAL_MISMATCH', message: '关联提案与当前来源不符' }));
        return;
      }
      setDetail(res.data);
      syncDraftBuffers(res.data);
      const reviewed = selectedRef.current.get(proposalId);
      const sameReviewed =
        !!reviewed &&
        reviewed.detail.current_revision === res.data.current_revision &&
        reviewed.detail.manifest_sha256 === res.data.manifest_sha256 &&
        reviewed.detail.evidence_sha256 === res.data.evidence_sha256;
      if (
        sameReviewed &&
        reviewed.disclosed &&
        disclosureReady(res.data, true) &&
        filesConfirmed(res.data, reviewed.confirmed) &&
        JSON.stringify(reviewed.detail.impact_summary?.topic_evidence) === JSON.stringify(res.data.impact_summary?.topic_evidence)
      )
        setDisclosed(true);
      const cache = drafts.get(proposalId);
      setReviewComment(sameReviewed ? reviewed.comment : '');
      if (!cache) return;
      const old = cache.detail;
      if (
        old.current_revision !== res.data.current_revision ||
        old.status !== res.data.status ||
        old.manifest_sha256 !== res.data.manifest_sha256 ||
        old.evidence_sha256 !== res.data.evidence_sha256
      ) {
        setOlder(cache);
        return;
      }
      setReviewComment(cache.reviewComment);
      setTarget(cache.target);
      setReviewDraft(cache.reviewDraft);
      setJointExtras(cache.jointExtras);
      setJointPath(cache.jointPath);
      setRejecting(!!cache.reviewComment);
      setConflictsDraft(cache.conflictsDraft);
      setPendingDraft(cache.pendingDraft);
      setRationaleDraft(cache.rationaleDraft);
      setSummaryNote(cache.summaryNote);
      setClarificationDraft(cache.clarificationDraft);
      setTopicBindings(cache.topicBindings ?? []);
    },
    [denyReview, fixedId, project.project_id, subView, syncDraftBuffers]
  );

  function refreshQueue(reloadDetail = false) {
    summary?.refresh();
    snapshot.current = undefined;
    if (tab === 'clues' && inbox && inboxFilter.page !== 1) setInboxFilter({ ...inboxFilter, page: 1 });
    else void loadQueue();
    if (reloadDetail && selectedId) void loadDetail(selectedId);
  }
  useEffect(() => {
    snapshot.current = undefined;
    if (refreshed.length) summary?.refresh();
  }, [refreshed, summary?.refresh]);
  useEffect(() => {
    void loadQueue();
  }, [loadQueue, refreshed]);

  useEffect(() => {
    setChecking(false);
    if (selectedId) {
      setMobileShowDetail(true);
      void loadDetail(selectedId);
    } else {
      detailGuardRef.current.abort();
      setDetailLoading(false);
      if (!activeRow.current) setMobileShowDetail(false);
      setDetail(null);
      setInspectedRevision(null);
    }
  }, [selectedId, loadDetail]);

  useEffect(() => {
    if (selectedId && refreshed.includes(selectedId)) void loadDetail(selectedId);
  }, [refreshed]);

  const handleInspectRevision = async (rev: number) => {
    if (!detail) return;
    const { generation, signal } = detailGuardRef.current.next();
    setActionError(null);
    const res = await getDistillationRevision(project.project_id, detail.proposal_id, rev, signal);
    if (!detailGuardRef.current.isCurrent(generation) || res.aborted) return;
    if (!res.ok || !res.data) {
      if ([401, 403].includes(res.httpStatus)) return denyReview(res);
      setActionError(toErrorState(res));
      return;
    }
    if (res.data.project_id !== project.project_id || res.data.proposal_id !== detail.proposal_id || res.data.revision !== rev) return;
    setChecking(false);
    setInspectedRevision(res.data);
  };

  function beginReviewAction() {
    setSubmitting(true);
    setActionError(null);
    setActionNotice(null);
  }

  function acceptRevision(
    signal: AbortSignal,
    res: ApiResult<DistillationProposalDetail>,
    conflict?: 'draft' | 'decision' | 'create'
  ): res is ApiResult<DistillationProposalDetail> & { data: DistillationProposalDetail } {
    if (signal.aborted) return false;
    setSubmitting(false);
    if (res.ok && res.data) {
      const row = res.data;
      if (
        row.project_id === project.project_id &&
        (conflict === 'create' ||
          (detail &&
            row.source === detail.source &&
            row.proposal_id === selectedId &&
            row.current_revision === detail.current_revision + (conflict === 'decision' ? 0 : 1)))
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
    setReviewComment('');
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
    if (!detail || !writable || dirty || sideDirty || !reviewComment.trim()) return;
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
        comment: reviewComment.trim(),
      },
      signal
    );
    if (!acceptRevision(signal, res, 'decision')) return;
    if (res.data.status !== 'rejected') return setActionError({ kind: 'error', message: '未确认驳回结果，请刷新核对。' });
    saved(res.data);
    setActionNotice(`已在 rev ${res.data.current_revision} 记录驳回并保留全部证据与差异。`);
  }
  const handleCommit = async (action: 'commit' | 'reconcile') => {
    if (!detail || detail.delivery?.group_id) return;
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
              commit_message: reviewComment.trim() || detail.title,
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
        comment: reviewComment.trim() || (detail.status === 'rejected' ? '重新提交审校' : '重开审校'),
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
    setReviewComment('');
    requestAnimationFrame(() => jump(changes.current));
    setActionNotice(`已重开为 rev ${res.data.current_revision}（保留历史审校结论）。`);
    refreshQueue();
  };

  const handleCreateProposal = async () => {
    if (submitting || (!canAlign && newSource !== 'b_zone_alignment')) return;
    createRequestId.current ??= crypto.randomUUID();
    setSubmitting(true);
    setActionError(null);
    const fieldPairs =
      newSource === 'b_zone_alignment' && newOldField.trim() && newNewField.trim()
        ? [
            {
              old_field: newOldField.trim(),
              new_field: newNewField.trim(),
              target_asset: newFilePath.trim(),
              status: 'matched',
            },
          ]
        : [];
    const { signal } = patchGuardRef.current.next();
    const { dependencies, evidence, ...metric } = pendingMetric;
    const res = await createDistillationProposal(
      project.project_id,
      newSource === 'unassigned'
        ? {
            source: 'manual',
            title: newTitle.trim() || metric.display_name,
            summary: '待归属本体',
            decision_rationale: '',
            unassigned_metric: { ...metric, depends_on_metrics: dependencies.split(/[,，\s]+/).filter(Boolean) },
            evidence_items: [{ source_type: 'manual', excerpt: evidence, scope: '', target_ref: metric.ref }],
          }
        : {
            source: newSource,
            title: newTitle.trim() || newFilePath.trim(),
            summary: newSource === 'manual' ? newSummary.trim() : '',
            files: [
              {
                file_path: newFilePath.trim(),
                operation: newOperation,
                yaml_content: newYaml,
              },
            ],
            ...(newSource === 'b_zone_alignment' && { field_pairs: fieldPairs }),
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
    if (!acceptRevision(signal, res, 'create')) return;
    createRequestId.current = null;
    setNewOldField('');
    setNewNewField('');
    setCurrentRow(undefined);
    setCreateOpen(false);
    setNewTitle('');
    setPendingMetric({ ref: '', display_name: '', business_formula: '', pending_reason: '', dependencies: '', evidence: '' });
    setNewSummary('');
    setDetail(res.data);
    syncDraftBuffers(res.data);
    setSelection({ projectId: project.project_id, proposalId: res.data.proposal_id });
    setMobileShowDetail(true);
    setActionNotice('已登记审校提案。');
    refreshQueue();
  };

  const overlays = useMemo(() => {
    const result: Record<string, FileDraftOverlay> = {};
    if (detail)
      for (const file of detail.files) {
        const path = file.file_path;
        const preview = getEffectiveFilePreview(detail, reviewDraft, path);
        const edits = Object.values(reviewDraft[path]?.fieldEdits ?? {});
        const diff = preview.dirty && !preview.parseError ? computeLineDiff(file.yaml_content, preview.content) : undefined;
        result[path] = {
          dirty: preview.dirty,
          effectiveContent: preview.content,
          parseError: preview.parseError,
          fieldOverrides: Object.fromEntries(edits.map((edit) => [fieldOverrideKey(edit.ref, edit.key), edit.text])),
          liveDiffText:
            diff &&
            [
              `@@ -1,${diff.filter((line) => line.type !== 'add').length} +1,${diff.filter((line) => line.type !== 'del').length} @@`,
              ...diff.map((line) => ({ add: '+', del: '-', context: ' ' })[line.type] + line.text),
            ].join('\n'),
        };
      }
    return result;
  }, [detail, reviewDraft]);
  const effectiveFiles = useMemo(
    () => Object.fromEntries(Object.entries(overlays).map(([path, overlay]) => [path, overlay.effectiveContent])),
    [overlays]
  );
  const fileDirty = Object.values(overlays).some((file) => file.dirty);
  const blockingDirty =
    !!detail &&
    JSON.stringify([conflictsDraft, pendingDraft, clarificationDraft]) !==
      JSON.stringify([detail.conflicts ?? [], detail.pending_items ?? [], detail.clarifications ?? {}]);
  const dirty =
    !!detail &&
    (!!target ||
      topicBindings.length > 0 ||
      !!summaryNote ||
      fileDirty ||
      jointDirty ||
      blockingDirty ||
      rationaleDraft !== (detail.decision_rationale ?? ''));
  useLayoutEffect(() => {
    if (!detail || detail.proposal_id !== selectedId || older) return;
    if (dirty || reviewComment)
      saveDraft(detail.proposal_id, {
        detail,
        target,
        reviewDraft,
        jointExtras,
        jointPath,
        conflictsDraft,
        pendingDraft,
        rationaleDraft,
        summaryNote,
        clarificationDraft,
        reviewComment,
        topicBindings,
      });
    else saveDraft(detail.proposal_id);
  }, [
    detail,
    selectedId,
    older,
    dirty,
    saveDraft,
    target,
    reviewDraft,
    jointExtras,
    jointPath,
    conflictsDraft,
    pendingDraft,
    rationaleDraft,
    summaryNote,
    clarificationDraft,
    reviewComment,
    topicBindings,
  ]);
  const currentDetailLoaded = !!detail && detail.proposal_id === selectedId && !older;
  useUnsavedChanges(
    dirty ||
      !!reviewComment ||
      !!older ||
      (!!selectedId && !currentDetailLoaded && drafts.has(selectedId)) ||
      [...drafts.keys()].some((id) => id !== selectedId)
  );
  const assetsRequired = detail ? missingApprovalPermission(detail, !!canAlign) : '';
  const scopedDetail = detail?.project_id === project.project_id && detail.proposal_id === selectedId ? detail : null;
  const scopedInspected =
    scopedDetail && inspectedRevision?.proposal_id === selectedId && inspectedRevision.project_id === project.project_id
      ? inspectedRevision
      : null;
  const activeView = scopedInspected ?? scopedDetail;
  const isHistoricalView = scopedInspected !== null;
  const evidenceOnly = scopedInspected
    ? !!scopedInspected.impact_summary?.evidence_only
    : !!scopedDetail && isEvidenceOnly(scopedDetail);
  const restrictedDraft = !canAlign && (detail?.source === 'manual' || evidenceOnly);
  const hasTopic = activeView?.files.some((f) => f.layer === 'knowledge');
  const topicRows = (activeView?.impact_summary?.topic_evidence ?? []) as TopicRow[];

  const row = currentRow ?? inbox?.items.find((item) => selectedId && item.proposal_id === selectedId);
  useLayoutEffect(() => {
    activeRow.current = row;
  }, [row]);
  const selectedCase = !!(row?.case_id || row?.work_id) && !row.proposal_id;
  const writable = scopedDetail?.status === 'pending_review' && !isHistoricalView && !older && !conflictStale && project.status === 'active' && !submitting;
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
  const canApprove = !approvalBlocked && approveResolution.enabled && (evidenceOnly || !!detail?.files.length);
  const pending = !!scopedDetail && !isHistoricalView && project.status === 'active' && scopedDetail.status === 'pending_review';
  const canBatch = pending && !dirty && !sideDirty && !older && !conflictStale && !!detail?.manifest_sha256 && !!detail.evidence_sha256;
  useLayoutEffect(() => {
    if (dirty || sideDirty || conflictStale || (hasTopic && !disclosed)) setChecking(false);
  }, [dirty, sideDirty, conflictStale, hasTopic, disclosed]);
  const batchVisible = batchMode || selected.size > 0;
  const reviewed = selectedId ? selected.get(selectedId) : undefined;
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
    else if (reviewed.comment !== reviewComment) choose(prior.proposal_id, { ...reviewed, comment: reviewComment });
  }, [reviewed, scopedDetail, canBatch, disclosed, choose, reviewComment]);
  function openInbox(next: QueueFilter) {
    selectRow();
    setTab('clues');
    snapshot.current = undefined;
    setExpired(false);
    setInbox(undefined);
    setInboxFilter({ ...next, page:1 });
  }
  function workDone() {
    if (migration) openInbox({ view: 'actionable' });
    else selectRow();
    refreshQueue();
  }
  function selectProposal(id?: string) {
    const focused = focus;
    selectRow();
    if (id) {
      setFocus(focused);
      returning.current = null;
      setSelection({ projectId: project.project_id, proposalId: id });
      setMobileShowDetail(true);
    } else returning.current = selectedId;
  }
  function selectRow(item?: InboxRow) {
    selectionSeq.current += 1;
    verifiedCase.current = null;
    if (!item && row) returning.current = rowKey(row);
    activeRow.current = item;
    setVerificationNotice('');
    setCurrentRow(item);
    setSelection(item?.proposal_id ? { projectId: project.project_id, proposalId: item.proposal_id } : null);
    setMobileShowDetail(!!item);
    if (!item) setFocus(false);
  }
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
      if (tab === 'clues' && inbox && !expired) {
        const index = row ? inbox.items.findIndex((item) => rowKey(item) === rowKey(row)) : -1;
        const next = inbox.items[index < 0 ? (k === 'j' ? 0 : inbox.items.length - 1) : index + (k === 'j' ? 1 : -1)];
        if (next) selectRow(next);
      } else if (tab !== 'clues') {
        const index = items.findIndex((item) => item.proposal_id === selectedId);
        const next = items[index < 0 ? (k === 'j' ? 0 : items.length - 1) : index + (k === 'j' ? 1 : -1)];
        if (next) selectProposal(next.proposal_id);
      }
    }
    document.addEventListener('keydown', shortcut);
    return () => document.removeEventListener('keydown', shortcut);
  });
  const nextPending = items.find((item) => item.proposal_id !== selectedId && item.status === 'pending_review');
  const dirtyIds = new Set(drafts.keys());
  for (const scope of sideDrafts.keys()) if (scope.startsWith('proposal:')) dirtyIds.add(scope.slice('proposal:'.length));
  if (selectedId && scopedDetail && !older) {
    if (dirty || reviewComment || sideDirty) dirtyIds.add(selectedId);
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
  const needsReconcile = group
    ? delivery?.waiting_reason === 'group_needs_reconcile' ||
      [delivery?.stage, delivery?.state].some((value) => value?.toUpperCase() === 'NEEDS_RECONCILE')
    : ['failed', 'needs_reconcile'].includes(scopedDetail?.commit_status ?? '');
  const reopenableStatus = scopedDetail?.status === 'rejected' || (scopedDetail?.status === 'approved' && !evidenceOnly);
  const canReopen = reopenableStatus && !isHistoricalView && project.status === 'active' && !older && !dirty && !sideDirty && !conflictStale && !submitting;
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
        if (tab === 'clues' && row) {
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
        } else void loadDetail(selectedId!);
      }}
    />
  );
  const listFailure = listError && (
    <RequestStateView state={listError.kind === 'error' ? { ...listError, onRetry: () => refreshQueue() } : listError} />
  );
  return (
    <section ref={panel} data-testid="distillation-review-panel" className="w-full min-w-0 space-y-5">
      {!fixedId && (
        <>
          <Toolbar actions={<>
              <Button
                data-testid="btn-refresh-distill-queue"
                disabled={submitting}
                onClick={() => refreshQueue(true)}
              >
                <RefreshCw size={16} />
                <span>刷新</span>
              </Button>
              <Button
                disabled={submitting || project.status !== 'active' || (!canAlign && project.type === 'knowledge_only')}
                data-testid="btn-open-new-proposal"
                onClick={() => {
                  setActionError(null);
                  setCreateOpen(true);
                }}
                variant="primary"
              >
                <Plus className="h-3.5 w-3.5" />
                <span>新建提案</span>
              </Button>
              <div
                className="relative"
                onKeyDown={(event) => {
                  if (event.key === 'Escape') setMenu(false);
                }}
                onBlur={(event) => {
                  if (!event.currentTarget.contains(event.relatedTarget)) setMenu(false);
                }}
              >
                <IconButton variant="border" aria-expanded={menu} label="更多工具" onClick={() => setMenu(!menu)}>
                  <Ellipsis size={18} aria-hidden />
                </IconButton>
                {menu && (
                  <div className="absolute right-0 z-20 grid w-52 gap-1 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-2 shadow-lg">
                    {(['治理策略', '演进漏斗', '交互记录'] as const).map((name) => (
                      <Button
                        variant="ghost"
                        key={name}
                        aria-expanded={tool === name}
                        onClick={() => {
                          if (name === '治理策略') setGovernanceOpened(true);
                          setTool(tool === name ? null : name);
                          setMenu(false);
                        }}
                      >
                        {name}
                      </Button>
                    ))}
                    {canRetryFeedback && project.status==='active' &&
                      <a className="wb-btn" href={`/p/${encodeURIComponent(project.project_id)}/distillation/conversation`}>提取完整交互</a>}
                    <Button
                      variant="ghost"
                      aria-pressed={batchMode}
                      onClick={() => {
                        setBatchMode(!batchMode);
                        setMenu(false);
                      }}
                    >
                      批量审校模式
                    </Button>
                    {pending && (
                      <Button
                        variant="ghost"
                        aria-expanded={assist}
                        onClick={() => {
                          setAssist(!assist);
                          setMenu(false);
                          if (!assist) jump(tools.current);
                        }}
                      >
                        AI 重生成 / 恢复初稿
                      </Button>
                    )}
                  </div>
                )}
              </div>
          </>}>
            <h2 className="text-xl font-semibold">演进工作台</h2>
            {!!pendingTotal && <StatusBadge tone="amber">{pendingTotal} 条待审批</StatusBadge>}
            <Button size="sm" variant="ghost" aria-pressed={focus} className="max-[720px]:hidden" onClick={() => setFocus(!focus)}>
              {focus ? '展开队列' : '专注模式'}
            </Button>
          </Toolbar>
          {!focus && <ReviewOverview disabled={submitting} active={tab==='clues' ? inboxFilter : undefined} change={openInbox} />}
          {governanceOpened && (
            <div hidden={tool !== '治理策略'}>
              <EvolutionGovernancePanel project={project} canAlign={!!canAlign} onUnauthorized={onUnauthorized} onDenied={denyReview} />
            </div>
          )}
          {tool === '交互记录' && <InteractionTraceViewer projectId={project.project_id} initiallyOpen/>}
          {tool === '演进漏斗' && (
            <EvolutionFunnelPanel projectId={project.project_id} revision={funnelRevision} onUnauthorized={onUnauthorized} onDenied={denyReview} />
          )}
          {batchMode && !selected.size && <Notice>批量审校模式 · 逐文件核对后可加入批量审校。</Notice>}
        </>
      )}
      {verificationNotice && <p role="status">{verificationNotice}</p>}
      {listError && (focus || mobileShowDetail) && (
        <p role="alert" className={focus ? '' : 'min-[721px]:hidden'}>
          {listError.message} {listError.requestId && `request_id ${listError.requestId}`}
        </p>
      )}
      <div
        className={`grid min-w-0 items-start gap-4 xl:gap-6 [overflow-wrap:anywhere] ${focus || fixedId ? 'grid-cols-1' : 'min-[721px]:grid-cols-[clamp(254px,28%,380px)_minmax(0,1fr)]'}`}
      >
        {!fixedId && (
          <div
            className={`min-w-0 min-[721px]:sticky min-[721px]:top-0 min-[721px]:max-h-[calc(100dvh-160px)] min-[721px]:overflow-auto min-[721px]:overscroll-contain min-[721px]:p-1 ${focus ? 'min-[721px]:hidden' : ''} ${mobileShowDetail ? 'max-[720px]:hidden' : ''}`}
          >
            <ReviewProposalQueue
              activeTab={tab}
              pendingCount={pendingTotal}
              allCount={tab === 'all' ? total : null}
              cluesCount={inbox?.total ?? summary?.counts?.actionable_total ?? null}
              onTabChange={(value) => {
                if (value === tab) return;
                if (!deepId || selectedId !== deepId) selectRow();
                else setCurrentRow(undefined);
                setTab(value);
                setPage(1);
                setItems([]);
                setInbox(undefined);
                snapshot.current = undefined;
                setExpired(false);
              }}
              items={items}
              selectedId={selectedId}
              onSelect={selectProposal}
              itemButtonRefs={rowButtons.current}
              dirtyIds={dirtyIds}
              selectedBatchIds={new Set(selected.keys())}
              disabled={submitting}
              filters={{ keyword: search, source: sourceFilter, layer, status: statusFilter }}
              onFiltersChange={(filters) => {
                setSearch(filters.keyword);
                setLayer(filters.layer);
                setSourceFilter(filters.source);
                setStatusFilter(filters.status);
                setPage(1);
                selectRow();
              }}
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
              cluesSlot={
                <>
                  {listFailure}
                  {inbox && (
                    <EvolutionInboxQueue
                      buttons={rowButtons.current}
                      data={inbox}
                      filter={inboxFilter}
                      current={row && rowKey(row)}
                      sources={{...SOURCE_CHANNEL_LABELS, mcp_supplement:'用户主动补充'}}
                      warehouse={project.type === 'warehouse'}
                      select={selectRow}
                      expired={expired}
                      refresh={() => refreshQueue(true)}
                      busy={listLoading || submitting}
                      change={(next, paging) => {
                        if (!paging) snapshot.current = undefined;
                        setInboxFilter(next);
                      }}
                    />
                  )}
                </>
              }
            />
          </div>
        )}
        <div
          ref={detailPanelRef}
          tabIndex={-1}
          className={`min-w-0 space-y-3 text-sm focus:outline-none ${!fixedId && !mobileShowDetail ? 'max-[720px]:hidden' : ''}`}
          data-testid={selectedCase ? 'distill-case-panel' : 'distill-detail-panel'}
        >
          {!fixedId && (selectedId || selectedCase) && (
            <Button
              className={`${selectedCase ? '' : 'min-[721px]:hidden'}`}
              data-testid="btn-mobile-back-to-list"
              disabled={submitting}
              onClick={() => (row ? selectRow() : selectProposal())}
            >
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
              {row.work_kind==='feedback' && row.work_id && row.feedback_channel && (
                <FeedbackPanel key={row.work_id} initialItemId={row.work_id} channel={row.feedback_channel}
                  project={project} canRetry={!!canRetryFeedback} onUnauthorized={onUnauthorized}
                  canReadKnowledge={canAlign} canReadBuilds={canReadBuilds} onDone={workDone} />
              )}
              {row.work_kind==='migration' && row.work_id && (
                <MigrationRun key={row.work_id} access={{projectId:project.project_id,onDenied:denyReview,onUnauthorized}}
                  id={row.work_id} onResolved={workDone} workbench
                  onChange={id=>{restoredWork.current=id; openInbox({source:'migration',keyword:id});}} />
              )}
              {row.work_kind==='alignment' && row.work_id && <div className="wb-card space-y-4 p-5">
                <p className="leading-6 text-[var(--sub)]">{row.alignment_side==='c_live'?'线上版本':'已提交版本'}的物理引用与最新 B 区存在差异。请查看前后字段和影响范围，确认修复方案。</p>
                <a className="wb-btn wb-btn-primary min-h-11" href={`/p/${encodeURIComponent(project.project_id)}/distillation/alignment?reconcile_side=${row.alignment_side ?? 'c_head'}&alignment_id=${encodeURIComponent(row.work_id)}`}>核对 B-C 差异</a>
              </div>}
              {!row.work_kind && <p>此事项暂无提案，可直接处置。</p>}
              {verification}
              {row.case_id && <ClaimGroupsBar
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
              />}
            </>
          ) : !selectedId ? (
            <>
              {summary?.counts ? <ReviewSources change={openInbox} disabled={submitting} warehouse={project.type==='warehouse'} /> :
                <EmptyState icon={<FileSearch size={22} />} title="请从左侧队列选择提案或线索。" />}
              {summary && project.status==='active' && (
                <div className="flex flex-wrap gap-x-5 gap-y-1 text-[var(--accent)]">
                  {canAlign && <a className="inline-flex min-h-11 items-center gap-2 px-1 font-medium hover:underline"
                    href={`/p/${encodeURIComponent(project.project_id)}/knowledge/semantics`}>
                    <FileSearch aria-hidden size={16}/>修改现有模型文件
                  </a>}
                  {canRetryFeedback && <a className="inline-flex min-h-11 items-center gap-2 px-1 font-medium hover:underline"
                    href={`/p/${encodeURIComponent(project.project_id)}/distillation/conversation`}>
                    从完整问答和 SQL 提取知识
                  </a>}
                </div>
              )}
              {tool !== '交互记录' && <InteractionTraceViewer projectId={project.project_id} />}
            </>
          ) : (
            <>
              {actionNotice && (
                <div data-testid="distill-action-notice" role="status" className="wb-note flex flex-wrap items-center justify-between gap-2">
                  {actionNotice}
                  {nextPending && (
                    <Button disabled={submitting} onClick={() => selectProposal(nextPending.proposal_id)}>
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
                <Button onClick={() => void loadDetail(selectedId)}>
                  {fixedId ? '重新加载关联提案' : '重新加载提案'}
                </Button>
              ) : (
                <div className="min-w-0 space-y-4 [&_:focus]:scroll-mb-48 sm:[&_:focus]:scroll-mb-32" key={JSON.stringify([selectedId, revision])}>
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
                        variant="danger" className="whitespace-normal"
                        onClick={() => {
                          saveDraft(detail.proposal_id);
                          setOlder(null);
                          setReviewComment('');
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
                            needsReconcile,
                            onReconcile:
                              project.status === 'active' && canAlign
                                ? () => (group ? void reconcileGroup(group) : void handleCommit('reconcile'))
                                : undefined,
                            canCommit:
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
                  <ProposalContext impact={activeView.impact_summary}/>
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
                      key={JSON.stringify([detail.manifest_sha256, detail.evidence_sha256, reviewComment, disclosed])}
                      detail={detail}
                      resolution={approveResolution}
                      evidenceOnly={evidenceOnly}
                      disclosed={!!hasTopic && disclosed}
                      comment={reviewComment.trim()}
                      submitting={submitting}
                      batchOnly={batchCheck}
                      close={() => setChecking(false)}
                      confirm={approve}
                      onFailure={previewFailure}
                      add={
                        selected.size >= 50 && !reviewed
                          ? undefined
                          : (confirmed) => {
                              choose(selectedId, { detail, confirmed, comment: reviewComment, disclosed });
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
                      readOnly={isHistoricalView || !!older || restrictedDraft || project.status !== 'active' || detail.status !== 'pending_review'}
                      busy={submitting || sideDirty || conflictStale || !!topicBindings.length}
                      draftOverlays={isHistoricalView ? undefined : overlays}
                      activeFieldEdit={isHistoricalView ? undefined : target}
                      onStartFieldEdit={(edit) => {
                        const file = detail.files.find((file) => file.file_path === edit.filePath);
                        if (!file || target) return;
                        const field =
                          file.layer === 'knowledge'
                            ? undefined
                            : locateSemanticField(
                                file.structured_doc,
                                edit.ref,
                                edit.fieldKey,
                                detail.files
                                  .filter((file) => file.layer === 'ontology' && file.operation !== 'delete')
                                  .map((file) => file.structured_doc)
                              );
                        const targetValid =
                          !!edit.sha &&
                          file.content_sha256 === edit.sha &&
                          (!!field || (file.layer === 'knowledge' && file.structured_doc.ref === edit.ref && edit.fieldKey === 'markdown'));
                        setTarget({
                          ...edit,
                          targetValid,
                          isStructuredJson: !!field && typeof field.owner[field.key] !== 'string',
                          currentText: getEffectiveFieldText(detail, reviewDraft, edit.filePath, edit.ref, edit.fieldKey),
                        });
                      }}
                      onChangeFieldEditText={(currentText) => target && setTarget({ ...target, currentText })}
                      onCancelFieldEdit={() => setTarget(undefined)}
                      onApplyFieldEdit={() => {
                        if (target?.targetValid) {
                          setReviewDraft(setFieldEdit(reviewDraft, { ...target, key: target.fieldKey, text: target.currentText }));
                          setTarget(undefined);
                        }
                      }}
                      onUndoFieldEdit={(path, ref, key) => setReviewDraft(undoFieldEdit(reviewDraft, path, ref, key))}
                      onChangeFileSource={
                        target
                          ? undefined
                          : (path, value) => {
                              const file = detail.files.find((file) => file.file_path === path);
                              if (file) setReviewDraft(setFileSourceEdit(reviewDraft, path, value, file.content_sha256));
                            }
                      }
                      onUndoFileEdit={(path) => setReviewDraft(undoFileEdit(reviewDraft, path))}
                    />
                    {canAlign && !evidenceOnly && !isHistoricalView && !older && project.status === 'active' && detail.source === 'manual' && detail.status === 'pending_review' && (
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
                    <div role="group" aria-label="审校操作" className="wb-decision-bar z-10 justify-end rounded-t-xl border-x border-[var(--line)] bg-[var(--surface-raised)] px-3 shadow-surface-lg sm:px-4">
                      {dirty ? (
                        <>
                          <input
                            aria-label="修订说明"
                            placeholder="修订说明（选填）"
                            data-testid="input-distill-summary-note"
                            value={summaryNote}
                            className="wb-field min-h-9 min-w-0 flex-[1_1_14rem]"
                            disabled={submitting}
                            onChange={(event) => setSummaryNote(event.target.value)}
                          />
                          <Button
                            variant="ghost"
                            disabled={submitting}
                            onClick={() => {
                              syncDraftBuffers(detail);
                              setReviewComment('');
                            }}
                          >
                            撤销全部修改
                          </Button>
                          {jointDirty && <span role="status">请在「联合修改其他关联文件」中预览整份修订并联合送审。</span>}
                          <Button
                            data-testid="btn-distill-save-draft"
                            disabled={!canSaveDraft}
                            onClick={() => void submitPatchDraft(fileDirty)}
                          >
                            仅保存草稿
                          </Button>
                          <Button
                            variant="primary"
                            disabled={!canSaveDraft}
                            onClick={() => void submitPatchDraft(fileDirty, undefined, undefined, true)}
                          >
                            保存并进入核对
                          </Button>
                        </>
                      ) : pending ? (
                        <>
                          {batchVisible && (
                            <Button
                              disabled={!canBatch || submitting}
                              onClick={() => (reviewed ? choose(selectedId) : openCheck(!canApprove))}
                            >
                              {reviewed ? '移出批量' : '逐文件核对'}
                            </Button>
                          )}
                          <Button
                            variant="ghost"
                            disabled={!writable || sideDirty}
                            aria-expanded={rejecting}
                            onClick={() => {
                              if (rejecting) setReviewComment('');
                              setRejecting(!rejecting);
                              setChecking(false);
                            }}
                          >
                            {rejecting ? '取消驳回' : '驳回'}
                          </Button>
                          {rejecting && (
                            <>
                              <input
                                autoFocus
                                className="wb-field min-h-9 min-w-0 flex-[1_1_14rem]"
                                aria-label="驳回理由"
                                placeholder="请填写驳回理由"
                                data-testid="distill-review-comment"
                                disabled={!writable || sideDirty}
                                value={reviewComment}
                                onChange={(event) => setReviewComment(event.target.value)}
                              />
                              <Button
                                variant="danger"
                                disabled={!writable || sideDirty || !reviewComment.trim()}
                                data-testid="btn-distill-reject"
                                onClick={reject}
                              >
                                确认驳回
                              </Button>
                            </>
                          )}
                          {!restrictedDraft && !evidenceOnly && (
                            <Button
                              disabled={!writable || sideDirty}
                              onClick={() => {
                                setChecking(false);
                                jump(changes.current);
                              }}
                            >
                              不同意，直接修改
                            </Button>
                          )}
                          <Button
                            variant="primary"
                            disabled={!canApprove}
                            data-testid="btn-distill-approve"
                            onClick={() => openCheck()}
                          >
                            核对并{approveResolution.primaryLabel ?? '批准'}
                          </Button>
                        </>
                      ) : (
                        reopenableStatus && (
                          <Button disabled={!canReopen} data-testid="btn-distill-reopen" onClick={handleReopen}>
                            {detail.status === 'rejected' ? '重开并修改' : '重开修订'}
                          </Button>
                        )
                      )}
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </div>
      <AccessibleModal
        open={createOpen}
        title="新建知识变更提案"
        description="系统将校验文件、引用和依赖。审批通过并发布后，新口径才会用于问答。"
        onClose={closeCreate}
        testId="modal-create-distill-proposal"
      >
        <fieldset disabled={submitting} className="min-w-0 space-y-3 text-[12px]" onChangeCapture={() => {
          createRequestId.current = null;
          setActionError(null);
        }}>
          {actionError && <RequestStateView state={actionError} />}
          <div className="grid gap-2 sm:grid-cols-2">
            <label>
              <span className="text-[var(--muted)]">渠道</span>
              <select
                data-testid="create-proposal-source"
                value={newSource}
                onChange={(e) => {
                  setNewSource(e.target.value as typeof newSource);
                  setNewOldField('');
                  setNewNewField('');
                }}
                className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
              >
                {canAlign && project.type === 'warehouse' && <option value="unassigned">待归属本体</option>}
                {canAlign && <option value="manual">手工变更</option>}
                {project.type !== 'knowledge_only' && <option value="b_zone_alignment">B-C 对齐</option>}
              </select>
            </label>
            {newSource !== 'unassigned' && (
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
          <TextField id={titleId} label="提案标题" size="medium" data-testid="create-proposal-title"
            value={newTitle} onValue={setNewTitle} placeholder="例如：补充区域概念或对齐 B 区字段变更" />
          {newSource === 'manual' && <>
            <TextField label="变更原因" id={titleId + '-summary'} value={newSummary} onValue={setNewSummary}
              placeholder="说明原口径的问题和调整依据" />
            <p className="leading-5 text-[var(--sub)]">手动变更无需模型起草。修改、废弃或删除已有指标时，可从
              <a className="mx-1 text-[var(--accent)] underline underline-offset-2" target="_blank" rel="noopener noreferrer"
                href={`/p/${encodeURIComponent(project.project_id)}/knowledge/semantics`}>语义资产（新窗口）</a>
              选择对应模型，编辑完整文件草稿后送审。
            </p>
          </>}
          {newSource === 'unassigned' ? (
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
            </>
          )}
          <div className="flex justify-end gap-2 pt-2">
            <Button onClick={closeCreate}>
              取消
            </Button>
            <Button
              disabled={submitting}
              data-testid="btn-submit-create-proposal"
              onClick={() => void handleCreateProposal()}
              variant="primary"
            >
              提交提案
            </Button>
          </div>
        </fieldset>
      </AccessibleModal>
    </section>
  );
}
