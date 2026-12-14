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
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import {
  createZoneAFolder,
  fetchZoneADocumentDetail,
  fetchZoneATree,
  uploadZoneADocuments,
  type ZoneABatchUploadData,
  type ZoneADocumentDetailData,
  type ZoneAFolderNode,
  type ZoneATreeData,
} from '../lib/documentsApi';
import type { ProjectItem } from '../lib/projectsApi';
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

function statusLabel(status: string): string {
  return STATUS_FILTERS.find((s) => s.id === status)?.label ?? status;
}

function collectMatchingFolderPaths(nodes: ZoneAFolderNode[]): Record<string, boolean> {
  const expanded: Record<string, boolean> = {};
  const walk = (node: ZoneAFolderNode) => {
    if (node.matching_count > 0) {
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
  project: ProjectItem;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

export function ZoneADocumentsPanel({ project, onUnauthorized }: ZoneADocumentsPanelProps) {
  const projectId = project.project_id;
  const isArchived = project.status === 'archived';

  const [selectedFolder, setSelectedFolder] = useState('');
  const [statusFilter, setStatusFilter] = useState('ALL');
  const [searchInput, setSearchInput] = useState('');
  const [page, setPage] = useState(1);

  const [expandedFolders, setExpandedFolders] = useState<Record<string, boolean>>({});
  const preSearchExpandedRef = useRef<Record<string, boolean> | null>(null);
  const wasSearchingRef = useRef(false);

  const [treeData, setTreeData] = useState<ZoneATreeData | null>(null);
  const [treeLoading, setTreeLoading] = useState(true);
  const [treeError, setTreeError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);

  const [selectedDocIds, setSelectedDocIds] = useState<string[]>([]);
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

  // Narrow-screen reading mode & scroll restoration
  const [mobileReading, setMobileReading] = useState(false);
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

  // Reset per-project selection, folder, and reading position immediately on project switch.
  useEffect(() => {
    treeGuardRef.current.abort();
    detailGuardRef.current.abort();
    setSelectedDocIds([]);
    setActiveDocId(null);
    setSelectedVersionId(null);
    setSelectedSectionId(null);
    setDocDetail(null);
    setDocError(null);
    setSelectedFolder('');
    setStatusFilter('ALL');
    setSearchInput('');
    setPage(1);
    setExpandedFolders({});
    preSearchExpandedRef.current = null;
    wasSearchingRef.current = false;
    setMobileReading(false);
    savedScrollTopRef.current = 0;
    setTreeData(null);
    setTreeError(null);
  }, [projectId]);

  const loadTree = useCallback(
    async (opts?: { overrideFolder?: string; overridePage?: number }) => {
      const { generation, signal } = treeGuardRef.current.next();
      setTreeLoading(true);
      setTreeError(null);
      const res = await fetchZoneATree(
        projectId,
        {
          folderPath: opts?.overrideFolder ?? selectedFolder,
          status: statusFilter,
          search: searchInput,
          page: opts?.overridePage ?? page,
          pageSize: 6,
        },
        signal,
      );
      if (!treeGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      setTreeLoading(false);
      if (res.kind === 'unauthorized') {
        onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
        return;
      }
      if (res.ok && res.data && Array.isArray(res.data.folders)) {
        setTreeData(res.data);
        if (searchInput.trim()) {
          const hitExpanded = collectMatchingFolderPaths(res.data.folders);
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
    [onUnauthorized, page, projectId, searchInput, selectedFolder, statusFilter],
  );

  useEffect(() => {
    void loadTree();
  }, [loadTree]);

  const handleSearchChange = (value: string) => {
    const trimmed = value.trim();
    if (trimmed && !wasSearchingRef.current) {
      // Snapshot pre-search folder expansion state before auto-expanding matches.
      preSearchExpandedRef.current = { ...expandedFolders };
      wasSearchingRef.current = true;
    } else if (!trimmed && wasSearchingRef.current) {
      wasSearchingRef.current = false;
      setExpandedFolders(preSearchExpandedRef.current ?? {});
      preSearchExpandedRef.current = null;
    }
    setPage(1);
    setSearchInput(value);
  };

  const loadDocDetail = useCallback(
    async (docId: string, versionId: string | null, sectionId: string | null) => {
      const { generation, signal } = detailGuardRef.current.next();
      setDocLoading(true);
      setDocError(null);
      const res = await fetchZoneADocumentDetail(
        projectId,
        docId,
        { versionId, sectionId },
        signal,
      );
      if (!detailGuardRef.current.isCurrent(generation) || res.aborted) {
        return;
      }
      setDocLoading(false);
      if (res.kind === 'unauthorized') {
        onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
        return;
      }
      if (res.ok && res.data && Array.isArray(res.data.lines)) {
        setDocDetail(res.data);
        return;
      }
      setDocDetail(null);
      setDocError({
        code: res.code,
        message: res.message,
        requestId: res.requestId,
      });
    },
    [onUnauthorized, projectId],
  );

  useEffect(() => {
    if (!activeDocId) {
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
    setMobileReading(true);
  };

  const handleMobileBackToList = () => {
    setMobileReading(false);
    requestAnimationFrame(() => {
      if (listContainerRef.current) {
        listContainerRef.current.scrollTop = savedScrollTopRef.current;
      }
    });
  };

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
    await loadTree({ overrideFolder: createdPath, overridePage: 1 });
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
    await loadTree({ overrideFolder: res.data.folder_path, overridePage: 1 });

    const firstDoc = res.data.items.find(
      (item) => (item.outcome === 'accepted' || item.outcome === 'duplicate') && item.doc_id,
    );
    if (firstDoc?.doc_id) {
      setActiveDocId(firstDoc.doc_id);
      setSelectedVersionId(firstDoc.version_id ?? null);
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
  const totalPages = treeData?.total_pages ?? 0;

  return (
    <div data-testid="zone-a-documents-panel" className="space-y-4">
      {/* Top Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
        <div>
          <h2 className="text-[16px] font-semibold">
            A 区业务文档与版本化原文 · {project.name}（
            <span className="font-mono">{project.project_id}</span>）
          </h2>
          <p className="mt-0.5 text-[12px] text-[var(--muted)]">
            支持 Markdown / PDF / Word 批量导入、多级目录树浏览、敏感字段拒收与不可变历史版本阅读。
          </p>
        </div>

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
            className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[13px] font-medium hover:bg-[var(--hover)] disabled:opacity-50"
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
            className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 text-[13px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-50"
          >
            <Upload className="h-3.5 w-3.5" />
            <span>上传文档</span>
          </button>
        </div>
      </div>

      {/* Main Split Workspace */}
      <div className="grid gap-4 lg:grid-cols-12">
        {/* Left/Center Index Pane (hidden on narrow viewport when reading a doc) */}
        <div
          className={`space-y-3 lg:col-span-5 ${mobileReading ? 'hidden lg:block' : 'block'}`}
          data-testid="zone-a-index-pane"
        >
          {/* Search & 5-state Filters */}
          <div className="space-y-2.5 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4">
            <div className="relative">
              <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-[var(--muted)]" />
              <input
                type="search"
                aria-label="搜索文档或目录"
                data-testid="zone-a-search-input"
                value={searchInput}
                onChange={(e) => handleSearchChange(e.target.value)}
                placeholder="搜索标题、文件名、目录或正文…"
                className="w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] py-1.5 pl-9 pr-3 text-[13px]"
              />
            </div>

            <div className="flex flex-wrap gap-1">
              {STATUS_FILTERS.map((st) => {
                const active = statusFilter === st.id;
                return (
                  <button
                    key={st.id}
                    type="button"
                    data-testid={`zone-a-filter-${st.id}`}
                    onClick={() => {
                      setStatusFilter(st.id);
                      setPage(1);
                    }}
                    className={`rounded-md px-2 py-1 text-[11px] font-medium transition-colors ${
                      active
                        ? 'bg-[var(--tint)] text-[var(--accent)]'
                        : 'bg-[var(--rail)] text-[var(--muted)] hover:text-[var(--ink)]'
                    }`}
                  >
                    {st.label}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Multi-level Folder Tree */}
          <div
            data-testid="zone-a-folder-tree"
            className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-3"
          >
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

            {treeData && treeData.folders.length > 0 ? (
              renderFolderTree(treeData.folders)
            ) : (
              <div className="px-2 py-2 text-[12px] text-[var(--muted)]">
                暂无子目录，点击「新建目录」或上传文档时指定目录。
              </div>
            )}
          </div>

          {/* Paginated Document List */}
          <div
            ref={listContainerRef}
            data-testid="zone-a-doc-list-scroll"
            className="max-h-[420px] space-y-2 overflow-y-auto rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-3"
          >
            {selectedDocIds.length > 0 && (
              <div
                data-testid="zone-a-selected-bar"
                className="flex items-center justify-between rounded-xl bg-[var(--tint2)] px-3 py-1.5 text-[12px]"
              >
                <span>已勾选 {selectedDocIds.length} 篇文档</span>
                <button
                  type="button"
                  onClick={() => setSelectedDocIds([])}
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
              <RequestStateView
                state={{
                  kind: 'empty',
                  title: '暂无匹配文档',
                  description: '当前筛选条件下没有文档，可更换目录或上传新文档。',
                }}
              />
            ) : (
              <div className="divide-y divide-[var(--line)]">
                {items.map((item) => {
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
                        aria-label={`勾选 ${item.filename}`}
                        data-testid={`checkbox-doc-${item.doc_id}`}
                        checked={checked}
                        onChange={() =>
                          setSelectedDocIds((prev) =>
                            prev.includes(item.doc_id)
                              ? prev.filter((id) => id !== item.doc_id)
                              : [...prev, item.doc_id],
                          )
                        }
                        className="mt-1"
                      />
                      <button
                        type="button"
                        data-testid={`open-doc-${item.doc_id}`}
                        onClick={() => handleOpenDocument(item.doc_id)}
                        className="min-w-0 flex-1 text-left"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate text-[13px] font-semibold text-[var(--ink)]">
                            {item.filename}
                          </span>
                          <span className="shrink-0 rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--muted)]">
                            v{item.latest_version_number} · {statusLabel(item.migration_status)}
                          </span>
                        </div>
                        <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--muted)]">
                          目录：{item.folder_path || '根目录'} · {item.file_format}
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
          className={`lg:col-span-7 ${mobileReading ? 'block' : 'hidden lg:block'}`}
          data-testid="zone-a-doc-reader"
        >
          <div className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5">
            {mobileReading && (
              <div className="mb-3 border-b border-[var(--line)] pb-2.5 lg:hidden">
                <button
                  type="button"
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
                      <h3 className="truncate text-[16px] font-semibold">{docDetail.title}</h3>
                    </div>
                    <p className="mt-1 truncate font-mono text-[12px] text-[var(--muted)]">
                      {docDetail.folder_path || '根目录'} / {docDetail.filename} · 摘要{' '}
                      {docDetail.active_version.content_sha256.slice(0, 12)}
                    </p>
                  </div>

                  <div className="flex items-center gap-2">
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

                {/* Section Navigation */}
                {docDetail.sections.length > 0 && (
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
                          onClick={() => setSelectedSectionId(sec.section_id)}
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
                <div className="max-h-[380px] divide-y divide-[var(--line)] overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--paper)]">
                  {docDetail.lines.map((ln) => {
                    const hl =
                      docDetail.highlighted_range &&
                      ln.line_no >= docDetail.highlighted_range.start_line &&
                      ln.line_no <= docDetail.highlighted_range.end_line;
                    return (
                      <div
                        key={ln.line_no}
                        data-testid={`doc-line-${ln.line_no}`}
                        data-highlighted={hl ? 'true' : 'false'}
                        className={`flex items-start gap-3 px-3 py-1.5 text-[13px] ${
                          hl ? 'bg-[var(--tint)]' : ''
                        }`}
                      >
                        <span className="w-16 shrink-0 font-mono text-[11px] text-[var(--muted)]">
                          L{ln.line_no}
                          {ln.page_number ? ` · P${ln.page_number}` : ''}
                          {ln.paragraph_index ? ` · ¶${ln.paragraph_index}` : ''}
                        </span>
                        <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">
                          {ln.text}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </div>
            ) : null}
          </div>
        </div>
      </div>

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
