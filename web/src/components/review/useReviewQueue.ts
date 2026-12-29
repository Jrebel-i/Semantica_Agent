import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { components } from '../../api/schema.generated';
import { RequestGenerationGuard, type ApiResult } from '../../lib/apiClient';
import {
  getEvolutionCase,
  getEvolutionInbox,
  listDistillationItems,
  type DistillationProposalSummary,
  type InboxPage,
  type InboxRow,
} from '../../lib/distillationApi';
import { includesCase, rowKey, type QueueFilter } from '../EvolutionInboxQueue';
import type { VerificationDraft } from '../EvolutionFunnelPanel';
import { useReview } from '../ReviewBatch';
import { dispatchReviewSummaryRefresh } from '../ReviewOverview';
import type { ReviewQueueTab, ReviewQueueFilters } from '../ReviewProposalQueue';
import { toErrorState, type ErrorBannerState } from '../RequestStateView';
import { useUnsavedChanges } from '../UnsavedChanges';

export function useReviewQueue(
  project: components['schemas']['ProjectItem'],
  subView: string | null,
  fixedId: string | undefined,
  denyReview: (result: ApiResult<unknown>) => void
) {
  const { queues, inboxFilters, refreshed, choose } = useReview();
  const rowButtons = useRef(new Map<string, HTMLButtonElement>());
  const key = subView || 'all';
  const deepId =
    key === 'all' && window.location.pathname === '/p/' + encodeURIComponent(project.project_id) + '/distillation/all'
      ? new URLSearchParams(window.location.search).get('proposal')
      : null;
  const deepLink = key === 'all' && !fixedId ? new URLSearchParams(window.location.search) : null;
  const migration = deepLink?.get('migration');
  const showInbox = !!migration || deepLink?.get('view') === 'actionable';
  const restoredWork = useRef(migration);
  const cached = deepId || showInbox ? undefined : queues.get(key);
  const [tab, setTab] = useState<ReviewQueueTab>(deepId || key === 'alignment' || key === 'review' ? 'all' : (cached?.tab ?? 'inbox'));
  const restoredCase = useRef(cached?.caseId);
  const [inbox, setInbox] = useState<InboxPage>();
  const [appliedFilter, setAppliedFilter] = useState<QueueFilter>();
  const [pendingFilter, setPendingFilter] = useState<QueueFilter>(() => {
    if (migration) return { source: 'migration', keyword: migration };
    if (showInbox) return { view: 'actionable' };
    return inboxFilters.get(key) ?? { view: 'actionable' };
  });
  const [historyFallback, setHistoryFallback] = useState<string>();
  const initialLoad = useRef(true);
  const [expired, setExpired] = useState(false);
  const [focus, setFocus] = useState(false);
  const [currentRow, setCurrentRow] = useState<InboxRow>();
  const [verificationDrafts, setVerificationDrafts] = useState(new Map<string, VerificationDraft>());
  const [verificationNotice, setVerificationNotice] = useState('');
  const activeRow = useRef<InboxRow | undefined>(undefined);
  const verifiedCase = useRef<string | null>(null);
  const selectionSeq = useRef(0);
  useUnsavedChanges(verificationDrafts.size > 0);

  const snapshot = useRef<string | undefined>(undefined);
  const restoredId = useRef(cached?.id);
  const [page, setPage] = useState(cached?.page ?? 1);
  const [total, setTotal] = useState(0);
  const initialSearch = cached?.search ?? '';
  const [search, setSearch] = useState(initialSearch);
  const [layer, setLayer] = useState(cached?.layer ?? '');
  const [sourceFilter, setSourceFilter] = useState<string>(() => cached?.sourceFilter ?? (subView === 'alignment' ? 'b_zone_alignment' : ''));
  const [statusFilter, setStatusFilter] = useState(cached?.statusFilter ?? '');
  const [items, setItems] = useState<DistillationProposalSummary[]>([]);
  const [listLoading, setListLoading] = useState<boolean>(true);
  const [listError, setListError] = useState<ErrorBannerState | null>(null);

  const [selection, setSelection] = useState<{ projectId: string; proposalId: string } | null>(
    deepId ? { projectId: project.project_id, proposalId: deepId } : null
  );
  const selectedId = fixedId ?? (selection?.projectId === project.project_id ? selection.proposalId : null);
  const hasSelection = Boolean(selectedId || currentRow);

  const detailPanelRef = useRef<HTMLDivElement>(null);
  const returning = useRef<string | null>(null);
  useEffect(() => {
    if (hasSelection) detailPanelRef.current?.focus({ preventScroll: true });
  }, [hasSelection]);
  useEffect(() => {
    if (!hasSelection && returning.current && !listLoading) {
      rowButtons.current.get(returning.current)?.focus();
      returning.current = null;
    }
  }, [hasSelection, listLoading]);
  const queueGuardRef = useRef(new RequestGenerationGuard());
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
    const guard = queueGuardRef.current;
    return () => guard.abort();
  }, []);
  const queryRef = useRef({ sourceFilter, statusFilter, layer, page, search });
  queryRef.current = { sourceFilter, statusFilter, layer, page, search };

  // A case readback can carry a different work key after relinking.
  const reconcileRow = useCallback(
    (updated: InboxRow, expected?: InboxRow) => {
      const current = activeRow.current ?? expected;
      if (!current || (rowKey(updated) !== rowKey(current) && !(current.case_id && includesCase(updated, current.case_id)))) return;
      if (current.case_id === updated.case_id && current.generation != null && updated.generation != null && updated.generation < current.generation) return;
      const mergedRow: InboxRow =
        current.case_id &&
        updated.case_id === current.case_id &&
        !updated.proposal_id &&
        !updated.work_id &&
        current.work_kind === 'feedback'
          ? {
              ...updated,
              work_kind: current.work_kind,
              work_id: current.work_id,
              feedback_channel: current.feedback_channel,
            }
          : updated;
      activeRow.current = mergedRow;
      setCurrentRow(mergedRow);
      if (current.proposal_id === mergedRow.proposal_id) return;
      selectionSeq.current += 1;
      const previousCase = current.case_id;
      if (previousCase) {
        setVerificationDrafts((previous) => {
          if (!previous.has(previousCase)) return previous;
          const next = new Map(previous);
          next.delete(previousCase);
          return next;
        });
      }
      if (current.proposal_id) choose(current.proposal_id);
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
    if (tab === 'inbox') {
      const { preset, ...filters } = pendingFilter;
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
      // A deployment without the inbox route can still serve proposal history.
      // Never switch views mid-review, on a permission failure or on an expired snapshot.
      const first = initialLoad.current;
      initialLoad.current = false;
      if (first && result.httpStatus === 404 && !migration && !activeRow.current && !snapshot.current) {
        setHistoryFallback(`统一待办不可用，当前显示历史提案。${result.requestId ?? ''}`);
        setTab('all');
        return;
      }
      if (result.httpStatus === 409) {
        setExpired(true);
        setListLoading(false);
        if (!snapshot.current) setListError(toErrorState(result));
        return;
      }
      if (result.ok && typeof result.data?.snapshot_id === 'string' && result.data.snapshot_id.trim() && Array.isArray(result.data.items)) {
        const data = result.data;

        snapshot.current = data.snapshot_id;
        const rows = [
          ...new Map(data.items.filter((row) => row.case_id || row.proposal_id || row.work_id).map((row) => [rowKey(row), row])).values(),
        ];
        const active = activeRow.current;
        const startSeq = selectionSeq.current;
        const activeCase = active?.case_id;
        const match =
          active &&
          (activeCase
            ? rows.find((item) => includesCase(item, activeCase))
            : rows.find((item) => rowKey(item) === rowKey(active)));
        if (!match && active) setCurrentRow((current) => current ?? active);
        setInbox({ ...data, items: rows });
        setExpired(false);
        setListLoading(false);
        setAppliedFilter({ ...pendingFilter, page: data.page });
        inboxFilters.set(key, { ...pendingFilter, page: 1 });
        // Prune stale verification drafts for any returned case that is no longer verifiable or switched proposals.
        setVerificationDrafts((previous) => {
          if (!previous.size) return previous;
          let changed = false;
          const next = new Map(previous);
          for (const [id, saved] of previous) {
            const item = rows.find(candidate => includesCase(candidate, id));
            if (!item) continue;
            const verifiable = ['PUBLISHED_UNVERIFIED', 'COMMITTED', 'VERIFIED_RESOLVED'].includes(item.status);
            if (!verifiable || (saved.proposalId ?? null) !== (item.proposal_id ?? null)) {
              next.delete(id);
              changed = true;
            }
          }
          return changed ? next : previous;
        });
        const prior = restoredId.current;
        restoredId.current = undefined;
        const restored = rows.find((item) =>
          restoredWork.current
            ? item.work_id === restoredWork.current
            : restoredCase.current
              ? includesCase(item, restoredCase.current)
              : prior && item.proposal_id === prior
        );
        restoredWork.current = null;
        restoredCase.current = undefined;
        if (restored && !active) {
          setCurrentRow(restored);
          if (restored.proposal_id) setSelection({ projectId: project.project_id, proposalId: restored.proposal_id });
        }
        if (match) reconcileRow(match);
        // An open case (verified locally or mutated externally) can leave the active filter while its detail remains open.
        const wasVerified = !!verifiedCase.current;
        const caseId = verifiedCase.current ?? (!match ? (active?.case_id ?? null) : null);
        if (caseId && !rows.some((item) => includesCase(item, caseId))) {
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
        status: activeQuery.statusFilter || undefined,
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
    pendingFilter,
    deepId,
    key,
    migration,
    inboxFilters,
    tab,
  ]);

  const row = currentRow ?? inbox?.items.find((item) => selectedId && item.proposal_id === selectedId);
  useLayoutEffect(() => {
    activeRow.current = row;
  }, [row]);
  function openInbox(next: QueueFilter) {
    setHistoryFallback(undefined);
    selectRow();
    returning.current = null;
    setTab('inbox');
    snapshot.current = undefined;
    setExpired(false);
    setPendingFilter({ ...next, page: 1 });
  }
  function workDone() {
    if (migration) {
      openInbox({ view: 'actionable' });
      dispatchReviewSummaryRefresh(project.project_id);
    } else {
      selectRow();
      refreshList();
    }
  }
  function selectProposal(id?: string) {
    const focused = focus;
    selectRow();
    if (id) {
      setFocus(focused);
      returning.current = null;
      setSelection({ projectId: project.project_id, proposalId: id });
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
    if (!item) setFocus(false);
  }
  function refreshList() {
    dispatchReviewSummaryRefresh(project.project_id);
    snapshot.current = undefined;
    if (tab === 'inbox' && inbox && pendingFilter.page !== 1) setPendingFilter({ ...pendingFilter, page: 1 });
    else void loadQueue();
  }
  useEffect(() => {
    snapshot.current = undefined;
    if (refreshed.length) dispatchReviewSummaryRefresh(project.project_id);
  }, [refreshed, project.project_id]);
  useEffect(() => {
    void loadQueue();
  }, [loadQueue, refreshed]);

  function toggleHistory() {
    if (tab === 'all' && deepId && selectedId === deepId) restoredId.current = deepId;
    initialLoad.current = false;
    setHistoryFallback(undefined);
    selectRow();
    returning.current = null;
    setTab(tab === 'all' ? 'inbox' : 'all');
    snapshot.current = undefined;
    setExpired(false);
    setAppliedFilter(undefined);
    setInbox(undefined);
    setItems([]);
  }
  function changeFilter(next: QueueFilter, paging = false) {
    snapshot.current = paging ? inbox?.snapshot_id : undefined;
    setPendingFilter(next);
  }
  function changeHistory(filters: ReviewQueueFilters) {
    setSearch(filters.keyword);
    setLayer(filters.layer);
    setSourceFilter(filters.source);
    setStatusFilter(filters.status);
    setPage(1);
    selectRow();
  }
  return {
    tab,
    toggleHistory,
    historyFallback,
    rowButtons,
    row,
    selectRow,
    selectProposal,
    selectedId,
    hasSelection,
    detailPanelRef,
    inbox,
    expired,
    appliedFilter: appliedFilter ?? pendingFilter,
    inboxFilter: listError || expired ? (appliedFilter ?? pendingFilter) : pendingFilter,
    changeFilter,
    openInbox,
    restoredWork,
    items,
    page,
    total,
    setPage,
    historyFilters: { keyword: search, layer, source: sourceFilter, status: statusFilter },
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
  };
}
