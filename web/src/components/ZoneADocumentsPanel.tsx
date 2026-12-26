import { FormActions, FormError, TextField } from './ui/FormControls';
import { ModelRecord } from './MigrationModels';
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
  Code2,
  Eye,
  FileText,
  Folder,
  FolderOpen,
  FolderPlus,
  ListTree,
  Lock,
  Search,
  Upload,
} from 'lucide-react';
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type RefObject } from 'react';
import { reportUnauthorized, RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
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
  type ZoneADocumentListItem,
  type ZoneAFolderNode,
  type ZoneATreeData,
  type ZoneAMigrationTaskItem,
} from '../lib/documentsApi';
import type { ProjectItem } from '../lib/projectsApi';
import { DocumentBatchProgress, SourceLine, type SourceRange } from './DocumentBatchProgress';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';
import {
  areAllFoldersExpanded,
  collectAllFolderPaths,
  defaultExpandedFolders,
  directFolderCount,
  expandPathMap,
  extractCompleteFolderDocs,
  folderNeedsFetch,
  foldersInOrder,
  groupDocumentsByFolder,
  documentSelection,
  shouldShowRootPager,
  ZONE_A_TREE_PAGE_SIZE,
} from './zoneATree';
import { isMarkdownDocument } from './zoneAMarkdown';
import { ZoneAMarkdownView } from './ZoneAMarkdownView';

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

function statusTone(status: string): 'green' | 'amber' | 'danger' | 'neutral' {
  if (status === 'synced') return 'green';
  if (status === 'failed') return 'danger';
  if (status === 'verify_warning' || status === 'pending') return 'amber';
  return 'neutral';
}

interface FolderPageState {
  items: ZoneADocumentListItem[];
  page: number;
  totalPages: number;
  loading: boolean;
  error?: string;
}

interface ZoneADocumentsPanelProps {
  platformAdmin?: boolean;
  canMigrate?: boolean;
  project: ProjectItem;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

interface DocumentBodyProps {
  lines: ZoneADocumentDetailData['lines'];
  format: 'markdown' | 'raw';
  highlight: ZoneADocumentDetailData['highlighted_range'];
  jump: SourceRange | null;
  first: RefObject<HTMLDivElement | null>;
}

// Tree searches and migration progress can change independently of the open version.
const DocumentBody = memo(function DocumentBody(props: DocumentBodyProps) {
  const canDefer = props.lines.length >= 128 && typeof ResizeObserver !== 'undefined' &&
    typeof IntersectionObserver !== 'undefined' && window.CSS?.supports?.('content-visibility', 'auto') &&
    window.CSS.supports('contain-intrinsic-block-size', 'auto 1px');
  return canDefer ? <MeasuredDocumentBody {...props} /> : renderDocumentBody(props);
});

// Only reuse measured heights for this document and selection. Guessing breaks wrapped text.
function MeasuredDocumentBody(props: DocumentBodyProps) {
  const { lines, format, highlight, jump } = props;
  const range = jump ?? highlight;
  const article = useRef<HTMLElement>(null);
  const layout = useMemo<{ saved?: { width: number; height: number; rows: number[] } }>(() => ({}), [lines, range]);
  useLayoutEffect(() => {
    const root = article.current;
    const saved = layout.saved;
    if (!root && !saved) return;
    const rows = Array.from(root?.querySelectorAll<HTMLElement>('[data-paragraph]') ?? []);
    let nearby: IntersectionObserver | undefined;
    const reveal = (row: HTMLElement) => {
      nearby?.unobserve(row);
      row.style.contentVisibility = '';
      row.style.containIntrinsicBlockSize = '';
    };
    const restore = () => {
      observer.disconnect();
      nearby?.disconnect();
      if (saved) rows.forEach(reveal);
    };
    const invalidate = (event?: Event) => {
      // During viewport resize the full layout keeps the scroll offset. Suppress
      // anchoring only while replacing the offscreen placeholders in that layout.
      const resizing = event?.type === 'resize' && saved ? root : null;
      if (resizing) resizing.style.overflowAnchor = 'none';
      delete layout.saved;
      restore();
      if (resizing) {
        resizing.getBoundingClientRect();
        resizing.style.overflowAnchor = '';
      }
    };
    const observer = new ResizeObserver(([{ contentRect: { width, height } }]) => {
      if (layout.saved) {
        if (width !== layout.saved.width || height !== layout.saved.height) invalidate();
      } else if (width && document.fonts?.status !== 'loading') {
        const heights = rows.map(row => row.getBoundingClientRect().height);
        if (heights.every(n => n > 0)) layout.saved = { width, height, rows: heights };
      }
    });
    if (root && rows.length) {
      if (saved?.rows.length === rows.length) {
        rows.forEach((row, i) => {
          row.style.containIntrinsicBlockSize = `auto ${saved.rows[i]}px`;
          row.style.contentVisibility = 'auto';
        });
        // A sidebar toggle changes wrapping without firing a window resize.
        if (root.getBoundingClientRect().width !== saved.width) return invalidate();
        // Paint nearby text normally. CSS containment can change font antialiasing.
        nearby = new IntersectionObserver(entries => {
          for (const entry of entries) if (entry.isIntersecting) reveal(entry.target as HTMLElement);
        }, { root: root.closest('main'), rootMargin: '100% 0px' });
        for (const row of rows) nearby.observe(row);
        const visible = rows.filter(row => {
          const { top, bottom } = row.getBoundingClientRect();
          return (bottom > -innerHeight && top < innerHeight * 2) || row.querySelector('[data-highlighted=true]') !== null;
        });
        visible.forEach(reveal);
      }
      observer.observe(root);
    }
    window.addEventListener('resize', invalidate, { capture: true, once: true });
    window.addEventListener('beforeprint', invalidate);
    document.fonts?.addEventListener('loading', invalidate);
    return () => {
      window.removeEventListener('resize', invalidate, true);
      window.removeEventListener('beforeprint', invalidate);
      document.fonts?.removeEventListener('loading', invalidate);
      restore();
    };
  }, [layout, format]);
  return renderDocumentBody(props, article);
}

function renderDocumentBody(
  { lines, format, highlight, jump, first }: DocumentBodyProps,
  article?: RefObject<HTMLElement | null>,
) {
  const range = jump ?? highlight;
  if (format === 'markdown') {
    return <ZoneAMarkdownView articleRef={article} lines={lines} activeRange={range} firstHighlightedRef={first} />;
  }
  return (
    <article
      data-testid="zone-a-raw-article"
      className="min-w-0 max-w-[820px] overflow-x-auto rounded-[10px] border border-[var(--line)] bg-[var(--sheet)] py-2 font-mono text-[13px] leading-[1.75]"
    >
      {lines.map((ln) => {
        const hl = range && ln.line_no >= range.start_line && ln.line_no <= range.end_line;
        return (
          <div
            key={ln.line_no}
            ref={ln.line_no === range?.start_line ? first : null}
            data-testid={`doc-line-${ln.line_no}`}
            data-highlighted={hl ? 'true' : 'false'}
            className={`flex items-start gap-3 px-3 py-0.5 ${hl ? 'bg-[var(--tint)]' : ''}`}
          >
            <span className="w-12 shrink-0 select-none text-right text-[11px] text-[var(--muted)]">
              L{ln.line_no}
              {ln.page_number ? `·P${ln.page_number}` : ''}
              {ln.paragraph_index ? `·¶${ln.paragraph_index}` : ''}
            </span>
            <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-[var(--ink)]">
              <SourceLine text={ln.text} range={hl ? jump : null} />
            </span>
          </div>
        );
      })}
    </article>
  );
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
  const treeInitializedRef = useRef(false);
  const [folderPages, setFolderPages] = useState<Record<string, FolderPageState>>({});
  const folderGuardsRef = useRef(new Map<string, RequestGenerationGuard>());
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
  const selection = useMemo(() => documentSelection(documentPaths), [documentPaths]);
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
  const [readerFormat, setReaderFormat] = useState<'auto' | 'markdown' | 'raw'>('auto');
  const [migrationDetailsOpen, setMigrationDetailsOpen] = useState(false);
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
  const migrationProps = { platformAdmin, documentPaths, projectId, documents: selection.ids,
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
    const folderGuards = folderGuardsRef.current;
    return () => {
      tree.abort();
      detail.abort();
      action.abort();
      for (const guard of folderGuards.values()) {
        guard.abort();
      }
      folderGuards.clear();
    };
  }, []);

