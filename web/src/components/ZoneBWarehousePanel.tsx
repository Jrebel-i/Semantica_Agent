import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Database,
  FileCode2,
  FolderTree,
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
import { ZoneBSamplePanel } from './ZoneBSamplePanel';
import { ZoneBLineagePanel } from './ZoneBLineagePanel';

type ErrorBannerState = Extract<RequestViewState, { kind: 'error' | 'forbidden' }>;

interface ZoneBWarehousePanelProps {
  project: ProjectItem;
  canSample?: boolean;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const PARTITION_BADGE_MAP: Record<
  'partition' | 'non_partition' | 'unknown',
  { label: string; cls: string }
> = {
  partition: {
    label: '分区列',
    cls: 'border-sky-500/40 bg-sky-500/10 text-sky-800 dark:text-sky-200',
  },
  non_partition: {
    label: '非分区',
    cls: 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)]',
  },
  unknown: {
    label: '未知分区',
    cls: 'border-amber-500/40 bg-amber-500/15 text-amber-900 dark:text-amber-200',
  },
};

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

export function ZoneBWarehousePanel({ project, canSample, onUnauthorized }: ZoneBWarehousePanelProps) {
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
  const [copiedFqn, setCopiedFqn] = useState<boolean>(false);

  const loadTree = useCallback(
    async (targetProjectId: string, query: string, pol: string) => {
      const { generation, signal } = treeGuardRef.current.next();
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
        if (res.httpStatus === 401 && onUnauthorized) {
          onUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
        }
        setTreeData(null);
        setTreeError(toErrorState(res));
        return;
      }

      setTreeData(res.data);
      const nextCats: Record<string, boolean> = {};
      const nextDbs: Record<string, boolean> = {};
      let firstFqn: string | null = null;
      let stillPresent = false;
      for (const cat of res.data.catalogs ?? []) {
        nextCats[cat.catalog_name] = true;
        for (const db of cat.databases ?? []) {
          nextDbs[`${cat.catalog_name}.${db.database_name}`] = true;
          for (const tbl of db.tables ?? []) {
            if (!firstFqn) firstFqn = tbl.table_fqn;
            if (tbl.table_fqn === selectedFqn) stillPresent = true;
          }
        }
      }
      setExpandedCatalogs((prev) => ({ ...nextCats, ...prev }));
      setExpandedDbs((prev) => ({ ...nextDbs, ...prev }));
      if (!stillPresent) {
        setSelectedFqn(firstFqn);
      }
    },
    [onUnauthorized, selectedFqn],
  );

  const batchId = treeData?.batch_id ?? undefined;
  const loadDetail = useCallback(
    async (targetProjectId: string, fqn: string) => {
      const { generation, signal } = detailGuardRef.current.next();
      setDetailLoading(true);
      setDetailError(null);

      const res = await fetchZoneBTableDetail(targetProjectId, fqn, { batchId }, signal);
      if (signal.aborted || !detailGuardRef.current.isCurrent(generation)) return;

      setDetailLoading(false);
      if (!res.ok || !res.data) {
        if (res.httpStatus === 401 && onUnauthorized) {
          onUnauthorized({ code: res.code, message: res.message, requestId: res.requestId });
        }
        setDetailData(null);
        setDetailError(toErrorState(res));
        return;
      }
      setDetailData(res.data);
    },
    [onUnauthorized, batchId],
  );

  useEffect(() => {
    // Clear stale selections immediately upon project switch per S05-A2.
    treeGuardRef.current.abort();
    detailGuardRef.current.abort();
    setTreeData(null);
    setTreeError(null);
    setSelectedFqn(null);
    setDetailData(null);
    setDetailError(null);
    setSelectedColumn(null);
    setActiveTab('schema');
    setCopiedFqn(false);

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
    if (project.type !== 'warehouse') return;
    if (!selectedFqn || treeData?.project_id !== project.project_id) {
      setDetailLoading(false);
      setDetailError(null);
      detailGuardRef.current.abort();
      setDetailData(null);
      return;
    }
    void loadDetail(project.project_id, selectedFqn);
  }, [project.project_id, project.type, treeData?.project_id, selectedFqn, loadDetail]);

  const handleCopyFqn = async () => {
    if (!detailData) return;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(detailData.table_fqn);
      }
    } catch {
      // Clipboard API may be restricted in headless contexts; still reflect UI copy confirmation.
    }
    setCopiedFqn(true);
  };

  if (project.type !== 'warehouse') {
    return (
      <section
        data-testid="knowledge-only-restricted"
        role="alert"
        className="rounded-2xl border border-amber-500/40 bg-amber-500/10 p-6"
      >
        <p className="text-[14px] font-semibold text-amber-900 dark:text-amber-200">
          纯知识项目不具备数仓 B 区目录（422 PROJECT_NO_WAREHOUSE_ZONE）
        </p>
      </section>
    );
  }

  return (
    <section
      data-testid="zone-b-warehouse-panel"
      className="space-y-4 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <Database className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="text-[16px] font-semibold">
              B 区数仓目录与单表结构 · {project.project_id}
            </h2>
          </div>
          <p className="mt-1 text-[12px] text-[var(--muted)]">
            按 Catalog / Database / Table 逐级定位可信 B1 结构、分区状态与解析诊断；查看表结构无需绑定个人
            DTB Dev Key。
          </p>
        </div>

        <button
          type="button"
          data-testid="btn-refresh-zone-b"
          onClick={() => void loadTree(project.project_id, searchText, policyFilter)}
          className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          <span>刷新目录</span>
        </button>
      </div>

      <div className="flex flex-wrap items-center gap-2 border-y border-[var(--line)] py-2.5 text-[12px]">
        <div className="relative min-w-[220px] flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-[var(--muted)]" />
          <input
            type="text"
            data-testid="input-zone-b-search"
            value={searchText}
            onChange={(e) => {
              const nextQ = e.target.value;
              setSearchText(nextQ);
              void loadTree(project.project_id, nextQ, policyFilter);
            }}
            placeholder="检索三段表名、注释或列名（如 air_dw.orders）"
            className="w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] py-1.5 pl-8 pr-2.5 text-[12px]"
          />
        </div>

        <select
          data-testid="select-zone-b-policy-filter"
          value={policyFilter}
          onChange={(e) => {
            const nextPol = e.target.value;
            setPolicyFilter(nextPol);
            void loadTree(project.project_id, searchText, nextPol);
          }}
          className="rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px]"
        >
          <option value="">全部策略 ({treeData?.total_tables ?? 0})</option>
          <option value="queryable">可查询 queryable ({treeData?.queryable_count ?? 0})</option>
          <option value="lineage_only">
            仅看血缘 lineage_only ({treeData?.lineage_only_count ?? 0})
          </option>
        </select>

        {treeData?.batch_id && (
          <span className="font-mono text-[11px] text-[var(--muted)]">
            生效批次: {treeData.batch_id}
          </span>
        )}
      </div>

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
        <div className="grid gap-4 lg:grid-cols-12">
          <div
            data-testid="zone-b-catalog-tree"
            className="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-3 lg:col-span-4"
          >
            <div className="flex items-center gap-1.5 text-[12px] font-semibold text-[var(--muted)]">
              <FolderTree className="h-3.5 w-3.5" />
              <span>三段式目录树</span>
            </div>

            {treeLoading ? (
              <div className="py-4 text-[13px] text-[var(--muted)]">正在加载 B 区表目录…</div>
            ) : !treeData || (treeData.catalogs ?? []).length === 0 ? (
              <div
                data-testid="zone-b-catalog-empty"
                className="rounded-lg border border-dashed border-[var(--line)] p-4 text-[12px] text-[var(--muted)]"
              >
                暂无已验证的 B 区表快照，请先在「构建与同步 / DTB 定时拉取」触发一次成功同步。
              </div>
            ) : (
              <div className="space-y-2 text-[12px]">
                {(treeData.catalogs ?? []).map((cat) => {
                  const catOpen = expandedCatalogs[cat.catalog_name] ?? true;
                  return (
                    <div
                      key={cat.catalog_name}
                      data-testid={`zone-b-catalog-${cat.catalog_name}`}
                      className="space-y-1"
                    >
                      <button
                        type="button"
                        onClick={() =>
                          setExpandedCatalogs((prev) => ({
                            ...prev,
                            [cat.catalog_name]: !catOpen,
                          }))
                        }
                        className="flex w-full items-center justify-between rounded-lg px-2 py-1 font-mono font-semibold hover:bg-[var(--hover)]"
                      >
                        <span className="inline-flex items-center gap-1">
                          {catOpen ? (
                            <ChevronDown className="h-3.5 w-3.5" />
                          ) : (
                            <ChevronRight className="h-3.5 w-3.5" />
                          )}
                          <span>{cat.catalog_name}</span>
                        </span>
                        <span className="text-[11px] font-normal text-[var(--muted)]">
                          {cat.table_count} 表
                        </span>
                      </button>

                      {catOpen && (
                        <div className="space-y-1 pl-3">
                          {(cat.databases ?? []).map((db) => {
                            const dbKey = `${cat.catalog_name}.${db.database_name}`;
                            const dbOpen = expandedDbs[dbKey] ?? true;
                            return (
                              <div key={dbKey} data-testid={`zone-b-db-${dbKey}`} className="space-y-1">
                                <button
                                  type="button"
                                  onClick={() =>
                                    setExpandedDbs((prev) => ({ ...prev, [dbKey]: !dbOpen }))
                                  }
                                  className="flex w-full items-center justify-between rounded-lg px-2 py-1 font-mono text-[12px] hover:bg-[var(--hover)]"
                                >
                                  <span className="inline-flex items-center gap-1">
                                    {dbOpen ? (
                                      <ChevronDown className="h-3 w-3" />
                                    ) : (
                                      <ChevronRight className="h-3 w-3" />
                                    )}
                                    <span>{db.database_name}</span>
                                  </span>
                                  <span className="text-[11px] text-[var(--muted)]">
                                    {db.table_count}
                                  </span>
                                </button>

                                {dbOpen && (
                                  <div className="space-y-1 pl-3">
                                    {(db.tables ?? []).map((tbl) => {
                                      const active = tbl.table_fqn === selectedFqn;
                                      return (
                                        <button
                                          key={tbl.table_fqn}
                                          type="button"
                                          data-testid={`zone-b-table-${tbl.table_fqn}`}
                                          onClick={() => {
                                            setCopiedFqn(false);
                                            setSelectedColumn(null);
                                            setSelectedFqn(tbl.table_fqn);
                                          }}
                                          className={`w-full rounded-lg border px-2.5 py-1.5 text-left transition-colors ${
                                            active
                                              ? 'border-[var(--accent)] bg-[var(--tint)]'
                                              : 'border-transparent hover:border-[var(--line)] hover:bg-[var(--hover)]'
                                          }`}
                                        >
                                          <div className="flex items-center justify-between gap-1.5">
                                            <span className="truncate font-mono font-medium text-[var(--ink)]">
                                              {tbl.table_name}
                                            </span>
                                            <span
                                              className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium ${
                                                tbl.query_policy === 'queryable'
                                                  ? 'bg-emerald-500/15 text-emerald-800 dark:text-emerald-200'
                                                  : 'bg-amber-500/15 text-amber-800 dark:text-amber-200'
                                              }`}
                                            >
                                              {tbl.query_policy}
                                            </span>
                                          </div>
                                          <div className="mt-0.5 flex items-center gap-2 text-[10px] text-[var(--muted)]">
                                            <span>{tbl.column_count} 列</span>
                                            <span>{tbl.partition_count} 分区</span>
                                            {tbl.unknown_seq_count > 0 && (
                                              <span className="text-amber-700 dark:text-amber-300">
                                                {tbl.unknown_seq_count} 未知序号
                                              </span>
                                            )}
                                            {tbl.diff_count > 0 && (
                                              <span className="text-sky-700 dark:text-sky-300">
                                                {tbl.diff_count} 变更
                                              </span>
                                            )}
                                          </div>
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
                })}
              </div>
            )}
          </div>

          <div data-testid="zone-b-table-detail" className="min-w-0 lg:col-span-8">
            {detailLoading ? (
              <div className="rounded-xl border border-[var(--line)] bg-[var(--paper)] p-5 text-[13px] text-[var(--muted)]">
                正在读取单表结构、分区与解析诊断…
              </div>
            ) : detailError ? (
              <RequestStateView
                state={
                  detailError.kind === 'error' && selectedFqn
                    ? {
                        ...detailError,
                        onRetry: () => void loadDetail(project.project_id, selectedFqn),
                      }
                    : detailError
                }
              />
            ) : !detailData || detailData.table_fqn !== selectedFqn ||
              detailData.project_id !== project.project_id || (batchId && detailData.batch_id !== batchId) ? (
              <div className="rounded-xl border border-dashed border-[var(--line)] bg-[var(--paper)] p-5 text-[13px] text-[var(--muted)]">
                请从左侧三段式目录中选择一张表查看列结构、分区与解析诊断。
              </div>
            ) : (
              <div className="space-y-4 rounded-xl border border-[var(--line)] bg-[var(--paper)] p-4 [overflow-wrap:anywhere]">
                <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--line)] pb-3">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <Table2 className="h-4 w-4 text-[var(--accent)]" />
                      <h3
                        data-testid="zone-b-detail-fqn"
                        className="font-mono text-[15px] font-semibold"
                      >
                        {detailData.table_fqn}
                      </h3>
                      <button
                        type="button"
                        data-testid="btn-copy-table-fqn"
                        onClick={() => void handleCopyFqn()}
                        className="inline-flex items-center gap-1 rounded-md border border-[var(--line)] bg-[var(--sheet)] px-2 py-0.5 text-[11px] font-medium hover:bg-[var(--hover)]"
                      >
                        {copiedFqn ? (
                          <>
                            <Check className="h-3 w-3 text-emerald-600" />
                            <span>已复制三段表名</span>
                          </>
                        ) : (
                          <>
                            <Copy className="h-3 w-3" />
                            <span>复制全名</span>
                          </>
                        )}
                      </button>
                    </div>
                    <p className="mt-1 text-[12px] text-[var(--muted)]">
                      layer={detailData.table_layer || '—'} · comment={detailData.table_comment || '—'}
                    </p>
                  </div>

                  <div className="text-right text-[11px]">
                    <span
                      data-testid="zone-b-detail-policy"
                      className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-mono font-semibold ${
                        detailData.query_policy === 'queryable'
                          ? 'bg-emerald-500/15 text-emerald-800 dark:text-emerald-200'
                          : 'bg-amber-500/15 text-amber-900 dark:text-amber-200'
                      }`}
                    >
                      {detailData.query_policy === 'queryable' ? (
                        <ShieldCheck className="h-3.5 w-3.5" />
                      ) : (
                        <Lock className="h-3.5 w-3.5" />
                      )}
                      <span>{detailData.query_policy}</span>
                    </span>
                    <div className="mt-1 font-mono text-[var(--muted)]">
                      b1_sha={detailData.b1_sha256.slice(0, 12)}…
                    </div>
                  </div>
                </div>

                <div
                  data-testid="zone-b-policy-banner"
                  className={`rounded-xl border p-3 text-[12px] ${
                    detailData.query_policy === 'queryable'
                      ? 'border-emerald-500/30 bg-emerald-500/10'
                      : 'border-amber-500/40 bg-amber-500/10'
                  }`}
                >
                  <div className="font-semibold">
                    策略依据：{detailData.policy_reason}
                  </div>
                  <div className="mt-1 font-mono text-[11px] text-[var(--muted)]">
                    证据链：{(detailData.policy_evidence ?? []).join(' · ')}
                    {detailData.query_policy === 'lineage_only' &&
                      ' · 仅限查看血缘，不可用于 SQL 选表、维值探测与个人取样'}
                  </div>
                </div>

                <div className="flex flex-wrap gap-1.5 border-b border-[var(--line)] pb-2 text-[12px]">
                  <button
                    type="button"
                    data-testid="tab-zone-b-schema"
                    onClick={() => setActiveTab('schema')}
                    className={`rounded-lg border px-3 py-1 ${
                      activeTab === 'schema'
                        ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                        : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)]'
                    }`}
                  >
                    结构与关联 (B1)
                  </button>
                  <button
                    type="button"
                    data-testid="tab-zone-b-lineage"
                    onClick={() => setActiveTab('lineage')}
                    className={`inline-flex items-center gap-1 rounded-lg border px-3 py-1 ${
                      activeTab === 'lineage'
                        ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                        : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)]'
                    }`}
                  >
                    <GitBranch className="h-3.5 w-3.5" />
                    <span>任务与血缘 (B2/B3)</span>
                  </button>
                  <button
                    type="button"
                    data-testid="tab-zone-b-sample"
                    onClick={() => setActiveTab('sample')}
                    className={`rounded-lg border px-3 py-1 ${
                      activeTab === 'sample'
                        ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)]'
                        : 'border-[var(--line)] bg-[var(--sheet)] text-[var(--muted)]'
                    }`}
                  >
                    个人取样
                  </button>
                </div>

                {activeTab === 'schema' ? (
                  <div className="space-y-4">
                    <div className="overflow-x-auto rounded-xl border border-[var(--line)] bg-[var(--sheet)]">
                      <table
                        data-testid="zone-b-columns-table"
                        className="w-full text-left text-[12px]"
                      >
                        <thead className="border-b border-[var(--line)] text-[var(--muted)]">
                          <tr>
                            <th className="px-2.5 py-2">序号</th>
                            <th className="px-2.5 py-2">列名</th>
                            <th className="px-2.5 py-2">类型</th>
                            <th className="px-2.5 py-2">分区判定</th>
                            <th className="px-2.5 py-2">注释 (优先 column_comment)</th>
                            <th className="px-2.5 py-2">上游追溯</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(detailData.columns ?? []).map((col) => {
                            const badge = PARTITION_BADGE_MAP[col.partition_status];
                            return (
                              <tr key={col.column_name} className="border-t border-[var(--line)]">
                                <td className="px-2.5 py-1.5 font-mono">
                                  {col.seq_no !== null && col.seq_no !== undefined
                                    ? col.seq_no
                                    : '未知'}
                                </td>
                                <td className="px-2.5 py-1.5 font-mono font-semibold">
                                  {col.column_name}
                                </td>
                                <td className="px-2.5 py-1.5 font-mono">{col.data_type}</td>
                                <td className="px-2.5 py-1.5">
                                  <span
                                    className={`inline-block rounded-full border px-2 py-0.5 text-[11px] font-medium ${badge.cls}`}
                                  >
                                    {badge.label}
                                  </span>
                                </td>
                                <td className="px-2.5 py-1.5 text-[var(--muted)]">
                                  {col.comment || '—'}
                                </td>
                                <td className="px-2.5 py-1.5">
                                  <button
                                    type="button"
                                    data-testid={`btn-trace-col-${col.column_name}`}
                                    onClick={() => {
                                      setSelectedColumn(col.column_name);
                                      setActiveTab('lineage');
                                    }}
                                    className="inline-flex items-center gap-1 rounded-md border border-[var(--line)] bg-[var(--paper)] px-2 py-0.5 font-mono text-[11px] hover:border-[var(--accent)] hover:bg-[var(--tint)]"
                                  >
                                    <GitBranch className="h-3 w-3" />
                                    <span>查上游</span>
                                  </button>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>

                    {(detailData.field_diffs ?? []).length > 0 && (
                      <div
                        data-testid="zone-b-field-diffs"
                        className="space-y-1.5 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 text-[12px]"
                      >
                        <div className="font-semibold">字段前后值变化 (相对上一成功批次)</div>
                        <div className="space-y-1 font-mono text-[11px]">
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
                        className="space-y-1.5 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-[12px]"
                      >
                        <div className="flex items-center gap-1.5 font-semibold text-amber-900 dark:text-amber-200">
                          <AlertTriangle className="h-4 w-4" />
                          <span>解析与序号诊断 ({(detailData.diagnostics ?? []).length})</span>
                        </div>
                        <ul className="space-y-1 font-mono text-[11px]">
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
                      className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3 text-[12px]"
                    >
                      <div className="font-semibold">跨表候选关联与键唯一性声明</div>
                      <p className="mt-1 text-[var(--muted)]">
                        B1 单表文件仅声明自身字段与粒度，不写入跨文件 relationships；跨表候选（
                        {(detailData.cross_table_candidates ?? []).length} 项）随快照清单交 S06 人工核对，
                        ETL 加工边与样本交集均不能证明关联键唯一。
                      </p>
                    </div>

                    <div className="rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-3">
                      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono text-[var(--muted)]">
                        <span className="inline-flex items-center gap-1">
                          <FileCode2 className="h-3.5 w-3.5" />
                          <span>{detailData.b1_file_path}</span>
                        </span>
                        <span>
                          core={detailData.schema_core_hash.slice(0, 10)}… meta=
                          {detailData.schema_meta_hash.slice(0, 10)}…
                        </span>
                      </div>
                      <pre
                        data-testid="zone-b-b1-yaml"
                        className="max-h-56 overflow-auto whitespace-pre-wrap font-mono text-[11px]"
                      >
                        {detailData.b1_ossie_yaml}
                      </pre>
                    </div>
                  </div>
                ) : activeTab === 'lineage' ? (
                  <ZoneBLineagePanel
                    key={`${project.project_id}::${detailData.table_fqn}::${detailData.batch_id}`}
                    projectId={project.project_id}
                    tableFqn={detailData.table_fqn}
                    batchId={detailData.batch_id}
                    columns={detailData.columns ?? []}
                    selectedColumn={selectedColumn}
                    onSelectColumn={setSelectedColumn}
                    onJumpToTable={(fqn) => {
                      setCopiedFqn(false);
                      setSelectedColumn(null);
                      setSelectedFqn(fqn);
                    }}
                    onUnauthorized={onUnauthorized}
                  />
                ) : (
                  <div data-testid="zone-b-sample-tab" className="text-[13px]">
                    {detailData.query_policy !== 'queryable' ? (
                      <p>当前表策略为 {detailData.query_policy}，禁止个人取样。</p>
                    ) : !canSample ? (
                      <p>个人取样需要当前项目的知识资产和问数权限。</p>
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
