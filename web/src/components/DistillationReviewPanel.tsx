import { COMMIT_STATUS_LABELS, PROPOSAL_STATUS_LABELS, SOURCE_CHANNEL_LABELS, labelOf } from '../lib/reviewLabels';
import { EvidenceExcerptCard } from './EvidenceExcerptCard';
import { ReviewAuditDetails } from './ReviewAuditDetails';
import { UnifiedDiffView } from './UnifiedDiffView';
import { EvolutionInboxQueue, rowKey, type QueueFilter } from './EvolutionInboxQueue';
import { ClaimGroupsBar, isVerifiableSource } from './ClaimGroupsBar';
import { LayeredCandidateReader, fileKey, requiresFileReview, filesConfirmed } from './LayeredCandidateReader';
import { DeliveryV2Badge } from './DeliveryV2Badge';
import { TargetedFieldEditor, targetedFiles, type FieldDraft } from './TargetedFieldEditor';
import { BatchPreviewDrawer } from './BatchPreviewDrawer';
import { EmptyState } from './ui/EmptyState';
import { PageHeader } from './ui/PageHeader';
import { CaseVerificationCard, EvolutionFunnelPanel, type VerificationDraft } from './EvolutionFunnelPanel';
import { EvolutionGovernancePanel } from './EvolutionGovernancePanel';
import { PromotionPlannerPanel } from './PromotionPlannerPanel';
import { StatusBadge } from './ui/StatusBadge';
import { WorkbenchTabs } from './WorkbenchTabs';
import { useUnsavedChanges } from './UnsavedChanges';
import { EvidenceChanges, PublishedRevision } from './EvidenceRelease';
import {AlignmentReview} from './AlignmentReview';
import {ReviewRegenerate} from './ReviewRegenerate';
import {ReviewWorkspace,ReviewChoice,emptySide,disclosureReady,missingApprovalPermission,useReview,field,type Draft} from './ReviewBatch';
import {FeedbackPanel} from './FeedbackPanel';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  Plus,
  RefreshCw,
  RotateCcw,
  ChevronRight,
  Files,
  SlidersHorizontal,
  XCircle,
} from 'lucide-react';
import type { components } from '../api/schema.generated';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import {
  createDistillationProposal,
  decideDistillationItem,
  getDistillationItem,
  getEvolutionCase, getEvolutionInbox, reconcileCommitGroup, type InboxPage, type InboxRow, type ResolutionOp,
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
import {
  EvidenceConflictsTab,
  FilesDiffTab,
  ImpactHistoryTab,
  OverviewTab,
  detectBlockingGate,
  getStructuredPrimaryFields,
  type ConflictRecord,
  type FormEditBuffer,
  type PendingItemRecord,
  type ReviewTabKey,
} from './DistillationReviewTabs';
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
  return <ReviewWorkspace key={[props.project.project_id,props.project.status,props.project.type,props.currentUserId ?? '',props.canRetryFeedback,props.canAlign,props.canReadBuilds].join(':')}
    canReadBuilds={!!props.canReadBuilds} canAlign={!!props.canAlign} projectId={props.project.project_id} onUnauthorized={props.onUnauthorized}>
    <Channel key={`${props.subView}:${window.location.search}`} {...props}/>
  </ReviewWorkspace>;
}