  useEffect(() => {
    const line = firstHighlightedLine.current;
    (line?.querySelector('mark') ?? line)?.scrollIntoView?.({ block: 'nearest' });
  }, [docDetail?.lines, readerTab, readerFormat, jumpRange]);

  const [treeRevision,setTreeRevision] = useState(0);
  const refreshTree = () => setTreeRevision(n => n + 1);
  const clearFolderPages = useCallback(() => {
    for (const guard of folderGuardsRef.current.values()) {
      guard.abort();
    }
    folderGuardsRef.current.clear();
    setFolderPages({});
  }, []);

  useEffect(() => {
    clearFolderPages();
  }, [clearFolderPages, projectId, statusFilter, searchInput, treeRevision]);

  const fetchTreePage = useCallback(
    (folderPath: string, page: number, signal: AbortSignal) => fetchZoneATree(projectId, {
      folderPath,
      status: statusFilter,
      search: searchInput,
      page,
      pageSize: ZONE_A_TREE_PAGE_SIZE,
    }, signal),
    [projectId, searchInput, statusFilter],
  );

  const loadFolderDocs = useCallback(
    async (folderPath: string, targetPage = 1) => {
      let guard = folderGuardsRef.current.get(folderPath);
      if (!guard) {
        guard = new RequestGenerationGuard();
        folderGuardsRef.current.set(folderPath, guard);
      }
      const { generation, signal } = guard.next();
      const store = (entry: FolderPageState) =>
        setFolderPages(prev => ({ ...prev, [folderPath]: entry }));
      const emptyPage = { items: [], page: targetPage, totalPages: 1 };
      store({ ...emptyPage, loading: true });
      const res = await fetchTreePage(folderPath, targetPage, signal);
      if (!guard.isCurrent(generation) || res.aborted) {
        return;
      }
      if (res.kind === 'forbidden' || res.kind === 'unauthorized') revoke();
      if (reportUnauthorized(res, onUnauthorized)) return;
      if (res.ok && res.data && res.data.project_id === projectId) {
        store({
          items: (res.data.items ?? []).filter(item => item.folder_path === folderPath),
          page: res.data.page ?? targetPage,
          totalPages: res.data.total_pages ?? 1,
          loading: false,
        });
      } else {
        store({ ...emptyPage, loading: false, error: res.message || '目录加载失败' });
      }
    },
    [fetchTreePage, onUnauthorized, projectId, revoke],
  );

