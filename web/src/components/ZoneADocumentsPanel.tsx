import { ModelPolicy, ModelRecord } from './MigrationModels';
import { migrationIssue } from './useMigration';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge } from './ui/StatusBadge';
import { WorkbenchTabs } from './WorkbenchTabs';
import { KnowledgeMigration } from './KnowledgeMigration';
import {
  ArrowLeft,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  FileText,
  Folder,
  FolderOpen,
  FolderPlus,
  Search,
  Upload,
} from 'lucide-react';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import {
  confirmZoneAImport,
  createZoneAFolder,
  fetchZoneADocumentDetail,
  fetchZoneAMigrationTasks,
  fetchZoneATree,
  retryZoneAMigrationTask,
  runZoneAMigrationTask,
  updateZoneADocumentFlags,
  uploadZoneADocuments,
  type ZoneABatchUploadData,
  type ZoneADocumentDetailData,
  type ZoneAFolderNode,
  type ZoneATreeData,
  type ZoneAMigrationTaskItem,
} from '../lib/documentsApi';
import type { ProjectItem } from '../lib/projectsApi';
import { DocumentBatchProgress, SourceLine, type SourceRange } from './DocumentBatchProgress';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';

const STATUS_FILTERS: ReadonlyArray<{ id: string; label: string }> = [
  { id: 'ALL', label: '全部' },
  { id: 'synced', label: '已同步' },
  { id: 'migrating', label: '迁移中' },
  { id: 'verify_warning', label: '校验警告' },
  { id: 'pending', label: '待迁移' },
  { id: 'failed', label: '迁移失败' },
];

function partialSync(item: { partial_quarantine?: boolean; quarantined_count?: number }, status: string, stage?: string | null) {
  const count = item.quarantined_count ?? 0;
  if (!item.partial_quarantine || count <= 0) return null;
  const label = status === 'synced' ? '部分同步' : stage ?? statusLabel(status);
  return `${label} · 已隔离 ${count} 条`;
}

function statusLabel(status: string): string {
  return STATUS_FILTERS.find((s) => s.id === status)?.label ?? status;
}

function collectFolderPaths(nodes: ZoneAFolderNode[], matchingOnly: boolean): Record<string, boolean> {
  const expanded: Record<string, boolean> = {};
  const walk = (node: ZoneAFolderNode) => {
    if (!matchingOnly || node.matching_count > 0) {
      expanded[node.path] = true;
    }
    for (const child of node.children ?? []) {
      walk(child);
    }
  };
  for (const n of nodes) {
    walk(n);
  }
  return expanded;
}

