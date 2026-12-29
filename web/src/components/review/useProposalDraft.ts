import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../../lib/apiClient';
import { getDistillationItem, getDistillationRevision, type DistillationProposalDetail, type DistillationRevisionDetail } from '../../lib/distillationApi';
import type { BatchChange } from '../../lib/semanticsApi';
import { createEmptyDraft } from '../../lib/reviewDraft';
import { filesConfirmed } from '../../lib/reviewFileChecks';
import type { ConflictRecord, PendingItemRecord } from '../../lib/reviewGates';
import type { Binding } from '../KnowledgeTopics';
import { useReview, disclosureReady, type Draft } from '../ReviewBatch';
import { toErrorState, type ErrorBannerState } from '../RequestStateView';
import { useUnsavedChanges } from '../UnsavedChanges';
import { useFileEdits } from './useFileEdits';

// Restore edits only when the frozen revision, status and both digests still match.
export function useProposalDraft(
  projectId: string, selectedId: string | null, fixedId: string | undefined, subView: string | null,
  denyReview: (result: ApiResult<unknown>) => void,
) {
  const { selected, refreshed, drafts, saveDraft } = useReview();
  const [assist, setAssist] = useState(false);
  const [moreEvidence, setMoreEvidence] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const [checking, setChecking] = useState(false);
  const [batchCheck, setBatchCheck] = useState(false);
  function openCheck(forBatch = false) {
    setBatchCheck(forBatch);
    setChecking(true);
  }
  const [jointExtras, setJointExtras] = useState<BatchChange[]>([]);
  const [jointPath, setJointPath] = useState('');
  const jointDirty = jointExtras.length > 0 || !!jointPath.trim();
  const [older, setOlder] = useState<Draft | null>(null);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const [detail, setDetail] = useState<DistillationProposalDetail | null>(null);
  const { target, setTarget, reviewDraft, setReviewDraft, overlays, effectiveFiles, fileDirty, fileHandlers } = useFileEdits(detail);
  const [inspectedRevision, setInspectedRevision] = useState<DistillationRevisionDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [actionError, setActionError] = useState<ErrorBannerState | null>(null);
  const [conflictStale, setConflictStale] = useState<boolean>(false);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [conflictsDraft, setConflictsDraft] = useState<ConflictRecord[]>([]);
  const [pendingDraft, setPendingDraft] = useState<PendingItemRecord[]>([]);
  const [rationaleDraft, setRationaleDraft] = useState<string>('');
  const [topicBindings, setTopicBindings] = useState<Binding[]>([]);
  const [disclosed, setDisclosed] = useState(false);
  const [summaryNote, setSummaryNote] = useState<string>('');
  const [rejectReason, setRejectReason] = useState('');
  const [clarificationDraft, setClarificationDraft] = useState<Record<string, string>>({});
  const detailGuardRef = useRef(new RequestGenerationGuard());
  useLayoutEffect(() => {
    const read = detailGuardRef.current;
    return () => read.abort();
  }, [projectId, selectedId]);

  const returnToCurrent = useCallback(() => {
    detailGuardRef.current.abort();
    setInspectedRevision(null);
  }, []);

  const syncDraftBuffers = useCallback(
    (loaded: DistillationProposalDetail) => {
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
      setRejectReason('');
      setClarificationDraft(loaded.clarifications ?? {});
      setConflictsDraft((loaded.conflicts ?? []) as ConflictRecord[]);
      setPendingDraft((loaded.pending_items ?? []) as PendingItemRecord[]);
      setRationaleDraft(loaded.decision_rationale ?? '');
      returnToCurrent();
      setConflictStale(false);
    },
    [returnToCurrent]
  );

  const loadDetail = useCallback(
    async (proposalId: string, notice: string | null = null) => {
      setChecking(false);
      const { generation, signal } = detailGuardRef.current.next();
      setDetailLoading(true);
      setDetail(null);
      setActionNotice(notice);
      setRejectReason('');
      setActionError(null);
      setConflictStale(false);
      const res = await getDistillationItem(projectId, proposalId, signal);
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
        res.data.project_id !== projectId ||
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
      setRejectReason(cache.reviewComment);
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
    [denyReview, drafts, fixedId, projectId, subView, syncDraftBuffers]
  );

  useEffect(() => {
    setChecking(false);
    if (selectedId) {
      void loadDetail(selectedId);
    } else {
      detailGuardRef.current.abort();
      setDetailLoading(false);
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
    const res = await getDistillationRevision(projectId, detail.proposal_id, rev, signal);
    if (!detailGuardRef.current.isCurrent(generation) || res.aborted) return;
    if (!res.ok || !res.data) {
      if ([401, 403].includes(res.httpStatus)) return denyReview(res);
      setActionError(toErrorState(res));
      return;
    }
    if (res.data.project_id !== projectId || res.data.proposal_id !== detail.proposal_id || res.data.revision !== rev) return;
    setChecking(false);
    setInspectedRevision(res.data);
  };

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
    if (dirty || rejectReason)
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
        reviewComment: rejectReason,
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
    rejectReason,
    topicBindings,
  ]);
  const currentDetailLoaded = !!detail && detail.proposal_id === selectedId && !older;
  useUnsavedChanges(
    dirty ||
      !!rejectReason ||
      !!older ||
      (!!selectedId && !currentDetailLoaded && drafts.has(selectedId)) ||
      [...drafts.keys()].some((id) => id !== selectedId)
  );
  return {
    detail, setDetail, detailLoading, loadDetail, older, setOlder, syncDraftBuffers,
    inspectedRevision, handleInspectRevision, returnToCurrent,
    actionError, setActionError, actionNotice, setActionNotice, conflictStale, setConflictStale,
    assist, setAssist, moreEvidence, setMoreEvidence, rejecting, setRejecting, checking, setChecking, batchCheck, openCheck,
    jointExtras, setJointExtras, jointPath, setJointPath, jointDirty, target, reviewDraft, overlays, effectiveFiles, fileDirty, fileHandlers,
    conflictsDraft, setConflictsDraft, pendingDraft, setPendingDraft, rationaleDraft, setRationaleDraft,
    topicBindings, setTopicBindings, disclosed, setDisclosed, summaryNote, setSummaryNote,
    rejectReason, setRejectReason, clarificationDraft, setClarificationDraft, blockingDirty, dirty,
  };
}