  const loadTree = useCallback(
    async () => {
      const { generation, signal } = treeGuardRef.current.next();
      setTreeLoading(true);
      setTreeError(null);
      const res = await fetchTreePage(selectedFolder, page, signal);
      if (!treeGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      setTreeLoading(false);
      if (res.kind === 'forbidden' || res.kind === 'unauthorized') revoke();
      if (reportUnauthorized(res, onUnauthorized)) return;
      if (res.ok && res.data && Array.isArray(res.data.folders) && res.data.project_id === projectId) {
        setTreeData(res.data);
        const totalDocs = res.data.total ?? res.data.status_counts?.all ?? res.data.items.length;
        const completeFolders = extractCompleteFolderDocs(res.data.folders, res.data.items ?? [], {
          selectedFolder,
          total: res.data.total ?? res.data.items.length,
          useMatching: Boolean(searchInput.trim() || statusFilter !== 'ALL'),
        });
        if (Object.keys(completeFolders).length > 0) {
          setFolderPages((prev) => {
            const next = { ...prev };
            for (const [folderPath, folderItems] of Object.entries(completeFolders)) {
              next[folderPath] = {
                items: folderItems,
                page: 1,
                totalPages: 1,
                loading: false,
              };
            }
            return next;
          });
        }
        const firstId = res.data.items?.[0]?.doc_id;
        if (firstId && !returnedToList.current && (typeof window === 'undefined' || window.innerWidth > 720)) {
          setActiveDocId(current => current ?? firstId);
        }
        if (searchInput.trim()) {
          setExpandedFolders(collectAllFolderPaths(res.data.folders, true));
        } else if (!treeInitializedRef.current) {
          treeInitializedRef.current = true;
          setExpandedFolders(defaultExpandedFolders(res.data.folders, res.data.items, totalDocs));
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
    [fetchTreePage, onUnauthorized, page, projectId, revoke, searchInput, selectedFolder, statusFilter],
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
      if (reportUnauthorized(res, onUnauthorized)) return;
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

  function openVersion(docId: string, versionId: string | null) {
    setActiveDocId(docId);
    setSelectedVersionId(versionId);
    setSelectedSectionId(null);
    setJumpRange(null);
    setReaderTab('original');
    setReaderFormat('auto');
    setMigrationDetailsOpen(false);
    setMobileReading(true);
  }

  const handleOpenDocument = (docId: string) => {
    if (listContainerRef.current) {
      savedScrollTopRef.current = listContainerRef.current.scrollTop;
    }
    openVersion(docId, null);
    setTaskActionError(null);
  };

  const handleJumpToLines = (startLine: number, endLine: number, range?: SourceRange) => {
    if (!docDetail) return;
    setSelectedVersionId(docDetail.active_version.version_id);
    setSelectedSectionId(null);
    setJumpRange(range ?? { start_line: startLine, end_line: endLine });
    setReaderTab('original');
    setReaderFormat('raw');
  };

  function renderLineJump(item: Record<string, unknown>, kind: 'notice' | 'pending' | 'diff', index: number) {
    const start = item.start_line;
    if (typeof start !== 'number') return null;
    return (
      <button
        type="button"
        data-testid={kind === 'notice' ? undefined : `btn-jump-${kind}-${index}`}
        onClick={() => handleJumpToLines(start, kind === 'notice' ? start : Number(item.end_line ?? start))}
        className={kind === 'diff'
          ? 'shrink-0 rounded border border-[var(--line)] bg-[var(--sheet)] px-2 py-1 text-[11px] font-medium hover:bg-[var(--hover)]'
          : 'shrink-0 rounded border border-[var(--line)] px-2 py-0.5 text-[11px]'}
      >
        {kind === 'diff' ? '跳转原文' : '定位原文'} L{start}
      </button>
    );
  }

  // A completed write can affect the active list even after its reader has changed.
  const currentAction = (generation: number, succeeded: boolean) => {
    const current = actionGuardRef.current.isCurrent(generation);
    if (succeeded && !current) refreshTree();
    return current;
  };

  function beginAction() {
    const { generation } = actionGuardRef.current.next();
    setTaskActionPending(true);
    setTaskActionError(null);
    return generation;
  }

  function finishAction(generation: number, res: ApiResult<unknown>) {
    if (!currentAction(generation, res.ok)) return false;
    setTaskActionPending(false);
    if (reportUnauthorized(res, onUnauthorized)) return false;
    if (res.kind === 'forbidden') {
      revoke();
      return false;
    }
    return true;
  }

  function refreshDocument(detail: ZoneADocumentDetailData) {
    refreshTree();
    return loadDocDetail(detail.doc_id, detail.active_version.version_id, selectedSectionId);
  }

  const handleToggleFlag = async (field: 'is_deprecated' | 'is_frozen') => {
    if (!docDetail || isArchived) return;
    const generation = beginAction();
    const nextVal = field === 'is_deprecated' ? !docDetail.is_deprecated : !docDetail.is_frozen;
    const res = await updateZoneADocumentFlags(projectId, docDetail.doc_id, {
      [field]: nextVal,
    });
    if (!finishAction(generation, res)) return;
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
    await refreshDocument(docDetail);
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
    const generation = beginAction();
    const res = operation === 'run'
      ? await runZoneAMigrationTask(projectId, task.task_id)
      : await confirmZoneAImport(projectId, task.task_id, manifest!);
    if (!finishAction(generation, res)) return;
    if (!res.ok) {
      setTaskActionError(migrationIssue(res.code) || '单篇核验或导入失败，请核对原文版本与任务进度。');
    }
    await refreshDocument(docDetail);
  };

  const handleRetryMigration = async () => {
    if (!docDetail?.latest_task || isArchived || taskActionPending) return;
    if (uncertain && !window.confirm(
      `请核对后台模型网关记录（${task?.outstanding_call_id}），确认调用已停止且没有可恢复的结果。重复调用可能产生费用。已核对并重试？`
    )) return;
    const generation = beginAction();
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
    await refreshDocument(docDetail);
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

  function acceptSubmission<T>(
    res: ApiResult<T>,
    close: (open: boolean) => void,
    showError: (message: string) => void,
  ): res is ApiResult<T> & { data: T } {
    if (res.kind === 'forbidden') revoke();
    else if (res.kind === 'unauthorized') {
      close(false);
      reportUnauthorized(res, onUnauthorized);
    } else if (res.ok && res.data) return true;
    else showError(`${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`);
    return false;
  }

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
    if (!acceptSubmission(res, setFolderModalOpen, setFolderModalError)) return;
    const createdPath = res.data.path;
    setFolderModalOpen(false);
    setNewFolderInput('');
    setSelectedFolder(createdPath);
    setPage(1);
    setExpandedFolders((prev) => ({ ...prev, ...expandPathMap([createdPath]) }));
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
    if (!acceptSubmission(res, setUploadModalOpen, setUploadError)) return;
    setUploadResult(res.data);
    setSelectedFolder(res.data.folder_path);
    setPage(1);
    if (res.data.folder_path) {
      setExpandedFolders((prev) => ({ ...prev, ...expandPathMap([res.data!.folder_path]) }));
    }
    refreshTree();

    const firstDoc = res.data.items.find(
      (item) => (item.outcome === 'accepted' || item.outcome === 'duplicate') && item.doc_id,
    );
    if (firstDoc?.doc_id) {
      opener.current = null;
      openVersion(firstDoc.doc_id, firstDoc.version_id ?? null);
    }
  };

  const toggleExpandFolder = (path: string) => {
    setExpandedFolders((prev) => ({ ...prev, [path]: !prev[path] }));
  };

  const items = useMemo(() => treeData?.items ?? [], [treeData]);
  const folders = useMemo(() => treeData?.folders ?? [], [treeData]);
  const isFiltering = Boolean(searchInput.trim() || statusFilter !== 'ALL');
  const effectiveTotal = treeData?.total ?? items.length;
  const foldersByPath = useMemo(() => {
    const index = new Map<string, ZoneAFolderNode>();
    for (const node of foldersInOrder(folders)) {
      if (!index.has(node.path)) index.set(node.path, node);
    }
    return index;
  }, [folders]);
  const { byFolder: treeItemsByFolder, rootItems } = useMemo(
    () => groupDocumentsByFolder(items, foldersByPath),
    [items, foldersByPath],
  );
  const allFoldersExpanded = useMemo(
    () => areAllFoldersExpanded(folders, expandedFolders),
    [folders, expandedFolders],
  );

  const needsPage = useCallback((node: ZoneAFolderNode) =>
    folderNeedsFetch(node, {
      selectedFolder,
      total: effectiveTotal,
      loadedCount: items.length,
      useMatching: isFiltering,
      cached: Object.prototype.hasOwnProperty.call(folderPages, node.path),
    }), [selectedFolder, effectiveTotal, items.length, isFiltering, folderPages]);

  // Auto-load direct files for expanded folders that are outside the current paginated items window.
  useEffect(() => {
    if (!treeData || treeLoading) return;
    const needed: ZoneAFolderNode[] = [];
    for (const node of foldersInOrder(folders, expandedFolders)) {
      if (needsPage(node)) needed.push(node);
    }
    if (!needed.length) return;
    const autoTargets =
      needed.length <= 3
        ? needed
        : needed.filter((node) => node.path === selectedFolder || node.path === docDetail?.folder_path).slice(0, 3);
    for (const node of autoTargets) {
      void loadFolderDocs(node.path, 1);
    }
  }, [
    docDetail?.folder_path,
    expandedFolders,
    folders,
    needsPage,
    loadFolderDocs,
    selectedFolder,
    treeData,
    treeLoading,
  ]);

  const openUploadForFolder = (targetFolder: string) => {
    setUploadFolderInput(targetFolder);
    setPickedFiles([]);
    setUploadError(null);
    setUploadResult(null);
    setUploadModalOpen(true);
  };

  const renderDocRow = (item: ZoneADocumentListItem, showFolderHint = false) => {
    const path = item.folder_path ? `${item.folder_path}/${item.filename}` : item.filename;
    const checked = selection.includes(item.doc_id);
    const isActive = activeDocId === item.doc_id;
    return (
      <div
        key={item.doc_id}
        data-testid={`doc-row-${item.doc_id}`}
        className={`group relative flex items-center gap-1.5 overflow-hidden rounded-[7px] px-2 py-[8px] text-[13px] transition-colors ${
          isActive
            ? 'bg-[var(--tint)] text-[var(--accent)] before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-[var(--accent)]'
            : 'hover:bg-[var(--tint2)]'
        }`}
      >
        <input
          type="checkbox"
          aria-label={`勾选 ${path}`}
          disabled={item.is_deprecated && !checked}
          data-testid={`checkbox-doc-${item.doc_id}`}
          checked={checked}
          onChange={() =>
            setDocumentPaths((prev) => {
              const next = { ...prev };
              if (checked) delete next[item.doc_id];
              else next[item.doc_id] = path;
              return next;
            })
          }
          className="h-3.5 w-3.5 shrink-0 cursor-pointer accent-[var(--primary)] opacity-50 transition-opacity checked:opacity-100 group-hover:opacity-100 focus-visible:opacity-100"
        />
        <button
          type="button"
          data-testid={`open-doc-${item.doc_id}`}
          title={`${path} · v${item.latest_version_number} · ${statusLabel(item.migration_status)}${item.is_frozen ? ' · 已冻结' : ''}`}
          onClick={(event) => {
            opener.current = event.currentTarget;
            handleOpenDocument(item.doc_id);
          }}
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
        >
          <FileText
            aria-hidden="true"
            className={`h-3.5 w-3.5 shrink-0 ${
              isActive ? 'text-[var(--accent)]' : 'text-[var(--muted)]'
            }`}
          />
          <span className="min-w-0 flex-1 truncate">
            <span className={isActive ? 'font-semibold text-[var(--accent)]' : 'text-[var(--ink)]'}>
              {item.filename}
            </span>
            {showFolderHint && item.folder_path && (
              <span className="ml-1.5 text-[11px] text-[var(--muted)]">{item.folder_path}</span>
            )}
            {!showFolderHint && item.folder_path && (
              <span className="sr-only"> ({item.folder_path})</span>
            )}
          </span>
          {item.is_frozen && (
            <Lock aria-label="已冻结" className="h-3 w-3 shrink-0 text-[var(--muted)]" />
          )}
          {item.is_deprecated && (
            <span
              data-testid={`badge-deprecated-${item.doc_id}`}
              title="已废弃，不能选作迁移目标"
              className="shrink-0 text-[11px] font-medium text-[var(--warning)]"
            >
              已废弃
            </span>
          )}
          {(() => {
            const partialLabel = partialSync(item, item.migration_status);
            if (partialLabel) {
              return (
                <span
                  data-testid={`badge-status-${item.doc_id}`}
                  className="shrink-0 text-[11px] font-medium text-[var(--warning)]"
                >
                  {partialLabel}
                </span>
              );
            }
            if (item.migration_status === 'synced') {
              return (
                <span data-testid={`badge-status-${item.doc_id}`} className="sr-only">
                  v{item.latest_version_number} · 已同步
                </span>
              );
            }
            return (
              <span
                data-testid={`badge-status-${item.doc_id}`}
                className={`shrink-0 text-[11px] font-medium ${
                  item.migration_status === 'failed'
                    ? 'text-[var(--danger)]'
                    : item.migration_status === 'migrating'
                      ? 'text-[var(--accent)]'
                      : 'text-[var(--warning)]'
                }`}
              >
                {statusLabel(item.migration_status)}
              </span>
            );
          })()}
        </button>
      </div>
    );
  };

  function renderPager(current: number, pages: number, folder?: string) {
    const inline = folder !== undefined;
    const primary = !inline || folder === selectedFolder;
    const button = inline
      ? 'inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 hover:bg-[var(--hover)] disabled:opacity-40'
      : 'inline-flex items-center gap-1 rounded-md border border-[var(--line)] px-2 py-1 disabled:opacity-40';
    const icon = inline ? 'h-3 w-3' : 'h-3.5 w-3.5';
    function turn(step: -1 | 1) {
      const next = (p: number) => step < 0 ? Math.max(1, p - 1) : p + 1;
      if (primary) setPage(next);
      else void loadFolderDocs(folder, next(current));
    }
    return (
      <div className={inline
        ? 'flex items-center justify-between px-2 py-1.5 text-[11px] text-[var(--muted)]'
        : 'flex items-center justify-between border-t border-[var(--line)] pt-2 text-[12px]'}>
        <button type="button" className={button} disabled={current <= 1}
          data-testid={primary ? 'btn-zone-a-prev' : undefined} onClick={() => turn(-1)}>
          <ChevronLeft className={icon} />
          <span>上一页</span>
        </button>
        <span data-testid={primary ? 'zone-a-page-indicator' : undefined} className={inline ? 'tabular-nums' : 'font-mono'}>
          {current} / {pages}
        </span>
        <button type="button" className={button} disabled={current >= pages}
          data-testid={primary ? 'btn-zone-a-next' : undefined} onClick={() => turn(1)}>
          <span>下一页</span>
          <ChevronRight className={icon} />
        </button>
      </div>
    );
  }

  const renderFolderTree = (nodes: ZoneAFolderNode[]) => (
    <div className="space-y-0.5">
      {nodes.map((node) => {
        const displayCount = isFiltering ? node.matching_count : node.doc_count;
        const isSelected = selectedFolder === node.path;
        if (isFiltering && displayCount === 0 && !isSelected) {
          return null;
        }
        const isExpanded = Boolean(expandedFolders[node.path]);
        const childFolders = node.children ?? [];
        const directCount = directFolderCount(node, isFiltering);
        const cachedFolder = folderPages[node.path];
        const folderDocs = !isSelected && cachedFolder
          ? cachedFolder.items
          : (treeItemsByFolder.get(node.path) ?? []);
        const needsManualLoad = !isSelected && !cachedFolder && needsPage(node);
        const inlineTotalPages = isSelected ? (treeData?.total_pages ?? 1) : (cachedFolder?.totalPages ?? 1);
        const inlinePage = isSelected ? page : (cachedFolder?.page ?? 1);
        const showInlinePager = childFolders.length === 0 && inlineTotalPages > 1;
        const isEmptyLeaf = !isFiltering && childFolders.length === 0 && directCount === 0 && folderDocs.length === 0;

        return (
          <div key={node.path}>
            <div
              className={`flex items-center gap-1 rounded-[7px] px-1 py-1.5 text-[13.5px] transition-colors ${
                isSelected
                  ? 'bg-[var(--tint2)] text-[var(--accent)]'
                  : 'text-[var(--ink)] hover:bg-[var(--tint2)]'
              }`}
            >
              <button
                type="button"
                data-testid={`toggle-folder-${node.path}`}
                aria-label={isExpanded ? `收起 ${node.path}` : `展开 ${node.path}`}
                aria-expanded={isExpanded}
                onClick={() => toggleExpandFolder(node.path)}
                className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--ink)]"
              >
                {isExpanded ? (
                  <ChevronDown className="h-3.5 w-3.5" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" />
                )}
              </button>

              <button
                type="button"
                aria-pressed={isSelected}
                aria-label={node.path}
                data-testid={`select-folder-${node.path}`}
                title={node.path}
                onClick={() => {
                  if (isSelected) {
                    toggleExpandFolder(node.path);
                    return;
                  }
                  setSelectedFolder(node.path);
                  setPage(1);
                  setExpandedFolders((prev) => ({ ...prev, ...expandPathMap([node.path]) }));
                }}
                className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
              >
                {isExpanded ? (
                  <FolderOpen aria-hidden="true" className="h-4 w-4 shrink-0 text-[var(--warning)]" />
                ) : (
                  <Folder aria-hidden="true" className="h-4 w-4 shrink-0 text-[var(--warning)]" />
                )}
                <span className={`min-w-0 flex-1 truncate ${isSelected ? 'font-semibold' : 'font-medium'}`}>
                  {node.name}
                </span>
                <span className="shrink-0 pl-1 text-[11px] tabular-nums text-[var(--muted)]">
                  {displayCount}
                </span>
              </button>
            </div>

            {isExpanded && (
              <div className="my-0.5 ml-[13px] space-y-0.5 border-l border-[var(--line)] pl-[8px]">
                {childFolders.length > 0 && renderFolderTree(childFolders)}
                {cachedFolder?.loading ? (
                  <p className="px-2 py-1.5 text-[12px] text-[var(--muted)]">正在加载文档…</p>
                ) : cachedFolder?.error ? (
                  <div className="flex items-center justify-between gap-2 px-2 py-1.5 text-[12px] text-[var(--danger)]">
                    <span className="truncate">{cachedFolder.error}</span>
                    <button
                      type="button"
                      className="shrink-0 text-[var(--accent)] hover:underline"
                      onClick={() => void loadFolderDocs(node.path, cachedFolder.page)}
                    >
                      重试
                    </button>
                  </div>
                ) : needsManualLoad ? (
                  <button
                    type="button"
                    data-testid={`load-folder-${node.path}`}
                    className="px-2 py-1.5 text-[12px] text-[var(--accent)] hover:underline"
                    onClick={() => void loadFolderDocs(node.path, 1)}
                  >
                    加载此目录的 {directCount} 篇文档
                  </button>
                ) : (
                  <>
                    {folderDocs.map((docItem) => renderDocRow(docItem, false))}
                    {showInlinePager && renderPager(inlinePage, inlineTotalPages, node.path)}
                    {isEmptyLeaf && (
                      <button
                        type="button"
                        disabled={isArchived}
                        onClick={() => openUploadForFolder(node.path)}
                        className="flex items-center gap-1.5 rounded-[7px] px-2 py-1.5 text-[12px] font-medium text-[var(--accent)] hover:bg-[var(--tint2)] disabled:opacity-50"
                      >
                        <Upload aria-hidden="true" className="h-3.5 w-3.5" />
                        <span>上传至此目录</span>
                      </button>
                    )}
                  </>
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );

  const isMarkdownDoc = Boolean(
    docDetail && isMarkdownDocument(docDetail.file_format, docDetail.filename),
  );
  const effectiveFormat: 'markdown' | 'raw' =
    readerFormat === 'auto' ? (isMarkdownDoc ? 'markdown' : 'raw') : readerFormat;
  const needsMigrationAttention = Boolean(
    task &&
      (task.status === 'failed' ||
        task.status === 'verify_warning' ||
        task.status === 'migrating' ||
        uncertain ||
        restaging ||
        staged ||
        task.error_code ||
        taskActionError),
  );
  const showMigrationDetails = needsMigrationAttention || migrationDetailsOpen;
  const hasTechnicalDetails = Boolean(
    (task?.batches && task.batches.length > 0) ||
      task?.generate_model ||
      task?.verify_model ||
      docDetail?.active_version.snapshot_sha256 ||
      docDetail?.active_version.content_sha256,
  );

  const totalPages = treeData?.total_pages ?? 0;
  const target = foldersByPath.get(selectedFolder);
  const selectedLeafHasInlinePager = Boolean(
    selectedFolder && totalPages > 1 && expandedFolders[selectedFolder] && target && !target.children?.length,
  );

  const showRootPager = shouldShowRootPager(folders, {
    selectedFolder,
    total: effectiveTotal,
    totalPages,
    rootLoadedCount: rootItems.length,
    useMatching: isFiltering,
    selectedLeafHasInlinePager,
  });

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
            onClick={() => openUploadForFolder(selectedFolder)}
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
        {/* Left/Center Unified Folder & Document Tree (hidden on narrow viewport when reading a doc) */}
        <div
          className={`min-w-0 space-y-3 min-[721px]:sticky min-[721px]:top-4 min-[721px]:self-start min-[721px]:border-r min-[721px]:border-[var(--line)] min-[721px]:pr-5 ${mobileReading ? 'max-[720px]:hidden' : ''}`}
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
                className="w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] py-1.5 pl-9 pr-3 text-[13px]"
              />
            </div>

            {searchInput && <button type="button" className="text-xs text-[var(--accent)] hover:underline" onClick={()=>{handleSearchChange('');searchField.current?.focus();}}>清空搜索</button>}
            <select
              aria-label="核验与迁移状态"
              data-testid="zone-a-status-filter"
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value);
                setPage(1);
              }}
              className="w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 text-[13px]"
            >
              {STATUS_FILTERS.map((st) => <option key={st.id} value={st.id}>{st.id === 'ALL' ? '全部核验与迁移状态' : st.label}</option>)}
            </select>
          </div>

          {selection.ids.length > 0 && (
            <div
              data-testid="zone-a-selected-bar"
              className="flex items-center justify-between rounded-lg bg-[var(--tint2)] px-3 py-1.5 text-[12px]"
            >
              <span>已勾选 {selection.ids.length} 篇文档</span>
              <button
                type="button"
                onClick={() => setDocumentPaths({})}
                className="text-[var(--accent)] hover:underline"
              >
                清空勾选
              </button>
            </div>
          )}

          {/* Unified Multi-level Folder & Document Tree */}
          <div data-testid="zone-a-folder-tree" className="space-y-1.5">
            <div className="flex items-center justify-between gap-2 px-1 pt-1 text-[12px] text-[var(--muted)]">
              <span>文档 · {treeData ? effectiveTotal : '…'}</span>
              <div className="flex items-center gap-3">
                {selectedFolder && (
                  <button
                    type="button"
                    data-testid="select-folder-root"
                    className="text-[var(--accent)] hover:underline"
                    onClick={() => {
                      setSelectedFolder('');
                      setPage(1);
                    }}
                  >
                    全部目录
                  </button>
                )}
                {folders.length > 0 && (
                  <button
                    type="button"
                    className="font-medium text-[var(--accent)] hover:underline"
                    onClick={() =>
                      setExpandedFolders(
                        allFoldersExpanded ? {} : collectAllFolderPaths(folders, false),
                      )
                    }
                  >
                    {allFoldersExpanded ? '收起全部' : '展开全部'}
                  </button>
                )}
              </div>
            </div>

            {selectedFolder && (
              <div className="flex items-center justify-between gap-2 rounded-lg bg-[var(--tint2)] px-2.5 py-1 text-[11px] text-[var(--sub)]">
                <span className="min-w-0 truncate" title={selectedFolder}>
                  当前目录：{selectedFolder}
                </span>
              </div>
            )}

            <div
              ref={listContainerRef}
              data-testid="zone-a-doc-list-scroll"
              className="max-h-[calc(100dvh-265px)] min-h-[220px] space-y-0.5 overflow-y-auto pr-1"
            >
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
              ) : (
                <>
                  {folders.length > 0 && renderFolderTree(folders)}
                  {rootItems.length > 0 && (
                    <div className="space-y-0.5">
                      {rootItems.map((item) => renderDocRow(item, Boolean(item.folder_path)))}
                    </div>
                  )}
                  {items.length === 0 && (isFiltering || folders.length === 0) && (
                    <p className="px-2 py-6 text-center text-[13px] text-[var(--muted)]">
                      {isFiltering ? '未找到匹配项，请调整关键词或状态筛选' : '暂无文档，点击右上角「上传文档」开始导入'}
                    </p>
                  )}
                </>
              )}
            </div>

            {showRootPager && renderPager(page, totalPages)}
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
                {/* Clean Document Header */}
                <div className="space-y-2 border-b border-[var(--line)] pb-3.5">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0">
                      <h3 className="text-[22px] font-semibold tracking-tight text-[var(--ink)]">
                        {docDetail.title}
                      </h3>
                      <p className="mt-1 break-all text-[12.5px] text-[var(--muted)]">
                        {docDetail.folder_path || '根目录'} / {docDetail.filename}
                      </p>
                    </div>

                    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                      <button
                        type="button"
                        disabled={isArchived || taskActionPending}
                        data-testid="btn-toggle-deprecated"
                        onClick={() => void handleToggleFlag('is_deprecated')}
                        className={`rounded-[8px] border px-2.5 py-1 text-[12px] font-medium transition-colors ${
                          docDetail.is_deprecated
                            ? 'border-amber-500/40 bg-[var(--warm)] text-[var(--warning)]'
                            : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--sub)] hover:bg-[var(--tint2)] hover:text-[var(--accent)]'
                        }`}
                      >
                        {docDetail.is_deprecated ? '已废弃（取消）' : '标记废弃'}
                      </button>
                      <button
                        type="button"
                        disabled={isArchived || taskActionPending}
                        data-testid="btn-toggle-frozen"
                        onClick={() => void handleToggleFlag('is_frozen')}
                        className={`rounded-[8px] border px-2.5 py-1 text-[12px] font-medium transition-colors ${
                          docDetail.is_frozen
                            ? 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--accent)]'
                            : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--sub)] hover:bg-[var(--tint2)] hover:text-[var(--accent)]'
                        }`}
                      >
                        {docDetail.is_frozen ? '已冻结（解冻）' : '冻结版本'}
                      </button>
                      <label htmlFor="select-doc-version" className="sr-only">
                        版本
                      </label>
                      <select
                        id="select-doc-version"
                        aria-label="版本"
                        data-testid="select-doc-version"
                        value={docDetail.active_version.version_id}
                        onChange={(e) => {
                          setSelectedVersionId(e.target.value);
                          setSelectedSectionId(null);
                          setJumpRange(null);
                        }}
                        className="rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[12px] text-[var(--ink)]"
                      >
                        {docDetail.versions.map((ver) => (
                          <option key={ver.version_id} value={ver.version_id}>
                            版本 v{ver.version_number} ({ver.version_id})
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>
                </div>

                {/* Compact Migration & Audit Status Strip (details collapsed during calm reading) */}
                <div
                  data-testid="zone-a-migration-tasks"
                  className="space-y-2.5 rounded-[10px] bg-[var(--tint2)] px-3.5 py-2.5 text-[12px]"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 text-[12px]">
                      <span data-testid="doc-detail-migration-status">
                        <StatusBadge
                          tone={
                            partialSync(docDetail, docDetail.active_version.migration_status)
                              ? 'amber'
                              : statusTone(docDetail.active_version.migration_status)
                          }
                        >
                          {partialSync(
                            docDetail,
                            docDetail.active_version.migration_status,
                            migrationLabel,
                          ) ??
                            migrationLabel ??
                            statusLabel(docDetail.active_version.migration_status)}
                        </StatusBadge>
                      </span>
                      {docDetail.is_deprecated && (
                        <span data-testid="doc-detail-deprecated-badge">
                          <StatusBadge tone="amber">已废弃</StatusBadge>
                        </span>
                      )}
                      <span className="break-all text-[11.5px] text-[var(--muted)]">
                        最近同步：{docDetail.published_version_id ?? '尚未同步'} · 当前生效：
                        {docDetail.effective_version_id ?? '暂无发布信息'}
                      </span>
                      {docDetail.latest_task?.stale_ignored && (
                        <span className="text-[11.5px] text-[var(--warning)]">已忽略过期结果</span>
                      )}
                      {docDetail.latest_task?.failure_stage === 'platform_sk' && (
                        <span className="text-[11.5px] text-[var(--danger)]">
                          平台凭据或网关不可用，请联系平台管理员。
                        </span>
                      )}
                      {uncertain && (
                        <span className="text-[11.5px] text-[var(--warning)]">
                          存在未确认的模型调用，重试前请先核对。
                        </span>
                      )}
                    </div>

                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      {docDetail.latest_task?.status === 'pending' && (
                        <button
                          type="button"
                          disabled={isArchived || taskActionPending}
                          data-testid="btn-run-migration"
                          onClick={() => void handleMigration('run')}
                          className="rounded-[7px] bg-[var(--primary)] px-2.5 py-1 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50"
                        >
                          执行单篇核验
                        </button>
                      )}
                      {docDetail.latest_task &&
                        (docDetail.latest_task.status === 'failed' ||
                          docDetail.latest_task.status === 'verify_warning' ||
                          uncertain) && (
                          <button
                            type="button"
                            disabled={isArchived || taskActionPending}
                            data-testid="btn-retry-migration"
                            onClick={() => void handleRetryMigration()}
                            className="rounded-[7px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[12px] font-medium text-[var(--ink)] hover:bg-[var(--hover)] disabled:opacity-50"
                          >
                            {uncertain
                              ? '核对后重试'
                              : task?.status === 'verify_warning'
                                ? '重新提取并核验（将调用模型）'
                                : '重试迁移'}{' '}
                            (v{docDetail.active_version.version_number})
                          </button>
                        )}
                      {hasTechnicalDetails && !needsMigrationAttention && (
                        <button
                          type="button"
                          data-testid="btn-toggle-migration-details"
                          aria-expanded={showMigrationDetails}
                          onClick={() => setMigrationDetailsOpen((open) => !open)}
                          className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11.5px] text-[var(--sub)] hover:bg-[var(--hover)] hover:text-[var(--ink)]"
                        >
                          <span>核验详情</span>
                          {showMigrationDetails ? (
                            <ChevronDown className="h-3.5 w-3.5" />
                          ) : (
                            <ChevronRight className="h-3.5 w-3.5" />
                          )}
                        </button>
                      )}
                    </div>
                  </div>

                  {(restaging || staged) && (
                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--tint)] px-3 py-2">
                      <span className="text-[var(--ink)]">
                        {restaging
                          ? '将复用生成结果，重新独立核验后再生成导入清单。'
                          : '候选已暂存。独立导入完成后，核对清单以确认同步。'}
                      </span>
                      <button
                        type="button"
                        disabled={
                          isArchived ||
                          taskActionPending ||
                          docDetail.is_deprecated ||
                          (staged && !manifest)
                        }
                        onClick={() => void handleMigration(restaging ? 'run' : 'confirm')}
                        className="rounded-[7px] bg-[var(--primary)] px-3 py-1 font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50"
                      >
                        {restaging ? '重新核验并暂存' : '核对导入清单'}
                      </button>
                    </div>
                  )}

                  {showMigrationDetails && (
                    <div
                      data-testid="zone-a-migration-details"
                      className="space-y-2 border-t border-[var(--line)] pt-2.5 text-[12px]"
                    >
                      {task?.batches && task.batches.length > 0 && (
                        <DocumentBatchProgress
                          batches={task.batches}
                          onJump={(range) => handleJumpToLines(range.start_line, range.end_line, range)}
                        />
                      )}
                      {(task?.generate_model || task?.verify_model) && (
                        <ModelRecord generate={task?.generate_model} verify={task?.verify_model} />
                      )}
                      <p className="break-all font-mono text-[11px] text-[var(--muted)]">
                        摘要 {docDetail.active_version.content_sha256.slice(0, 12)}
                        {docDetail.active_version.parser_version
                          ? ` · ${docDetail.active_version.parser_version}`
                          : ''}
                        {docDetail.active_version.snapshot_sha256
                          ? ` · 快照 SHA-256 ${docDetail.active_version.snapshot_sha256}`
                          : ''}
                      </p>
                    </div>
                  )}

                  {taskActionError && (
                    <div
                      data-testid="zone-a-task-error"
                      role="alert"
                      className="rounded-lg border border-red-500/30 bg-red-500/10 px-2.5 py-1.5 text-[11.5px] text-[var(--danger)]"
                    >
                      {taskActionError}
                    </div>
                  )}

                  {docDetail.latest_task?.error_code && (
                    <div className="text-[11.5px] text-[var(--danger)]">
                      最近失败 · {migrationIssue(docDetail.latest_task.error_code) || '请核对分片与原文后重试。'}
                    </div>
                  )}
                </div>

                {/* Segmented Reader Tabs + Markdown / Raw Source Switch */}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="wb-segment text-[13px]" role="group" aria-label="文档视图">
                    <button
                      type="button"
                      data-testid="tab-doc-original"
                      aria-pressed={readerTab === 'original'}
                      onClick={() => setReaderTab('original')}
                      className="wb-segment-btn"
                    >
                      正文
                    </button>
                    <button
                      type="button"
                      data-testid="tab-doc-candidates"
                      aria-pressed={readerTab === 'candidates'}
                      onClick={() => setReaderTab('candidates')}
                      className="wb-segment-btn inline-flex items-center gap-1.5"
                    >
                      <span>候选与提及 ({(docDetail.mentions ?? []).length})</span>
                      {!!docDetail.business_questions?.length && (
                        <span className="text-[11px] font-medium text-[var(--warning)]">
                          业务问题 {docDetail.business_questions.length}
                        </span>
                      )}
                    </button>
                    <button
                      type="button"
                      data-testid="tab-doc-diffs"
                      aria-pressed={readerTab === 'diffs'}
                      onClick={() => setReaderTab('diffs')}
                      className="wb-segment-btn"
                    >
                      校验差异 ({(docDetail.verification_diffs ?? []).length})
                    </button>
                  </div>

                  {readerTab === 'original' && isMarkdownDoc && (
                    <div className="wb-segment text-[12px]" role="group" aria-label="正文渲染模式">
                      <button
                        type="button"
                        data-testid="btn-view-markdown"
                        aria-pressed={effectiveFormat === 'markdown'}
                        onClick={() => setReaderFormat('markdown')}
                        className="wb-segment-btn inline-flex items-center gap-1"
                      >
                        <Eye aria-hidden="true" className="h-3.5 w-3.5" />
                        <span>Markdown</span>
                      </button>
                      <button
                        type="button"
                        data-testid="btn-view-raw"
                        aria-pressed={effectiveFormat === 'raw'}
                        onClick={() => setReaderFormat('raw')}
                        className="wb-segment-btn inline-flex items-center gap-1"
                      >
                        <Code2 aria-hidden="true" className="h-3.5 w-3.5" />
                        <span>原文</span>
                      </button>
                    </div>
                  )}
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
                            {renderLineJump(note, 'notice', index)}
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
                            {renderLineJump(pend, 'pending', idx)}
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
                          {renderLineJump(diff, 'diff', idx)}
                        </div>
                      ))
                    )}
                  </div>
                )}

