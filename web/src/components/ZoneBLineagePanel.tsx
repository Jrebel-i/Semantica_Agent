import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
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
import { RequestStateView, type RequestViewState } from './RequestStateView';

type ErrorBannerState = Extract<RequestViewState, { kind: 'error' | 'forbidden' }>;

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
    void loadGraph(projectId, tableFqn, selectedColumn, direction, hops, batchId);
    const activeGuard = guardRef.current;
    return () => {
      activeGuard.abort();
    };
  }, [projectId, tableFqn, selectedColumn, direction, hops, batchId, loadGraph]);

  return (
    <div data-testid="zone-b-lineage-tab" className="space-y-4">
      <div className="flex flex-wrap items-center gap-2 rounded-[10px] bg-[var(--tint2)] p-3 text-[12.5px]">
        <label className="inline-flex min-w-0 max-w-full items-center gap-1.5">
          <span className="shrink-0 text-[var(--sub)]">粒度</span>
          <select
            data-testid="select-lineage-column"
            value={selectedColumn ?? ''}
            onChange={(e) => onSelectColumn(e.target.value || null)}
            className="min-w-0 max-w-[260px] rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 font-mono text-[12px]"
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
            className="rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 text-[12px]"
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
            className="rounded-[8px] border border-[var(--line)] bg-[var(--sheet)] px-2.5 py-1 font-mono text-[12px]"
          >
            {[1, 2, 3, 4, 5].map((h) => (
              <option key={h} value={String(h)}>
                {h} 跳
              </option>
            ))}
          </select>
        </label>

        <button
          type="button"
          data-testid="btn-refresh-lineage"
          onClick={() =>
            void loadGraph(projectId, tableFqn, selectedColumn, direction, hops, batchId)
          }
          className="wb-btn wb-btn-border ml-auto !min-h-[30px] !px-2.5 !py-1 !text-[12px]"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          <span>刷新血缘</span>
        </button>
      </div>

      {loading ? (
        <div className="rounded-[10px] bg-[var(--tint2)] p-4 text-[13px] text-[var(--muted)]">
          正在加载字段/表级血缘与脱敏加工 SQL…
        </div>
      ) : error ? (
        <RequestStateView
          state={
            error.kind === 'error'
              ? {
                  ...error,
                  onRetry: () =>
                    void loadGraph(projectId, tableFqn, selectedColumn, direction, hops, batchId),
                }
              : error
          }
        />
      ) : !graph ? null : (
        <div className="space-y-4">
          <div
            data-testid="zone-b-lineage-disclaimer"
            className="rounded-[10px] bg-[var(--tint2)] px-4 py-3 text-[12.5px] leading-relaxed"
          >
            <p className="font-medium text-[var(--ink)]">
              加工血缘只说明数据来源。表关联证明需另行核验关联键、唯一性和有效期。
            </p>
            <p className="mt-0.5 text-[var(--sub)]">{graph.join_proof_disclaimer}</p>
          </div>

          {!graph.lineage_collected && (
            <div
              data-testid="zone-b-lineage-disabled-banner"
              className="rounded-[10px] bg-[var(--warm)] px-4 py-3 text-[12.5px] text-[var(--warning)]"
            >
              该批次拉取已关闭血缘采集（include_lineage=false），未收集 B2/B3 任务加工依赖。
            </div>
          )}

          {graph.has_cycle && (
            <div
              data-testid="zone-b-lineage-cycle-banner"
              className="rounded-[10px] bg-[var(--warm)] px-4 py-3 text-[12.5px] text-[var(--warning)]"
            >
              <div className="flex items-center gap-1.5 font-semibold">
                <AlertTriangle className="h-4 w-4 shrink-0" />
                <span>检测到循环依赖 ({(graph.cycles ?? []).length} 组)</span>
              </div>
              <div className="mt-1 space-y-1 font-mono text-[11.5px] text-[var(--sub)]">
                {(graph.cycles ?? []).map((cyc, idx) => (
                  <div key={idx}>{cyc.join(' → ')}</div>
                ))}
              </div>
            </div>
          )}

          <div
            data-testid="zone-b-lineage-nodes"
            className="space-y-2 rounded-[10px] border border-[var(--line)] bg-[var(--sheet)] p-3.5"
          >
            <div className="flex items-center gap-1.5 text-[13px] font-semibold text-[var(--ink)]">
              <GitBranch className="h-4 w-4 text-[var(--accent)]" />
              <span>上下游节点 ({(graph.nodes ?? []).length})</span>
            </div>

            <div className="divide-y divide-[var(--line)] text-[12.5px]">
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
                        <span className="rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--sub)]">
                          hop={node.hop_distance}
                        </span>
                        <span className="rounded bg-[var(--rail)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--sub)]">
                          {node.query_policy}
                        </span>
                      </div>
                      {node.jump_warning && (
                        <div
                          data-testid={`lineage-ref-warning-${idx}`}
                          className="flex items-center gap-1 text-[11.5px] text-[var(--warning)]"
                        >
                          <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
                          <span>{node.jump_warning}</span>
                        </div>
                      )}
                    </div>

                    {resolved && node.table_fqn && !isSelf ? (
                      <button
                        type="button"
                        data-testid={`btn-lineage-jump-${node.table_fqn}`}
                        aria-label={`跳转到 ${node.table_fqn}`}
                        data-lineage-node={node.node_id}
                        onClick={() => onJumpToTable(node.table_fqn!, node.column_name ?? null, node.node_id)}
                        className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-[7px] bg-[var(--tint)] px-2.5 py-1 text-[12px] font-medium text-[var(--accent)] hover:opacity-90"
                      >
                        <ExternalLink className="h-3.5 w-3.5" />
                        <span>跳转到三段表</span>
                      </button>
                    ) : isSelf ? (
                      <span className="text-[11.5px] text-[var(--muted)]">当前表</span>
                    ) : (
                      <span className="text-[11.5px] font-medium text-[var(--warning)]">
                        保留原引用 · 禁止跳转
                      </span>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          <div
            data-testid="zone-b-lineage-edges"
            className="space-y-2 rounded-[10px] border border-[var(--line)] bg-[var(--sheet)] p-3.5"
          >
            <div className="text-[13px] font-semibold text-[var(--ink)]">
              依赖边明细 ({(graph.edges ?? []).length})
            </div>
            {(graph.edges ?? []).length === 0 ? (
              <div className="text-[12.5px] text-[var(--muted)]">当前条件下无匹配血缘边。</div>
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
                      <span className="rounded bg-[var(--rail)] px-1.5 py-0.5 text-[10.5px] text-[var(--sub)]">
                        {edge.evidence_source}
                      </span>
                      {edge.is_cycle_edge && (
                        <span className="rounded bg-[var(--warm)] px-1.5 py-0.5 text-[10.5px] text-[var(--warning)]">
                          CYCLE
                        </span>
                      )}
                    </div>
                    {edge.expression_redacted && (
                      <div className="mt-1 text-[11.5px] text-[var(--muted)]">
                        expr: {edge.expression_redacted}
                      </div>
                    )}
                    {edge.resolution_warning && (
                      <div className="mt-1 text-[11.5px] text-[var(--warning)]">
                        {edge.resolution_warning}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>

          <div
            data-testid="zone-b-lineage-tasks"
            className="space-y-2 rounded-[10px] border border-[var(--line)] bg-[var(--sheet)] p-3.5"
          >
            <div className="text-[13px] font-semibold text-[var(--ink)]">
              关联离线任务 ({(graph.tasks ?? []).length})
            </div>
            {(graph.tasks ?? []).length === 0 ? (
              <div className="text-[12.5px] text-[var(--muted)]">暂无关联离线任务。</div>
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
                      <span
                        className={`rounded px-1.5 py-0.5 text-[11px] ${
                          task.parse_status === 'parsed'
                            ? 'bg-[var(--tint)] text-[var(--accent)]'
                            : 'bg-[var(--warm)] text-[var(--warning)]'
                        }`}
                      >
                        {task.parse_status}
                      </span>
                    </div>
                    {(task.unresolved_variables ?? []).length > 0 && (
                      <div className="mt-1 text-[11.5px] text-[var(--warning)]">
                        未解变量（严禁执行）: {(task.unresolved_variables ?? []).join(', ')}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>

          <div
            data-testid="zone-b-b3-sql"
            className="space-y-2.5 rounded-[10px] border border-[var(--line)] bg-[var(--sheet)] p-3.5"
          >
            <div className="flex items-center gap-1.5 text-[13px] font-semibold text-[var(--ink)]">
              <Code2 className="h-4 w-4 text-[var(--accent)]" />
              <span>脱敏加工 SQL ({(graph.b3_statements ?? []).length})</span>
            </div>

            {(graph.b3_statements ?? []).length === 0 ? (
              <div className="text-[12.5px] text-[var(--muted)]">
                当前表/字段无抽取到的 B3 SQL 语句（例如 merge_onself 或未采集血缘）。
              </div>
            ) : (
              <div className="space-y-3">
                {(graph.b3_statements ?? []).map((stmt, idx) => (
                  <div
                    key={`${stmt.task_identity_key}::${stmt.statement_index}::${idx}`}
                    className="overflow-hidden rounded-[9px] border border-[var(--line)] bg-[var(--rail)]"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] px-3 py-1.5 font-mono text-[11px] text-[var(--sub)]">
                      <span>
                        {stmt.source_system}:{stmt.source_project_name || '—'} · task={stmt.task_id}{' '}
                        v{stmt.version_id} ({stmt.task_name}) · {stmt.extractor} · L{stmt.start_line}
                        -L{stmt.end_line}
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 ${
                          stmt.parse_status === 'parsed'
                            ? 'bg-[var(--tint)] text-[var(--accent)]'
                            : 'bg-[var(--warm)] text-[var(--warning)]'
                        }`}
                      >
                        {stmt.dialect} · {stmt.parse_status}
                      </span>
                    </div>
                    {stmt.parse_status === 'unknown' && (
                      <div className="border-b border-[var(--line)] bg-[var(--warm)] px-3 py-1.5 text-[11.5px] text-[var(--warning)]">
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
          </div>

          {(graph.diagnostics ?? []).length > 0 && (
            <div
              data-testid="zone-b-lineage-diagnostics"
              className="space-y-1.5 rounded-[10px] bg-[var(--warm)] p-3.5 text-[12.5px]"
            >
              <div className="flex items-center gap-1.5 font-semibold text-[var(--warning)]">
                <AlertTriangle className="h-4 w-4 shrink-0" />
                <span>血缘与静态解析诊断 ({(graph.diagnostics ?? []).length})</span>
              </div>
              <ul className="space-y-1 font-mono text-[11.5px] text-[var(--sub)]">
                {(graph.diagnostics ?? []).map((diag, idx) => (
                  <li key={idx}>
                    [{String(diag.code)}] {String(diag.message)}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
