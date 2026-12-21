import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowLeft,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Database,
  FileCode2,
  Folder,
  FolderOpen,
  GitBranch,
  Lock,
  RefreshCw,
  Search,
  ShieldCheck,
  Table2,
} from 'lucide-react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import type { ProjectItem } from '../lib/projectsApi';
import {
  fetchZoneBCatalogTree,
  fetchZoneBTableDetail,
  type ZoneBCatalogTreeData,
  type ZoneBTableDetailData,
} from '../lib/warehouseApi';
import { RequestStateView, type RequestViewState } from './RequestStateView';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge } from './ui/StatusBadge';
import { ZoneBSamplePanel } from './ZoneBSamplePanel';
import { ZoneBLineagePanel, type LineageControls } from './ZoneBLineagePanel';

interface LineageStep {
  tableFqn: string;
  column: string | null;
  tab: 'lineage';
  controls: LineageControls;
  focus: string;
  scroll: Array<{ element: HTMLElement; top: number; left: number }>;
}
const defaultControls: LineageControls = { direction: 'both', hops: 2 };

type ErrorBannerState = Extract<RequestViewState, { kind: 'error' | 'forbidden' }>;

interface ZoneBWarehousePanelProps {
  project: ProjectItem;
  canSample?: boolean;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

function renderPartitionCell(status: 'partition' | 'non_partition' | 'unknown') {
  if (status === 'partition') {
    return <StatusBadge tone="green">分区列</StatusBadge>;
  }
  if (status === 'unknown') {
    return <StatusBadge tone="amber">未知分区</StatusBadge>;
  }
  return <span className="text-[12px] text-[var(--muted)]">非分区</span>;
}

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

export function ZoneBWarehousePanel(props: ZoneBWarehousePanelProps) {
  return <Warehouse key={JSON.stringify([props.project.project_id, props.project.type])} {...props} />;
}

function Warehouse({ project, canSample, onUnauthorized }: ZoneBWarehousePanelProps) {
  const treeGuardRef = useRef(new RequestGenerationGuard());
  const detailGuardRef = useRef(new RequestGenerationGuard());

  const [searchText, setSearchText] = useState<string>('');
  const [policyFilter, setPolicyFilter] = useState<string>('');
  const [treeData, setTreeData] = useState<ZoneBCatalogTreeData | null>(null);
  const [treeLoading, setTreeLoading] = useState<boolean>(true);
  const [treeError, setTreeError] = useState<ErrorBannerState | null>(null);

  const [expandedCatalogs, setExpandedCatalogs] = useState<Record<string, boolean>>({});
  const [expandedDbs, setExpandedDbs] = useState<Record<string, boolean>>({});
  const [selectedFqn, setSelectedFqn] = useState<string | null>(null);

  const [detailData, setDetailData] = useState<ZoneBTableDetailData | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [detailError, setDetailError] = useState<ErrorBannerState | null>(null);
  const [activeTab, setActiveTab] = useState<'schema' | 'lineage' | 'sample'>('schema');
  const [selectedColumn, setSelectedColumn] = useState<string | null>(null);
  const [copyStatus, setCopyStatus] = useState<'copied' | 'manual' | null>(null);
  const [jumpError, setJumpError] = useState('');
  const [showDetail, setShowDetail] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const origin = useRef<HTMLButtonElement | null>(null);
  const detailPane = useRef<HTMLDivElement>(null);
  const batchId = treeData?.batch_id;

  const [controls, setControls] = useState(defaultControls);
  const [steps, setSteps] = useState<LineageStep[]>([]);
  const restore = useRef<LineageStep | null>(null);
  const trace = useRef<HTMLButtonElement>(null);
  const unauthorized = useRef(onUnauthorized);
  unauthorized.current = onUnauthorized;
  const invalidateJump = useCallback(() => {
    detailGuardRef.current.abort();
    setJumpError('');
  }, []);
  const denyWarehouse = useCallback((res: ApiResult<unknown>) => {
    treeGuardRef.current.abort();
    invalidateJump();
    restore.current = null;
    origin.current = null;
    setSteps([]);
    setControls(defaultControls);
    setTreeData(null);
    setDetailData(null);
    setSelectedColumn(null);
    setSelectedFqn(null);
    setSearchText('');
    setPolicyFilter('');
    setExpandedCatalogs({});
    setExpandedDbs({});
    setActiveTab('schema');
    setDetailError(null);
    setShowDetail(false);
    setDetailLoading(false);
    setTreeLoading(false);
    setCopyStatus(null);
    setTreeError(toErrorState(res));
    if (res.httpStatus === 401) unauthorized.current?.(res);
  }, [invalidateJump]);

  const restoreGraph = useCallback(() => {
    const step = restore.current;
    if (!step) return;
    restore.current = null;
    const buttons = detailPane.current?.querySelectorAll<HTMLElement>('[data-lineage-node]') ?? [];
    const button = Array.from(buttons).find(element => element.dataset.lineageNode === step.focus);
    (button ?? detailPane.current)?.focus({ preventScroll: true });
    for (const { element, top, left } of step.scroll) {
      element.scrollTop = top;
      element.scrollLeft = left;
    }
  }, []);

  useEffect(() => {
    if (activeTab === 'schema' && steps.length && selectedColumn) trace.current?.focus();
  }, [activeTab, steps, selectedColumn, detailData]);

  async function loadDetail(fqn: string, batch: string, jump?: { column: string | null; from?: LineageStep; back?: LineageStep }) {
    const { generation, signal } = detailGuardRef.current.next();
    setJumpError('');
    setCopyStatus(null);
    if (!jump) {
      setSelectedFqn(fqn);
      setDetailLoading(true);
      setDetailData(null);
      setDetailError(null);
    }
    const res = await fetchZoneBTableDetail(project.project_id, fqn, { batchId: batch }, signal);
    if (!detailGuardRef.current.isCurrent(generation)) return;
    setDetailLoading(false);
    const table = res.data;
    if (!res.ok || !table) {
      if (res.httpStatus === 401 || res.httpStatus === 403) return denyWarehouse(res);
      if (jump) setJumpError('无法核对目标表，已保留原表。');
      else setDetailError(toErrorState(res));
      return;
    }
    if (table.project_id !== project.project_id || table.batch_id !== batch || table.table_fqn !== fqn ||
        [table.catalog_name, table.database_name, table.table_name].join('.') !== fqn ||
        (jump?.column && !table.columns?.some(col => col.column_name === jump.column))) {
      const message = '表标识、批次或字段不匹配，请刷新目录后核对。';
      if (jump) setJumpError(message);
      else setDetailError({ kind: 'error', message });
      return;
    }
    if (jump) {
      setSelectedFqn(fqn);
      setSelectedColumn(jump.column);
      if (jump.back) {
        restore.current = jump.back;
        setSteps(stack => stack.slice(0, -1));
        setControls(jump.back.controls);
        setActiveTab(jump.back.tab);
      } else if (jump.from) {
        const from = jump.from;
        setSteps(stack => [...stack, from]);
        setControls({ ...defaultControls, direction: jump.column ? 'upstream' : 'both' });
        setActiveTab('schema');
      }
      detailPane.current?.focus();
    }
    setDetailData(table);
  }

  function jumpToTable(fqn: string, column: string | null, focus: string) {
    if (!detailData || activeTab !== 'lineage') return;
    const scroll: LineageStep['scroll'] = [];
    for (let element: HTMLElement | null = detailPane.current; element; element = element.parentElement) {
      scroll.push({ element, top: element.scrollTop, left: element.scrollLeft });
    }
    const from: LineageStep = { tableFqn: detailData.table_fqn, column: selectedColumn, tab: activeTab, controls, focus, scroll };
    void loadDetail(fqn, detailData.batch_id, { column, from });
  }

  function resetTrail() {
    restore.current = null;
    setSteps([]);
    setControls(defaultControls);
    setSelectedColumn(null);
  }

  const loadTree = useCallback(
    async (targetProjectId: string, query: string, pol: string) => {
      const { generation, signal } = treeGuardRef.current.next();
      detailGuardRef.current.abort();
      setDetailData(null);
      setDetailError(null);
      setDetailLoading(false);
      resetTrail();
      setJumpError('');
      setTreeLoading(true);
      setTreeError(null);

      const res = await fetchZoneBCatalogTree(
        targetProjectId,
        { q: query.trim() || undefined, queryPolicy: pol || undefined },
        signal,
      );
      if (signal.aborted || !treeGuardRef.current.isCurrent(generation)) return;

      setTreeLoading(false);
      if (!res.ok || !res.data) {
        if (res.httpStatus === 401 || res.httpStatus === 403) return denyWarehouse(res);
        setTreeData(null);
        setTreeError(toErrorState(res));
        return;
      }

      if (res.data.project_id !== targetProjectId || (res.data.total_tables && !res.data.batch_id)) {
        setTreeData(null);
        setTreeError({ kind: 'error', message: '无法核对目录所属项目或快照批次。' });
        return;
      }
      setTreeData(res.data);
      const nextCats: Record<string, boolean> = {};
      const nextDbs: Record<string, boolean> = {};
      let firstFqn: string | null = null;
      let stillPresent = false;
      const identities = new Set<string>();
      for (const cat of res.data.catalogs ?? []) {
        nextCats[cat.catalog_name] = true;
        for (const db of cat.databases ?? []) {
          nextDbs[`${cat.catalog_name}.${db.database_name}`] = true;
          for (const tbl of db.tables ?? []) {
            if (tbl.table_fqn !== `${cat.catalog_name}.${db.database_name}.${tbl.table_name}` ||
                tbl.catalog_name !== cat.catalog_name || tbl.database_name !== db.database_name || identities.has(tbl.table_fqn)) {
              setTreeData(null);
              setTreeError({ kind: 'error', message: '目录中存在冲突的表标识，请重新核对批次。' });
              return;
            }
            identities.add(tbl.table_fqn);
            if (!firstFqn) firstFqn = tbl.table_fqn;
            if (tbl.table_fqn === selectedFqn) stillPresent = true;
          }
        }
      }
      setExpandedCatalogs((prev) => ({ ...nextCats, ...prev }));
      setExpandedDbs((prev) => ({ ...nextDbs, ...prev }));
      const next = stillPresent ? selectedFqn : firstFqn;
      setSelectedFqn(next);
      if (next && res.data.batch_id) void loadDetail(next, res.data.batch_id);
      else setShowDetail(false);
    },
    [denyWarehouse, selectedFqn, project.project_id],
  );

  useEffect(() => {
    // Warehouse is keyed by project and type so selections never survive a scope change.
    if (project.type !== 'warehouse') {
      setTreeLoading(false);
      return;
    }
    void loadTree(project.project_id, searchText, policyFilter);
    return () => {
      treeGuardRef.current.abort();
      detailGuardRef.current.abort();
    };
    // Intentionally reset & reload cleanly when project changes; search/policy filter use explicit handler or effect below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [project.project_id, project.type]);

  useEffect(() => {
    if (showDetail) detailPane.current?.focus();
    else origin.current?.focus();
  }, [showDetail]);

  function switchTab(tab: typeof activeTab) {
    // A pending target lookup belongs to the lineage view that requested it.
    invalidateJump();
    restore.current = null;
    setActiveTab(tab);
  }

  const handleCopyFqn = async () => {
    const title = heading.current;
    if (!detailData || !title) return;
    try {
      await navigator.clipboard.writeText(detailData.table_fqn);
      if (heading.current === title) setCopyStatus('copied');
    } catch {
      if (heading.current !== title) return;
      window.getSelection()?.selectAllChildren(title);
      setCopyStatus('manual');
    }
  };

  if (project.type !== 'warehouse') {
    return (
      <section
        data-testid="knowledge-only-restricted"
        role="alert"
        className="rounded-2xl border border-amber-500/40 bg-amber-500/10 p-6"
      >
        <p className="text-[14px] font-semibold text-amber-900 dark:text-amber-200">
          纯知识项目不提供数仓目录
        </p>
      </section>
    );
  }

  if (treeError?.kind === 'forbidden') return <RequestStateView state={treeError} />;

  const catalogs = treeData?.catalogs ?? [];
  const allCatalogNodesExpanded =
    catalogs.length > 0 &&
    catalogs.every(
      (cat) =>
        (expandedCatalogs[cat.catalog_name] ?? true) &&
        (cat.databases ?? []).every((db) => expandedDbs[`${cat.catalog_name}.${db.database_name}`] ?? true),
    );

  const handleToggleAllCatalogs = () => {
    const nextOpen = !allCatalogNodesExpanded;
    const nextCats: Record<string, boolean> = {};
    const nextDbs: Record<string, boolean> = {};
    for (const cat of catalogs) {
      nextCats[cat.catalog_name] = nextOpen;
      for (const db of cat.databases ?? []) {
        nextDbs[`${cat.catalog_name}.${db.database_name}`] = nextOpen;
      }
    }
    setExpandedCatalogs(nextCats);
    setExpandedDbs(nextDbs);
  };

  return (
    <section
      data-testid="zone-b-warehouse-panel"
      className="min-w-0 space-y-4 [overflow-wrap:anywhere]"
    >
      <PageHeader
        title="数仓与血缘"
        subtitle={`${project.name} · Catalog → Database → Table`}
        actions={
          <button
            type="button"
            data-testid="btn-refresh-zone-b"
            onClick={() => void loadTree(project.project_id, searchText, policyFilter)}
            className="wb-btn wb-btn-border"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>刷新目录</span>
          </button>
        }
      />

      {treeError ? (
        <RequestStateView
          state={
            treeError.kind === 'error'
              ? {
                  ...treeError,
                  onRetry: () => void loadTree(project.project_id, searchText, policyFilter),
                }
              : treeError
          }
        />
      ) : (
        <div className="grid min-w-0 grid-cols-1 gap-6 min-[721px]:grid-cols-[minmax(272px,32%)_minmax(0,1fr)]">
          {/* Left Three-Level Catalog Tree */}
          <div
            data-testid="zone-b-catalog-tree"
            className={`min-w-0 space-y-3 min-[721px]:sticky min-[721px]:top-4 min-[721px]:self-start min-[721px]:border-r min-[721px]:border-[var(--line)] min-[721px]:pr-5 ${showDetail ? 'max-[720px]:hidden' : ''}`}
          >
            <div className="space-y-2">
              <div className="relative">
                <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-[var(--muted)]" />
                <input
                  type="search"
                  aria-label="搜索目录"
                  data-testid="input-zone-b-search"
                  value={searchText}
                  onChange={(e) => {
                    const nextQ = e.target.value;
                    setSearchText(nextQ);
                    void loadTree(project.project_id, nextQ, policyFilter);
                  }}
                  placeholder="搜索表名、数据库、注释或列名…"
                  className="w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] py-1.5 pl-9 pr-3 text-[13px]"
                />
              </div>

              <select
                aria-label="查询策略"
                data-testid="select-zone-b-policy-filter"
                value={policyFilter}
                onChange={(e) => {
                  const nextPol = e.target.value;
                  setPolicyFilter(nextPol);
                  void loadTree(project.project_id, searchText, nextPol);
                }}
                className="w-full rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 text-[13px]"
              >
                <option value="">全部策略 ({treeData?.total_tables ?? 0})</option>
                <option value="queryable">可查询 ({treeData?.queryable_count ?? 0})</option>
                <option value="lineage_only">仅看血缘 ({treeData?.lineage_only_count ?? 0})</option>
              </select>
            </div>

            <div className="space-y-1">
              <div className="flex items-center justify-between gap-2 px-1 pt-0.5 text-[12px] text-[var(--muted)]">
                <span>数据表 · {treeData ? treeData.total_tables : '…'}</span>
                {catalogs.length > 0 && (
                  <button
                    type="button"
                    onClick={handleToggleAllCatalogs}
                    className="font-medium text-[var(--accent)] hover:underline"
                  >
                    {allCatalogNodesExpanded ? '收起全部' : '展开全部'}
                  </button>
                )}
              </div>
              {treeData?.batch_id && (
                <p
                  title={`目录批次 · ${treeData.batch_id}（取样另验生效发布）`}
                  className="truncate px-1 font-mono text-[11px] text-[var(--muted)]"
                >
                  目录批次 · {treeData.batch_id}
                </p>
              )}
            </div>

            <div className="max-h-[calc(100dvh-280px)] min-h-[220px] space-y-0.5 overflow-y-auto pr-1">
              {treeLoading ? (
                <div className="px-2 py-6 text-center text-[13px] text-[var(--muted)]">
                  正在加载数仓表目录…
                </div>
              ) : catalogs.length === 0 ? (
                <div
                  data-testid="zone-b-catalog-empty"
                  className="rounded-lg border border-dashed border-[var(--line)] p-4 text-[12.5px] leading-relaxed text-[var(--muted)]"
                >
                  暂无已验证的 B 区表快照，请先在「构建与同步 / DTB 定时拉取」触发一次成功同步。
                </div>
              ) : (
                catalogs.map((cat) => {
                  const catOpen = expandedCatalogs[cat.catalog_name] ?? true;
                  return (
                    <div key={cat.catalog_name} data-testid={`zone-b-catalog-${cat.catalog_name}`}>
                      <button
                        type="button"
                        aria-expanded={catOpen}
                        onClick={() =>
                          setExpandedCatalogs((prev) => ({
                            ...prev,
                            [cat.catalog_name]: !catOpen,
                          }))
                        }
                        className="flex w-full items-center gap-1 rounded-[7px] px-1 py-1.5 text-left text-[13.5px] text-[var(--ink)] transition-colors hover:bg-[var(--tint2)]"
                      >
                        <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center text-[var(--muted)]">
                          {catOpen ? (
                            <ChevronDown className="h-3.5 w-3.5" />
                          ) : (
                            <ChevronRight className="h-3.5 w-3.5" />
                          )}
                        </span>
                        <Database
                          aria-hidden="true"
                          className="h-4 w-4 shrink-0 text-[var(--warning)]"
                        />
                        <span className="min-w-0 flex-1 truncate font-medium">
                          {cat.catalog_name}
                        </span>
                        <span className="shrink-0 pl-1 text-[11px] tabular-nums text-[var(--muted)]">
                          {cat.table_count}
                        </span>
                      </button>

                      {catOpen && (
                        <div className="my-0.5 ml-[13px] space-y-0.5 border-l border-[var(--line)] pl-[8px]">
                          {(cat.databases ?? []).map((db) => {
                            const dbKey = `${cat.catalog_name}.${db.database_name}`;
                            const dbOpen = expandedDbs[dbKey] ?? true;
                            return (
                              <div key={dbKey} data-testid={`zone-b-db-${dbKey}`}>
                                <button
                                  type="button"
                                  aria-expanded={dbOpen}
                                  onClick={() =>
                                    setExpandedDbs((prev) => ({ ...prev, [dbKey]: !dbOpen }))
                                  }
                                  className="flex w-full items-center gap-1 rounded-[7px] px-1 py-1.5 text-left text-[13px] text-[var(--ink)] transition-colors hover:bg-[var(--tint2)]"
                                >
                                  <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center text-[var(--muted)]">
                                    {dbOpen ? (
                                      <ChevronDown className="h-3.5 w-3.5" />
                                    ) : (
                                      <ChevronRight className="h-3.5 w-3.5" />
                                    )}
                                  </span>
                                  {dbOpen ? (
                                    <FolderOpen
                                      aria-hidden="true"
                                      className="h-4 w-4 shrink-0 text-[var(--warning)]"
                                    />
                                  ) : (
                                    <Folder
                                      aria-hidden="true"
                                      className="h-4 w-4 shrink-0 text-[var(--warning)]"
                                    />
                                  )}
                                  <span className="min-w-0 flex-1 truncate font-medium">
                                    {db.database_name}
                                  </span>
                                  <span className="shrink-0 pl-1 text-[11px] tabular-nums text-[var(--muted)]">
                                    {db.table_count}
                                  </span>
                                </button>

                                {dbOpen && (
                                  <div className="my-0.5 ml-[13px] space-y-0.5 border-l border-[var(--line)] pl-[8px]">
                                    {(db.tables ?? []).map((tbl) => {
                                      const active = tbl.table_fqn === selectedFqn;
                                      const isLineageOnly = tbl.query_policy !== 'queryable';
                                      return (
                                        <button
                                          key={tbl.table_fqn}
                                          type="button"
                                          data-testid={`zone-b-table-${tbl.table_fqn}`}
                                          aria-label={tbl.table_fqn}
                                          aria-pressed={active}
                                          title={`${tbl.table_fqn}${tbl.table_comment ? ` · ${tbl.table_comment}` : ''} · ${tbl.column_count} 列 · ${tbl.partition_count} 分区 · ${tbl.query_policy}`}
                                          onClick={(event) => {
                                            if (!batchId) return;
                                            origin.current = event.currentTarget;
                                            setShowDetail(true);
                                            detailPane.current?.focus();
                                            resetTrail();
                                            void loadDetail(tbl.table_fqn, batchId);
                                          }}
                                          className={`group relative flex w-full items-center gap-1.5 overflow-hidden rounded-[7px] px-2 py-[7px] text-left text-[13px] transition-colors ${
                                            active
                                              ? 'bg-[var(--tint)] font-semibold text-[var(--accent)] before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-[var(--accent)]'
                                              : 'text-[var(--ink)] hover:bg-[var(--tint2)]'
                                          }`}
                                        >
                                          <Table2
                                            aria-hidden="true"
                                            className={`h-3.5 w-3.5 shrink-0 ${
                                              active ? 'text-[var(--accent)]' : 'text-[var(--muted)]'
                                            }`}
                                          />
                                          <span className="min-w-0 flex-1 truncate font-mono text-[12.5px]">
                                            {tbl.table_name}
                                          </span>
                                          {isLineageOnly ? (
                                            <span className="shrink-0 text-[11px] font-medium text-[var(--warning)]">
                                              仅血缘
                                            </span>
                                          ) : tbl.diff_count > 0 ? (
                                            <span
                                              title={`${tbl.diff_count} 项字段变更`}
                                              className="shrink-0 text-[11px] font-medium text-[var(--accent)]"
                                            >
                                              +{tbl.diff_count}
                                            </span>
                                          ) : tbl.unknown_seq_count > 0 ? (
                                            <span
                                              title={`${tbl.unknown_seq_count} 列分区/序号未知`}
                                              className="shrink-0 text-[11px] font-medium text-[var(--warning)]"
                                            >
                                              待核
                                            </span>
                                          ) : null}
                                        </button>
                                      );
                                    })}
                                  </div>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  );
                })
              )}
            </div>
          </div>

          {/* Right Table Detail Pane */}
          <div
            data-testid="zone-b-table-detail"
            ref={detailPane}
            tabIndex={-1}
            className={`min-w-0 focus:outline-none [&:focus-visible]:outline-none ${showDetail ? '' : 'max-[720px]:hidden'}`}
          >
            <div className="mb-3 flex flex-wrap items-center gap-2 empty:hidden">
              <button
                type="button"
                className="wb-btn wb-btn-border !min-h-[30px] !px-2.5 !py-1 !text-[12.5px] min-[721px]:hidden"
                onClick={() => {
                  invalidateJump();
                  resetTrail();
                  setShowDetail(false);
                }}
              >
                返回目录
              </button>
              {steps.length > 0 && batchId && (
                <button
                  type="button"
                  className="inline-flex items-center gap-1 text-[13px] font-medium text-[var(--accent)] hover:underline"
                  onClick={() => {
                    const back = steps.at(-1)!;
                    void loadDetail(back.tableFqn, batchId, { column: back.column, back });
                  }}
                >
                  <ArrowLeft aria-hidden="true" className="h-3.5 w-3.5" />
                  <span>返回上一步血缘</span>
                </button>
              )}
            </div>

            {jumpError && (
              <p
                role="alert"
                className="mb-3 rounded-[9px] bg-[var(--rose)] px-3.5 py-2 text-[12.5px] text-[var(--danger)]"
              >
                {jumpError}
              </p>
            )}

            {detailLoading ? (
              <div className="rounded-xl bg-[var(--tint2)] p-5 text-[13px] text-[var(--muted)]">
                正在读取单表结构、分区与解析诊断…
              </div>
            ) : detailError ? (
              <RequestStateView
                state={
                  detailError.kind === 'error' && selectedFqn
                    ? {
                        ...detailError,
                        onRetry: () => batchId && void loadDetail(selectedFqn, batchId),
                      }
                    : detailError
                }
              />
            ) : !detailData ||
              detailData.table_fqn !== selectedFqn ||
              detailData.project_id !== project.project_id ||
              (batchId && detailData.batch_id !== batchId) ? (
              <div className="rounded-xl border border-dashed border-[var(--line)] p-6 text-center text-[13px] text-[var(--muted)]">
                请从左侧目录中选择一张表查看字段结构、上下游血缘与个人取样。
              </div>
            ) : (
              <div className="space-y-4 pb-8 [overflow-wrap:anywhere]">
                {/* Clean Table Header */}
                <div className="space-y-2 border-b border-[var(--line)] pb-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      {detailData.table_layer && (
                        <StatusBadge tone="neutral">{detailData.table_layer}</StatusBadge>
                      )}
                      <span data-testid="zone-b-detail-policy">
                        <StatusBadge
                          tone={detailData.query_policy === 'queryable' ? 'green' : 'amber'}
                        >
                          {detailData.query_policy === 'queryable' ? (
                            <ShieldCheck className="h-3.5 w-3.5" />
                          ) : (
                            <Lock className="h-3.5 w-3.5" />
                          )}
                          <span className="font-mono">{detailData.query_policy}</span>
                        </StatusBadge>
                      </span>
                    </div>

                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        data-testid="btn-copy-table-fqn"
                        onClick={() => void handleCopyFqn()}
                        className="wb-btn wb-btn-border !min-h-[30px] !px-2.5 !py-1 !text-[12px]"
                      >
                        {copyStatus === 'copied' ? (
                          <>
                            <Check className="h-3.5 w-3.5 text-[var(--accent)]" />
                            <span>已复制三段表名</span>
                          </>
                        ) : (
                          <>
                            <Copy className="h-3.5 w-3.5" />
                            <span>复制全名</span>
                          </>
                        )}
                      </button>
                      {copyStatus === 'manual' && (
                        <span role="status" className="text-[12px] text-[var(--sub)]">
                          请手动复制所选表名
                        </span>
                      )}
                    </div>
                  </div>

                  <h3
                    ref={heading}
                    data-testid="zone-b-detail-fqn"
                    className="font-mono text-[19px] font-semibold tracking-tight text-[var(--ink)]"
                  >
                    {detailData.table_fqn}
                  </h3>

                  <p className="text-[13px] text-[var(--sub)]">
                    <span>{detailData.table_comment || '暂无表注释'}</span>
                    <span className="text-[var(--muted)]">
                      {' '}
                      · {(detailData.columns ?? []).length} 列 ·{' '}
                      {(detailData.partition_columns ?? []).length} 分区
                      {detailData.output_task_id ? ` · 产出任务 ${detailData.output_task_id}` : ''}
                    </span>
                  </p>
                </div>

                {/* Policy Strip: Prominent amber warning for lineage_only; calm collapsible detail for queryable */}
                {detailData.query_policy === 'lineage_only' ? (
                  <div
                    data-testid="zone-b-policy-banner"
                    className="rounded-[10px] bg-[var(--warm)] px-3.5 py-2.5 text-[12.5px]"
                  >
                    <div className="font-medium text-[var(--warning)]">
                      仅限查看血缘，不可用于 SQL 选表、维值探测与个人取样
                    </div>
                    <div className="mt-1 text-[12px] text-[var(--sub)]">
                      策略依据：{detailData.policy_reason}
                    </div>
                    {(detailData.policy_evidence ?? []).length > 0 && (
                      <div className="mt-0.5 font-mono text-[11px] text-[var(--muted)]">
                        证据链：{(detailData.policy_evidence ?? []).join(' · ')}
                      </div>
                    )}
                  </div>
                ) : (
                  <details
                    data-testid="zone-b-policy-banner"
                    className="group rounded-[10px] bg-[var(--tint2)] px-3.5 py-2 text-[12px]"
                  >
                    <summary className="flex cursor-pointer list-none items-center justify-between gap-2 text-[var(--sub)] [&::-webkit-details-marker]:hidden">
                      <span className="truncate">
                        可查询表 · 批次 <span className="font-mono">{detailData.batch_id}</span>
                      </span>
                      <span className="inline-flex shrink-0 items-center gap-1 text-[11.5px] font-medium text-[var(--accent)]">
                        <span>策略与快照详情</span>
                        <ChevronRight className="h-3.5 w-3.5 transition-transform group-open:rotate-90" />
                      </span>
                    </summary>
                    <div className="mt-2 space-y-1 border-t border-[var(--line)] pt-2 text-[11.5px] text-[var(--muted)]">
                      <div>策略依据：{detailData.policy_reason}</div>
                      <div className="font-mono">
                        证据链：{(detailData.policy_evidence ?? []).join(' · ') || '—'} · b1_sha=
                        {detailData.b1_sha256.slice(0, 12)}…
                      </div>
                    </div>
                  </details>
                )}

                {/* Segmented Tabs */}
                <div className="wb-segment text-[13px]" role="group" aria-label="数据表视图">
                  <button
                    type="button"
                    aria-pressed={activeTab === 'schema'}
                    data-testid="tab-zone-b-schema"
                    onClick={() => switchTab('schema')}
                    className="wb-segment-btn"
                  >
                    字段结构 ({(detailData.columns ?? []).length})
                  </button>
                  <button
                    type="button"
                    aria-pressed={activeTab === 'lineage'}
                    data-testid="tab-zone-b-lineage"
                    onClick={() => switchTab('lineage')}
                    className="wb-segment-btn inline-flex items-center gap-1.5"
                  >
                    <GitBranch className="h-3.5 w-3.5" />
                    <span>任务与血缘</span>
                  </button>
                  <button
                    type="button"
                    aria-pressed={activeTab === 'sample'}
                    data-testid="tab-zone-b-sample"
                    onClick={() => switchTab('sample')}
                    className="wb-segment-btn"
                  >
                    个人取样
                  </button>
                </div>

                {activeTab === 'schema' ? (
                  <div className="space-y-4">
                    {!detailData.columns?.length && (
                      <p role="status" className="text-[13px] text-[var(--muted)]">
                        当前快照缺少字段信息，无法追溯字段或取样。
                      </p>
                    )}

                    {/* Clean Horizontal Schema Table — zero mid-word wrapping */}
                    <div
                      tabIndex={0}
                      role="region"
                      aria-label="字段结构"
                      className="overflow-x-auto rounded-[10px] border border-[var(--line)] bg-[var(--sheet)]"
                    >
                      <table
                        data-testid="zone-b-columns-table"
                        className="w-full border-collapse text-left text-[13px]"
                      >
                        <thead className="border-b border-[var(--line)] bg-[var(--rail)] text-[12px] font-medium text-[var(--sub)]">
                          <tr>
                            <th className="w-12 whitespace-nowrap px-3 py-2.5 text-center">序号</th>
                            <th className="whitespace-nowrap px-3 py-2.5">列名</th>
                            <th className="whitespace-nowrap px-3 py-2.5">类型</th>
                            <th className="whitespace-nowrap px-3 py-2.5">分区</th>
                            <th className="min-w-[160px] px-3 py-2.5">字段注释</th>
                            <th className="whitespace-nowrap px-3 py-2.5 text-right">血缘</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-[var(--line)]">
                          {(detailData.columns ?? []).map((col) => (
                            <tr
                              key={col.column_name}
                              className="transition-colors hover:bg-[var(--tint2)]/60"
                            >
                              <td className="whitespace-nowrap px-3 py-2.5 text-center font-mono text-[12px] tabular-nums text-[var(--muted)]">
                                {col.seq_no !== null && col.seq_no !== undefined
                                  ? col.seq_no
                                  : '未知'}
                              </td>
                              <td className="whitespace-nowrap px-3 py-2.5 font-mono text-[12.5px] font-medium text-[var(--ink)]">
                                {col.column_name}
                              </td>
                              <td className="whitespace-nowrap px-3 py-2.5 font-mono text-[12px] text-[var(--sub)]">
                                {col.data_type}
                              </td>
                              <td className="whitespace-nowrap px-3 py-2.5">
                                {renderPartitionCell(col.partition_status)}
                              </td>
                              <td className="px-3 py-2.5 text-[12.5px] leading-relaxed text-[var(--sub)]">
                                {col.comment || '—'}
                              </td>
                              <td className="whitespace-nowrap px-3 py-2 text-right">
                                <button
                                  type="button"
                                  ref={col.column_name === selectedColumn ? trace : undefined}
                                  aria-label={`查上游 · ${col.column_name}`}
                                  data-testid={`btn-trace-col-${col.column_name}`}
                                  onClick={() => {
                                    invalidateJump();
                                    setControls({ ...defaultControls, direction: 'upstream' });
                                    setSelectedColumn(col.column_name);
                                    setActiveTab('lineage');
                                  }}
                                  className="inline-flex items-center gap-1 whitespace-nowrap rounded-md px-2 py-1 text-[12px] font-medium text-[var(--accent)] transition-colors hover:bg-[var(--tint)]"
                                >
                                  <GitBranch className="h-3.5 w-3.5 shrink-0" />
                                  <span>查上游</span>
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>

                    {(detailData.field_diffs ?? []).length > 0 && (
                      <div
                        data-testid="zone-b-field-diffs"
                        className="space-y-1.5 rounded-[10px] border border-[var(--line)] bg-[var(--sheet)] p-3.5 text-[12.5px]"
                      >
                        <div className="font-semibold text-[var(--ink)]">
                          字段变化（相对上一成功批次）
                        </div>
                        <div className="space-y-1 font-mono text-[11.5px] text-[var(--sub)]">
                          {(detailData.field_diffs ?? []).map((d, idx) => (
                            <div key={idx}>
                              [{String(d.diff_kind)}] {String(d.column_name)}: before=
                              {JSON.stringify(d.before)} → after={JSON.stringify(d.after)}
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {(detailData.diagnostics ?? []).length > 0 && (
                      <div
                        data-testid="zone-b-diagnostics"
                        className="space-y-1.5 rounded-[10px] bg-[var(--warm)] p-3.5 text-[12.5px]"
                      >
                        <div className="flex items-center gap-1.5 font-semibold text-[var(--warning)]">
                          <AlertTriangle className="h-4 w-4 shrink-0" />
                          <span>解析与序号诊断 ({(detailData.diagnostics ?? []).length})</span>
                        </div>
                        <ul className="space-y-1 font-mono text-[11.5px] text-[var(--sub)]">
                          {(detailData.diagnostics ?? []).map((diag, idx) => (
                            <li key={idx}>
                              [{String(diag.code)}] {String(diag.message)}
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}

                    <div
                      data-testid="zone-b-cross-candidates"
                      className="rounded-[10px] bg-[var(--tint2)] px-4 py-3 text-[12.5px]"
                    >
                      <span className="font-medium text-[var(--ink)]">跨表候选关联</span>
                      <span className="ml-2 text-[var(--sub)]">
                        共 {(detailData.cross_table_candidates ?? []).length} 项候选，需人工核对关联键和粒度（加工血缘与样本交集均不能证明关联键唯一）。
                      </span>
                    </div>

                    <details className="group rounded-[10px] border border-[var(--line)] bg-[var(--sheet)]">
                      <summary className="flex cursor-pointer list-none flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-[12px] text-[var(--sub)] [&::-webkit-details-marker]:hidden">
                        <span className="inline-flex items-center gap-1.5 font-mono">
                          <FileCode2 className="h-3.5 w-3.5 text-[var(--muted)]" />
                          <span>{detailData.b1_file_path}</span>
                        </span>
                        <span className="inline-flex items-center gap-2 text-[11.5px]">
                          <span className="font-mono text-[var(--muted)]">
                            core={detailData.schema_core_hash.slice(0, 10)}…
                          </span>
                          <span className="inline-flex items-center gap-0.5 font-medium text-[var(--accent)]">
                            <span>B1 快照 YAML</span>
                            <ChevronRight className="h-3.5 w-3.5 transition-transform group-open:rotate-90" />
                          </span>
                        </span>
                      </summary>
                      <pre
                        data-testid="zone-b-b1-yaml"
                        className="max-h-64 overflow-auto whitespace-pre-wrap border-t border-[var(--line)] bg-[var(--rail)] px-4 py-3 font-mono text-[11.5px] leading-[1.65] text-[var(--ink)]"
                      >
                        {detailData.b1_ossie_yaml}
                      </pre>
                    </details>
                  </div>
                ) : activeTab === 'lineage' ? (
                  <ZoneBLineagePanel
                    key={`${project.project_id}::${detailData.table_fqn}::${detailData.batch_id}`}
                    projectId={project.project_id}
                    tableFqn={detailData.table_fqn}
                    batchId={detailData.batch_id}
                    columns={detailData.columns ?? []}
                    selectedColumn={selectedColumn}
                    controls={controls}
                    onControls={next => { invalidateJump(); setControls(next); }}
                    onSelectColumn={column => {
                      invalidateJump();
                      if (column) setControls({ ...controls, direction: 'upstream' });
                      setSelectedColumn(column);
                    }}
                    onJumpToTable={jumpToTable}
                    onInvalidate={invalidateJump}
                    onGraphReady={restoreGraph}
                    onDenied={denyWarehouse}
                  />
                ) : (
                  <div data-testid="zone-b-sample-tab" className="text-[13px]">
                    {detailData.query_policy !== 'queryable' ? (
                      <p className="rounded-[10px] bg-[var(--warm)] px-4 py-3 text-[var(--warning)]">
                        当前表策略为 {detailData.query_policy}，禁止个人取样。
                      </p>
                    ) : !detailData.columns?.length ? (
                      <p className="text-[var(--muted)]">缺少字段信息，无法取样。</p>
                    ) : !canSample || project.status !== 'active' ? (
                      <p className="rounded-[10px] bg-[var(--tint2)] px-4 py-3 text-[var(--sub)]">
                        个人取样需要当前项目的知识资产和问数权限。
                      </p>
                    ) : (
                      <ZoneBSamplePanel
                        key={JSON.stringify([project.project_id, detailData.table_fqn, detailData.batch_id])}
                        detail={detailData}
                        onUnauthorized={onUnauthorized}
                      />
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