                {/* Slim Single-Row Section Outline */}
                {readerTab === 'original' && docDetail.sections.length > 0 && (
                  <nav
                    aria-label="文档章节目录"
                    data-testid="doc-section-toc"
                    className="flex items-center gap-1 overflow-x-auto border-b border-[var(--line)] pb-2 text-[12px]"
                  >
                    <ListTree
                      aria-hidden="true"
                      className="mr-1 h-3.5 w-3.5 shrink-0 text-[var(--muted)]"
                    />
                    {docDetail.sections.map((sec) => {
                      const activeSec = selectedSectionId === sec.section_id;
                      const label = `${sec.title}${sec.occurrence > 1 ? ` (#${sec.occurrence})` : ''}`;
                      return (
                        <button
                          key={sec.section_id}
                          type="button"
                          data-testid={`btn-section-${sec.section_id}`}
                          title={`${label} · L${sec.start_line}`}
                          onClick={() => {
                            setJumpRange(null);
                            setSelectedVersionId(docDetail.active_version.version_id);
                            setSelectedSectionId(sec.section_id);
                          }}
                          className={`max-w-[180px] shrink-0 truncate rounded-md px-2 py-1 transition-colors ${
                            activeSec
                              ? 'bg-[var(--tint)] font-medium text-[var(--accent)]'
                              : 'text-[var(--sub)] hover:bg-[var(--tint2)] hover:text-[var(--accent)]'
                          }`}
                        >
                          {label}
                        </button>
                      );
                    })}
                  </nav>
                )}

                {readerTab === 'original' && (
                  <DocumentBody lines={docDetail.lines} format={effectiveFormat}
                    highlight={docDetail.highlighted_range} jump={jumpRange} first={firstHighlightedLine} />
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
          <FormError message={folderModalError} />
          <TextField
            id="new-folder-path" data-testid="input-new-folder-path" label="目录路径" size="large" mono
            value={newFolderInput} onValue={setNewFolderInput}
            placeholder="例如 air/出票规则"
          />
          <FormActions
            submitId="btn-submit-create-folder" onCancel={() => setFolderModalOpen(false)}
            submitDisabled={folderSubmitting}
          >
            创建目录
          </FormActions>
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
          <FormError message={uploadError} testId="upload-form-error" />

          <TextField
            id="upload-folder-path" data-testid="input-upload-folder-path" label="目标目录（已带出当前选中目录）"
            size="large" mono
            value={uploadFolderInput} onValue={setUploadFolderInput}
            placeholder="留空则写入根目录，或输入 air/rules"
          />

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