function Channel(props:DistillationReviewPanelProps){
  const channel = props.subView;
  if(channel==='alignment'){
    if(props.project.type!=='warehouse') return <p role="alert">纯知识项目不支持 B-C 对齐。</p>;
    if(props.canAlign) return <AlignmentReview key={`${props.alignmentSearch}:${props.canReadBuilds}`}
      search={props.alignmentSearch} canReadBuilds={props.canReadBuilds}
      projectId={props.project.project_id} readOnly={props.project.status!=='active'}
      onUnauthorized={props.onUnauthorized} render={id=><ProposalReviewPanel {...props} fixedId={id}/>}/>;
  }
  if (channel === 'coldstart' && props.project.type !== 'warehouse') return <p role="alert">纯知识项目不支持历史 SQL 扫描。</p>;
  if (channel !== 'gaps' && channel !== 'correction' && channel !== 'conversation' && channel !== 'coldstart') return <ProposalReviewPanel {...props} />;
  return <FeedbackPanel key={props.project.project_id + ':' + channel} project={props.project}
    channel={channel} canRetry={!!props.canRetryFeedback}
    canReadKnowledge={!!props.canAlign} canReadBuilds={!!props.canReadBuilds}
    promotionSlot={channel === 'coldstart' ? <PromotionPlannerPanel project={props.project} onUnauthorized={props.onUnauthorized} /> : undefined}
    onUnauthorized={props.onUnauthorized}
    renderProposal={(id, onDenied) => <ProposalReviewPanel key={id} {...props} fixedId={id} onDenied={onDenied} />} />;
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
  const {refreshed,selected,choose,drafts,queues,inboxFilters,deny,sideDrafts,saveSide}=useReview();
  const panel=useRef<HTMLElement>(null);
  const rowButtons=useRef(new Map<string,HTMLButtonElement>());
  const key=subView || 'all';
  const deepId = key==='all' && window.location.pathname==='/p/'+encodeURIComponent(project.project_id)+'/distillation/all'
    ? new URLSearchParams(window.location.search).get('proposal') : null;
  const cached=deepId ? undefined : queues.get(key);
  const [history,setHistory]=useState(false);
  const [tool,setTool]=useState<'治理策略' | '演进漏斗' | null>(null);
  const [inbox,setInbox]=useState<InboxPage>();
  const [inboxFilter,setInboxFilter]=useState<QueueFilter>(()=>deepId ? {} : inboxFilters.get(key) ?? {});
  const [expired,setExpired]=useState(false);
  const [focus,setFocus]=useState(false);
  const [currentRow,setCurrentRow]=useState<InboxRow>();
  const [governanceOpened, setGovernanceOpened] = useState(false);
  const [verificationDrafts, setVerificationDrafts] = useState(new Map<string, VerificationDraft>());
  const [verificationNotice, setVerificationNotice] = useState('');
  const [funnelRevision, setFunnelRevision] = useState(0);
  const activeRow = useRef<InboxRow | undefined>(undefined);
  const verifiedCase = useRef<string | null>(null);
  const selectionSeq = useRef(0);
  useUnsavedChanges(verificationDrafts.size > 0);

  const [target,setTarget]=useState<FieldDraft>();
  const [reader,setReader]=useState(false);
  const [publishing,setPublishing]=useState<string[] | false>(false);
  const inboxAvailable=useRef(false);
  const legacy=useRef(false);
  const snapshot=useRef<string | undefined>(undefined);
  const restoredId = useRef(cached?.id);
  const [older,setOlder]=useState<Draft|null>(null);
  const selectedRef=useRef(selected);
  selectedRef.current=selected;
  const [page,setPage]=useState(cached?.page ?? 1);
  const [total,setTotal]=useState(0);
  const initialSearch=cached?.search ?? '';
  const [keyword,setKeyword]=useState(initialSearch);
  const [search,setSearch]=useState(initialSearch);
  const [layer,setLayer]=useState(cached?.layer ?? '');
  const [sourceFilter, setSourceFilter] = useState<string>(() => cached?.sourceFilter ?? defaultSourceForSubView(subView));
  const [statusFilter, setStatusFilter] = useState(cached?.statusFilter ?? '');
  const filtersActive = sourceFilter !== defaultSourceForSubView(subView) || !!layer || !!search;
  const [showFilters, setShowFilters] = useState(filtersActive);
  const [items, setItems] = useState<DistillationProposalSummary[]>([]);
  const [listLoading, setListLoading] = useState<boolean>(true);
  const [listError, setListError] = useState<ErrorBannerState | null>(null);

  const [selection, setSelection] = useState<{ projectId: string; proposalId: string } | null>(
    deepId ? {projectId:project.project_id,proposalId:deepId} : null,
  );
  const selectedId = fixedId ?? (selection?.projectId === project.project_id ? selection.proposalId : null);
  const [mobileShowDetail, setMobileShowDetail] = useState<boolean>(false);
  const rowButton=useRef<HTMLButtonElement>(null);
  const detailPanelRef=useRef<HTMLDivElement>(null);
  const returning = useRef<string | null>(null);
  useEffect(()=>{
    if(mobileShowDetail) detailPanelRef.current?.focus({ preventScroll: true });
  },[mobileShowDetail]);
  useEffect(()=>{
    if(!mobileShowDetail && returning.current && !listLoading){
      (rowButtons.current.get(returning.current) ?? rowButton.current)?.focus();
      returning.current = null;
    }
  },[mobileShowDetail, selectedId, listLoading]);
  const tabGroup = useId();
  const [activeTab, setActiveTab] = useState<ReviewTabKey>('overview');
  const [detail, setDetail] = useState<DistillationProposalDetail | null>(null);
  const [inspectedRevision, setInspectedRevision] = useState<DistillationRevisionDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [actionError, setActionError] = useState<ErrorBannerState | null>(null);
  const [conflictStale, setConflictStale] = useState<boolean>(false);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState<boolean>(false);

  const [selectedFileIndex, setSelectedFileIndex] = useState<number>(0);
  const [historyMode,setHistoryMode]=useState<'yaml'|'form'>('yaml');
  const [editMode, setEditMode] = useState<'yaml' | 'form'>('yaml');
  const [editedYamls, setEditedYamls] = useState<Record<string, string>>({});
  const [formBuffers, setFormBuffers] = useState<Record<string, FormEditBuffer>>({});
  const [conflictsDraft, setConflictsDraft] = useState<ConflictRecord[]>([]);
  const [pendingDraft, setPendingDraft] = useState<PendingItemRecord[]>([]);
  const [rationaleDraft, setRationaleDraft] = useState<string>('');
  const [topicBindings,setTopicBindings]=useState<Binding[]>([]);
  const [disclosed,setDisclosed]=useState(false);
  const [summaryNote, setSummaryNote] = useState<string>('');
  const [reviewComment, setReviewComment] = useState<string>('');
  const [clarificationDraft, setClarificationDraft] = useState<Record<string, string>>({});

  const [createOpen, setCreateOpen] = useState<boolean>(false);
  const [newSource, setNewSource] = useState<'manual' | 'b_zone_alignment' | 'unassigned'>(canAlign ? 'manual' : 'b_zone_alignment');
  const [pendingMetric,setPendingMetric]=useState({ref:'',display_name:'',business_formula:'',pending_reason:'',dependencies:'',evidence:''});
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
  useEffect(()=>{
    if(!fixedId && !listLoading) queues.set(key,{page,search,layer,sourceFilter,statusFilter,id:selectedId ?? undefined});
  },[fixedId,listLoading,queues,key,page,search,layer,sourceFilter,statusFilter,selectedId]);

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
    const patch=patchGuardRef.current;
    return ()=>patch.abort();
  }, [project.project_id, selectedId, detail?.current_revision]);
  useLayoutEffect(()=>{
    const read=detailGuardRef.current;
    return ()=>read.abort();
  },[project.project_id,selectedId]);

  const denyReview = useCallback((result: ApiResult<unknown>) => {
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
    setEditedYamls({});
    setFormBuffers({});
    setReviewComment('');
    setSummaryNote('');
    setConflictsDraft([]);
    setPendingDraft([]);
    setRationaleDraft('');
    setClarificationDraft({});
    setActionNotice(null);
    setActionError(null);
    setListError(toErrorState(result));
    drafts.clear();
    deny();
    onDenied?.();
    if (result.httpStatus === 401) {
      const { code, message, requestId } = result;
      onUnauthorized?.({ code, message, requestId });
    }
  }, [onUnauthorized, onDenied,drafts,deny]);

  const syncDraftBuffers = useCallback((loaded: DistillationProposalDetail) => {
    setTarget(undefined);
    setReader(false);
    setPublishing(false);
    setOlder(null);
    setTopicBindings([]);
    setDisclosed(false);
    const yamlMap: Record<string, string> = {};
    const formMap: Record<string, FormEditBuffer> = {};
    for (const f of loaded.files ?? []) {
      yamlMap[f.file_path] = f.yaml_content;
      const fields = getStructuredPrimaryFields(f.structured_doc);
      formMap[f.file_path] = {
        displayName: fields.displayName,
        description: fields.description,
      };
    }
    setEditedYamls(yamlMap);
    setFormBuffers(formMap);
    setSelectedFileIndex(0);
    setSummaryNote('');
    setClarificationDraft(loaded.clarifications ?? {});
    setConflictsDraft((loaded.conflicts ?? []) as ConflictRecord[]);
    setPendingDraft((loaded.pending_items ?? []) as PendingItemRecord[]);
    setRationaleDraft(loaded.decision_rationale ?? '');
    setInspectedRevision(null);
    setConflictStale(false);
  }, []);

  const queryRef = useRef({ sourceFilter, statusFilter, layer, page, search });
  queryRef.current = { sourceFilter, statusFilter, layer, page, search };

  // rowKey prefers case_id. A case survives replacement or removal of its proposal.
  const reconcileRow = useCallback((updated: InboxRow, expected?: InboxRow) => {
    const current = activeRow.current ?? expected;
    if (!current || rowKey(updated) !== rowKey(current)) return;
    if (current.generation != null && updated.generation != null && updated.generation < current.generation) return;
    activeRow.current = updated;
    setCurrentRow(updated);
    if (current.proposal_id === updated.proposal_id) return;
    if (updated.case_id) {
      setVerificationDrafts(previous => {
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
  }, [choose, project.project_id]);

  const loadQueue = useCallback(
    async () => {
      if (fixedId) return;
      const { generation, signal } = queueGuardRef.current.next();
      const activeQuery = queryRef.current;
      setListLoading(true);
      setListError(null);
      if (!legacy.current && !history) {
        const {preset, ...filters}=inboxFilter;
        const result=await getEvolutionInbox(project.project_id,{
          ...filters, page_size:20, page:snapshot.current ? filters.page ?? 1 : 1, snapshot_id:snapshot.current,
        },signal);
        if(signal.aborted || !queueGuardRef.current.isCurrent(generation)) return;
        if([401,403].includes(result.httpStatus)) return denyReview(result);
        if(result.httpStatus===409){
          setExpired(true);setListLoading(false);
          if(!snapshot.current) setListError(toErrorState(result));
          return;
        }
        if(result.ok && typeof result.data?.snapshot_id==='string' && result.data.snapshot_id.trim() && Array.isArray(result.data.items)){
          const data=result.data;
          inboxAvailable.current=true;
          snapshot.current=data.snapshot_id;
          const rows=[...new Map(data.items.filter(row=>row.case_id || row.proposal_id).map(row=>[rowKey(row),row])).values()];
          const active = activeRow.current;
          const startSeq = selectionSeq.current;
          const match = active && rows.find(item => rowKey(item) === rowKey(active));
          if (!match && active) setCurrentRow(current => current ?? active);
          setInbox({...data,items:rows});
          setExpired(false);
          setListLoading(false);
          inboxFilters.set(key,{...inboxFilter,page:1});
          // Prune stale verification drafts for any returned case that is no longer verifiable or switched proposals.
          setVerificationDrafts(previous => {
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
          const prior=restoredId.current;
          restoredId.current=undefined;
          if(prior && rows.some(row=>row.proposal_id===prior)) setSelection(current=>current ?? {projectId:project.project_id,proposalId:prior});
          if (match) reconcileRow(match);
          // An open case (verified locally or mutated externally) can leave the active filter while its detail remains open.
          const wasVerified = !!verifiedCase.current;
          const caseId = verifiedCase.current ?? (!match ? active?.case_id ?? null : null);
          if (caseId && !rows.some(item => item.case_id === caseId)) {
            const latest = await getEvolutionCase(project.project_id, caseId, signal);
            if (!queueGuardRef.current.isCurrent(generation) || latest.aborted) return;
            if ([401,403].includes(latest.httpStatus)) return denyReview(latest);
            if (selectionSeq.current !== startSeq) { verifiedCase.current = null; return; }
            const updated = latest.data;
            if (latest.ok && updated?.case_id === caseId) {
              reconcileRow(updated, active);
            } else if (wasVerified || latest.httpStatus === 0 || latest.httpStatus >= 500) {
              setListError({ kind: 'error', message: wasVerified ? '无法核对复验后的事项，请刷新列表。' : '当前打开事项的最新状态尚未确认，请刷新列表后再操作。', requestId: latest.requestId });
            }
          }
          verifiedCase.current = null;
          return;
        }
        if(inboxAvailable.current || result.ok || ![404,405,501].includes(result.httpStatus)){
          setListError(result.ok?{kind:'error',message:'事项列表缺少有效快照，请重试。'}:toErrorState(result));setListLoading(false);return;
        }
        legacy.current=true;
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
        signal,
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
      const nextItems = (res.data.items ?? []).filter(row=>row.project_id===project.project_id);
      const count=res.data.total ?? nextItems.length;
      setTotal(count);
      if(activeQuery.page>1 && !nextItems.length && count<=(activeQuery.page-1)*20){
        setPage(Math.max(1,Math.ceil(count/20)));
        return;
      }
      setItems(nextItems);
      setListLoading(false);

      const prior = restoredId.current;
      restoredId.current = undefined;
      setSelection(current => {
        if(current?.proposalId===deepId) return current;
        const id = current?.proposalId ?? prior;
        return id && nextItems.some(item => item.proposal_id === id)
          ? { projectId: project.project_id, proposalId: id }
          : null;
      });
    },
    [denyReview, reconcileRow, fixedId, project.project_id, sourceFilter, statusFilter, layer,page,search,inboxFilter,deepId,key,inboxFilters,history],
  );

  const loadDetail = useCallback(
    async (proposalId: string) => {
      const { generation, signal } = detailGuardRef.current.next();
      setDetailLoading(true);
      setDetail(null);
      setActionNotice(null);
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
      const channel=subView==='alignment'?'b_zone_alignment':subView;
      if (res.data.proposal_id !== proposalId || res.data.project_id !== project.project_id ||
          (fixedId && res.data.source !== channel && !res.data.revision_sources?.some(s=>s.source_channel===channel))) {
        setDetail(null);
        setActionError(toErrorState({...res, code:'PROPOSAL_MISMATCH', message:'关联提案与当前来源不符'}));
        return;
      }
      setDetail(res.data);
      syncDraftBuffers(res.data);
      const reviewed=selectedRef.current.get(proposalId);
      const sameReviewed=!!reviewed && reviewed.detail.current_revision===res.data.current_revision &&
        reviewed.detail.manifest_sha256===res.data.manifest_sha256 && reviewed.detail.evidence_sha256===res.data.evidence_sha256;
      if(sameReviewed && reviewed.disclosed && disclosureReady(res.data,true) &&
        filesConfirmed(res.data,reviewed.confirmed) && JSON.stringify(reviewed.detail.impact_summary?.topic_evidence)===JSON.stringify(res.data.impact_summary?.topic_evidence)) setDisclosed(true);
      const cache=drafts.get(proposalId);
      setReviewComment(sameReviewed ? reviewed.comment : '');
      if(!cache) return;
      const old=cache.detail;
      if(old.current_revision!==res.data.current_revision || old.status!==res.data.status ||
        old.manifest_sha256!==res.data.manifest_sha256 || old.evidence_sha256!==res.data.evidence_sha256){
        setOlder(cache);
        return;
      }
      setReviewComment(cache.reviewComment);
      setTarget(cache.target);
      setEditMode(cache.editMode);
      setEditedYamls(cache.editedYamls);
      setFormBuffers(cache.formBuffers);
      setConflictsDraft(cache.conflictsDraft);
      setPendingDraft(cache.pendingDraft);
      setRationaleDraft(cache.rationaleDraft);
      setSummaryNote(cache.summaryNote);
      setClarificationDraft(cache.clarificationDraft);
      setTopicBindings(cache.topicBindings ?? []);
    },
    [denyReview, fixedId, project.project_id, subView, syncDraftBuffers],
  );

  function refreshQueue(reloadDetail = false) {
    snapshot.current=undefined;
    if(inbox && inboxFilter.page!==1) setInboxFilter({...inboxFilter,page:1});
    else void loadQueue();
    if(reloadDetail && selectedId) void loadDetail(selectedId);
  }
  useEffect(()=>{snapshot.current=undefined;},[refreshed]);
  useEffect(() => {
    void loadQueue();
  }, [loadQueue,refreshed]);

  useEffect(() => {
    setReader(false);setPublishing(false);
    if (selectedId) {
      setActiveTab('overview');
      void loadDetail(selectedId);
    } else {
      detailGuardRef.current.abort();
      setDetailLoading(false);
      setMobileShowDetail(false);
      setDetail(null);
      setInspectedRevision(null);
    }
  }, [selectedId, loadDetail]);

  useEffect(()=>{
    if(selectedId && refreshed.includes(selectedId)) void loadDetail(selectedId);
  },[refreshed]);

  const handleInspectRevision = async (rev: number) => {
    if (!detail) return;
    const { generation, signal } = detailGuardRef.current.next();
    setActionError(null);
    const res = await getDistillationRevision(
      project.project_id,
      detail.proposal_id,
      rev,
      signal,
    );
    if (!detailGuardRef.current.isCurrent(generation) || res.aborted) return;
    if (!res.ok || !res.data) {
      if([401,403].includes(res.httpStatus)) return denyReview(res);
      setActionError(toErrorState(res));
      return;
    }
    if(res.data.project_id!==project.project_id || res.data.proposal_id!==detail.proposal_id || res.data.revision!==rev) return;
    setHistoryMode('yaml');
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
    conflict?: 'draft' | 'decision' | 'create',
  ): res is ApiResult<DistillationProposalDetail> & { data: DistillationProposalDetail } {
    if (signal.aborted) return false;
    setSubmitting(false);
    if (res.ok && res.data) {
      const row=res.data;
      if(row.project_id===project.project_id && (conflict==='create' || (detail && row.proposal_id===selectedId &&
        row.current_revision===detail.current_revision+(conflict==='decision'?0:1)))) return true;
      setActionError({kind:'error',code:'REVISION_CONFLICT',message:'返回的项目、提案或修订与预期不符。',requestId:null});
      return false;
    }
    if (res.httpStatus === 401 || res.httpStatus === 403) {
      denyReview(res);
    } else {
      setActionError(toErrorState(res));
      if (res.httpStatus === 409 &&
          (conflict === 'decision' || (conflict === 'draft' && res.code === 'REVISION_CONFLICT'))) {
        setConflictStale(true);
      }
    }
    return false;
  }

  const submitPatchDraft = async (includeFileEdits: boolean, joint?:BatchChange[], digest?:string) => {
    if (!detail || target || sideDirty || !canAlign && (detail.impact_summary?.evidence_only || topicBindings.length || joint ||
      (includeFileEdits && detail.source==='manual'))) return;
    beginReviewAction();
    setConflictStale(false);

    const filePayloads = includeFileEdits
      ? detail.files.map((f) => {
          if (f.operation === 'delete') return {file_path:f.file_path,operation:'delete' as const};
          const editedYaml = editedYamls[f.file_path];
          const formBuf = formBuffers[f.file_path];
          if (f.layer !== 'knowledge' && editMode === 'form' && formBuf) {
            const cloned = structuredClone(f.structured_doc) as Record<string, unknown>;
            const primary = getStructuredPrimaryFields(cloned);
            if (primary.entry && primary.labels) {
              if (primary.displayName !== formBuf.displayName) primary.labels.display_name = formBuf.displayName;
              if (primary.description !== formBuf.description) primary.entry.description = formBuf.description;
              return {file_path: f.file_path, operation: f.operation === 'create' ? 'create' as const : 'update' as const, structured_doc: cloned};
            }
          }
          return {
            file_path: f.file_path,
            operation: (f.operation === 'create' ? 'create' : 'update') as 'create' | 'update',
            yaml_content: editedYaml ?? f.yaml_content,
          };
        })
      : undefined;

    const cleanedClarifications = Object.fromEntries(
      Object.entries(clarificationDraft).filter(([, val]) => val.trim() !== ''),
    );

    const { signal } = patchGuardRef.current.next();
    const res = await patchDistillationDraft(project.project_id, detail.proposal_id, {
      expected_revision: detail.current_revision,
      summary_note:
        summaryNote ||
        (includeFileEdits
          ? editMode === 'form'
            ? 'Form revision update'
            : 'YAML revision update'
          : 'Evidence & conflict resolution update'),
      ...(topicBindings.length ? {topic_bindings: topicBindings} : {}),
      files: joint ?? filePayloads,
      preview_manifest_sha256:digest,
      conflicts: conflictsDraft as EvidenceConflictInput[],
      pending_items: pendingDraft as PendingVerificationItemInput[],
      clarifications: cleanedClarifications,
      decision_rationale: rationaleDraft,
    }, signal);
    if (!acceptRevision(signal, res, 'draft')) return;
    setDetail(res.data);
    syncDraftBuffers(res.data);
    setActionNotice(`已保存 rev ${res.data.current_revision}（未执行任何 Git 写入）。`);
    refreshQueue();
  };

  const handleDecide = async (action: 'approve' | 'reject', confirmed?:string[]) => {
    if (!detail || sideDirty || (action==='reject' && !reviewComment.trim())) return;
    if (action === 'approve') {
      if (approvalBlocked || !filesConfirmed(detail,confirmed)) return;
      const gate = detectBlockingGate(detail);
      if (gate.blocked) {
        setActionError({
          kind: 'error',
          code: gate.code,
          message: gate.message,
          requestId: null,
        });
        return;
      }
    }

    beginReviewAction();
    const {signal}=patchGuardRef.current.next();
    const res = await decideDistillationItem(project.project_id, detail.proposal_id, {
      action,
      ...(action==='approve' && disclosed && hasTopic ? {disclosure:'confirmed' as const} : {}),
      expected_revision: detail.current_revision,
      expected_manifest_sha256: detail.manifest_sha256,
      expected_evidence_sha256: detail.evidence_sha256 ?? null,
      comment: reviewComment.trim(),
    },signal);
    if (!acceptRevision(signal, res, 'decision')) return;
    choose(detail.proposal_id);
    setDetail(res.data);
    setReviewComment('');
    setActionNotice(
      action === 'approve'
        ? res.data.commit_status==='evidence_only'
          ? '仅证据修订已批准，沿用原 Git 提交。请核对构建与发布进度。'
          : `已批准修订 ${res.data.current_revision}，待提交至 Git。`
        : `已在 rev ${res.data.current_revision} 记录驳回并保留全部证据与差异。`,
    );
    refreshQueue();
  };

  const handleCommit = async (action: 'commit' | 'reconcile') => {
    if (!detail || detail.delivery?.group_id) return;
    beginReviewAction();
    const { signal } = patchGuardRef.current.next();
    const revision = { proposal_id: detail.proposal_id, revision: detail.current_revision };
    const res = action === 'reconcile'
      ? await reconcileZoneCCommit(project.project_id, revision, signal)
      : await commitApprovedRevision(project.project_id, {
          ...revision,
          expected_manifest_sha256: detail.manifest_sha256,
          commit_message: reviewComment.trim() || detail.title,
        }, signal);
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
    if (latest.ok && latest.data?.project_id===project.project_id && latest.data.proposal_id===detail.proposal_id &&
      latest.data.current_revision===detail.current_revision) setDetail(latest.data);
    if (data) {
      setActionNotice(action === 'reconcile'
        ? '已完成 Git 核验补记，等待构建发布。'
        : data.idempotent_replay
          ? '该修订已提交至 Git，无需重复提交。'
          : `已原子提交至 Git。${data.build_job_id ? '已登记构建任务。' : '构建状态待核对。'}`);
    }
    if (data || action === 'commit') refreshQueue();
  };

  const handleReopen = async () => {
    if (!detail) return;
    beginReviewAction();
    const {signal}=patchGuardRef.current.next();
    const res = await reopenDistillationItem(project.project_id, detail.proposal_id, {
      expected_revision: detail.current_revision,
      comment: reviewComment.trim() || (detail.status==='rejected'?'重新提交审校':'重开审校'),
    },signal);
    if (!acceptRevision(signal, res)) return;
    if(res.data.project_id!==project.project_id || res.data.proposal_id!==detail.proposal_id ||
      res.data.source!==detail.source || res.data.current_revision!==detail.current_revision+1 || res.data.status!=='pending_review') {
      setActionError({kind:'error',code:'REVISION_CONFLICT',message:'返回的修订与预期不符，请刷新核对。',requestId:null});
      return;
    }
    setDetail(res.data);
    syncDraftBuffers(res.data);
    setReviewComment('');
    setActionNotice(`已重开为 rev ${res.data.current_revision}（保留历史审校结论）。`);
    refreshQueue();
  };

  const handleCreateProposal = async () => {
    if (!canAlign && newSource!=='b_zone_alignment') return;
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
    const {signal}=patchGuardRef.current.next();
    const {dependencies,evidence,...metric}=pendingMetric;
    const res = await createDistillationProposal(project.project_id, newSource==='unassigned' ? {
      source:'manual', title:newTitle.trim() || metric.display_name,summary:'待归属本体',decision_rationale:'',
      unassigned_metric:{...metric,depends_on_metrics:dependencies.split(/[,，\s]+/).filter(Boolean)},
      evidence_items:[{source_type:'manual',excerpt:evidence,scope:'',target_ref:metric.ref}],
    } : {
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
      decision_rationale: '',
    },signal);
    if (!acceptRevision(signal, res,'create')) return;
    setCurrentRow(undefined);
    setCreateOpen(false);
    setNewTitle('');
    setPendingMetric({ref:'',display_name:'',business_formula:'',pending_reason:'',dependencies:'',evidence:''});
    setNewSummary('');
    setDetail(res.data);
    syncDraftBuffers(res.data);
    setSelection({ projectId: project.project_id, proposalId: res.data.proposal_id });
    setMobileShowDetail(true);
    setActiveTab('overview');
    setActionNotice('已登记审校提案。');
    refreshQueue();
  };

  const fileDirty=!!detail && detail.files.some(f=>{
    const original=getStructuredPrimaryFields(f.structured_doc);
    const form=formBuffers[f.file_path];
    return f.yaml_content!==editedYamls[f.file_path] || original.displayName!==form?.displayName || original.description!==form?.description;
  });
  const dirty=!!detail && (!!target || topicBindings.length>0 || !!summaryNote || fileDirty || rationaleDraft!==(detail.decision_rationale ?? '') ||
    JSON.stringify([conflictsDraft,pendingDraft,clarificationDraft])!==JSON.stringify([detail.conflicts ?? [],detail.pending_items ?? [],detail.clarifications ?? {}]));
  useEffect(()=>{
    if(!detail || detail.proposal_id!==selectedId || older) return;
    if(dirty || reviewComment) drafts.set(detail.proposal_id,{detail,target,editedYamls,formBuffers,conflictsDraft,pendingDraft,
      rationaleDraft,summaryNote,clarificationDraft,reviewComment,editMode,topicBindings});
    else drafts.delete(detail.proposal_id);
  },[detail,selectedId,older,dirty,drafts,target,editedYamls,formBuffers,conflictsDraft,pendingDraft,
    rationaleDraft,summaryNote,clarificationDraft,reviewComment,editMode,topicBindings]);
  const currentDetailLoaded = !!detail && detail.proposal_id === selectedId && !older;
  useUnsavedChanges(
    dirty ||
      !!reviewComment ||
      !!older ||
      (!!selectedId && !currentDetailLoaded && drafts.has(selectedId)) ||
      [...drafts.keys()].some(id => id !== selectedId),
  );
  const assetsRequired=detail ? missingApprovalPermission(detail,!!canAlign) : '';
  const scopedDetail = detail?.project_id === project.project_id && detail.proposal_id===selectedId ? detail : null;
  const scopedInspected =
    scopedDetail && inspectedRevision?.proposal_id===selectedId && inspectedRevision.project_id === project.project_id ? inspectedRevision : null;
  const activeView = scopedInspected ?? scopedDetail;
  const isHistoricalView = scopedInspected !== null;
  const evidenceOnly = !!activeView?.impact_summary?.evidence_only || (!scopedInspected && scopedDetail?.commit_status==='evidence_only');
  const restrictedDraft = !canAlign && (detail?.source==='manual' || evidenceOnly);
  const hasTopic = activeView?.files.some(f=>f.layer==='knowledge');
  const topicRows = (activeView?.impact_summary?.topic_evidence ?? []) as TopicRow[];

  const layered=!!scopedDetail && requiresFileReview(scopedDetail);
  const showSemantics=!!inbox || !!scopedDetail?.semantic_diff_status || !!scopedDetail?.revision_sources?.some(isVerifiableSource);
  const row=currentRow ?? inbox?.items.find(item=>selectedId && item.proposal_id===selectedId);
  useLayoutEffect(() => { activeRow.current = row; }, [row]);
  const selectedCase=!!row?.case_id && !row.proposal_id;
  const writable=!!scopedDetail && !older && !conflictStale && !isHistoricalView && !submitting && project.status==='active' && scopedDetail.status==='pending_review';
  const sideScope=JSON.stringify([project.project_id,row?.case_id ?? null,selectedId ?? null]);
  const sideVersion=JSON.stringify([row?.generation ?? null,scopedDetail?.current_revision ?? null]);
  const sideKey=JSON.stringify([sideScope,sideVersion]);
  const storedSide=sideDrafts.get(sideScope);
  const staleSide=storedSide && storedSide.version!==sideVersion ? storedSide.draft : undefined;
  const sideDraft=storedSide && storedSide.version===sideVersion ? storedSide.draft : emptySide;
  const sideDirty=!!storedSide;
  const approvalBlocked=!writable || dirty || sideDirty || !!assetsRequired || !scopedDetail || !disclosureReady(scopedDetail,disclosed) ||
    !scopedDetail?.manifest_sha256 || !scopedDetail.evidence_sha256 || detectBlockingGate(scopedDetail).blocked;
  function selectRow(item?:InboxRow) {
    selectionSeq.current += 1;
    if(!item && row) returning.current=rowKey(row);
    activeRow.current = item;
    setVerificationNotice('');
    setCurrentRow(item);
    setSelection(item?.proposal_id?{projectId:project.project_id,proposalId:item.proposal_id}:null);
    setMobileShowDetail(!!item);
    if(!item) setFocus(false);
  }
  async function saveChange(op?:ResolutionOp | ResolutionOp[]){
    if(!scopedDetail || !writable || (op ? dirty : sideDirty || !target || restrictedDraft || evidenceOnly)) return;
    const {signal}=patchGuardRef.current.next();
    beginReviewAction();
    const id=scopedDetail.proposal_id;
    let files;
    if(!op && target){
      const live=await getDistillationItem(project.project_id,id,signal);
      if(signal.aborted) return;
      if([401,403].includes(live.httpStatus)) return denyReview(live);
      if(live.ok && live.data?.proposal_id===id && live.data.project_id===project.project_id &&
        live.data.current_revision===scopedDetail.current_revision && live.data.manifest_sha256===scopedDetail.manifest_sha256 &&
        live.data.evidence_sha256===scopedDetail.evidence_sha256) files=targetedFiles(live.data,target);
      if(!files){
        setSubmitting(false);setConflictStale(true);
        setActionError({kind:'error',code:'FIELD_STALE',message:'文件摘要、修订或目标字段无法核对，请刷新。',requestId:live.requestId});return;
      }
    }
    const result=await patchDistillationDraft(project.project_id,id,{
      expected_revision:scopedDetail.current_revision,summary_note:op?'逐项裁决':`修改 ${target?.ref} · ${target?.key}`,
      ...(op?{resolution_ops:Array.isArray(op)?op:[op]}:{files}),
    },signal);
    if(!acceptRevision(signal,result,'draft')) return;
    if(op) saveSide(sideScope);
    choose(id);setDetail(result.data);syncDraftBuffers(result.data);setActionNotice(`已保存 rev ${result.data.current_revision}`);refreshQueue();
  }
  async function reconcileGroup(group:string){
    if(!scopedDetail || submitting || project.status!=='active' || group!==scopedDetail.delivery?.group_id) return;
    beginReviewAction();
    const {signal}=patchGuardRef.current.next();
    const result=await reconcileCommitGroup(project.project_id,group,signal);
    if(signal.aborted) return;
    if([401,403].includes(result.httpStatus)) return denyReview(result);
    setSubmitting(false);
    if(!result.ok || !result.data) return setActionError(toErrorState(result));
    refreshQueue();void loadDetail(scopedDetail.proposal_id);
  }
  function saveCurrent(){
    if(!writable || !dirty || (restrictedDraft && (fileDirty || evidenceOnly))) return;
    if(target) void saveChange();
    else void submitPatchDraft(fileDirty);
  }
  useLayoutEffect(()=>{
    function shortcut(e:KeyboardEvent){
      const root=panel.current;
      if(!root || root.closest('[hidden],[inert],[aria-hidden="true"]') || root.checkVisibility?.({visibilityProperty:true})===false) return;
      if(e.defaultPrevented || e.repeat || e.isComposing || e.keyCode===229 || e.altKey || e.metaKey || e.shiftKey || submitting ||
        (e.target instanceof Element && e.target.closest('input,textarea,select,[contenteditable]:not([contenteditable="false"])'))) return;
      const modal=Array.from(document.querySelectorAll('[role="dialog"]')).at(-1);
      if(modal){
        if(root.contains(modal) && e.ctrlKey && e.key==='Enter'){
          const confirm=modal.querySelector<HTMLButtonElement>('[data-review-confirm]');
          if(confirm && !confirm.disabled){e.preventDefault();confirm.click();}
        }
        return;
      }
      const k=e.key.toLowerCase();
      if(e.ctrlKey){if(k==='s' && writable){e.preventDefault();saveCurrent();}return;}
      if(inbox && (k==='j'||k==='k') && !listLoading && !expired){
        const index=row?inbox.items.findIndex(item=>rowKey(item)===rowKey(row)):-1;
        const next=inbox.items[index<0?(k==='j'?0:inbox.items.length-1):index+(k==='j'?1:-1)];
        if(next) selectRow(next);
      }
      if(!scopedDetail || isHistoricalView) return;
      if(k==='e') setActiveTab('files');
      if(k==='d') setActiveTab('overview');
      if(k==='v' && layered && writable && !dirty && !sideDirty) setReader(true);
    }
    document.addEventListener('keydown',shortcut);
    return ()=>document.removeEventListener('keydown',shortcut);
  });
  const pendingCount = listLoading || listError ? 0 : items.filter(item => item.status === 'pending_review').length;
  function filterStatus(status: string) {
    selectionSeq.current += 1;
    setPage(1);
    setStatusFilter(status);
    setSelection(null);
    setMobileShowDetail(false);
  }
  const header = (
    <PageHeader title={inbox?'演进工作台':'知识审校'}
      badge={pendingCount > 0 && <StatusBadge tone="amber">{total > items.length ? '本页 ' : ''}{pendingCount} 条待审校</StatusBadge>}
      actions={<>
          {inbox && (['治理策略','演进漏斗'] as const).map(name => <button key={name} type="button"
            className={`wb-btn ${tool===name?'wb-btn-primary':'wb-btn-border'}`} aria-expanded={tool===name}
            onClick={()=>{ if (name === '治理策略') setGovernanceOpened(true); setTool(tool===name?null:name); }}>{name}</button>)}
          {(inbox || history) && <button type="button" disabled={submitting} className="wb-btn wb-btn-border" onClick={()=>{
            selectRow();setHistory(!history);setInbox(undefined);setItems([]);snapshot.current=undefined;
          }}>{history?'返回演进工作台':'全部提案与历史'}</button>}
          <button type="button" data-testid="btn-refresh-distill-queue"
            onClick={()=>refreshQueue(true)} className="wb-btn wb-btn-border">
            <RefreshCw size={16} />
            <span>刷新</span>
          </button>
          <button
            type="button"
            disabled={project.status!=='active' || (!canAlign && project.type==='knowledge_only')}
            data-testid="btn-open-new-proposal"
            onClick={() => { setActionError(null); setCreateOpen(true); }}
            className="wb-btn wb-btn-primary disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新建审校提案</span>
          </button>
      </>} />
  );
  const workspace = <>
      {!fixedId && !inbox && showFilters && (
      <div className="flex flex-wrap items-center gap-3 rounded-xl border border-[var(--line)] bg-[var(--rail)]/55 px-3.5 py-2.5 text-[13px]">
        <label className="flex items-center gap-1.5">
          <span className="text-[var(--muted)]">渠道</span>
          <select
            disabled={subView==='alignment' || submitting}
            data-testid="select-distill-source-filter"
            value={sourceFilter}
            onChange={(e) => {setPage(1);setSourceFilter(e.target.value);}}
            className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2 py-1 text-[12px]"
          >
            <option value="">全部渠道</option>
            {Object.entries(SOURCE_CHANNEL_LABELS).map(([value,label]) =>
              project.type==='knowledge_only' && (value==='b_zone_alignment' || value==='coldstart') ? null :
                <option key={value} value={value}>{label}</option>)}
          </select>
        </label>

        <label className="flex items-center gap-1.5">
          <span className="text-[var(--muted)]">状态</span>
          <select
            disabled={submitting}
            data-testid="select-distill-status-filter"
            value={statusFilter}
            onChange={(e) => filterStatus(e.target.value)}
            className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2 py-1 text-[12px]"
          >
            <option value="">全部状态</option>
            {Object.entries(PROPOSAL_STATUS_LABELS).map(([status,label]) => <option key={status} value={status}>{label}</option>)}
          </select>
        </label>
        <select aria-label="提案层级" className={field} value={layer} onChange={e=>{setPage(1);setLayer(e.target.value);}}>
          <option value="">全部层级</option>
          <option value="ontology">本体</option>
          {project.type==='warehouse' && <option value="mappings">映射</option>}
          <option value="semantic">指标</option><option value="scenarios">场景</option>
        </select>
        <form className="flex min-w-0 flex-wrap gap-2" onSubmit={e=>{e.preventDefault();setPage(1);setSearch(keyword.trim());}}>
          <input maxLength={200} aria-label="提案关键词" placeholder="搜索提案" className={field} value={keyword} onChange={e=>setKeyword(e.target.value)}/>
          <button className="wb-btn wb-btn-border">搜索提案</button>
        </form>
      </div>

      )}
      {listError && !inbox && !selectedId ? (
        <RequestStateView
          state={
            listError.kind === 'error'
              ? { ...listError, onRetry: () => void loadQueue() }
              : listError
          }
        />
      ) : (
        <div className={inbox ? `grid min-w-0 items-start gap-5 [overflow-wrap:anywhere] ${focus?'min-[1121px]:grid-cols-[minmax(0,1fr)_316px]':'min-[721px]:grid-cols-[260px_minmax(0,1fr)] min-[1121px]:grid-cols-[268px_minmax(0,1fr)_316px]'}`:'min-w-0 [overflow-wrap:anywhere]'}>
          {inbox && !focus && <div className={`min-w-0 min-[721px]:sticky min-[721px]:top-0 min-[721px]:max-h-[calc(100dvh-160px)] min-[721px]:overflow-auto ${selectedId || selectedCase?'max-[720px]:hidden':''}`}>
            {listError && <RequestStateView state={listError}/>}
            <EvolutionInboxQueue buttons={rowButtons.current} data={inbox} filter={inboxFilter} current={row && rowKey(row)} sources={SOURCE_CHANNEL_LABELS}
              warehouse={project.type==='warehouse'} select={selectRow} expired={expired} refresh={()=>refreshQueue(true)} busy={listLoading || submitting}
              change={(next,paging)=>{if(!paging) snapshot.current=undefined;setInboxFilter(next);}}/>
          </div>}
          {inbox && !selectedId && <div className="min-w-0 space-y-3">
            {selectedCase ? <><button className="wb-btn wb-btn-border" onClick={()=>selectRow()}>返回事项列表</button><h3>{row?.title}</h3><p>此事项暂无提案，可直接处置。</p></> : <p>选择事项查看业务差异与证据。</p>}
          </div>}
          {!inbox && !fixedId && !selectedId && <div
            className="min-w-0 space-y-2"
            data-testid="distill-queue-list"
          >
            {(total > 20 || page > 1) && <div className="flex flex-wrap items-center gap-2 text-xs">
              <button className="wb-btn wb-btn-border" disabled={listLoading || page===1} onClick={()=>setPage(page-1)}>上一页</button>
              第 {page} 页 · 共 {total} 项
              <button className="wb-btn wb-btn-border" disabled={listLoading || page*20>=total} onClick={()=>setPage(page+1)}>下一页</button>
            </div>}
            {listLoading ? (
              <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4 text-[13px] text-[var(--muted)]">
                正在加载审校队列…
              </div>
            ) : items.length === 0 ? (
              <div data-testid="distill-queue-empty">
                <EmptyState icon={<Files size={24} />} title="当前筛选条件下暂无审校记录。" description="可在 Zone C 保存草案或点击“新建审校提案”。" />
              </div>
            ) : (
              <div className="divide-y divide-[var(--line)] border-t border-[var(--line)]">
                {items.map((item) => {
                  const blockers = item.blocking_count ?? item.unresolved_ambiguities_count;
                  return (
                    <button
                      key={item.proposal_id}
                      ref={returning.current === item.proposal_id ? rowButton : null}
                      type="button"
                      data-testid={`distill-item-${item.proposal_id}`}
                      onClick={() => {
                        selectionSeq.current += 1;
                        setSelection({ projectId: project.project_id, proposalId: item.proposal_id });
                        setMobileShowDetail(true);
                      }}
                      className="flex w-full items-start gap-3 rounded-lg px-3 py-4 text-left transition-colors hover:bg-[var(--tint2)]"
                    >
                      <span className="mt-0.5 shrink-0 rounded-lg bg-[var(--tint2)] p-2 text-[var(--accent)]"><Files size={18} /></span>
                      <span className="min-w-0 flex-1">
                        <span className="block text-[15px] font-semibold leading-6 text-[var(--ink)]">{item.title}</span>
                        <span className="mt-1 flex flex-wrap items-center gap-1.5 text-[13px] text-[var(--muted)]">
                          <span>{labelOf(SOURCE_CHANNEL_LABELS, item.source, '未知来源')}</span>
                          <span>·</span>
                          <span>{item.file_count == null ? '文件数未知' : `${item.file_count} 个文件`}</span>
                          <span data-testid={`distill-blocking-badge-${item.proposal_id}`}
                            className={blockers === 0 ? 'sr-only' : blockers == null ? 'wb-chip wb-chip-gray' : 'wb-chip wb-chip-amber'}>
                            {blockers == null ? '阻塞数未知' : `${blockers} 项阻塞`}
                          </span>
                          {selected.has(item.proposal_id) && <span>· 已选</span>}
                          {item.commit_status && (
                            <span
                              data-testid={`distill-commit-badge-${item.proposal_id}`}
                              className={`wb-chip ${['conflict', 'failed', 'needs_reconcile'].includes(item.commit_status) ? 'wb-chip-bad' : ''}`}
                            >
                              {labelOf(COMMIT_STATUS_LABELS, item.commit_status)}
                            </span>
                          )}
                        </span>
                      </span>
                      <span data-testid={`distill-status-${item.proposal_id}`} className="mt-1 shrink-0">
                        <StatusBadge tone={item.status === 'pending_review' ? 'amber' : item.status === 'approved' ? 'green' : item.status === 'rejected' ? 'danger' : 'neutral'}>
                          {labelOf(PROPOSAL_STATUS_LABELS, item.status)}
                        </StatusBadge>
                      </span>
                      <ChevronRight size={17} className="mt-1.5 shrink-0 text-[var(--muted)]" />
                    </button>
                  );
                })}
              </div>
            )}
          </div>}

          {selectedId && <div ref={detailPanelRef} tabIndex={-1} className="min-w-0 focus:outline-none [&:focus-visible]:outline-none" data-testid="distill-detail-panel">
            {!fixedId && (
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <button
                  type="button"
                  data-testid="btn-mobile-back-to-list"
                  disabled={submitting}
                  onClick={() => {
                    if (submitting) return;
                    returning.current = selectedId;
                    selectRow();
                  }}
                  className="wb-btn -ml-1.5 px-2"
                >
                  <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>返回审校列表</span>
                </button>
                {inbox ? <button className="wb-btn wb-btn-border max-[720px]:hidden" onClick={()=>setFocus(!focus)}>{focus?'展开队列':'专注模式'}</button> : <button
                  type="button"
                  aria-expanded={showFilters}
                  onClick={() => setShowFilters(!showFilters)}
                  className={`wb-btn ${filtersActive ? 'bg-[var(--tint)] font-medium text-[var(--accent)]' : 'text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--ink)]'}`}
                >
                  <SlidersHorizontal size={14} aria-hidden="true" />筛选
                </button>}
              </div>
            )}

            {actionNotice && (
              <div
                data-testid="distill-action-notice"
                className="wb-note mb-3 flex items-center gap-2 text-sm text-[var(--accent)]"
              >
                <CheckCircle2 className="h-4 w-4 shrink-0" />
                <span>{actionNotice}</span>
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
                    <span className="font-mono font-semibold">{actionError.code}</span>:{' '}
                    {actionError.message}
                  </span>
                </div>
                {conflictStale && detail && detail.project_id === project.project_id && (
                  <button
                    type="button"
                    data-testid="btn-reload-latest-revision"
                    onClick={() => void loadDetail(detail.proposal_id)}
                    className="wb-btn wb-btn-border whitespace-normal"
                  >
                    重载最新修订并核对本地输入
                  </button>
                )}
              </div>
            )}

            {detailLoading ? (
              <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-5 text-[13px] text-[var(--muted)]">
                正在读取修订明细与冻结证据…
              </div>
            ) : !detail || detail.project_id !== project.project_id || !activeView ? (
              <button type="button" className="wb-btn wb-btn-border" onClick={() => void loadDetail(selectedId)}>
                {fixedId ? '重新加载关联提案' : '重新加载提案'}
              </button>
            ) : (
              <div className="space-y-4">
                <header className="space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2.5">
                    <h3 className="text-[21px] font-semibold tracking-tight text-[var(--ink)]">{detail.title}</h3>
                    <StatusBadge tone={detail.status === 'pending_review' ? 'amber' : detail.status === 'approved' ? 'green' : detail.status === 'rejected' ? 'danger' : 'neutral'}>
                      {labelOf(PROPOSAL_STATUS_LABELS, detail.status)}
                    </StatusBadge>
                  </div>
                  <p className="text-[13px] text-[var(--sub)]">
                    {labelOf(SOURCE_CHANNEL_LABELS, detail.source, '未知来源')} · {isHistoricalView
                      ? `历史回溯第 ${scopedInspected!.revision} 次修订（当前第 ${detail.current_revision} 次）`
                      : `第 ${detail.current_revision} 次修订`} · 涉及 {activeView.files.length} 个文件 · 提交人 {detail.created_by_username}
                  </p>
                </header>

                {isHistoricalView && (
                  <div
                    data-testid="historical-revision-banner"
                    className="flex flex-wrap items-center justify-between gap-2 wb-note wb-note-amber text-[var(--warning)] text-sm"
                  >
                    <span>
                      正在只读回溯历史版本 <strong className="font-mono">rev {scopedInspected!.revision}</strong>（展示该版冻结的证据与基线）
                    </span>
                    <button
                      type="button"
                      data-testid="btn-return-current-revision"
                      onClick={() => setInspectedRevision(null)}
                      className="wb-btn wb-btn-border"
                    >
                      返回最新修订 rev {detail.current_revision}
                    </button>
                  </div>
                )}

                {!isHistoricalView && detail.delivery?.eligibility && <DeliveryV2Badge delivery={detail.delivery} disabled={submitting || project.status!=='active' || !canAlign} reconcile={id=>void reconcileGroup(id)}/>}
                {!isHistoricalView && reader && <LayeredCandidateReader key={JSON.stringify([detail.proposal_id,detail.current_revision,detail.files.map(fileKey)])}
                  detail={detail} close={()=>setReader(false)} disabled={approvalBlocked} canPublish={!!canAlign && !!canReadBuilds}
                  allowBatch={!sideDirty && (selected.size<50 || selected.has(detail.proposal_id))}
                  handoff={keys=>{setReader(false);void handleDecide('approve',keys);}}
                  confirm={(publish,keys)=>{
                    if(!writable || dirty || sideDirty || !filesConfirmed(detail,keys) || (publish && approvalBlocked)) return;
                    if(!publish){
                      if(selected.size>=50 && !selected.has(detail.proposal_id)) return;
                      choose(detail.proposal_id,{detail,comment:reviewComment,confirmed:keys,disclosed:!!hasTopic && disclosed && !topicRows.some(r=>r.needs_rebind)});
                    }
                    setReader(false);setPublishing(publish && keys);
                  }}/>}
                {publishing && filesConfirmed(detail,publishing) && !approvalBlocked && <BatchPreviewDrawer canCommit={!!canAlign} canPublish={!!canAlign && !!canReadBuilds} needsPublish={evidenceOnly} projectId={project.project_id} initialMode="approve_publish"
                  items={[{action:'approve',proposal_id:detail.proposal_id,expected_revision:detail.current_revision,expected_manifest_sha256:detail.manifest_sha256,
                    expected_evidence_sha256:detail.evidence_sha256,comment:reviewComment.trim(),...(hasTopic?{disclosure:'confirmed' as const}:{})}]}
                  denied={denyReview} close={()=>setPublishing(false)} done={result=>{
                    setPublishing(false);
                    const outcome=result.items.find(r=>r.proposal_id===detail.proposal_id);
                    if(!outcome?.ok) return setActionError({kind:'error',code:outcome?.code ?? 'UNCONFIRMED',message:outcome?.message ?? '结果未确认',requestId:null});
                    choose(detail.proposal_id);drafts.delete(detail.proposal_id);refreshQueue();void loadDetail(detail.proposal_id);
                  }}/>}
                {!isHistoricalView && detail.status!=='pending_review' && dirty && <p role="status">存在未保存修改，请核对后再重开。</p>}
                {older && <div role="alert" className="wb-note wb-note-amber space-y-2 text-sm">
                  <p>服务器修订已变化，已保留旧版人工稿（rev {older.detail.current_revision}）。请核对差异并复制需要保留的内容。</p>
                  <details><summary className="cursor-pointer">核对旧版人工稿</summary>
                    <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all">
                      {JSON.stringify({...older,detail:undefined},null,2)}
                    </pre>
                  </details>
                  <button className="wb-btn wb-btn-danger whitespace-normal" onClick={()=>{drafts.delete(detail.proposal_id);setOlder(null);setReviewComment('');}}>舍弃旧版人工稿，使用当前修订</button>
                </div>}
                {selected.get(detail.proposal_id)?.error && <button className="wb-btn wb-btn-border" disabled={submitting}
                  onClick={()=>void loadDetail(detail.proposal_id)}>核对最新修订</button>}
                {assetsRequired && <p className="text-sm text-[var(--warning)]">{assetsRequired}</p>}
                {restrictedDraft && <p className="text-sm text-[var(--sub)]">文件仅供核对。修改手工文件或仅证据修订需要知识资产权限。</p>}
                {target && activeTab!=='overview' && <button className="wb-btn wb-btn-border whitespace-normal" onClick={()=>setActiveTab('overview')}>返回目标字段编辑，保存或取消后再修改其他内容</button>}
                {activeTab==='evidence' && fileDirty && !isHistoricalView &&
                  <p role="status">保存证据时将同时保存本次文件修改，生成一份完整修订。</p>}
                {/* 4 Detail Tabs */}
                <div
                  role="tablist"
                  aria-label="审校详情视图"
                  className="flex gap-5 overflow-x-auto border-b border-[var(--line)] text-sm"
                >
                  {(
                    [
                      ['overview', '概览'],
                      ['files', evidenceOnly?'原文件（无变更）':`文件差异 (${activeView.files.length})`],
                      [
                        'evidence',
                        `证据${(detail.blocking_count ?? 0) > 0 ? ` (${detail.blocking_count} 阻塞)` : ''}`,
                      ],
                      ['impact', '影响范围'],
                    ] as Array<[ReviewTabKey, string]>
                  ).map(([key, label], index, tabs) => (
                    <button
                      key={key}
                      type="button"
                      role="tab"
                      id={`${tabGroup}-${key}`}
                      aria-controls={`${tabGroup}-panel`}
                      tabIndex={activeTab===key ? 0 : -1}
                      onKeyDown={event=>{
                        const last=tabs.length-1;
                        const next=event.key==='Home'?0:event.key==='End'?last:
                          event.key==='ArrowRight'?(index+1)%tabs.length:
                          event.key==='ArrowLeft'?(index+last)%tabs.length:null;
                        if(next===null) return;
                        event.preventDefault();
                        const target=tabs[next][0];
                        setActiveTab(target);
                        document.getElementById(`${tabGroup}-${target}`)?.focus();
                      }}
                      aria-selected={activeTab === key}
                      data-testid={`tab-review-${key}`}
                      onClick={() => setActiveTab(key)}
                      className="shrink-0 border-b-2 border-transparent px-1 py-3 text-[var(--muted)] aria-selected:border-[var(--accent)] aria-selected:font-semibold aria-selected:text-[var(--accent)]"
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <div role="tabpanel" id={`${tabGroup}-panel`} aria-labelledby={`${tabGroup}-${activeTab}`} tabIndex={0}>
                {!isHistoricalView && !!detail.impact_summary?.unassigned_metric && (
                  <div hidden={activeTab !== 'overview'} className="mb-4">
                    <AssignOntology
                      key={detail.proposal_id+detail.current_revision} detail={detail} busy={dirty || sideDirty || submitting || !!older}
                      onDenied={denyReview} refresh={()=>void loadDetail(detail.proposal_id)} />
                  </div>
                )}
                {activeTab === 'overview' ? (
                  <OverviewTab
                    hideHistoricalBanner
                    semanticsSlot={<>
                      {!isHistoricalView && showSemantics && <TargetedFieldEditor detail={detail} draft={target} change={setTarget}
                        save={()=>void saveChange()} busy={submitting} disabled={!writable || sideDirty || restrictedDraft || evidenceOnly || (dirty && !target)}/>}
                      {detail.source === 'b_zone_alignment' && (
                        <div className="grid gap-3 min-[721px]:grid-cols-2">
                          <section className="min-w-0 space-y-2">
                            <h4 className="font-semibold">B 区证据</h4>
                            {activeView.evidence_items?.filter(item => item.source_type === 'zone_b').map((item, i) => (
                              <EvidenceExcerptCard key={String(item.evidence_id ?? i)} compact sourceType="zone_b"
                                excerpt={String(item.excerpt ?? '')} versionId={String(item.version_id ?? '')}
                                targetRef={String(item.target_ref ?? '')} docId={String(item.doc_id ?? '')}
                                scope={String(item.scope ?? '')} />
                            ))}
                          </section>
                          <section className="min-w-0 space-y-2">
                            <h4 className="font-semibold">C 区修订差异</h4>
                            {activeView.files.map(file => evidenceOnly ? <p key={file.file_path}>{file.file_path}</p> : (
                              <UnifiedDiffView key={file.file_path} compact filePath={file.file_path}
                                diffText={file.diff_text} maxHeightClass="max-h-60" />
                            ))}
                          </section>
                        </div>
                      )}
                      <EvidenceChanges impact={activeView.impact_summary ?? {}} />
                      {!isHistoricalView && <ScenarioDelivery detail={detail} refresh={()=>void loadDetail(detail.proposal_id)} />}
                      {!isHistoricalView && canAlign && detail.status==='approved' && (detail.source!=='manual' || evidenceOnly) &&
                        <PublishedRevision key={[detail.project_id,detail.proposal_id,detail.current_revision,detail.delivery?.current_release].join('/')}
                          projectId={detail.project_id} proposal={detail.proposal_id} revision={detail.current_revision}/>}
                      {hasTopic && <>
                        <TopicReview key={[project.project_id,detail.proposal_id,activeView.evidence_sha256].join('/')}
                          project={project.project_id} proposal={detail.proposal_id} revision={scopedInspected?.revision ?? detail.current_revision}
                          files={activeView.files} rows={topicRows} bindings={topicBindings} change={bindings=>{setDisclosed(false);choose(detail.proposal_id);setTopicBindings(bindings);}}
                          disabled={sideDirty || !!target || !canAlign || project.status!=='active' || isHistoricalView || submitting || detail.status!=='pending_review' || !!older || fileDirty} />
                        {canAlign && !!topicBindings.length && !isHistoricalView && <button className="wb-btn wb-btn-border" disabled={submitting || fileDirty} onClick={()=>void submitPatchDraft(false)}>保存专题依据并重新审校</button>}
                        {!isHistoricalView && detail.status==='pending_review' && <label className="wb-note block text-sm"><input type="checkbox" checked={disclosed} disabled={dirty || submitting} onChange={e=>{setDisclosed(e.target.checked);if(!e.target.checked) choose(detail.proposal_id);}} /> 已核对标题、正文、示例、摘要和引用，确认可向项目知识读者披露。无法脱敏请驳回。</label>}
                      </>}
                    </>}
                    detail={detail}
                    activeView={activeView}
                    isKnowledgeOnly={project.type === 'knowledge_only'}
                    onJumpToBlockers={() => setActiveTab('evidence')}
                    onJumpToFiles={() => setActiveTab('files')}
                    onCommitApproved={() => void handleCommit('commit')}
                    onReconcileCommit={() => void handleCommit('reconcile')}
                    refreshProofs={() => void loadDetail(detail.proposal_id)}
                    onProofDenied={result => {
                      denyReview(result);
                      if (result.httpStatus === 403) void loadQueue();
                    }}
                    submitting={submitting || project.status!=='active'}
                    onInspectRevision={(rev) => void handleInspectRevision(rev)}
                    onReturnToCurrent={() => setInspectedRevision(null)}
                  />
                ) : activeTab === 'files' ? (
                  <>
                  {fileDirty && !isHistoricalView && <p role="status">请保存或撤销文件修改后再切换 YAML 与表单。</p>}
                  <FilesDiffTab
                    evidenceOnly={evidenceOnly}
                    files={activeView.files}
                    selectedFileIndex={selectedFileIndex}
                    onSelectFileIndex={setSelectedFileIndex}
                    editMode={isHistoricalView?historyMode:editMode}
                    onChangeEditMode={mode=>{
                      if(isHistoricalView) setHistoryMode(mode);
                      else if(!fileDirty) setEditMode(mode);
                    }}
                    editedYamls={isHistoricalView?{}:editedYamls}
                    onChangeYaml={(path, val) =>
                      setEditedYamls((prev) => ({ ...prev, [path]: val }))
                    }
                    formBuffers={isHistoricalView?{}:formBuffers}
                    onChangeFormField={(path, patch) =>
                      setFormBuffers((prev) => ({
                        ...prev,
                        [path]: {
                          displayName: patch.displayName ?? prev[path]?.displayName ?? '',
                          description: patch.description ?? prev[path]?.description ?? '',
                        },
                      }))
                    }
                    summaryNote={summaryNote}
                    onChangeSummaryNote={setSummaryNote}
                    onSaveDraft={() => void submitPatchDraft(true)}
                    nextRevision={detail.current_revision + 1}
                    submitting={submitting}
                    readOnly={sideDirty || !!target || restrictedDraft || evidenceOnly || isHistoricalView || !!older || project.status!=='active'}
                  />
                  {!sideDirty && !target && canAlign && !evidenceOnly && !isHistoricalView && !older && project.status==='active' && detail.source==='manual' && editMode==='yaml' &&
                    <JointRevision key={detail.project_id+':'+detail.proposal_id+':'+detail.current_revision} detail={detail}
                      onDenied={denyReview} edits={editedYamls} busy={submitting} submit={(files,digest)=>void submitPatchDraft(true,files,digest)} />}
                  </>
                ) : activeTab === 'evidence' ? (
                  <EvidenceConflictsTab
                    evidenceRefs={activeView.evidence_refs ?? []}
                    evidenceItems={activeView.evidence_items ?? []}
                    conflicts={
                      (isHistoricalView
                        ? (activeView.conflicts ?? [])
                        : conflictsDraft) as ConflictRecord[]
                    }
                    pendingItems={
                      (isHistoricalView
                        ? (activeView.pending_items ?? [])
                        : pendingDraft) as PendingItemRecord[]
                    }
                    ambiguities={activeView.ambiguous_candidates ?? []}
                    clarificationDraft={
                      isHistoricalView
                        ? (activeView.clarifications ?? {})
                        : clarificationDraft
                    }
                    onChangeClarification={(itemId, val) => {
                      setClarificationDraft((prev) => {
                        const updated = { ...prev };
                        if (!val) delete updated[itemId];
                        else updated[itemId] = val;
                        return updated;
                      });
                    }}
                    onChangeConflict={(cid, patch) =>
                      setConflictsDraft((prev) =>
                        prev.map((c) => (c.conflict_id === cid ? { ...c, ...patch } : c)),
                      )
                    }
                    onChangePendingItem={(iid, patch) =>
                      setPendingDraft((prev) =>
                        prev.map((p) => (p.item_id === iid ? { ...p, ...patch } : p)),
                      )
                    }
                    rationaleDraft={
                      isHistoricalView
                        ? (activeView.decision_rationale ?? '')
                        : rationaleDraft
                    }
                    onChangeRationale={setRationaleDraft}
                    onSaveEvidenceRevision={() => void submitPatchDraft(fileDirty)}
                    nextRevision={detail.current_revision + 1}
                    submitting={submitting}
                    readOnly={sideDirty || !!target || (evidenceOnly && !canAlign) || detail.commit_status==='evidence_only' || isHistoricalView || !!older || project.status!=='active'}
                  />
                ) : (
                  <ImpactHistoryTab detail={detail} activeView={activeView} />
                )}
                </div>

                {!isHistoricalView && detail.status==='pending_review' && project.status==='active' &&
                  <section aria-label="修订工具" className="rounded-lg bg-[var(--rail)] p-3 empty:hidden [&_input]:min-w-0">
                    <ReviewRegenerate platformAdmin={platformAdmin} key={detail.proposal_id+':'+detail.current_revision} detail={detail}
                      canGenerate={!!canRetryFeedback} canMigrate={!!canRetryFeedback && !!canAlign &&
                        (detail.source!=='b_zone_alignment' || project.type==='warehouse')} blocked={restrictedDraft || dirty || sideDirty || !!older} busy={submitting}
                      onDenied={denyReview} onBusy={setSubmitting} onSave={row=>{
                        choose(row.proposal_id);
                        setDetail(row);
                        syncDraftBuffers(row);
                        setActionNotice('已保存待审修订 rev '+row.current_revision+'，请重新核对。');
                        refreshQueue();
                      }}/>
                  </section>}
                <ReviewAuditDetails title="提案标识与审计溯源" subtitle="" showEmpty items={[
                  { label: '提案编号', value: detail.proposal_id },
                  { label: '当前最新修订', value: `rev ${detail.current_revision}`, testId: 'detail-current-revision' },
                  ...(isHistoricalView ? [{ label: '当前回溯修订', value: `rev ${scopedInspected!.revision}` }] : []),
                  { label: '原始状态码', value: detail.status, testId: 'detail-status' },
                  {
                    label: isHistoricalView ? `rev ${scopedInspected!.revision} 清单指纹 (SHA-256)` : '清单指纹 (SHA-256)',
                    value: activeView.manifest_sha256,
                    testId: 'detail-manifest-sha',
                  },
                ]} />
                <div className="flex flex-wrap items-center justify-between gap-2 empty:hidden">
                  {!isHistoricalView && project.status==='active' && !older &&
                    <ReviewChoice detail={detail} disclosed={disclosed} read={()=>setReader(true)} dirty={dirty || sideDirty || conflictStale} comment={reviewComment}/>}
                  {dirty && !older && !isHistoricalView && <button className="wb-btn wb-btn-border" disabled={submitting}
                    onClick={()=>syncDraftBuffers(detail)}>撤销未保存修改</button>}
                </div>
                {!isHistoricalView && project.status==='active' && detail.commit_status !== 'evidence_only' && (
                  <div className="wb-decision-bar z-10 justify-end">
                      <input
                        maxLength={2000}
                        data-testid="distill-review-comment"
                        value={reviewComment}
                        onChange={(e) => setReviewComment(e.target.value)}
                        aria-label="审校意见（驳回须填写理由）"
                        placeholder="审校意见（驳回须填写理由）"
                        className="min-w-0 flex-[1_1_12rem] rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1.5 text-[12px]"
                      />
                      {detail.status === 'pending_review' ? (
                        <div className="flex max-w-full flex-wrap justify-end gap-2 [&_button]:px-2">
                          <button
                            type="button"
                            disabled={submitting || dirty || sideDirty || !!older || conflictStale ||
                              !reviewComment.trim()}
                            data-testid="btn-distill-reject"
                            onClick={() => void handleDecide('reject')}
                            className="wb-btn wb-btn-danger"
                          >
                            <XCircle className="h-3.5 w-3.5" />
                            <span>驳回</span>
                          </button>
                          <button
                            type="button"
                            disabled={approvalBlocked || (!evidenceOnly && !detail.files.length)}
                            data-testid="btn-distill-approve"
                            onClick={() => layered ? setReader(true) : void handleDecide('approve')}
                            className="wb-btn wb-btn-primary"
                          >
                            <CheckCircle2 className="h-3.5 w-3.5" />
                            <span>{layered?'核对并批准':'批准当前修订'}</span>
                          </button>
                        </div>
                      ) : (
                        <button
                          type="button"
                          disabled={submitting || !!older || dirty}
                          data-testid="btn-distill-reopen"
                          onClick={() => void handleReopen()}
                          className="wb-btn wb-btn-border"
                        >
                          <RotateCcw className="h-3.5 w-3.5" />
                          <span>{detail.status==='rejected'?'重新提交':'重开'}为 rev {detail.current_revision + 1}</span>
                        </button>
                      )}
                    </div>
                )}
              </div>
            )}
          </div>}
          {(selectedCase || (showSemantics && scopedDetail && !isHistoricalView)) && <div className={inbox && !selectedCase?'min-w-0 max-[1120px]:-order-1 max-[1120px]:col-span-full max-[1120px]:justify-self-end':'min-w-0'}>
            {row?.case_id && <CaseVerificationCard projectId={project.project_id} caseId={row.case_id} status={row.status}
              proposalId={row.proposal_id} currentUserId={currentUserId} draft={verificationDrafts.get(row.case_id)}
              changeDraft={draft => setVerificationDrafts(previous => {
                const next = new Map(previous);
                if (draft) next.set(row.case_id!, draft); else next.delete(row.case_id!);
                return next;
              })}
              readOnly={project.status!=='active'} onUnauthorized={onUnauthorized} onVerified={(record, source = 'direct')=>{
                verifiedCase.current = record.case_id;
                const regressed = record.status === 'REGRESSED';
                const priority = row.priority === 'P0' ? 'P0' : 'P1';
                if (source === 'external_change') {
                  const actorText = record.verified_by_user_id ? `（提交人 ${record.verified_by_user_id}）` : '';
                  setVerificationNotice(`未确认本次提交生效；回读发现事项已产生复发回退记录${actorText}，已同步重新打开事项（优先级 ${priority}），请核对最新记录。`);
                } else {
                  const prefix = source === 'confirmed' ? '回读确认提交已生效：' : '';
                  setVerificationNotice(regressed
                    ? `${prefix}已重新打开事项，优先级 ${priority}`
                    : `${prefix}复验通过`);
                }
                setFunnelRevision(value => value + 1);
                if (regressed) {
                  reconcileRow({ ...row, status: 'NEEDS_REVIEW', proposal_id: null, priority,
                    generation: row.generation == null ? null : row.generation + 1, next_action: 'triage', requires_action: true });
                } else setCurrentRow({ ...row, status: record.status });
                refreshQueue(!regressed);
              }}/>}
            <ClaimGroupsBar key={sideKey} row={row} detail={scopedDetail} draft={sideDraft}
              staleDraft={staleSide}
              restoreStale={()=>{
                if(!staleSide) return;
                const valid=new Set(scopedDetail?.revision_sources?.filter(s=>isVerifiableSource(s) && s.source_id).map(s=>String(s.source_id)) ?? []);
                const conclusions=Object.fromEntries(Object.entries(staleSide.conclusions).filter(([id])=>valid.has(id)));
                saveSide(sideScope,sideVersion,{...staleSide,conclusions});
              }}
              discardStale={()=>saveSide(sideScope)}
              change={patch=>{if(staleSide) return; saveSide(sideScope,sideVersion,{...sideDraft,...patch});}}
              reset={()=>{if(staleSide) return; saveSide(sideScope);}}
              projectId={project.project_id} disabled={!!staleSide || project.status!=='active' || (!selectedCase && (!writable || dirty || restrictedDraft))}
              denied={denyReview} done={()=>{saveSide(sideScope);selectRow();refreshQueue();}} resolve={op=>void saveChange(op)}/>
          </div>}
        </div>
      )}

    </>;
  return (
    <section ref={panel} data-testid="distillation-review-panel" className="min-w-0 space-y-4">
      {inbox && header}
      {governanceOpened && <div hidden={!inbox || tool !== '治理策略'}>
        <EvolutionGovernancePanel project={project} canAlign={!!canAlign} onUnauthorized={onUnauthorized} />
      </div>}
      {inbox ? <>
        {verificationNotice && <p role="status">{verificationNotice}</p>}
        {listError && !listLoading && (focus || mobileShowDetail || !!selectedId || selectedCase) && (
          <p role="alert" className={focus ? '' : 'min-[721px]:hidden'}>
            {listError.message}{listError.requestId ? `（request_id ${listError.requestId}）` : ''}
          </p>
        )}
        {tool==='演进漏斗' && <EvolutionFunnelPanel projectId={project.project_id} revision={funnelRevision} onUnauthorized={onUnauthorized} />}
        {workspace}</> : fixedId || selectedId ? workspace : <>
        {header}
        <WorkbenchTabs label="提案状态" tabs={{ '': '全部提案', ...PROPOSAL_STATUS_LABELS }} active={statusFilter} disabled={submitting} select={filterStatus}
          aside={<button type="button" aria-expanded={showFilters} onClick={() => setShowFilters(!showFilters)}
            className={`wb-btn mb-2 shrink-0 ${filtersActive ? 'bg-[var(--tint)] text-[var(--accent)]' : 'wb-btn-border'}`}>
            <SlidersHorizontal size={16} />筛选
          </button>}>
          {workspace}
        </WorkbenchTabs>
      </>}
      <AccessibleModal
        open={createOpen}
        title="新建手工或 B 区对齐审校提案"
        description="提交后会进行整树 3 层语义校验并冻结基准与 manifest_sha256，不会直接写入 Zone C。"
        onClose={() => setCreateOpen(false)}
        testId="modal-create-distill-proposal"
      >
        <div className="space-y-3 text-[12px]">
          {actionError && <RequestStateView state={actionError} />}
          <div className="grid gap-2 sm:grid-cols-2">
            <label>
              <span className="text-[var(--muted)]">渠道</span>
              <select
                data-testid="create-proposal-source"
                value={newSource}
                onChange={(e) => setNewSource(e.target.value as typeof newSource)}
                className="mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
              >
                {canAlign && project.type==='warehouse' && <option value="unassigned">待归属本体</option>}
                {canAlign && <option value="manual">手工变更</option>}
                {project.type !== 'knowledge_only' && (
                  <option value="b_zone_alignment">B-C 对齐</option>
                )}
              </select>
            </label>
            {newSource!=='unassigned' && <label>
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
            </label>}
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
          {newSource==='unassigned' ? <>
            <p>仅保存审校提案。待归属本体并获批发布后，指标才可检索和解释。</p>
            {([['ref','拟用指标标识'],['display_name','指标名称'],['business_formula','业务公式'],
              ['pending_reason','待绑定原因'],['dependencies','直接依赖的指标标识（可选，逗号分隔）'],['evidence','口径证据']] as const)
              .map(([key,label])=><label className="block" key={key}>{label}
                <input className={field} value={pendingMetric[key]} onChange={e=>setPendingMetric({...pendingMetric,[key]:e.target.value})}/>
              </label>)}
          </> : <>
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
          </>}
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
