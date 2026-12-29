import { WorkbenchTabs } from './WorkbenchTabs';
import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { Notice } from './ui/Notice';
import { Toolbar } from './ui/Toolbar';
import { EmptyState } from './ui/EmptyState';
import { SplitPane } from './ui/SplitPane';
import { TableContainer } from './ui/TableContainer';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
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
  fetchGrainDeclarations,
  fetchZoneBCatalogTree,
  fetchZoneBTableDetail,
  isValidGrainPage,
  type GrainDeclarationItem,
  type TableAlignment,
  type ZoneBCatalogTreeData,
  type ZoneBTableDetailData,
} from '../lib/warehouseApi';
import { RequestStateView, toErrorState, type ErrorBannerState } from './RequestStateView';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge } from './ui/StatusBadge';
import { validateGrainColumns, ZoneBGrainPanel } from './ZoneBGrainPanel';
import { ZoneBSamplePanel } from './ZoneBSamplePanel';
import { ZoneBDiagnostics, ZoneBLineagePanel, type LineageControls } from './ZoneBLineagePanel';

interface LineageStep {
  tableFqn: string;
  column: string | null;
  tab: 'lineage';
  controls: LineageControls;
  focus: string;
  scroll: Array<{ element: HTMLElement; top: number; left: number }>;
}
const defaultControls: LineageControls = { direction: 'both', hops: 2 };


const riskLabels = new Map([
  ['b1_missing_column', 'B1 缺列'],
  ['b1_type_drift', 'B1 类型漂移'],
  ['grain_proof', 'D2 粒度失效'],
  ['join_proof', 'JOIN 证明失效'],
]);

function coverageSummary({ declared_coverage, live_risk_codes }: TableAlignment) {
  const coverage = declared_coverage === true ? '已沉淀' : declared_coverage === false ? '未沉淀' : '未知';
  const risk = live_risk_codes == null ? '未知' : live_risk_codes.length === 0 ? '无风险'
    : live_risk_codes.map(code => riskLabels.get(code) ?? code).join('、');
  return `C 区覆盖 · ${coverage}　实时风险 · ${risk}`;
}

