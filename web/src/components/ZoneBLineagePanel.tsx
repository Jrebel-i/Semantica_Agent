import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { Notice } from './ui/Notice';
import { Toolbar } from './ui/Toolbar';
import { StatusBadge } from './ui/StatusBadge';
import { useCallback, useEffect, useRef, useState } from 'react';
import {

  ArrowRight,
  Code2,
  ExternalLink,
  GitBranch,
  RefreshCw,
  ShieldAlert,
} from 'lucide-react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import {
  fetchZoneBLineageGraph,
  type ZoneBColumnDetail,
  type ZoneBLineageGraphData,
} from '../lib/warehouseApi';
import { RequestStateView, toErrorState, type ErrorBannerState } from './RequestStateView';


export function ZoneBDiagnostics({ items, lineage }: {
  items?: Record<string, unknown>[];
  lineage?: boolean;
}) {
  if (!items?.length) return null;
  return (
    <Notice tone="warning" data-testid={lineage ? 'zone-b-lineage-diagnostics' : 'zone-b-diagnostics'}
      title={`${lineage ? '血缘与静态解析诊断' : '解析与序号诊断'} (${items.length})`}>
      <ul className="space-y-1 font-mono text-[12px] text-[var(--sub)]">
        {items.map((diag, idx) => <li key={idx}>[{String(diag.code)}] {String(diag.message)}</li>)}
      </ul>
    </Notice>
  );
}

export type LineageControls = { direction: 'upstream' | 'downstream' | 'both'; hops: number };

interface ZoneBLineagePanelProps {
  projectId: string;
  tableFqn: string;
  batchId: string;
  columns: ZoneBColumnDetail[];
  selectedColumn: string | null;
  onSelectColumn: (col: string | null) => void;
  controls: LineageControls;
  onControls: (next: LineageControls) => void;
  onInvalidate: () => void;
  onJumpToTable: (tableFqn: string, column: string | null, nodeId: string) => void;
  onDenied: (res: ApiResult<unknown>) => void;
  onGraphReady: () => void;
}