interface ZoneADocumentsPanelProps {
  platformAdmin?: boolean;
  canMigrate?: boolean;
  project: ProjectItem;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function ZoneADocumentsPanel(props: ZoneADocumentsPanelProps) {
  return <DocumentAccess key={props.project.project_id} {...props} />;
}

function DocumentAccess(props: ZoneADocumentsPanelProps) {
  const [denied, setDenied] = useState(false);
  const revoke = useCallback(() => setDenied(true), []);
  if (denied) return <p role="alert">文档访问权限已变化，请重新核对项目授权。</p>;
  return <ProjectDocuments {...props} revoke={revoke} />;
}

function ProjectDocuments({ project, onUnauthorized, canMigrate, platformAdmin, revoke }: ZoneADocumentsPanelProps & { revoke: () => void }) {
  const projectId = project.project_id;
  const isArchived = project.status === 'archived';

  const [selectedFolder, setSelectedFolder] = useState('');
  const [statusFilter, setStatusFilter] = useState('ALL');
  const [searchInput, setSearchInput] = useState('');
  const [page, setPage] = useState(1);

  const [expandedFolders, setExpandedFolders] = useState<Record<string, boolean>>({});
  const preSearchExpandedRef = useRef<Record<string, boolean> | null>(null);
  const searchOrigin = useRef<{folder:string;page:number;status:string;doc:string|null;version:string|null;section:string|null;tab:typeof readerTab;range:SourceRange|null} | null>(null);
  const searchField = useRef<HTMLInputElement>(null);
  const opener = useRef<HTMLButtonElement | null>(null);

  const [treeData, setTreeData] = useState<ZoneATreeData | null>(null);
  const [treeLoading, setTreeLoading] = useState(true);
  const [treeError, setTreeError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);

  const [documentPaths, setDocumentPaths] = useState<Record<string,string>>({});
  const selectedDocIds = Object.keys(documentPaths);
  const [activeDocId, setActiveDocId] = useState<string | null>(null);
  const [selectedVersionId, setSelectedVersionId] = useState<string | null>(null);
  const [selectedSectionId, setSelectedSectionId] = useState<string | null>(null);

  const [docDetail, setDocDetail] = useState<ZoneADocumentDetailData | null>(null);
  const [docLoading, setDocLoading] = useState(false);
  const [docError, setDocError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
  } | null>(null);
  const [readerTab, setReaderTab] = useState<'original' | 'candidates' | 'diffs'>('original');
  const [jumpRange, setJumpRange] = useState<SourceRange | null>(null);
  const [taskActionPending, setTaskActionPending] = useState(false);
  const [taskActionError, setTaskActionError] = useState<string | null>(null);

  // Narrow-screen reading mode & scroll restoration
  const [mobileReading, setMobileReading] = useState(false);
  const returnedToList = useRef(false);
  const [documentTab, setDocumentTab] = useState('library');
  const migrationAllowed = canMigrate && project.status === 'active';
  const migrationVisible = migrationAllowed && documentTab === 'migration';
  const dirtyModels = useRef(false);
  const documentsPanel = useRef<HTMLDivElement>(null);
  function selectDocumentTab(next: string) {
    if (next !== documentTab && dirtyModels.current && !window.confirm('平台模型修改尚未保存，确认放弃修改并关闭？')) return false;
    setDocumentTab(next);
    if (next === 'library') documentsPanel.current?.querySelector<HTMLElement>('[role="tab"]')?.focus();
    return true;
  }
  const pendingKeys = useRef(new Map<string, string>());
  const migrationProps = { platformAdmin, documentPaths, projectId, documents: selectedDocIds,
    folder: selectedFolder, onAccessLost: revoke, onUnauthorized, pendingKeys: pendingKeys.current };
  const listContainerRef = useRef<HTMLDivElement | null>(null);
  const savedScrollTopRef = useRef(0);

  // Folder create modal
  const [folderModalOpen, setFolderModalOpen] = useState(false);
  const [newFolderInput, setNewFolderInput] = useState('');
  const [folderModalError, setFolderModalError] = useState<string | null>(null);
  const [folderSubmitting, setFolderSubmitting] = useState(false);

  // Upload modal
  const [uploadModalOpen, setUploadModalOpen] = useState(false);
  const [uploadFolderInput, setUploadFolderInput] = useState('');
  const [pickedFiles, setPickedFiles] = useState<File[]>([]);
  const [uploadSubmitting, setUploadSubmitting] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [uploadResult, setUploadResult] = useState<ZoneABatchUploadData | null>(null);

  const treeGuardRef = useRef(new RequestGenerationGuard());
  const detailGuardRef = useRef(new RequestGenerationGuard());
  const actionGuardRef = useRef(new RequestGenerationGuard());
  const firstHighlightedLine = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const tree = treeGuardRef.current;
    const detail = detailGuardRef.current;
    const action = actionGuardRef.current;
    return () => {
      tree.abort();
      detail.abort();
      action.abort();
    };
  }, []);

  useEffect(() => {
    const line = firstHighlightedLine.current;
    (line?.querySelector('mark') ?? line)?.scrollIntoView?.({ block: 'nearest' });
  }, [docDetail?.lines, readerTab]);

  const [treeRevision,setTreeRevision] = useState(0);
  const refreshTree = () => setTreeRevision(n => n + 1);
  const loadTree = useCallback(
    async () => {
      const { generation, signal } = treeGuardRef.current.next();
      setTreeLoading(true);
      setTreeError(null);
      const res = await fetchZoneATree(
        projectId,
        {
          folderPath: selectedFolder,
          status: statusFilter,
          search: searchInput,
          page,
          pageSize: 6,
        },
        signal,
      );
      if (!treeGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      setTreeLoading(false);
      if (res.kind === 'forbidden' || res.kind === 'unauthorized') revoke();
      if (res.kind === 'unauthorized') {
        onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
        return;
      }
      if (res.ok && res.data && Array.isArray(res.data.folders) && res.data.project_id === projectId) {
        setTreeData(res.data);
        const firstId = res.data.items?.[0]?.doc_id;
        if (firstId && !returnedToList.current && (typeof window === 'undefined' || window.innerWidth > 720)) {
          setActiveDocId(current => current ?? firstId);
        }
        if (searchInput.trim()) {
          const hitExpanded = collectFolderPaths(res.data.folders, true);
          setExpandedFolders((prev) => ({ ...prev, ...hitExpanded }));
        }
        return;
      }
      if (!res.ok) {
        setTreeError({
          code: res.code,
          message: res.message,
          requestId: res.requestId,
          isForbidden: res.kind === 'forbidden',
        });
      }
    },
    [onUnauthorized, page, projectId, revoke, searchInput, selectedFolder, statusFilter],
  );

  useEffect(() => {
    void loadTree();
  }, [loadTree, treeRevision]);

  const handleSearchChange = (value: string) => {
    const trimmed = value.trim();
    const origin = searchOrigin.current;
    if (trimmed && !origin) {
      preSearchExpandedRef.current = expandedFolders;
      searchOrigin.current = {folder:selectedFolder,page,status:statusFilter,doc:activeDocId,version:selectedVersionId,
        section:selectedSectionId,tab:readerTab,range:jumpRange};
      setSelectedFolder('');
    } else if (!trimmed && origin) {
      searchOrigin.current = null;
      setSelectedFolder(origin.folder);
      setStatusFilter(origin.status);
      setActiveDocId(origin.doc);
      setSelectedVersionId(origin.version);
      setSelectedSectionId(origin.section);
      setReaderTab(origin.tab);
      setJumpRange(origin.range);
      setExpandedFolders(preSearchExpandedRef.current ?? {});
      preSearchExpandedRef.current = null;
    }
    setPage(!trimmed && origin ? origin.page : 1);
    setSearchInput(value);
  };

  const loadDocDetail = useCallback(
    async (docId: string, versionId: string | null, sectionId: string | null) => {
      const { generation, signal } = detailGuardRef.current.next();
      setDocLoading(true);
      setDocDetail(null);
      setDocError(null);
      const res = await fetchZoneADocumentDetail(
        projectId,
        docId,
        { versionId, sectionId, range: jumpRange },
        signal,
      );
      if (!detailGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      setDocLoading(false);
      if (res.kind === 'forbidden' || res.kind === 'unauthorized') revoke();
      if (res.kind === 'unauthorized') {
        onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
        return;
      }
      if (res.ok && res.data && Array.isArray(res.data.lines)) {
        if (
          res.data.doc_id !== docId ||
          res.data.project_id !== projectId ||
          (versionId && res.data.active_version.version_id !== versionId)
        ) {
          setDocError({
            code: 'DOC_VERSION_MISMATCH',
            message: '历史证据不可用，返回的文档或版本与请求不符。',
            requestId: res.requestId,
          });
          return;
        }
        setDocDetail(res.data);
        return;
      }
      setDocError({
        code: res.code,
        message: res.code === 'DOC_VERSION_NOT_FOUND'
          ? `历史证据不可用，未找到版本 ${versionId ?? ''} 的原文快照。`
          : res.message,
        requestId: res.requestId,
      });
    },
    [jumpRange, onUnauthorized, projectId, revoke],
  );

  useEffect(() => {
    actionGuardRef.current.abort();
    setTaskActionPending(false);
    setTaskActionError(null);
    if (!activeDocId) {
      detailGuardRef.current.abort();
      setDocLoading(false);
      setDocDetail(null);
      setDocError(null);
      return;
    }
    void loadDocDetail(activeDocId, selectedVersionId, selectedSectionId);
  }, [activeDocId, loadDocDetail, selectedSectionId, selectedVersionId]);

  const handleOpenDocument = (docId: string) => {
    if (listContainerRef.current) {
      savedScrollTopRef.current = listContainerRef.current.scrollTop;
    }
    setActiveDocId(docId);
    setSelectedVersionId(null);
    setSelectedSectionId(null);
    setJumpRange(null);
    setReaderTab('original');
    setTaskActionError(null);
    setMobileReading(true);
  };

  const handleJumpToLines = (startLine: number, endLine: number, range?: SourceRange) => {
    if (!docDetail) return;
    setSelectedVersionId(docDetail.active_version.version_id);
    setSelectedSectionId(null);
    setJumpRange(range ?? { start_line: startLine, end_line: endLine });
    setReaderTab('original');
  };

  // A completed write can affect the active list even after its reader has changed.
  const currentAction = (generation: number, succeeded: boolean) => {
    const current = actionGuardRef.current.isCurrent(generation);
    if (succeeded && !current) refreshTree();
    return current;
  };

  const handleToggleFlag = async (field: 'is_deprecated' | 'is_frozen') => {
    if (!docDetail || isArchived) return;
    const { generation } = actionGuardRef.current.next();
    setTaskActionPending(true);
    setTaskActionError(null);
    const nextVal = field === 'is_deprecated' ? !docDetail.is_deprecated : !docDetail.is_frozen;
    const res = await updateZoneADocumentFlags(projectId, docDetail.doc_id, {
      [field]: nextVal,
    });
    if (!currentAction(generation, res.ok)) return;
    setTaskActionPending(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.kind === 'forbidden') return revoke();
    if (!res.ok) {
      setTaskActionError('状态更新失败，请刷新后重试。');
      return;
    }
    if (field === 'is_deprecated' && nextVal) {
      setDocumentPaths(prev => {
        const next = {...prev};
        delete next[docDetail.doc_id];
        return next;
      });
    }
    refreshTree();
    await loadDocDetail(docDetail.doc_id, docDetail.active_version.version_id, selectedSectionId);
  };

  const task = docDetail?.latest_task;
  const currentMigration =
    task?.status === 'migrating' &&
    !task.stale_ignored &&
    task.version_id === docDetail?.active_version.version_id &&
    task.doc_id === docDetail.doc_id &&
    task.project_id === projectId &&
    ((task.legacy_baseline && !docDetail.published_version_id) ||
      !docDetail.versions.some((v) => v.version_number > docDetail.active_version.version_number));
  const restaging = currentMigration && task.stage === 'awaiting_restage';
  const staged = currentMigration && task.stage === 'staged_candidate';
  const manifest = staged ? task.candidate_manifest_sha256 : null;
  const migrationLabel = restaging ? '待重新核验' : staged ? '待核对导入' : null;

  const uncertain = Boolean(task?.outstanding_call_id);

  useEffect(() => {
    if (migrationVisible || !task || staged || restaging || task.stale_ignored ||
        (!taskActionPending && task.status !== 'pending' && task.status !== 'migrating')) return;
    const guard = new RequestGenerationGuard();
    let timer: number;
    const poll = async () => {
      const { generation, signal } = guard.next();
      let next: ZoneAMigrationTaskItem | undefined;
      let pages = 1;
      for (let page = 1; page <= pages; page++) {
        const result = await fetchZoneAMigrationTasks(projectId, { docId: task.doc_id, page }, signal);
        if (!guard.isCurrent(generation)) return;
        if (result.kind === 'unauthorized' || result.kind === 'forbidden') {
          revoke();
          setDocError({ code: result.code, message: result.message, requestId: result.requestId });
          if (result.kind === 'unauthorized') onUnauthorized?.(result);
          return;
        }
        if (!result.ok || !result.data) break;
        if (page === 1) pages = result.data.total_pages;
        next = result.data.items.find((entry) =>
          entry.project_id === projectId && entry.doc_id === task.doc_id &&
          entry.version_id === task.version_id && entry.task_id === task.task_id);
        if (next) break;
      }
      if (!next) {
        timer = window.setTimeout(poll, 2000);
        return;
      }
      if (!taskActionPending && (next.stage === 'staged_candidate' ||
          (next.status !== 'migrating' && next.status !== 'pending'))) {
        await loadDocDetail(task.doc_id, task.version_id, selectedSectionId);
      } else {
        setDocDetail((current) => current?.latest_task === task ? { ...current, latest_task: next } : current);
      }
    };
    timer = window.setTimeout(poll, 2000);
    return () => {
      window.clearTimeout(timer);
      guard.abort();
    };
  }, [migrationVisible, task, staged, restaging, taskActionPending, projectId, loadDocDetail, selectedSectionId, onUnauthorized, revoke]);

  const handleMigration = async (operation: 'run' | 'confirm') => {
    if (!docDetail || !task || isArchived || taskActionPending) return;
    if ((restaging || staged) && docDetail.is_deprecated) return;
    if (operation === 'confirm' && !manifest) return;
    const { generation } = actionGuardRef.current.next();
    setTaskActionPending(true);
    setTaskActionError(null);
    const res = operation === 'run'
      ? await runZoneAMigrationTask(projectId, task.task_id)
      : await confirmZoneAImport(projectId, task.task_id, manifest!);
    if (!currentAction(generation, res.ok)) return;
    setTaskActionPending(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.kind === 'forbidden') return revoke();
    if (!res.ok) {
      setTaskActionError(migrationIssue(res.code) || '单篇核验或导入失败，请核对原文版本与任务进度。');
    }
    refreshTree();
    await loadDocDetail(docDetail.doc_id, docDetail.active_version.version_id, selectedSectionId);
  };

  const handleRetryMigration = async () => {
    if (!docDetail?.latest_task || isArchived || taskActionPending) return;
    if (uncertain && !window.confirm(
      `请核对后台模型网关记录（${task?.outstanding_call_id}），确认调用已停止且没有可恢复的结果。重复调用可能产生费用。已核对并重试？`
    )) return;
    const { generation } = actionGuardRef.current.next();
    setTaskActionPending(true);
    setTaskActionError(null);
    const retryRes = await retryZoneAMigrationTask(
      projectId, docDetail.latest_task.task_id, docDetail.latest_task.outstanding_call_id ?? undefined,
    );
    if (!currentAction(generation, retryRes.ok)) return;
    if (retryRes.kind === 'unauthorized') {
      setTaskActionPending(false);
      onUnauthorized?.({
        code: retryRes.code,
        message: retryRes.message,
        requestId: retryRes.requestId,
      });
      return;
    }
    if (retryRes.kind === 'forbidden') return revoke();
    if (!retryRes.ok || !retryRes.data) {
      setTaskActionPending(false);
      setTaskActionError(migrationIssue(retryRes.code) || '无法重试，请刷新核对版本与任务状态。');
      return;
    }
    const runRes = await runZoneAMigrationTask(projectId, retryRes.data.task_id);
    if (!currentAction(generation, runRes.ok)) return;
    setTaskActionPending(false);
    if (runRes.kind === 'unauthorized') onUnauthorized?.(runRes);
    if (runRes.kind === 'unauthorized' || runRes.kind === 'forbidden') return revoke();
    if (!runRes.ok) {
      setTaskActionError(migrationIssue(runRes.code) || '核验失败，请核对分片进度。');
    }
    refreshTree();
    await loadDocDetail(docDetail.doc_id, docDetail.active_version.version_id, selectedSectionId);
  };

  const handleMobileBackToList = () => {
    returnedToList.current = true;
    setMobileReading(false);
  };

  useLayoutEffect(() => {
    if (!mobileReading && returnedToList.current && listContainerRef.current) {
      opener.current?.focus({preventScroll:true});
      listContainerRef.current.scrollTop = savedScrollTopRef.current;
    }
  }, [mobileReading]);

  const handleCreateFolderSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!newFolderInput.trim()) {
      setFolderModalError('请输入目录路径，例如 air/core_rules');
      return;
    }
    setFolderSubmitting(true);
    setFolderModalError(null);
    const res = await createZoneAFolder(projectId, newFolderInput);
    setFolderSubmitting(false);
    if (res.kind === 'forbidden') return revoke();
    if (res.kind === 'unauthorized') {
      setFolderModalOpen(false);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setFolderModalError(
        `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      );
      return;
    }
    const createdPath = res.data.path;
    setFolderModalOpen(false);
    setNewFolderInput('');
    setSelectedFolder(createdPath);
    setPage(1);
    setExpandedFolders((prev) => ({ ...prev, [createdPath]: true }));
    refreshTree();
  };

  const handleUploadSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (pickedFiles.length === 0) {
      setUploadError('请先选择至少一个 Markdown (.md)、PDF (.pdf) 或 Word (.docx) 文件。');
      return;
    }
    setUploadSubmitting(true);
    setUploadError(null);
    const res = await uploadZoneADocuments(projectId, pickedFiles, uploadFolderInput);
    setUploadSubmitting(false);
    if (res.kind === 'forbidden') return revoke();
    if (res.kind === 'unauthorized') {
      setUploadModalOpen(false);
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setUploadError(
        `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      );
      return;
    }
    setUploadResult(res.data);
    setSelectedFolder(res.data.folder_path);
    setPage(1);
    if (res.data.folder_path) {
      setExpandedFolders((prev) => ({ ...prev, [res.data!.folder_path]: true }));
    }
    refreshTree();

    const firstDoc = res.data.items.find(
      (item) => (item.outcome === 'accepted' || item.outcome === 'duplicate') && item.doc_id,
    );
    if (firstDoc?.doc_id) {
      opener.current = null;
      setMobileReading(true);
      setActiveDocId(firstDoc.doc_id);
      setSelectedVersionId(firstDoc.version_id ?? null);
      setJumpRange(null);
      setReaderTab('original');
      setSelectedSectionId(null);
    }
  };

  const toggleExpandFolder = (path: string) => {
    setExpandedFolders((prev) => ({ ...prev, [path]: !prev[path] }));
  };

  const renderFolderTree = (nodes: ZoneAFolderNode[], depth = 0) => (
    <div className="space-y-0.5">
      {nodes.map((node) => {
        const isExpanded = Boolean(expandedFolders[node.path]);
        const hasChildren = (node.children?.length ?? 0) > 0;
        const isSelected = selectedFolder === node.path;
        return (
          <div key={node.path}>
            <div
              className={`flex items-center gap-1 rounded-lg px-2 py-1 text-[13px] ${
                isSelected ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]' : 'hover:bg-[var(--hover)]'
              }`}
              style={{ paddingLeft: `${8 + depth * 14}px` }}
            >
              <button
                type="button"
                data-testid={`toggle-folder-${node.path}`}
                aria-label={isExpanded ? `收起 ${node.path}` : `展开 ${node.path}`}
                aria-expanded={isExpanded}
                onClick={() => toggleExpandFolder(node.path)}
                className="rounded p-0.5 text-[var(--muted)] hover:text-[var(--ink)]"
              >
                {hasChildren ? (
                  isExpanded ? (
                    <ChevronDown className="h-3.5 w-3.5" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5" />
                  )
                ) : (
                  <span className="inline-block w-3.5" />
                )}
              </button>

              <button
                type="button"
                aria-pressed={isSelected}
                aria-label={node.path}
                data-testid={`select-folder-${node.path}`}
                onClick={() => {
                  setSelectedFolder(node.path);
                  setPage(1);
                }}
                className="flex min-w-0 flex-1 items-center justify-between gap-1.5 text-left"
              >
                <span className="flex min-w-0 items-center gap-1.5 truncate">
                  {isExpanded ? (
                    <FolderOpen className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                  ) : (
                    <Folder className="h-3.5 w-3.5 shrink-0 text-[var(--muted)]" />
                  )}
                  <span className="truncate">{node.name}</span>
                </span>
                <span className="shrink-0 font-mono text-[11px] text-[var(--muted)]">
                  {searchInput.trim() ? node.matching_count : node.doc_count}
                </span>
              </button>
            </div>
            {hasChildren && isExpanded && renderFolderTree(node.children ?? [], depth + 1)}
          </div>
        );
      })}
    </div>
  );

  const items = treeData?.items ?? [];
  const sectionStarts = new Set(docDetail?.sections.map(section => section.start_line));
  const totalPages = treeData?.total_pages ?? 0;

  const toolbar = (
    <PageHeader title="业务文档" subtitle={`${project.name} · 原文、版本与迁移记录`} actions={
        !migrationVisible && (
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={isArchived}
            data-testid="btn-open-create-folder"
            onClick={() => {
              setNewFolderInput(selectedFolder ? `${selectedFolder}/` : '');
              setFolderModalError(null);
              setFolderModalOpen(true);
            }}
            className="wb-btn wb-btn-border disabled:opacity-50"
          >
            <FolderPlus className="h-3.5 w-3.5" />
            <span>新建目录</span>
          </button>

          <button
            type="button"
            disabled={isArchived}
            data-testid="btn-open-upload-docs"
            onClick={() => {
              setUploadFolderInput(selectedFolder);
              setPickedFiles([]);
              setUploadError(null);
              setUploadResult(null);
              setUploadModalOpen(true);
            }}
            className="wb-btn wb-btn-primary disabled:opacity-50"
          >
            <Upload className="h-3.5 w-3.5" />
            <span>上传文档</span>
          </button>
        </div>
        )
    } />
  );
  const library = (
      <div className="grid min-w-0 grid-cols-1 gap-6 min-[721px]:grid-cols-[minmax(280px,35%)_minmax(0,1fr)]">
        {/* Left/Center Index Pane (hidden on narrow viewport when reading a doc) */}
        <div
          className={`min-w-0 space-y-4 min-[721px]:border-r min-[721px]:border-[var(--line)] min-[721px]:pr-5 ${mobileReading ? 'max-[720px]:hidden' : ''}`}
          data-testid="zone-a-index-pane"
        >
          <div className="space-y-2">
            <div className="relative">
              <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-[var(--muted)]" />
              <input
                ref={searchField}
                type="search"
                aria-label="搜索文档或目录"
                data-testid="zone-a-search-input"
                value={searchInput}
                onKeyDown={e=>{if(e.key==='Escape' && searchInput){e.preventDefault();handleSearchChange('');}}}
                onChange={(e) => handleSearchChange(e.target.value)}
                placeholder="搜索标题、文件名、目录或正文…"
                className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] py-1.5 pl-9 pr-3 text-[13px]"
              />
            </div>

            {searchInput && <button type="button" className="text-xs underline" onClick={()=>{handleSearchChange('');searchField.current?.focus();}}>清空搜索</button>}
            <select
              aria-label="核验与迁移状态"
              data-testid="zone-a-status-filter"
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value);
                setPage(1);
              }}
              className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-[13px]"
            >
              {STATUS_FILTERS.map((st) => <option key={st.id} value={st.id}>{st.id === 'ALL' ? '全部核验与迁移状态' : st.label}</option>)}
            </select>
          </div>

          {/* Multi-level Folder Tree */}
          <div data-testid="zone-a-folder-tree">
            <div className="mb-2 flex items-center justify-between px-1 text-[12px] text-[var(--muted)]">
              <span>文档 · {treeData?.total ?? treeData?.status_counts.all ?? '…'}</span>
              {treeData && treeData.folders.length > 0 && (
                <button
                  type="button"
                  className="hover:text-[var(--accent)]"
                  onClick={() => setExpandedFolders(collectFolderPaths(treeData.folders, false))}
                >展开全部</button>
              )}
            </div>
            <button
              type="button"
              data-testid="select-folder-root"
              onClick={() => {
                setSelectedFolder('');
                setPage(1);
              }}
              className={`mb-1 flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-[13px] ${
                selectedFolder === ''
                  ? 'bg-[var(--tint)] font-semibold text-[var(--accent)]'
                  : 'hover:bg-[var(--hover)]'
              }`}
            >
              <span>全部目录</span>
              <span className="font-mono text-[11px] text-[var(--muted)]">
                {treeData?.status_counts.all ?? 0}
              </span>
            </button>

            {treeData && renderFolderTree(treeData.folders)}
          </div>

          {/* Paginated Document List */}
          <div
            ref={listContainerRef}
            data-testid="zone-a-doc-list-scroll"
            className="max-h-[55vh] space-y-2 overflow-y-auto"
          >
            {selectedDocIds.length > 0 && (
              <div
                data-testid="zone-a-selected-bar"
                className="flex items-center justify-between rounded-xl bg-[var(--tint2)] px-3 py-1.5 text-[12px]"
              >
                <span>已勾选 {selectedDocIds.length} 篇文档</span>
                <button
                  type="button"
                  onClick={() => setDocumentPaths({})}
                  className="underline hover:text-[var(--accent)]"
                >
                  清空勾选
                </button>
              </div>
            )}

            {treeLoading && !treeData ? (
              <RequestStateView state={{ kind: 'loading', label: '正在加载 A 区文档目录…' }} />
            ) : treeError ? (
              <RequestStateView
                state={{
                  kind: treeError.isForbidden ? 'forbidden' : 'error',
                  code: treeError.code,
                  message: treeError.message,
                  requestId: treeError.requestId,
                  onRetry: () => void loadTree(),
                }}
              />
            ) : items.length === 0 ? (
              <p className="px-2 py-3 text-[13px] text-[var(--muted)]">暂无匹配文档</p>
            ) : (
              <div className="divide-y divide-[var(--line)]">
                {items.map((item) => {
                  const path = item.folder_path ? `${item.folder_path}/${item.filename}` : item.filename;
                  const checked = selectedDocIds.includes(item.doc_id);
                  const isActive = activeDocId === item.doc_id;
                  return (
                    <div
                      key={item.doc_id}
                      data-testid={`doc-row-${item.doc_id}`}
                      className={`flex items-start gap-2.5 px-2 py-2.5 transition-colors ${
                        isActive ? 'rounded-xl bg-[var(--tint)]' : ''
                      }`}
                    >
                      <input
                        type="checkbox"
                        aria-label={`勾选 ${path}`}
                        disabled={item.is_deprecated && !checked}
                        data-testid={`checkbox-doc-${item.doc_id}`}
                        checked={checked}
                        onChange={() =>
                          setDocumentPaths(prev => {
                            const next = {...prev};
                            if (checked) delete next[item.doc_id];
                            else next[item.doc_id] = path;
                            return next;
                          })
                        }
                        className="mt-1"
                      />
                      <button
                        type="button"
                        data-testid={`open-doc-${item.doc_id}`}
                        onClick={event => {opener.current=event.currentTarget;handleOpenDocument(item.doc_id);}}
                        className="min-w-0 flex-1 text-left"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="text-[13px] font-semibold text-[var(--ink)]">
                            {path}
                          </span>
                          <div className="flex shrink-0 items-center gap-1">
                            {item.is_deprecated && (
                              <span
                                data-testid={`badge-deprecated-${item.doc_id}`}
                                className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:text-amber-200"
                              >
                                已废弃，不能选作迁移目标
                              </span>
                            )}
                            <span
                              data-testid={`badge-status-${item.doc_id}`}
                              className="rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--muted)]"
                            >
                              <StatusBadge tone={partialSync(item, item.migration_status) ? 'amber' : item.migration_status === 'synced' ? 'green' : item.migration_status === 'failed' ? 'danger' : 'neutral'}>
                                v{item.latest_version_number} · {partialSync(item, item.migration_status) ?? statusLabel(item.migration_status)}
                              </StatusBadge>
                            </span>
                          </div>
                        </div>
                        <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--muted)]">
                          {item.is_frozen ? '已冻结' : '未冻结'} · {item.file_format}
                        </div>
                      </button>
                    </div>
                  );
                })}
              </div>
            )}

            {totalPages > 1 && (
              <div className="flex items-center justify-between border-t border-[var(--line)] pt-2 text-[12px]">
                <button
                  type="button"
                  disabled={page <= 1}
                  data-testid="btn-zone-a-prev"
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  className="inline-flex items-center gap-1 rounded-md border border-[var(--line)] px-2 py-1 disabled:opacity-40"
                >
                  <ChevronLeft className="h-3.5 w-3.5" />
                  <span>上一页</span>
                </button>
                <span data-testid="zone-a-page-indicator" className="font-mono">
                  {page} / {totalPages}
                </span>
                <button
                  type="button"
                  disabled={page >= totalPages}
                  data-testid="btn-zone-a-next"
                  onClick={() => setPage((p) => p + 1)}
                  className="inline-flex items-center gap-1 rounded-md border border-[var(--line)] px-2 py-1 disabled:opacity-40"
                >
                  <span>下一页</span>
                  <ChevronRight className="h-3.5 w-3.5" />
                </button>
              </div>
            )}
          </div>
        </div>

        {/* Right Versioned Reader Pane */}
        <div
          className={`min-w-0 ${mobileReading ? '' : 'max-[720px]:hidden'}`}
          data-testid="zone-a-doc-reader"
        >
          <div className="min-w-0">
            {mobileReading && (
              <div className="mb-3 border-b border-[var(--line)] pb-2.5 min-[721px]:hidden">
                <button
                  type="button"
                  autoFocus
                  data-testid="btn-mobile-back-to-list"
                  onClick={handleMobileBackToList}
                  className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px] font-medium"
                >
                  <ArrowLeft className="h-3.5 w-3.5" />
                  <span>返回文档目录</span>
                </button>
              </div>
            )}

            {!activeDocId ? (
              <RequestStateView
                state={{
                  kind: 'empty',
                  title: '请选择文档以查看版本化原文',
                  description: '点击左侧列表任意文档，即可按版本与章节锚点定位原文行号或页码。',
                }}
              />
            ) : docLoading ? (
              <RequestStateView state={{ kind: 'loading', label: '正在加载不可变版本原文…' }} />
            ) : docError ? (
              <RequestStateView
                state={{
                  kind: 'error',
                  code: docError.code,
                  message: docError.message,
                  requestId: docError.requestId,
                  onRetry: () =>
                    void loadDocDetail(activeDocId, selectedVersionId, selectedSectionId),
                }}
              />
            ) : docDetail ? (
              <div className="space-y-4">
                <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--line)] pb-3">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <FileText className="h-4 w-4 shrink-0 text-[var(--accent)]" />
                      <h3 className="text-[21px] font-semibold">{docDetail.title}</h3>
                    </div>
                    <p className="mt-1 break-all font-mono text-[12px] text-[var(--muted)]">
                      {docDetail.folder_path || '根目录'} / {docDetail.filename} · 摘要{' '}
                      {docDetail.active_version.content_sha256.slice(0, 12)} · {docDetail.active_version.parser_version}
                    </p>
                  </div>

                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <button
                      type="button"
                      disabled={isArchived || taskActionPending}
                      data-testid="btn-toggle-deprecated"
                      onClick={() => void handleToggleFlag('is_deprecated')}
                      className={`rounded-[9px] border px-2.5 py-1 text-[11px] font-medium ${
                        docDetail.is_deprecated
                          ? 'border-amber-500/40 bg-amber-500/15 text-amber-900 dark:text-amber-200'
                          : 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)]'
                      }`}
                    >
                      {docDetail.is_deprecated ? '已废弃（取消）' : '标记废弃'}
                    </button>
                    <button
                      type="button"
                      disabled={isArchived || taskActionPending}
                      data-testid="btn-toggle-frozen"
                      onClick={() => void handleToggleFlag('is_frozen')}
                      className={`rounded-[9px] border px-2.5 py-1 text-[11px] font-medium ${
                        docDetail.is_frozen
                          ? 'border-sky-500/40 bg-sky-500/15 text-sky-900 dark:text-sky-200'
                          : 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)]'
                      }`}
                    >
                      {docDetail.is_frozen ? '已冻结（解冻）' : '冻结版本'}
                    </button>
                    <label htmlFor="select-doc-version" className="text-[12px] text-[var(--muted)]">
                      版本
                    </label>
                    <select
                      id="select-doc-version"
                      data-testid="select-doc-version"
                      value={docDetail.active_version.version_id}
                      onChange={(e) => {
                        setSelectedVersionId(e.target.value);
                        setSelectedSectionId(null);
                        setJumpRange(null);
                      }}
                      className="rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1 font-mono text-[12px]"
                    >
                      {docDetail.versions.map((ver) => (
                        <option key={ver.version_id} value={ver.version_id}>
                          v{ver.version_number} ({ver.version_id})
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {/* Migration Task Bar & Independent Flags Status */}
                <div
                  data-testid="zone-a-migration-tasks"
                  className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-[12px]"
                >
                  <h3 className="font-semibold">单篇核验 · 仅处理此版本</h3>
                  <ModelPolicy/>
                  <ModelRecord generate={task?.generate_model} verify={task?.verify_model}/>
                  {migrationAllowed && <p>如需补读其他文档，请勾选此篇后打开「迁移任务」进行跨篇合成。</p>}
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex min-w-0 flex-wrap items-center gap-2 break-all font-mono text-[11px]">
                      <span data-testid="doc-detail-migration-status">
                        <StatusBadge tone={partialSync(docDetail, docDetail.active_version.migration_status) ? 'amber' : 'neutral'}>
                          状态：{partialSync(docDetail, docDetail.active_version.migration_status, migrationLabel) ?? migrationLabel ?? statusLabel(docDetail.active_version.migration_status)}
                        </StatusBadge>
                      </span>
                      {docDetail.is_deprecated && (
                        <span
                          data-testid="doc-detail-deprecated-badge"
                          className="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-900 dark:text-amber-200"
                        >
                          已废弃
                        </span>
                      )}
                      <span>
                        最近同步：{docDetail.published_version_id ?? '尚未同步'}
                      </span>
                      <span>
                        当前生效：{docDetail.effective_version_id ?? '暂无发布信息'}
                      </span>
                      {docDetail.latest_task?.stale_ignored && <span>已忽略过期结果</span>}
                      {docDetail.latest_task?.failure_stage==='platform_sk' && <span>平台凭据或网关不可用，请联系平台管理员。</span>}
                      {uncertain && <span>存在未确认的模型调用，重试前请先核对。</span>}
                    </div>

                    {docDetail.latest_task && (
                      <div className="flex items-center gap-1.5">
                        {docDetail.latest_task.status === 'pending' && (
                          <button
                            type="button"
                            disabled={isArchived || taskActionPending}
                            data-testid="btn-run-migration"
                            onClick={() => void handleMigration('run')}
                            className="rounded-lg bg-[var(--primary)] px-2.5 py-1 text-[11px] font-medium text-white disabled:opacity-50"
                          >
                            执行单篇核验
                          </button>
                        )}
                        {(docDetail.latest_task.status === 'failed' ||
                          docDetail.latest_task.status === 'verify_warning' || uncertain) && (
                          <button
                            type="button"
                            disabled={isArchived || taskActionPending}
                            data-testid="btn-retry-migration"
                            onClick={() => void handleRetryMigration()}
                            className="rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[11px] font-medium hover:bg-[var(--hover)] disabled:opacity-50"
                          >
                            {uncertain ? '核对后重试' : task?.status === 'verify_warning' ? '重新提取并核验（将调用模型）' : '重试迁移'} (v{docDetail.active_version.version_number})
                          </button>
                        )}
                      </div>
                    )}
                  </div>

                  {task?.batches && task.batches.length > 0 && (
                    <DocumentBatchProgress
                      batches={task.batches}
                      onJump={(range) => handleJumpToLines(range.start_line, range.end_line, range)}
                    />
                  )}
                  {(restaging || staged) && (
                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--tint)] p-2">
                      <span>
                        {restaging
                          ? '将复用生成结果，重新独立核验后再生成导入清单。'
                          : '候选已暂存。独立导入完成后，核对清单以确认同步。'}
                      </span>
                      <button
                        type="button"
                        disabled={isArchived || taskActionPending || docDetail.is_deprecated || (staged && !manifest)}
                        onClick={() => void handleMigration(restaging ? 'run' : 'confirm')}
                        className="rounded-lg bg-[var(--primary)] px-3 py-1.5 font-medium text-white disabled:opacity-50"
                      >
                        {restaging ? '重新核验并暂存' : '核对导入清单'}
                      </button>
                    </div>
                  )}
                  {docDetail.active_version.snapshot_sha256 && (
                    <p className="break-all font-mono text-[11px] text-[var(--muted)]">
                      快照 SHA-256 · {docDetail.active_version.snapshot_sha256}
                    </p>
                  )}
                  {taskActionError && (
                    <div
                      data-testid="zone-a-task-error"
                      role="alert"
                      className="rounded-lg border border-red-500/30 bg-red-500/10 px-2.5 py-1.5 text-[11px] text-red-900 dark:text-red-200"
                    >
                      {taskActionError}
                    </div>
                  )}

                  {docDetail.latest_task?.error_code && (
                    <div className="text-[11px] text-red-700 dark:text-red-300">
                      最近失败 · {migrationIssue(docDetail.latest_task.error_code) || '请核对分片与原文后重试。'}
                    </div>
                  )}
                </div>

                {/* Reader Mode Tabs: Original / Structured Candidates / Diffs & Warnings */}
                <div className="flex flex-wrap gap-1.5 text-[12px]">
                  <button
                    type="button"
                    data-testid="tab-doc-original"
                    onClick={() => setReaderTab('original')}
                    className={`rounded-lg border px-3 py-1 ${
                      readerTab === 'original'
                        ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                        : 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)]'
                    }`}
                  >
                    版本化原文 ({docDetail.lines.length} 行)
                  </button>
                  <button
                    type="button"
                    data-testid="tab-doc-candidates"
                    onClick={() => setReaderTab('candidates')}
                    className={`rounded-lg border px-3 py-1 ${
                      readerTab === 'candidates'
                        ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                        : 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)]'
                    }`}
                  >
                    结构化候选与提及 ({(docDetail.mentions ?? []).length})
                    {!!docDetail.business_questions?.length && (
                      <span className="ml-2 font-medium text-amber-800 dark:text-amber-200">
                        业务问题 {docDetail.business_questions.length}
                      </span>
                    )}
                  </button>
                  <button
                    type="button"
                    data-testid="tab-doc-diffs"
                    onClick={() => setReaderTab('diffs')}
                    className={`rounded-lg border px-3 py-1 ${
                      readerTab === 'diffs'
                        ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                        : 'border-[var(--line)] bg-[var(--paper)] text-[var(--muted)]'
                    }`}
                  >
                    迁移对照 · 校验差异与警告 ({(docDetail.verification_diffs ?? []).length})
                  </button>
                </div>

                {readerTab === 'candidates' && (
                  <div
                    data-testid="zone-a-candidates-panel"
                    className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-[12px]"
                  >
                    {!!docDetail.business_questions?.length && (
                      <section className="space-y-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3">
                        <h4 className="font-semibold">需要业务判断的口径</h4>
                        {docDetail.business_questions.map((item, index) => (
                          <div key={index} className="space-y-1.5 [overflow-wrap:anywhere]">
                            <p className="font-semibold">{item.question}</p>
                            <p>{item.impact}</p>
                            {([ [item.start_line, item.first], [item.end_line, item.second] ] as const).map(([line, excerpt]) => (
                              <button
                                key={line}
                                type="button"
                                className="block w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2 text-left hover:bg-[var(--hover)]"
                                onClick={() => handleJumpToLines(line, line)}
                              >
                                <span className="mr-2 font-mono text-[var(--accent)]">L{line}</span>
                                {excerpt}
                              </button>
                            ))}
                          </div>
                        ))}
                      </section>
                    )}
                    <p className="text-[var(--muted)]">
                      {docDetail.latest_task?.stage === 'verify_warning' &&
                        (docDetail.business_questions == null
                          ? '本次核验未区分业务问题和技术问题。'
                          : '仍有未解决的核验问题，暂不导入。')}
                      核验记录无需逐条确认。写入正式语义资产前仍需维护者审批。
                    </p>
                    {(docDetail.review_notices ?? []).length > 0 && (
                      <section className="space-y-2 rounded-lg border border-[var(--line)] p-2.5">
                        <h4 className="font-semibold">核验提示（不阻断候选提取）</h4>
                        {(docDetail.review_notices ?? []).map((note, index) => (
                          <div key={index} className="flex items-center justify-between gap-2">
                            <span className="break-all">{String(note.message ?? '')}</span>
                            {typeof note.start_line === 'number' && (
                              <button
                                type="button"
                                className="shrink-0 rounded border border-[var(--line)] px-2 py-0.5 text-[11px]"
                                onClick={() => handleJumpToLines(Number(note.start_line), Number(note.start_line))}
                              >
                                定位原文 L{note.start_line}
                              </button>
                            )}
                          </div>
                        ))}
                      </section>
                    )}
                    {(docDetail.pending_verification_items ?? []).length > 0 && (
                      <details className="space-y-2 rounded-lg border border-[var(--line)] p-2.5">
                        <summary className="cursor-pointer font-semibold">
                          完整核验记录 ({docDetail.pending_verification_items?.length})
                        </summary>
                        {(docDetail.pending_verification_items ?? []).map((pend, idx) => (
                          <div key={idx} className="flex items-center justify-between gap-2">
                            <span>{String(pend.reason ?? '')}</span>
                            {typeof pend.start_line === 'number' && (
                              <button
                                type="button"
                                data-testid={`btn-jump-pending-${idx}`}
                                onClick={() =>
                                  handleJumpToLines(
                                    Number(pend.start_line),
                                    Number(pend.end_line ?? pend.start_line),
                                  )
                                }
                                className="shrink-0 rounded border border-[var(--line)] px-2 py-0.5 text-[11px]"
                              >
                                定位原文 L{Number(pend.start_line)}
                              </button>
                            )}
                          </div>
                        ))}
                      </details>
                    )}
                    {(docDetail.mentions ?? []).length === 0 ? (
                      <div className="text-[var(--muted)]">尚无双模型提取的概念/规则提及。</div>
                    ) : (
                      <div className="space-y-2">
                        {(docDetail.mentions ?? []).map((m) => (
                          <div
                            key={m.mention_id}
                            className="flex flex-wrap items-start justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--sheet)] p-2.5"
                          >
                            <div className="min-w-0 space-y-0.5 [overflow-wrap:anywhere]">
                              <div className="font-semibold">
                                {m.normalized_term} ·{' '}
                                <span className="font-mono text-[11px] text-[var(--accent)]">
                                  {m.triage_category}
                                </span>
                              </div>
                              <div className="text-[var(--muted)]">{m.summary_claim}</div>
                            </div>
                            <button
                              type="button"
                              data-testid={`btn-jump-mention-${m.mention_id}`}
                              onClick={() => handleJumpToLines(m.start_line, m.end_line, m)}
                              className="shrink-0 rounded border border-[var(--line)] bg-[var(--paper)] px-2 py-1 text-[11px] font-medium hover:bg-[var(--hover)]"
                            >
                              跳转原文 L{m.start_line}–{m.end_line}
                            </button>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {readerTab === 'diffs' && (
                  <div
                    data-testid="zone-a-diffs-panel"
                    className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 text-[12px]"
                  >
                    {(docDetail.verification_diffs ?? []).length === 0 ? (
                      <div className="text-[var(--muted)]">当前版本暂无校验差异或警告。</div>
                    ) : (
                      (docDetail.verification_diffs ?? []).map((diff, idx) => (
                        <div
                          key={idx}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-2.5"
                        >
                          <div>
                            <span className="font-mono font-semibold">
                              {String(diff.code ?? 'WARNING')}
                            </span>
                            : {String(diff.message ?? '')}
                          </div>
                          {typeof diff.start_line === 'number' && (
                            <button
                              type="button"
                              data-testid={`btn-jump-diff-${idx}`}
                              onClick={() =>
                                handleJumpToLines(
                                  Number(diff.start_line),
                                  Number(diff.end_line ?? diff.start_line),
                                )
                              }
                              className="shrink-0 rounded border border-[var(--line)] bg-[var(--sheet)] px-2 py-1 text-[11px] font-medium hover:bg-[var(--hover)]"
                            >
                              跳转原文 L{Number(diff.start_line)}
                            </button>
                          )}
                        </div>
                      ))
                    )}
                  </div>
                )}

                {/* Section Navigation */}
                {readerTab === 'original' && docDetail.sections.length > 0 && (
                  <div
                    data-testid="doc-section-toc"
                    className="flex flex-wrap gap-1.5 rounded-xl bg-[var(--rail)] p-2.5"
                  >
                    {docDetail.sections.map((sec) => {
                      const activeSec = selectedSectionId === sec.section_id;
                      return (
                        <button
                          key={sec.section_id}
                          type="button"
                          data-testid={`btn-section-${sec.section_id}`}
                          onClick={() => {
                            setJumpRange(null);
                            setSelectedVersionId(docDetail.active_version.version_id);
                            setSelectedSectionId(sec.section_id);
                          }}
                          className={`rounded-lg px-2.5 py-1 text-[12px] transition-colors ${
                            activeSec
                              ? 'bg-[var(--primary)] font-medium text-white'
                              : 'bg-[var(--paper)] text-[var(--ink)] hover:bg-[var(--hover)]'
                          }`}
                        >
                          {sec.title}
                          {sec.occurrence > 1 ? ` (#${sec.occurrence})` : ''} · L{sec.start_line}
                        </button>
                      );
                    })}
                  </div>
                )}

                {/* Normalized Numbered Lines */}
                {readerTab === 'original' && (
                  <article className="max-h-[65vh] max-w-[800px] overflow-y-auto text-[15px] leading-[1.85]">
                    {docDetail.lines.map((ln) => {
                      const activeRange = jumpRange ?? docDetail.highlighted_range;
                      const hl =
                        activeRange &&
                        ln.line_no >= activeRange.start_line &&
                        ln.line_no <= activeRange.end_line;
                      return (
                        <div
                          key={ln.line_no}
                          ref={ln.line_no === activeRange?.start_line ? firstHighlightedLine : null}
                          data-testid={`doc-line-${ln.line_no}`}
                          data-highlighted={hl ? 'true' : 'false'}
                          className={`flex items-start gap-3 rounded-lg px-2 py-1.5 ${
                            hl ? 'bg-[var(--tint)]' : ''
                          }`}
                        >
                        <span className="w-14 shrink-0 pt-1 font-mono text-[11px] text-[var(--muted)]">
                          L{ln.line_no}
                          {ln.page_number ? ` · P${ln.page_number}` : ''}
                          {ln.paragraph_index ? ` · ¶${ln.paragraph_index}` : ''}
                        </span>
                        <span className={`min-w-0 flex-1 whitespace-pre-wrap break-words ${sectionStarts.has(ln.line_no) ? 'text-[17px] font-semibold' : ''}`}>
                          <SourceLine text={ln.text} range={hl ? jumpRange : null} />
                        </span>
                      </div>
                    );
                  })}
                  </article>
                )}
              </div>
            ) : null}
          </div>
        </div>
      </div>
  );
  return (
    <div ref={documentsPanel} data-testid="zone-a-documents-panel" className="min-w-0 space-y-4 [overflow-wrap:anywhere]">
      {toolbar}
      {migrationAllowed ? (
        <WorkbenchTabs label="业务文档" tabs={{ library: '文档库', migration: '迁移任务' }} active={documentTab}
          select={selectDocumentTab}>
          {migrationVisible ? (
            <div onKeyDown={event => {
              if (event.key === 'Escape' && !event.defaultPrevented) {
                event.preventDefault();
                selectDocumentTab('library');
              }
            }}>
              <KnowledgeMigration {...migrationProps} inline={{dirty: dirtyModels}} />
            </div>
          ) : library}
        </WorkbenchTabs>
      ) : library}

      {/* Create Folder Modal */}
      <AccessibleModal
        open={folderModalOpen}
        title="新建 A 区目录"
        description="支持使用斜杠创建多级嵌套目录（例如 air/rules/core）。"
        onClose={() => !folderSubmitting && setFolderModalOpen(false)}
      >
        <form onSubmit={(e) => void handleCreateFolderSubmit(e)} className="space-y-3">
          {folderModalError && (
            <div
              role="alert"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {folderModalError}
            </div>
          )}
          <div>
            <label htmlFor="new-folder-path" className="block text-[13px] font-medium">
              目录路径
            </label>
            <input
              id="new-folder-path"
              data-testid="input-new-folder-path"
              type="text"
              value={newFolderInput}
              onChange={(e) => setNewFolderInput(e.target.value)}
              placeholder="例如 air/出票规则"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[13px]"
            />
          </div>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setFolderModalOpen(false)}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={folderSubmitting}
              data-testid="btn-submit-create-folder"
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white"
            >
              创建目录
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* Batch Upload Modal */}
      <AccessibleModal
        open={uploadModalOpen}
        title="批量上传 A 区业务文档"
        description="支持 .md、.markdown、.pdf 与 .docx；重复内容自动去重，违规文件给出逐件拒绝原因。"
        onClose={() => !uploadSubmitting && setUploadModalOpen(false)}
      >
        <form
          data-testid="zone-a-upload-modal"
          onSubmit={(e) => void handleUploadSubmit(e)}
          className="space-y-3.5"
        >
          {uploadError && (
            <div
              role="alert"
              data-testid="upload-form-error"
              className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
            >
              {uploadError}
            </div>
          )}

          <div>
            <label htmlFor="upload-folder-path" className="block text-[13px] font-medium">
              目标目录（已带出当前选中目录）
            </label>
            <input
              id="upload-folder-path"
              data-testid="input-upload-folder-path"
              type="text"
              value={uploadFolderInput}
              onChange={(e) => setUploadFolderInput(e.target.value)}
              placeholder="留空则写入根目录，或输入 air/rules"
              className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-2 font-mono text-[13px]"
            />
          </div>

          <div>
            <label htmlFor="upload-zone-a-files" className="block text-[13px] font-medium">
              选择文档文件（可多选）
            </label>
            <input
              id="upload-zone-a-files"
              data-testid="input-zone-a-files"
              type="file"
              multiple
              accept=".md,.markdown,.pdf,.docx"
              onChange={(e) => setPickedFiles(Array.from(e.target.files ?? []))}
              className="mt-1 block w-full text-[13px]"
            />
          </div>

          {uploadResult && (
            <div
              data-testid="upload-batch-results"
              className="max-h-48 space-y-1.5 overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--rail)] p-2.5 text-[12px]"
            >
              <div className="font-medium">
                受理 {uploadResult.accepted_count} · 重复 {uploadResult.duplicate_count} · 失败{' '}
                {uploadResult.failed_count}
              </div>
              {uploadResult.items.map((item, idx) => (
                <div
                  key={`${item.filename}-${idx}`}
                  data-testid={`upload-result-${item.filename}`}
                  className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5"
                >
                  <div className="flex items-center justify-between gap-2 font-mono">
                    <span>{item.filename}</span>
                    <span>
                      {item.outcome}
                      {item.error_code ? ` (${item.error_code})` : ''}
                    </span>
                  </div>
                  <div className="mt-0.5 text-[var(--muted)]">{item.message}</div>
                </div>
              ))}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              disabled={uploadSubmitting}
              onClick={() => setUploadModalOpen(false)}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]"
            >
              关闭
            </button>
            <button
              type="submit"
              disabled={uploadSubmitting}
              data-testid="btn-submit-upload-docs"
              className="rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white disabled:opacity-60"
            >
              {uploadSubmitting ? '导入中…' : '开始导入'}
            </button>
          </div>
        </form>
      </AccessibleModal>
    </div>
  );
}