interface ZoneBWarehousePanelProps {
  project: ProjectItem;
  canSample?: boolean;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

// Different (catalog, database) pairs may have the same dotted display name.
function databaseId(catalog: string, database: string) {
  return JSON.stringify([catalog, database]);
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

function ManualGrainBadge({ detail }: { detail: ZoneBTableDetailData }) {
  const guard = useRef(new RequestGenerationGuard());
  const [row, setRow] = useState<GrainDeclarationItem>();
  const [grainLoadError, setGrainLoadError] = useState<string | null>(null);
  const [retrySeq, setRetrySeq] = useState(0);

  useEffect(() => {
    const current = guard.current;
    const { generation, signal } = current.next();
    setRow(undefined);
    setGrainLoadError(null);
    void (async () => {
      for (let page = 1; ; page += 1) {
        const res = await fetchGrainDeclarations(
          detail.project_id,
          { database: detail.database_name, table_name: detail.table_name, page, page_size: 200 },
          signal,
        );
        if (!current.isCurrent(generation) || res.aborted) return;
        if (!res.ok || !isValidGrainPage(res.data)) {
          const reqSuffix = res.requestId ? ` · request_id: ${res.requestId}` : '';
          setGrainLoadError(
            res.ok
              ? `人工粒度加载失败（响应异常）${reqSuffix}`
              : `人工粒度加载失败（${res.code || `HTTP ${res.httpStatus}`}）${reqSuffix}`,
          );
          return;
        }
        const match = res.data.items.find(item => item.table_fqn === detail.table_fqn);
        if (match) {
          if (match.batch_id === detail.batch_id && match.schema_core_hash === detail.schema_core_hash) {
            setRow(match);
          }
          return;
        }
        if (page >= res.data.total_pages) return;
      }
    })();
    return () => current.abort();
  }, [detail, retrySeq]);

  if (grainLoadError) {
    return (
      <span data-testid="grain-load-error" className="inline-flex flex-wrap items-center gap-1.5">
        <span>人工粒度状态待核对</span>
        <span className="text-[var(--danger)]">· {grainLoadError}</span>
        <Button
          size="sm"
          variant="ghost"
          className="text-[var(--accent)]"
          onClick={() => setRetrySeq(seq => seq + 1)}
        >
          重试加载粒度
        </Button>
      </span>
    );
  }

  switch (row?.state) {
    case 'CONFIRMED': {
      const columns = row.columns.map(name => name.trim());
      if (validateGrainColumns(columns).ok) {
        return <span>已确认人工粒度 · <code>{columns.join(', ')}</code></span>;
      }
      break;
    }
    case 'UNCONFIRMED': return <span>人工粒度待确认</span>;
    case 'REVOKED': return <span>人工粒度已撤销</span>;
    case 'INVALID': return <span>人工粒度已损坏</span>;
  }
  return <span>人工粒度状态待核对</span>;
}

export function ZoneBWarehousePanel(props: ZoneBWarehousePanelProps) {
  return <Warehouse key={JSON.stringify([props.project.project_id, props.project.type])} {...props} />;
}

function Warehouse({ project, canSample, onUnauthorized }: ZoneBWarehousePanelProps) {
  const [grainView, setGrainView] = useState<'all' | 'table' | null>(null);
  const [grainWriting, setGrainWriting] = useState(false);
  const [grainDirty, setGrainDirty] = useState(false);
  const grainReturnTarget = useRef<'all' | 'table' | null>(null);
  const grainAllBtnRef = useRef<HTMLButtonElement>(null);
  const grainTableBtnRef = useRef<HTMLButtonElement>(null);
  const catalogScrollRef = useRef<HTMLDivElement>(null);
  const catalogScrollTop = useRef(0);
  const treeGuardRef = useRef(new RequestGenerationGuard());
  const detailGuardRef = useRef(new RequestGenerationGuard());

  const [searchText, setSearchText] = useState<string>('');
  const [policyFilter, setPolicyFilter] = useState<string>('');
  const [treeData, setTreeData] = useState<ZoneBCatalogTreeData | null>(null);
  const [treeLoading, setTreeLoading] = useState<boolean>(true);
  const [treeError, setTreeError] = useState<ErrorBannerState | null>(null);

  // New branches open by default. Search preserves collapsed branches until an explicit toggle-all.
  const [collapsed, setCollapsed] = useState(() => new Set<string>());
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
    setCollapsed(new Set());
    setActiveTab('schema');
    setDetailError(null);
    setShowDetail(false);
    setDetailLoading(false);
    setTreeLoading(false);
    setCopyStatus(null);
    setGrainWriting(false);
    setGrainDirty(false);
    setGrainView(null);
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
      let firstFqn: string | null = null;
      let stillPresent = false;
      const identities = new Set<string>();
      for (const cat of res.data.catalogs ?? []) {
        for (const db of cat.databases ?? []) {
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

  function switchTab(tab: string) {
    if (tab !== 'schema' && tab !== 'lineage' && tab !== 'sample') return false;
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
    return <Notice tone="warning" role="alert" data-testid="knowledge-only-restricted">纯知识项目不提供数仓目录</Notice>;
  }

  useEffect(() => {
    if (
      grainView !== null ||
      treeLoading ||
      (grainReturnTarget.current === 'table' && detailLoading) ||
      !grainReturnTarget.current
    ) {
      return;
    }
    const target = grainReturnTarget.current;
    grainReturnTarget.current = null;
    if (catalogScrollRef.current) {
      catalogScrollRef.current.scrollTop = catalogScrollTop.current;
    }
    const btn = target === 'table' ? grainTableBtnRef.current : grainAllBtnRef.current;
    btn?.focus({ preventScroll: true });
  }, [grainView, treeLoading, detailLoading]);

  if (grainView) {
    return (
      <section className="min-w-0 space-y-4 [overflow-wrap:anywhere]">
        <PageHeader title="粒度管理" subtitle={`${project.name} · 数仓与血缘`} actions={
          <Button
            disabled={grainWriting}
            onClick={() => {
              if (grainWriting) return;
              if (
                grainDirty &&
                !window.confirm('当前有未提交的粒度草稿，确认放弃并返回数仓目录吗？')
              ) {
                return;
              }
              grainReturnTarget.current = grainView;
              setGrainDirty(false);
              setGrainView(null);
              if (!treeData || !detailData) void loadTree(project.project_id, searchText, policyFilter);
            }}
          >
            {grainWriting ? '提交中，请稍候…' : '返回数仓目录'}
          </Button>
        } />
        <ZoneBGrainPanel
          project={project}
          target={grainView === 'table' ? detailData : null}
          onUnauthorized={onUnauthorized}
          onDenied={denyWarehouse}
          onWritingChange={setGrainWriting}
          onDirtyChange={setGrainDirty}
        />
      </section>
    );
  }

  function openGrain(view: 'all' | 'table') {
    catalogScrollTop.current = catalogScrollRef.current?.scrollTop ?? 0;
    invalidateJump();
    setGrainView(view);
  }

  if (treeError?.kind === 'forbidden') return <RequestStateView state={treeError} />;

  const catalogs = treeData?.catalogs ?? [];
  const allCatalogNodesExpanded = catalogs.length > 0 && (!collapsed.size || catalogs.every(cat =>
    !collapsed.has(`catalog:${cat.catalog_name}`) &&
    (cat.databases ?? []).every(db => !collapsed.has(databaseId(cat.catalog_name, db.database_name))),
  ));

  function handleToggleAllCatalogs() {
    const next = new Set<string>();
    if (allCatalogNodesExpanded) {
      for (const cat of catalogs) {
        next.add(`catalog:${cat.catalog_name}`);
        for (const db of cat.databases ?? []) next.add(databaseId(cat.catalog_name, db.database_name));
      }
    }
    setCollapsed(next);
  }

  function renderBranch(id: string, open: boolean, label: string, count: number) {
    const catalog = id.startsWith('catalog:');
    const Chevron = open ? ChevronDown : ChevronRight;
    const Icon = catalog ? Database : open ? FolderOpen : Folder;
    const toggle = () => setCollapsed(prev => {
      const next = new Set(prev);
      if (open) next.add(id);
      else next.delete(id);
      return next;
    });
    return (
      <Button variant="ghost" size="sm" title={`${catalog ? 'Catalog' : 'Database'} · ${label}`}
        aria-expanded={open} onClick={toggle}
        className={`w-full px-1 text-left ${catalog ? 'bg-[var(--tint2)] font-semibold' : ''}`}>
        <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center text-[var(--muted)]">
          <Chevron className="h-3.5 w-3.5" />
        </span>
        <Icon aria-hidden size={16} className="shrink-0 text-[var(--accent)]" />
        <span className="min-w-0 flex-1 truncate text-[var(--ink)]">{label}</span>
        <span className="shrink-0 pl-1 text-[12px] tabular-nums text-[var(--muted)]">{count}</span>
      </Button>
    );
  }

  return (
    <section
      data-testid="zone-b-warehouse-panel"
      className="min-w-0 space-y-4 [overflow-wrap:anywhere]"
    >
      <PageHeader
        title="数仓与血缘"
        badge={<StatusBadge tone="neutral" icon={<Lock size={14} aria-hidden />}>B 区只读快照</StatusBadge>}
        subtitle={`${project.name} · Catalog → Database → Table`}
        actions={
          <div className="flex flex-wrap gap-2">
            <Button ref={grainAllBtnRef} disabled={treeLoading} onClick={() => openGrain('all')}>
              粒度管理
            </Button>
            <Button
              data-testid="btn-refresh-zone-b"
              onClick={() => void loadTree(project.project_id, searchText, policyFilter)}
            >
              <RefreshCw className="h-3.5 w-3.5" />
              <span>刷新目录</span>
            </Button>
          </div>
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
        <SplitPane mobileShowDetail={showDetail} className="min-[721px]:max-h-[max(28rem,calc(100dvh-180px))]" master={
          <Panel title="数据目录" padded={false} data-testid="zone-b-catalog-tree" className="space-y-3 p-3">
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
                  className="w-full wb-field min-h-9 pl-9 pr-3 text-[13px]"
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
                className="w-full wb-field min-h-9 text-[13px]"
              >
                <option value="">全部策略 ({treeData?.total_tables ?? 0})</option>
                <option value="queryable">可查询 ({treeData?.queryable_count ?? 0})</option>
                <option value="lineage_only">仅看血缘 ({treeData?.lineage_only_count ?? 0})</option>
              </select>
            </div>

            <div className="space-y-1">
              <Toolbar className="text-[13px] text-[var(--sub)]" actions={catalogs.length > 0 && (
                <Button size="sm" variant="ghost" onClick={handleToggleAllCatalogs}>
                  {allCatalogNodesExpanded ? '收起全部' : '展开全部'}
                </Button>
              )}>
                <span>数据表 · {treeData ? treeData.total_tables : '…'}</span>
              </Toolbar>
              {treeData?.batch_id && (
                <p
                  title={`目录批次 · ${treeData.batch_id}（取样另验生效发布）`}
                  className="truncate px-1 font-mono text-[12px] text-[var(--muted)]"
                >
                  目录批次 · {treeData.batch_id}
                </p>
              )}
            </div>

            <div
              ref={catalogScrollRef}
              aria-label="数仓目录" role="region" aria-busy={treeLoading}
              className="max-h-[calc(100dvh-420px)] min-h-[180px] space-y-2 overflow-y-auto p-1"
            >
              {treeLoading ? (
                <div className="px-2 py-6 text-center text-[13px] text-[var(--muted)]">
                  正在加载数仓表目录…
                </div>
              ) : catalogs.length === 0 ? (
                <div
                  data-testid="zone-b-catalog-empty"
                  className="rounded-lg border border-dashed border-[var(--line)] p-4 text-[13px] leading-relaxed text-[var(--muted)]"
                >
                  {searchText.trim() || policyFilter
                    ? <EmptyState title="没有匹配的数据表" description="请调整搜索词或查询策略。" />
                    : '暂无已验证的 B 区表快照，请先在「构建与同步 / DTB 定时拉取」触发一次成功同步。'}
                </div>
              ) : (
                catalogs.map((cat) => {
                  const catId = `catalog:${cat.catalog_name}`;
                  const catOpen = !collapsed.has(catId);
                  return (
                    <div key={cat.catalog_name} data-testid={`zone-b-catalog-${cat.catalog_name}`}>
                      {renderBranch(catId, catOpen, cat.catalog_name, cat.table_count)}
                      {catOpen && (
                        <div className="my-0.5 ml-[13px] space-y-0.5 border-l border-[var(--line)] pl-[8px]">
                          {(cat.databases ?? []).map((db) => {
                            const dbKey = `${cat.catalog_name}.${db.database_name}`;
                            const dbId = databaseId(cat.catalog_name, db.database_name);
                            const dbOpen = !collapsed.has(dbId);
                            return (
                              <div key={dbKey} data-testid={`zone-b-db-${dbKey}`}>
                                {renderBranch(dbId, dbOpen, db.database_name, db.table_count)}
                                {dbOpen && (
                                  <div className="my-0.5 ml-[13px] space-y-0.5 border-l border-[var(--line)] pl-[8px]">
                                    {(db.tables ?? []).map((tbl) => {
                                      const active = tbl.table_fqn === selectedFqn;
                                      const policy = `${tbl.table_layer || '分层未知'} · ${tbl.query_policy} · 粒度 ${tbl.grain_status || '待核对'}`;
                                      const coverage = coverageSummary(tbl);
                                      return (
                                        <Button
                                          variant="ghost" size="sm"
                                          key={tbl.table_fqn}
                                          data-testid={`zone-b-table-${tbl.table_fqn}`}
                                          aria-label={tbl.table_fqn}
                                          aria-description={`${policy} · ${coverage}`}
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
                                          <span className="min-w-0 flex-1 space-y-0.5 whitespace-normal [overflow-wrap:anywhere]">
                                            <span className="block truncate font-mono text-[13px]">{tbl.table_name}</span>
                                            <span className={`block text-xs ${tbl.query_policy === 'queryable' ? 'text-[var(--sub)]' : 'text-[var(--warning)]'}`}>
                                              {policy}
                                            </span>
                                            <span className="block text-xs text-[var(--sub)]">{coverage}</span>
                                          </span>
                                          {tbl.unknown_seq_count > 0 ? (
                                            <span
                                              title={`${tbl.unknown_seq_count} 列分区/序号未知`}
                                              className="shrink-0 text-[12px] font-medium text-[var(--warning)]"
                                            >
                                              待核
                                            </span>
                                          ) : null}
                                        </Button>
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
          </Panel>
        } detail={
          <div
            data-testid="zone-b-table-detail"
            ref={detailPane}
            tabIndex={-1}
            className="min-w-0 p-1"
          >
            <div className="mb-3 flex flex-wrap items-center gap-2 empty:hidden">
              <Button
                size="sm" className="min-[721px]:hidden"
                onClick={() => {
                  invalidateJump();
                  resetTrail();
                  setShowDetail(false);
                }}
              >
                返回目录
              </Button>
              {steps.length > 0 && batchId && (
                <Button variant="ghost" size="sm"
                  onClick={() => {
                    const back = steps.at(-1)!;
                    void loadDetail(back.tableFqn, batchId, { column: back.column, back });
                  }}
                >
                  <ArrowLeft aria-hidden="true" className="h-3.5 w-3.5" />
                  <span>返回上一步血缘</span>
                </Button>
              )}
            </div>

            {jumpError && (
              <Notice tone="danger" className="mb-3">{jumpError}</Notice>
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
              <EmptyState title="请选择数据表" description="从目录中选择一张表查看字段结构、上下游血缘与个人取样。" />
            ) : (
              <div className="space-y-4 pb-8 [overflow-wrap:anywhere]">
                <Panel variant="section" className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[12px] text-[var(--sub)]">批次 <code>{detailData.batch_id}</code></span>
                      <StatusBadge tone="neutral">{detailData.table_layer || '分层未知'}</StatusBadge>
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
                      <Button
                        data-testid="btn-copy-table-fqn"
                        onClick={() => void handleCopyFqn()}
                        size="sm"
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
                      </Button>
                      {copyStatus === 'manual' && (
                        <span role="status" className="text-[12px] text-[var(--sub)]">
                          请手动复制所选表名
                        </span>
                      )}
                    </div>
                  </div>

                  <h2
                    key={detailData.table_fqn}
                    ref={heading}
                    data-testid="zone-b-detail-fqn"
                    className="font-mono text-[20px] leading-[30px] font-semibold tracking-tight text-[var(--ink)]"
                  >
                    {detailData.table_fqn}
                  </h2>

                  <p data-testid="zone-b-detail-coverage" className="text-[13px] font-medium">
                    {coverageSummary(detailData)}
                  </p>
                  <div className="flex flex-wrap items-center gap-2 text-[13px] text-[var(--sub)]">
                    {detailData.grain_candidates?.length ? (
                      <span>B1 原生粒度（只读不可覆盖） · <code>{detailData.grain_candidates.join(', ')}</code></span>
                    ) : detailData.grain_status ? (
                      <span>粒度状态 · {detailData.grain_status}</span>
                    ) : <ManualGrainBadge key={detailData.table_fqn} detail={detailData} />}
                    <Button ref={grainTableBtnRef} variant="ghost" size="sm" className="text-[var(--accent)]" onClick={() => openGrain('table')}>
                      查看本表粒度
                    </Button>
                  </div>
                  <p className="text-[13px] text-[var(--sub)]">
                    <span>{detailData.table_comment || '暂无表注释'}</span>
                    <span className="text-[var(--muted)]">
                      {' '}
                      · {(detailData.columns ?? []).length} 列 ·{' '}
                      {(detailData.partition_columns ?? []).length} 分区
                      {detailData.output_task_id ? ` · 产出任务 ${detailData.output_task_id}` : ''}
                    </span>
                  </p>
                </Panel>

                {detailData.query_policy !== 'queryable' ? (
                  <Notice tone="warning" data-testid="zone-b-policy-banner">
                    <div className="font-medium text-[var(--warning)]">
                      仅限查看血缘，不可用于 SQL 选表、维值探测与个人取样
                    </div>
                    <div className="mt-1 text-[12px] text-[var(--sub)]">
                      策略依据：{detailData.policy_reason}
                    </div>
                    {(detailData.policy_evidence ?? []).length > 0 && (
                      <div className="mt-0.5 font-mono text-[12px] text-[var(--muted)]">
                        证据链：{(detailData.policy_evidence ?? []).join(' · ')}
                      </div>
                    )}
                  </Notice>
                ) : (
                  <details
                    data-testid="zone-b-policy-banner"
                    className="group rounded-xl bg-[var(--tint2)] px-3.5 py-2 text-[12px]"
                  >
                    <summary className="flex cursor-pointer list-none items-center justify-between gap-2 text-[var(--sub)] [&::-webkit-details-marker]:hidden">
                      <span className="truncate">
                        物理策略允许查询，业务取数仍需已审 C 区绑定与实时校验
                      </span>
                      <span className="inline-flex shrink-0 items-center gap-1 text-[12px] font-medium text-[var(--accent)]">
                        <span>策略与快照详情</span>
                        <ChevronRight className="h-3.5 w-3.5 transition-transform group-open:rotate-90" />
                      </span>
                    </summary>
                    <div className="mt-2 space-y-1 border-t border-[var(--line)] pt-2 text-[12px] text-[var(--muted)]">
                      <div>策略依据：{detailData.policy_reason}</div>
                      <div className="font-mono">
                        证据链：{(detailData.policy_evidence ?? []).join(' · ') || '—'} · b1_sha=
                        {detailData.b1_sha256.slice(0, 12)}…
                      </div>
                    </div>
                  </details>
                )}

                <WorkbenchTabs label="数据表视图" testPrefix="tab-zone-b-" active={activeTab} select={switchTab}
                  tabs={{ schema: `字段结构 (${detailData.columns?.length ?? 0})`, lineage: '任务与血缘', sample: '个人取样' }}>

                {activeTab === 'schema' ? (
                  <div className="space-y-4">
                    {!detailData.columns?.length && (
                      <Notice tone="warning">当前快照缺少字段信息，无法追溯字段或取样。</Notice>
                    )}

                    <TableContainer stickyHeader aria-label="字段结构" className="max-h-[55dvh] scroll-pt-12">
                      <table data-testid="zone-b-columns-table" aria-label="字段结构">
                        <thead className="whitespace-nowrap">
                          <tr>
                            <th scope="col" className="w-12 text-center">序号</th>
                            <th scope="col">列名</th>
                            <th scope="col">类型</th>
                            <th scope="col">分区</th>
                            <th scope="col" className="min-w-[160px]">字段注释</th>
                            <th scope="col" className="text-right">血缘</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(detailData.columns ?? []).map((col) => (
                            <tr key={col.column_name}>
                              <td className="whitespace-nowrap px-3 py-2.5 text-center font-mono text-[12px] tabular-nums text-[var(--muted)]">
                                {col.seq_no !== null && col.seq_no !== undefined
                                  ? col.seq_no
                                  : '未知'}
                              </td>
                              <td className="whitespace-nowrap px-3 py-2.5 font-mono text-[13px] font-medium text-[var(--ink)]">
                                {col.column_name}
                              </td>
                              <td className="whitespace-nowrap px-3 py-2.5 font-mono text-[12px] text-[var(--sub)]">
                                {col.data_type}
                              </td>
                              <td className="whitespace-nowrap px-3 py-2.5">
                                {renderPartitionCell(col.partition_status)}
                              </td>
                              <td className="px-3 py-2.5 text-[13px] leading-relaxed text-[var(--sub)]">
                                {col.comment || '—'}
                              </td>
                              <td className="whitespace-nowrap px-3 py-2 text-right">
                                <Button
                                  ref={col.column_name === selectedColumn ? trace : undefined}
                                  aria-label={`查上游 · ${col.column_name}`}
                                  data-testid={`btn-trace-col-${col.column_name}`}
                                  onClick={() => {
                                    invalidateJump();
                                    setControls({ ...defaultControls, direction: 'upstream' });
                                    setSelectedColumn(col.column_name);
                                    setActiveTab('lineage');
                                  }}
                                  variant="ghost" size="sm" className="text-[var(--accent)]"
                                >
                                  <GitBranch className="h-3.5 w-3.5 shrink-0" />
                                  <span>查上游</span>
                                </Button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </TableContainer>

                    <ZoneBDiagnostics items={detailData.diagnostics} />

                    <Panel variant="subtle" title="跨表候选关联" data-testid="zone-b-cross-candidates">
                      <p className="text-[13px] text-[var(--sub)]">
                        共 {(detailData.cross_table_candidates ?? []).length} 项候选，需人工核对关联键和粒度（加工血缘与样本交集均不能证明关联键唯一）。
                      </p>
                    </Panel>

                    <details className="group rounded-xl border border-[var(--line)] bg-[var(--sheet)]">
                      <summary className="flex cursor-pointer list-none flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-[12px] text-[var(--sub)] [&::-webkit-details-marker]:hidden">
                        <span className="inline-flex items-center gap-1.5 font-mono">
                          <FileCode2 className="h-3.5 w-3.5 text-[var(--muted)]" />
                          <span>{detailData.b1_file_path}</span>
                        </span>
                        <span className="inline-flex items-center gap-2 text-[12px]">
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
                        className="max-h-64 overflow-auto whitespace-pre-wrap border-t border-[var(--line)] bg-[var(--rail)] px-4 py-3 font-mono text-[12px] leading-[1.65] text-[var(--ink)]"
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
                      <Notice tone="warning">当前表策略为 {detailData.query_policy}，禁止个人取样。</Notice>
                    ) : !detailData.columns?.length ? (
                      <Notice tone="warning">缺少字段信息，无法取样。</Notice>
                    ) : !canSample || project.status !== 'active' ? (
                      <Notice>个人取样需要当前项目的知识资产和问数权限。</Notice>
                    ) : (
                      <ZoneBSamplePanel
                        key={JSON.stringify([project.project_id, detailData.table_fqn, detailData.batch_id])}
                        detail={detailData}
                        onUnauthorized={onUnauthorized}
                      />
                    )}
                  </div>
                )}
                </WorkbenchTabs>
              </div>
            )}
          </div>
        } />
      )}
    </section>
  );
}