export function ZoneBLineagePanel({
  projectId,
  tableFqn,
  batchId,
  columns,
  selectedColumn,
  onSelectColumn,
  onJumpToTable,
  controls,
  onControls,
  onInvalidate,
  onDenied,
  onGraphReady,
}: ZoneBLineagePanelProps) {
  const guardRef = useRef(new RequestGenerationGuard());
  const { direction, hops } = controls;
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<ErrorBannerState | null>(null);
  const [graph, setGraph] = useState<ZoneBLineageGraphData | null>(null);
  const [maxNodes, setMaxNodes] = useState<number | undefined>(undefined);

  useEffect(() => {
    if (graph && !loading) onGraphReady();
  }, [graph, loading, onGraphReady]);

  const loadGraph = useCallback(
    async (
      targetProjectId: string,
      targetFqn: string,
      colName: string | null,
      dir: 'upstream' | 'downstream' | 'both',
      hopCount: number,
      targetBatchId: string,
      nodeLimit?: number,
    ) => {
      onInvalidate();
      const { generation, signal } = guardRef.current.next();
      setLoading(true);
      setError(null);

      const res = await fetchZoneBLineageGraph(
        targetProjectId,
        targetFqn,
        {
          columnName: colName || undefined,
          direction: dir,
          hops: hopCount,
          batchId: targetBatchId || undefined,
          maxNodes: nodeLimit,
        },
        signal,
      );
      if (signal.aborted || !guardRef.current.isCurrent(generation)) return;

      setLoading(false);
      if (!res.ok || !res.data) {
        if (res.httpStatus === 401 || res.httpStatus === 403) return onDenied(res);
        setGraph(null);
        setError(toErrorState(res));
        return;
      }
      const data = res.data;
      if (data.project_id !== targetProjectId || data.batch_id !== targetBatchId ||
          data.root_table_fqn !== targetFqn || (data.root_column ?? null) !== colName ||
          data.direction !== dir || data.hops !== hopCount) {
        setGraph(null);
        setError({ kind: 'error', message: '血缘与当前表、字段或批次不符，请重新核对。' });
        return;
      }
      setGraph(data);
    },
    [onDenied, onInvalidate],
  );

  useEffect(() => {
    setMaxNodes(undefined);
  }, [projectId, tableFqn, selectedColumn, direction, hops, batchId]);

  useEffect(() => {
    void loadGraph(projectId, tableFqn, selectedColumn, direction, hops, batchId, maxNodes);
    const activeGuard = guardRef.current;
    return () => {
      activeGuard.abort();
    };
  }, [projectId, tableFqn, selectedColumn, direction, hops, batchId, maxNodes, loadGraph]);

  return (
    <div data-testid="zone-b-lineage-tab" className="space-y-4">
      <Toolbar className="rounded-xl bg-[var(--tint2)] p-3 text-[13px]" actions={
        <Button data-testid="btn-refresh-lineage" size="sm" leadingIcon={<RefreshCw size={16} aria-hidden />}
          onClick={() => void loadGraph(projectId, tableFqn, selectedColumn, direction, hops, batchId, maxNodes)}>
          刷新血缘
        </Button>
      }>
        <label className="inline-flex min-w-0 max-w-full items-center gap-1.5">
          <span className="shrink-0 text-[var(--sub)]">追溯范围</span>
          <select
            data-testid="select-lineage-column"
            value={selectedColumn ?? ''}
            onChange={(e) => onSelectColumn(e.target.value || null)}
            className="min-w-0 max-w-[260px] wb-field min-h-9 w-auto font-mono text-[12px]"
          >
            <option value="">全表级 ({tableFqn})</option>
            {columns.map((c) => (
              <option key={c.column_name} value={c.column_name}>
                字段: {c.column_name}
              </option>
            ))}
          </select>
        </label>

        <label className="inline-flex items-center gap-1.5">
          <span className="text-[var(--sub)]">方向</span>
          <select
            data-testid="select-lineage-direction"
            value={direction}
            onChange={(e) =>
              onControls({ ...controls, direction: e.target.value as LineageControls['direction'] })
            }
            className="wb-field min-h-9 w-auto text-[12px]"
          >
            <option value="upstream">仅上游</option>
            <option value="downstream">仅下游</option>
            <option value="both">双向</option>
          </select>
        </label>

        <label className="inline-flex items-center gap-1.5">
          <span className="text-[var(--sub)]">跳数</span>
          <select
            data-testid="select-lineage-hops"
            value={String(hops)}
            onChange={(e) => onControls({ ...controls, hops: Number(e.target.value) })}
            className="wb-field min-h-9 w-auto font-mono text-[12px]"
          >
            {[1, 2, 3, 4, 5].map((h) => (
              <option key={h} value={String(h)}>
                {h} 跳
              </option>
            ))}
          </select>
        </label>
      </Toolbar>

      {loading ? (
        <div className="rounded-xl bg-[var(--tint2)] p-4 text-[13px] text-[var(--muted)]">
          正在加载字段/表级血缘与脱敏加工 SQL…
        </div>
      ) : error ? (
        <RequestStateView
          state={
            error.kind === 'error'
              ? {
                  ...error,
                  onRetry: () =>
                    void loadGraph(projectId, tableFqn, selectedColumn, direction, hops, batchId, maxNodes),
                }
              : error
          }
        />
      ) : !graph ? null : (
        <div className="space-y-4">
          <Notice data-testid="zone-b-lineage-disclaimer">
            <p className="font-medium text-[var(--ink)]">
              加工血缘只说明数据来源。表关联证明需另行核验关联键、唯一性和有效期。
            </p>
            <p className="mt-0.5 text-[var(--sub)]">{graph.join_proof_disclaimer}</p>
          </Notice>

          {!graph.lineage_collected && (
            <Notice tone="warning" data-testid="zone-b-lineage-disabled-banner">
              该批次拉取已关闭血缘采集（include_lineage=false），未收集 B2/B3 任务加工依赖。
            </Notice>
          )}

          {graph.truncated && (
            <Notice
              tone="warning"
              data-testid="lineage-truncated-notice"
              action={
                (maxNodes ?? 200) < 500 ? (
                  <Button
                    size="sm"
                    onClick={() => setMaxNodes(500)}
                  >
                    扩大上限至 500 节点
                  </Button>
                ) : undefined
              }
            >
              当前血缘图节点较多，已按节点上限截断显示（当前 {graph.nodes?.length ?? 0} 节点）。
              {(maxNodes ?? 200) < 500
                ? `可扩大上限至 500 节点或缩小追溯跳数（当前 ${hops} 跳）。`
                : `已达最大上限（500 节点），请缩小追溯跳数（当前 ${hops} 跳）或按单字段聚焦查看。`}
            </Notice>
          )}

          {graph.has_cycle && (
            <Notice tone="warning" data-testid="zone-b-lineage-cycle-banner"
              title={`检测到循环依赖 (${graph.cycles?.length ?? 0} 组)`}>
              <div className="mt-1 space-y-1 font-mono text-[12px] text-[var(--sub)]">
                {(graph.cycles ?? []).map((cyc, idx) => (
                  <div key={idx}>{cyc.join(' → ')}</div>
                ))}
              </div>
            </Notice>
          )}

          <Panel data-testid="zone-b-lineage-nodes"
            title={<span className="inline-flex items-center gap-2"><GitBranch size={16} aria-hidden />上下游节点 ({graph.nodes?.length ?? 0})</span>}>

            <div className="divide-y divide-[var(--line)] text-[13px]">
              {(graph.nodes ?? []).map((node, idx) => {
                const isSelf = node.table_fqn === tableFqn;
                const expectedId = node.column_name ? `${node.table_fqn}::${node.column_name}` : node.table_fqn;
                const resolved = node.jump_allowed && node.jump_status === 'resolved' && !node.jump_warning &&
                  node.node_id === expectedId && node.table_fqn?.split('.').length === 3;
                return (
                  <div
                    key={node.node_id}
                    data-testid={`lineage-node-${idx}`}
                    className="flex flex-wrap items-center justify-between gap-2 py-2.5 first:pt-1 last:pb-0"
                  >
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono font-medium text-[var(--ink)]">
                          {node.display_name}
                        </span>
                        <span className="rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[12px] text-[var(--sub)]">
                          hop={node.hop_distance}
                        </span>
                        <span className="rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[12px] text-[var(--sub)]">
                          {node.query_policy}
                        </span>
                      </div>
                      {node.jump_warning && (
                        <div
                          data-testid={`lineage-ref-warning-${idx}`}
                          className="flex items-center gap-1 text-[12px] text-[var(--warning)]"
                        >
                          <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
                          <span>{node.jump_warning}</span>
                        </div>
                      )}
                    </div>

                    {resolved && node.table_fqn && !isSelf ? (
                      <Button
                        data-testid={`btn-lineage-jump-${node.table_fqn}`}
                        aria-label={`跳转到 ${node.table_fqn}`}
                        data-lineage-node={node.node_id}
                        onClick={() => onJumpToTable(node.table_fqn!, node.column_name ?? null, node.node_id)}
                        variant="ghost" size="sm" className="text-[var(--accent)]"
                      >
                        <ExternalLink className="h-3.5 w-3.5" />
                        <span>跳转到三段表</span>
                      </Button>
                    ) : isSelf ? (
                      <span className="text-[12px] text-[var(--muted)]">当前表</span>
                    ) : (
                      <span className="text-[12px] font-medium text-[var(--warning)]">
                        保留原引用 · 禁止跳转
                      </span>
                    )}
                  </div>
                );
              })}
            </div>
          </Panel>

          <Panel data-testid="zone-b-lineage-edges"
            title={<>依赖边明细 ({graph.edges?.length ?? 0})</>}>
            {(graph.edges ?? []).length === 0 ? (
              <div className="text-[13px] text-[var(--muted)]">当前条件下无匹配血缘边。</div>
            ) : (
              <div className="divide-y divide-[var(--line)] text-[12px]">
                {(graph.edges ?? []).map((edge) => (
                  <div
                    key={edge.edge_id}
                    className="py-2 font-mono first:pt-1 last:pb-0"
                  >
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-medium text-[var(--ink)]">
                        {edge.source_table_fqn || edge.source_raw_ref}
                        {edge.source_column ? `.${edge.source_column}` : ''}
                      </span>
                      <ArrowRight className="h-3 w-3 shrink-0 text-[var(--muted)]" />
                      <span className="font-medium text-[var(--ink)]">
                        {edge.target_table_fqn || edge.target_raw_ref}
                        {edge.target_column ? `.${edge.target_column}` : ''}
                      </span>
                      <span className="rounded bg-[var(--rail)] px-1.5 py-0.5 text-[12px] text-[var(--sub)]">
                        {edge.evidence_source}
                      </span>
                      {edge.is_cycle_edge && (
                        <span className="text-[var(--warning)]">
                          CYCLE
                        </span>
                      )}
                    </div>
                    {edge.expression_redacted && (
                      <div className="mt-1 text-[12px] text-[var(--muted)]">
                        expr: {edge.expression_redacted}
                      </div>
                    )}
                    {edge.resolution_warning && (
                      <div className="mt-1 text-[12px] text-[var(--warning)]">
                        {edge.resolution_warning}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </Panel>

          <Panel data-testid="zone-b-lineage-tasks"
            title={<>关联离线任务 ({graph.tasks?.length ?? 0})</>}>
            {(graph.tasks ?? []).length === 0 ? (
              <div className="text-[13px] text-[var(--muted)]">暂无关联离线任务。</div>
            ) : (
              <div className="divide-y divide-[var(--line)] text-[12px] font-mono">
                {(graph.tasks ?? []).map((task) => (
                  <div
                    key={task.task_identity_key}
                    data-testid={`lineage-task-${task.task_id}-v${task.version_id}`}
                    className="py-2 first:pt-1 last:pb-0"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold text-[var(--ink)]">{task.task_name || task.task_id}</span>
                      <span className="text-[var(--sub)]">{task.source_system}:{task.source_project_name || '—'}</span>
                      <span className="text-[var(--muted)]">#{task.task_id} v{task.version_id}</span>
                      <span className="text-[var(--muted)]">{task.task_type} · {task.dialect}</span>
                      <StatusBadge tone={task.parse_status === 'parsed' ? 'green' : 'amber'}>{task.parse_status}</StatusBadge>
                    </div>
                    {(task.unresolved_variables ?? []).length > 0 && (
                      <div className="mt-1 text-[12px] text-[var(--warning)]">
                        未解变量（严禁执行）: {(task.unresolved_variables ?? []).join(', ')}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </Panel>

          <Panel data-testid="zone-b-b3-sql"
            title={<span className="inline-flex items-center gap-2"><Code2 size={16} aria-hidden />脱敏加工 SQL ({graph.b3_statements?.length ?? 0})</span>}>

            {(graph.b3_statements ?? []).length === 0 ? (
              <div className="text-[13px] text-[var(--muted)]">
                当前表/字段无抽取到的 B3 SQL 语句（例如 merge_onself 或未采集血缘）。
              </div>
            ) : (
              <div className="space-y-3">
                {(graph.b3_statements ?? []).map((stmt, idx) => (
                  <div
                    key={`${stmt.task_identity_key}::${stmt.statement_index}::${idx}`}
                    className="overflow-hidden rounded-lg border border-[var(--line)] bg-[var(--rail)]"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] px-3 py-1.5 font-mono text-[12px] text-[var(--sub)]">
                      <span>
                        {stmt.source_system}:{stmt.source_project_name || '—'} · task={stmt.task_id}{' '}
                        v{stmt.version_id} ({stmt.task_name}) · {stmt.extractor} · L{stmt.start_line}
                        -L{stmt.end_line}
                      </span>
                      <StatusBadge tone={stmt.parse_status === 'parsed' ? 'green' : 'amber'}>{stmt.dialect} · {stmt.parse_status}</StatusBadge>
                    </div>
                    {stmt.parse_status === 'unknown' && (
                      <div className="border-b border-[var(--line)] bg-[var(--warm)] px-3 py-1.5 text-[12px] text-[var(--warning)]">
                        静态解析失败，已标为 unknown（不可用于同义字段判定或在线 JOIN 证明）。
                      </div>
                    )}
                    <pre className="max-h-60 overflow-auto whitespace-pre-wrap px-3.5 py-3 font-mono text-[12px] leading-[1.65] text-[var(--ink)]">
                      {stmt.redacted_sql}
                    </pre>
                  </div>
                ))}
              </div>
            )}
          </Panel>

          <ZoneBDiagnostics items={graph.diagnostics} lineage />
        </div>
      )}
    </div>
  );
}
