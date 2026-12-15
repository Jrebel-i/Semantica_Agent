import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Database,
  KeyRound,
  Play,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import type { ProjectItem } from '../lib/projectsApi';
import {
  confirmDtbPullImport,
  fetchDtbPullOverview,
  resumeDtbPullBatch,
  triggerDtbPull,
  updateDtbPullConfig,
  type DtbPullBatchItem,
  type DtbPullOverviewData,
} from '../lib/warehouseApi';
import { AccessibleModal } from './AccessibleModal';
import { RequestStateView } from './RequestStateView';

interface DtbPullPanelProps {
  project: ProjectItem;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const STATUS_META: Record<
  string,
  { label: string; badgeClass: string }
> = {
  succeeded: {
    label: '拉取完成',
    badgeClass: 'bg-[var(--tint)] text-[var(--accent)]',
  },
  polling: {
    label: '轮询中',
    badgeClass: 'bg-sky-500/15 text-sky-800 dark:text-sky-200',
  },
  downloading: {
    label: '下载中',
    badgeClass: 'bg-sky-500/15 text-sky-800 dark:text-sky-200',
  },
  submitted: {
    label: '已提交',
    badgeClass: 'bg-sky-500/15 text-sky-800 dark:text-sky-200',
  },
  needs_reconcile: {
    label: '提交未知（待核对）',
    badgeClass: 'bg-amber-500/15 text-amber-900 dark:text-amber-200',
  },
  failed: {
    label: '失败',
    badgeClass: 'bg-red-500/15 text-red-800 dark:text-red-200',
  },
};

export function DtbPullPanel(props: DtbPullPanelProps) {
  return <ProjectPullPanel key={props.project.project_id} {...props} />;
}

function ProjectPullPanel({ project, onUnauthorized }: DtbPullPanelProps) {
  const [overview, setOverview] = useState<DtbPullOverviewData | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<{
    code: string;
    message: string;
    requestId: string | null;
    isForbidden: boolean;
  } | null>(null);
  const [banner, setBanner] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);

  const [page, setPage] = useState(1);
  const pageSize = 5;

  // Config form state synced from server overview
  const [enabled, setEnabled] = useState(false);
  const [cronExpr, setCronExpr] = useState('0 2 * * *');
  const [timezone, setTimezone] = useState('UTC');
  const [whitelistText, setWhitelistText] = useState('hive');
  const [maxDeletions, setMaxDeletions] = useState('0');
  const [needsApproval, setNeedsApproval] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [includeLineage, setIncludeLineage] = useState(true);
  const [syncDimIndex, setSyncDimIndex] = useState(false);
  const [dimIndexSource, setDimIndexSource] = useState('');
  const [editingConfig, setEditingConfig] = useState(false);
  const [savingConfig, setSavingConfig] = useState(false);
  const [triggering, setTriggering] = useState(false);
  const [pendingBatchId, setPendingBatchId] = useState<string | null>(null);

  const guardRef = useRef(new RequestGenerationGuard());

  const syncFormFromOverview = useCallback((next: DtbPullOverviewData) => {
    setEnabled(next.config.enabled);
    setMaxDeletions(String(next.config.max_deletions ?? 0));
    setNeedsApproval(next.config.scope_approval_required ?? false);
    setConfirmed(false);
    setCronExpr(next.config.cron_expr);
    setTimezone(next.config.timezone);
    setWhitelistText((next.config.catalog_whitelist ?? ['hive']).join(', '));
    setIncludeLineage(next.config.include_lineage);
    setSyncDimIndex(next.config.sync_dim_index);
    setDimIndexSource(next.config.dim_index_source ?? '');
  }, []);

  const loadOverview = useCallback(async () => {
    const { generation, signal } = guardRef.current.next();
    setLoading(true);
    setLoadError(null);
    const res = await fetchDtbPullOverview(project.project_id, { page, pageSize }, signal);
    if (!guardRef.current.isCurrent(generation) || res.aborted) {
      return;
    }
    setLoading(false);
    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (res.ok && res.data) {
      setOverview(res.data);
      syncFormFromOverview(res.data);
      return;
    }
    if (!res.ok) {
      setLoadError({
        code: res.code,
        message: res.message,
        requestId: res.requestId,
        isForbidden: res.kind === 'forbidden',
      });
    }
  }, [onUnauthorized, page, project.project_id, syncFormFromOverview]);

  useEffect(() => {
    const guard = guardRef.current;
    void loadOverview();
    return () => guard.abort();
  }, [loadOverview, project.project_id]);

  const cancelConfig = () => {
    if (savingConfig) return;
    if (overview) syncFormFromOverview(overview);
    setBanner(null);
    setEditingConfig(false);
  };

  const handleSaveConfig = async (event: FormEvent) => {
    event.preventDefault();
    const whitelist = whitelistText
      .split(/[\n,]+/)
      .map((item) => item.trim())
      .filter((item) => item.length > 0);
    if (whitelist.length === 0) {
      setBanner({
        kind: 'error',
        text: '请至少填写一个授权 catalog 或 catalog.database 白名单范围。',
      });
      return;
    }
    setSavingConfig(true);
    setBanner(null);
    const { generation } = guardRef.current.next();
    const res = await updateDtbPullConfig(project.project_id, {
      enabled,
      cron_expr: cronExpr.trim(),
      timezone: timezone.trim(),
      catalog_whitelist: whitelist,
      max_deletions: Number(maxDeletions),
      confirm_scope_change: needsApproval && confirmed,
      include_lineage: includeLineage,
      sync_dim_index: syncDimIndex,
      dim_index_source: syncDimIndex ? dimIndexSource.trim() : null,
    });
    setSavingConfig(false);
    if (!guardRef.current.isCurrent(generation)) return;
    if (!res.ok && res.code === 'SCOPE_CONFIRMATION_REQUIRED') {
      setNeedsApproval(true);
      setConfirmed(false);
    }

    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
      return;
    }
    setBanner({
      kind: 'ok',
      text: `已保存 DTB 拉取配置与授权范围（scope_hash: ${res.data.scope_hash.slice(0, 12)}）。`,
    });
    const saved = res.data;
    setEditingConfig(false);
    if (overview && overview.config.scope_hash !== saved.scope_hash) {
      setOverview({
        ...overview,
        config: saved,
        items: [],
        total: 0,
        page: 1,
        latest_succeeded_batch_id: null,
        active_batch_id: null,
      });
      if (page === 1) await loadOverview();
      else setPage(1);
    } else {
      setOverview((current) => current && { ...current, config: saved });
    }
  };

  const handleTriggerPull = async () => {
    setTriggering(true);
    setBanner(null);
    const { generation } = guardRef.current.next();
    const res = await triggerDtbPull(project.project_id, 'manual_ui_trigger');
    setTriggering(false);
    if (!guardRef.current.isCurrent(generation)) return;

    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
      await loadOverview();
      return;
    }
    const batch = res.data;
    setBanner({
      kind: batch.status === 'failed' || batch.status === 'needs_reconcile' ? 'error' : 'ok',
      text:
        batch.status === 'succeeded'
          ? `拉取批次 ${batch.batch_id} 已通过全部完整性与范围校验（表字段行数 ${batch.table_row_count}）。`
          : batch.status === 'polling'
            ? `拉取批次 ${batch.batch_id} 已提交（queryKey: ${batch.table_query_key ?? '-'}），等待继续轮询完成。`
            : `${batch.error_code ?? batch.status}: ${batch.error_message ?? '拉取未完成'}`,
    });
    if (page !== 1) setPage(1);
    else await loadOverview();
  };

  const handleBatchAction = async (
    batch: DtbPullBatchItem,
    reconcileAction: 'continue_poll' | 'mark_failed_to_retry' | 'confirm_import',
  ) => {
    setPendingBatchId(batch.batch_id);
    setBanner(null);
    const { generation } = guardRef.current.next();
    const res = reconcileAction === 'confirm_import'
      ? await confirmDtbPullImport(project.project_id, batch.batch_id)
      : await resumeDtbPullBatch(project.project_id, batch.batch_id, reconcileAction);
    setPendingBatchId(null);
    if (!guardRef.current.isCurrent(generation)) return;

    if (res.kind === 'unauthorized') {
      onUnauthorized?.({ code: res.code, message: res.message, requestId: res.requestId });
      return;
    }
    if (!res.ok || !res.data) {
      setBanner({
        kind: 'error',
        text: `${res.code}: ${res.message}${res.requestId ? ` (request_id: ${res.requestId})` : ''}`,
      });
      if (reconcileAction !== 'confirm_import') await loadOverview();
      return;
    }
    const updated = res.data;
    if (reconcileAction === 'confirm_import') {
      setOverview((current) => current && ({
        ...current,
        items: current.items?.map((item) => item.batch_id === updated.batch_id ? updated : item),
      }));
      return;
    }
    setBanner({
      kind: updated.status === 'failed' || updated.status === 'needs_reconcile' ? 'error' : 'ok',
      text:
        updated.status === 'succeeded'
          ? `恢复轮询成功：批次 ${updated.batch_id} 已就绪（表字段行数 ${updated.table_row_count}）。`
          : updated.status === 'polling'
            ? `批次 ${updated.batch_id} 仍在轮询中（queryKey: ${updated.table_query_key ?? '-'}）。`
            : `批次 ${updated.batch_id} 状态更新为 ${updated.status}：${updated.error_message ?? ''}`,
    });
    await loadOverview();
  };

  if (loading && !overview) {
    return (
      <RequestStateView
        state={{ kind: 'loading', label: `正在加载 ${project.project_id} 的 DTB 拉取配置与批次…` }}
      />
    );
  }

  const errorNotice = loadError && (
    <RequestStateView
      state={{
        kind: loadError.isForbidden ? 'forbidden' : 'error',
        code: loadError.code,
        message: loadError.message,
        requestId: loadError.requestId,
        onRetry: () => void loadOverview(),
      }}
    />
  );
  if (loadError && (!overview || loadError.isForbidden)) return errorNotice;

  const config = overview?.config;
  const batches = overview?.items ?? [];
  const total = overview?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const approvedSources = config?.approved_dim_index_sources ?? [];
  const busy = loading || triggering || savingConfig || !!pendingBatchId;
  const archived = project.status !== 'active';

  const notice = banner && (
    <div
      data-testid="dtb-pull-banner"
      role={banner.kind === 'error' ? 'alert' : 'status'}
      className={`rounded-xl border px-3.5 py-2.5 text-[13px] ${
        banner.kind === 'error'
          ? 'border-red-500/30 bg-red-500/10 text-red-900 dark:text-red-200'
          : 'border-[var(--accent)]/40 bg-[var(--tint)] text-[var(--ink)]'
      }`}
    >
      {banner.text}
    </div>
  );

  return (
    <div data-testid="dtb-pull-panel" className="space-y-5">
      {/* Header Summary Card */}
      <section className="rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <Database className="h-4 w-4 shrink-0 text-[var(--accent)]" />
              <h2 className="text-[16px] font-semibold">
                Zone B DTB 元数据安全拉取 · {project.name}
              </h2>
              <span
                data-testid="dtb-pull-key-status"
                className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                  config?.pull_key_bound
                    ? 'bg-[var(--tint)] text-[var(--accent)]'
                    : 'bg-amber-500/15 text-amber-900 dark:text-amber-200'
                }`}
              >
                <KeyRound className="h-3 w-3" />
                <span>
                  {config?.pull_key_bound
                    ? `Service Pull Key 已绑定 (${config.pull_key_masked ?? '••••'})`
                    : '未绑定项目 Service Pull Key (412)'}
                </span>
              </span>
            </div>

            <p className="text-[12px] text-[var(--muted)]">
              仅调用受控元数据模板（<span className="font-mono">metadata_tables_v1</span> /{' '}
              <span className="font-mono">metadata_tasks_v1</span>），禁止回退个人 Dev Key 与查询业务行。
            </p>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)]">
              <span className="break-all">
                网关：<span className="font-mono">{config?.gateway_base_url ?? '-'}</span>
              </span>
              <span className="inline-flex items-center gap-1">
                <Clock className="h-3.5 w-3.5" />
                <span>
                  {config?.cron_expr} · {config?.timezone} ·{' '}
                  {archived ? '归档项目已暂停调度'
                    : config?.scope_approval_required ? '等待范围核准'
                    : !config?.enabled ? '定时未开启'
                    : config.next_trigger_at_utc ? `下次计划：${config.next_trigger_at_utc}`
                    : '下次计划待确认'}
                </span>
              </span>
            </div>
            <p className="break-all text-[12px] text-[var(--muted)]">
              授权范围：{config?.catalog_whitelist?.join('、')} · 删除候选上限：{config?.max_deletions}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              data-testid="btn-edit-dtb-config"
              aria-haspopup="dialog"
              disabled={busy || archived || !overview}
              onClick={() => {
                if (!overview) return;
                syncFormFromOverview(overview);
                setBanner(null);
                setEditingConfig(true);
              }}
              className="rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[12px] hover:bg-[var(--hover)] disabled:opacity-55"
            >
              拉取设置
            </button>
            <button
              type="button"
              data-testid="btn-refresh-dtb-overview"
              disabled={busy}
              onClick={() => void loadOverview()}
              className="inline-flex items-center gap-1.5 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)]"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
              <span>刷新批次</span>
            </button>
            <button
              type="button"
              data-testid="btn-trigger-dtb-pull"
              disabled={busy || archived || config?.scope_approval_required}
              onClick={() => void handleTriggerPull()}
              className="inline-flex items-center gap-1.5 rounded-[9px] bg-[var(--primary)] px-3.5 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:cursor-not-allowed disabled:opacity-55"
            >
              <Play className="h-3.5 w-3.5" />
              <span>{triggering ? '拉取中…' : '立即手动拉取'}</span>
            </button>
          </div>
        </div>
      </section>

      {!editingConfig && notice}

      <AccessibleModal
        open={editingConfig}
        title="定时拉取设置"
        onClose={cancelConfig}
        maxWidthClass="max-w-3xl"
      >
        <form
          data-testid="dtb-pull-config-form"
          onSubmit={(e) => void handleSaveConfig(e)}
          className="space-y-4"
        >
          {notice}
          <fieldset disabled={archived || busy} className="min-w-0 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-[15px] font-semibold">授权范围与拉取策略</h3>
              <span className="font-mono text-[11px] text-[var(--muted)]">
                scope_hash: {config?.scope_hash.slice(0, 12) ?? '-'}
              </span>
            </div>

            <div className="grid gap-3.5 sm:grid-cols-2">
              <div>
                <label htmlFor="dtb-whitelist-input" className="block text-[12px] font-medium">
                  授权库表范围白名单（逗号分隔 `catalog` 或 `catalog.database`）
                </label>
                <input
                  id="dtb-whitelist-input"
                  data-testid="input-dtb-whitelist"
                  type="text"
                  value={whitelistText}
                  onChange={(e) => {
                    setWhitelistText(e.target.value);
                    setConfirmed(false);
                  }}
                  placeholder="例如 hive.air_dw, hive.hotel_dw"
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
                />
              </div>

              <div className="grid grid-cols-2 gap-2.5">
                <div>
                  <label htmlFor="dtb-cron-input" className="block text-[12px] font-medium">
                    定时 Cron 表达式
                  </label>
                  <input
                    id="dtb-cron-input"
                    data-testid="input-dtb-cron"
                    type="text"
                    value={cronExpr}
                    onChange={(e) => setCronExpr(e.target.value)}
                    className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
                  />
                </div>
                <div>
                  <label htmlFor="dtb-tz-input" className="block text-[12px] font-medium">
                    调度时区
                  </label>
                  <input
                    id="dtb-tz-input"
                    data-testid="input-dtb-timezone"
                    type="text"
                    value={timezone}
                    onChange={(e) => setTimezone(e.target.value)}
                    className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
                  />
                </div>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-[13px]">
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  data-testid="checkbox-dtb-enabled"
                  checked={enabled}
                  onChange={(e) => setEnabled(e.target.checked)}
                />
                <span>启用定时自动拉取</span>
              </label>
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  data-testid="checkbox-dtb-lineage"
                  checked={includeLineage}
                  onChange={(e) => {
                    setIncludeLineage(e.target.checked);
                    setConfirmed(false);
                  }}
                />
                <span>采集任务血缘 (`metadata_tasks_v1`)</span>
              </label>
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  data-testid="checkbox-dtb-dim-index"
                  checked={syncDimIndex}
                  disabled={!syncDimIndex && approvedSources.length === 0}
                  onChange={(e) => {
                    setSyncDimIndex(e.target.checked);
                    setConfirmed(false);
                  }}
                />
                <span>
                  同步已批准维度枚举索引
                  {approvedSources.length === 0 && '（暂无已批准的数据源）'}
                </span>
              </label>
            </div>

            {syncDimIndex && (
              <div>
                <label htmlFor="dtb-dim-source" className="block text-[12px] font-medium">
                  已批准维度枚举数据源标识（仅允许平台管理员预置白名单）
                </label>
                <select
                  id="dtb-dim-source"
                  data-testid="input-dtb-dim-source"
                  required
                  value={approvedSources.includes(dimIndexSource) ? dimIndexSource : ''}
                  onChange={(e) => {
                    setDimIndexSource(e.target.value);
                    setConfirmed(false);
                  }}
                  className="mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 font-mono text-[12px]"
                >
                  <option value="">请选择已批准的数据源，或关闭同步</option>
                  {approvedSources.map((source) => <option key={source}>{source}</option>)}
                </select>
              </div>
            )}

            <label className="flex flex-wrap items-center gap-2 text-[13px]">
              删除候选表数上限
              <input
                type="number"
                min={0}
                required
                value={maxDeletions}
                onChange={(e) => setMaxDeletions(e.target.value)}
                className="w-24 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5"
              />
            </label>
            {needsApproval && (
              <label className="flex items-start gap-2 text-[13px] text-amber-900 dark:text-amber-200">
                <input
                  type="checkbox"
                  checked={confirmed}
                  onChange={(e) => setConfirmed(e.target.checked)}
                />
                我已核准当前范围，下一次完整拉取将重新建立全量基线，不推断删表。
              </label>
            )}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[12px] text-[var(--muted)]">
                仅对相同范围的完整快照推断删除候选。超过上限时暂停交付，保留旧批次。
              </span>
              <button
                type="button"
                onClick={cancelConfig}
                className="ml-auto rounded-[9px] px-3 py-1.5 text-[12px] hover:bg-[var(--hover)]"
              >
                取消
              </button>
              <button
                type="submit"
                data-testid="btn-save-dtb-config"
                disabled={savingConfig || archived || (needsApproval && !confirmed)}
                className="rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3.5 py-1.5 text-[12px] font-medium hover:bg-[var(--hover)] disabled:opacity-55"
              >
                {savingConfig ? '保存中…' : '保存拉取配置'}
              </button>
            </div>
          </fieldset>
        </form>
      </AccessibleModal>

      {/* Batches List */}
      <section className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-[15px] font-semibold">元数据拉取批次流水</h3>
          <span className="text-[12px] text-[var(--muted)]">共 {total} 条批次</span>
        </div>

        {errorNotice ?? (loading ? (
          <RequestStateView state={{ kind: 'loading', label: '正在刷新当前范围的批次…' }} />
        ) : batches.length === 0 ? (
          <div
            data-testid="dtb-batches-empty"
            className="rounded-2xl border border-dashed border-[var(--line)] bg-[var(--sheet)] p-6 text-center text-[13px] text-[var(--muted)]"
          >
            当前范围暂无 DTB 元数据拉取记录。确认项目已绑定 Service Pull Key 与白名单范围后点击「立即手动拉取」。
          </div>
        ) : (
          <div data-testid="dtb-batches-list" className="space-y-3">
            {batches.map((batch) => {
              const meta = STATUS_META[batch.status] ?? {
                label: batch.status,
                badgeClass: 'bg-[var(--rail)] text-[var(--muted)]',
              };
              const checks = batch.integrity_checks;
              const canImport =
                batch.status === 'succeeded' &&
                batch.snapshot_status === 'staged_readonly' &&
                !!batch.manifest_sha256 &&
                batch.batch_id === overview?.latest_succeeded_batch_id &&
                batch.scope_hash === config?.scope_hash &&
                !config?.scope_approval_required;
              const isResumable =
                batch.status === 'polling' ||
                batch.status === 'downloading' ||
                batch.status === 'submitted';
              return (
                <article
                  key={batch.batch_id}
                  data-testid={`dtb-batch-card-${batch.batch_id}`}
                  className="space-y-2.5 break-all rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-[13px] font-semibold">{batch.batch_id}</span>
                      <span
                        data-testid={`dtb-batch-status-${batch.batch_id}`}
                        className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${meta.badgeClass}`}
                      >
                        {meta.label}
                      </span>
                      {batch.scope_changed && (
                        <span className="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-900 dark:text-amber-200">
                          范围已变更
                        </span>
                      )}
                      {!batch.deletion_inference_allowed && (
                        <span
                          data-testid={`dtb-batch-no-del-${batch.batch_id}`}
                          className="rounded-full bg-[var(--rail)] px-2 py-0.5 text-[11px] text-[var(--muted)]"
                        >
                          禁止推断删表
                        </span>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                      {canImport && (
                          <button
                            type="button"
                            disabled={busy || archived}
                            onClick={() => void handleBatchAction(batch, 'confirm_import')}
                            className="rounded-[9px] bg-[var(--primary)] px-3 py-1 text-[12px] font-medium text-white disabled:opacity-55"
                          >
                            {pendingBatchId === batch.batch_id ? '核验中…' : '核验交付并提交候选构建'}
                          </button>
                        )}
                      {isResumable && (
                        <button
                          type="button"
                          data-testid={`btn-resume-dtb-batch-${batch.batch_id}`}
                          disabled={busy || archived}
                          onClick={() => void handleBatchAction(batch, 'continue_poll')}
                          className="rounded-[9px] bg-[var(--primary)] px-3 py-1 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-55"
                        >
                          {pendingBatchId === batch.batch_id ? '轮询中…' : '继续轮询'}
                        </button>
                      )}
                      {batch.status === 'needs_reconcile' && (
                        <button
                          type="button"
                          data-testid={`btn-reconcile-dtb-batch-${batch.batch_id}`}
                          disabled={busy || archived}
                          onClick={() => void handleBatchAction(batch, 'mark_failed_to_retry')}
                          className="rounded-[9px] border border-amber-500/40 bg-amber-500/10 px-3 py-1 text-[12px] font-medium text-amber-900 hover:bg-amber-500/20 dark:text-amber-200"
                        >
                          确认终止并解锁重拉
                        </button>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[var(--muted)]">
                    <span>
                      表字段行数：<strong className="text-[var(--ink)]">{batch.table_row_count}</strong>
                      {batch.table_expected_total !== null && ` / 预期 ${batch.table_expected_total}`}
                      （页数 {batch.table_pages_received}
                      {batch.table_pages_expected !== null ? `/${batch.table_pages_expected}` : ''}）
                    </span>
                    {batch.include_lineage && (
                      <span>
                        任务行数：<strong className="text-[var(--ink)]">{batch.task_row_count}</strong>
                        {batch.task_expected_total !== null && ` / 预期 ${batch.task_expected_total}`}
                      </span>
                    )}
                    {!batch.include_lineage && <span>血缘未采集</span>}
                    <span>变更表数：{batch.changed_table_count}</span>
                    <span>{batch.trigger_mode === 'scheduled' ? '定时拉取' : '手动拉取'} · {batch.started_at_utc}</span>
                  </div>

                  <div className="space-y-1 break-all text-[12px]">
                    {batch.snapshot_status === 'staged_readonly' && <p>{canImport ? '只读暂存，待核验交付' : '只读暂存，当前不可交付'}</p>}
                    {batch.snapshot_status === 'imported' && <p>只读快照已交付</p>}
                    {batch.snapshot_status === 'rejected' && <p>快照已拒绝</p>}
                    {batch.build_status === 'queued' ? (
                      <>
                        <p>候选构建已排队 · {batch.build_job_id}</p>
                        <p>生效版本请查看双轨构建。</p>
                      </>
                    ) : <p>候选构建未触发</p>}
                    {batch.manifest_sha256 && (
                      <p className="font-mono text-[11px] text-[var(--muted)]">清单 SHA-256 · {batch.manifest_sha256}</p>
                    )}
                    {batch.failure_category === 'deletion_limit_exceeded' && (
                      <p className="text-amber-900 dark:text-amber-200">删除候选表数超过上限，已暂停交付。请核对范围和清单。</p>
                    )}
                    {[
                      { label: '变更表', tables: batch.changed_tables },
                      { label: '删除候选', tables: batch.deletion_candidates },
                    ].map(({ label, tables }) => tables && tables.length > 0 && (
                      <details key={label}>
                        <summary className="cursor-pointer text-[var(--accent)]">{label}（{tables.length}）</summary>
                        <ul className="max-h-44 overflow-auto font-mono">
                          {tables.map((table) => <li key={table}>{table}</li>)}
                        </ul>
                      </details>
                    ))}
                  </div>

                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-[11px] text-[var(--muted)]">
                    <span>tableQueryKey: {batch.table_query_key ?? '-'}</span>
                    {batch.include_lineage && (
                      <span>taskQueryKey: {batch.task_query_key ?? '-'}</span>
                    )}
                    {batch.table_artifact_sha256 && (
                      <span>sha256: {batch.table_artifact_sha256.slice(0, 12)}…</span>
                    )}
                  </div>

                  <div className="flex flex-wrap gap-1.5 text-[11px]">
                    {(
                      [
                        ['业务状态', checks.business_status_ok],
                        ['附件完整', checks.attachment_complete],
                        ['分页连续', checks.pagination_contiguous],
                        ['总数一致', checks.total_count_matched],
                        ['范围授权', checks.scope_authorized],
                        ['只读暂存', checks.snapshot_immutable_staged],
                      ] as const
                    ).map(([label, ok]) => (
                      <span
                        key={label}
                        className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 ${
                          ok
                            ? 'bg-[var(--tint)] text-[var(--accent)]'
                            : 'bg-[var(--rail)] text-[var(--muted)]'
                        }`}
                      >
                        {ok ? (
                          <CheckCircle2 className="h-3 w-3" />
                        ) : (
                          <ShieldCheck className="h-3 w-3 opacity-60" />
                        )}
                        <span>{label}</span>
                      </span>
                    ))}
                  </div>

                  {(batch.failure_stage || batch.error_message) && (
                    <div
                      data-testid={`dtb-batch-error-${batch.batch_id}`}
                      className="flex items-start gap-2 rounded-xl border border-red-500/25 bg-red-500/8 px-3 py-2 text-[12px] text-red-900 dark:text-red-200"
                    >
                      {batch.status === 'needs_reconcile' ? (
                        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                      ) : (
                        <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      )}
                      <div className="min-w-0 break-words">
                        <span>
                          阶段：{batch.failure_stage ?? batch.current_stage} · 分类：
                          {batch.failure_category ?? '-'} · 错误码：{batch.error_code ?? '-'}
                        </span>
                        {batch.error_message && <div className="mt-0.5">{batch.error_message}</div>}
                      </div>
                    </div>
                  )}
                </article>
              );
            })}

            {totalPages > 1 && (
              <div className="flex items-center justify-between text-[12px] text-[var(--muted)]">
                <span>
                  第 {page} / {totalPages} 页
                </span>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    data-testid="btn-dtb-prev-page"
                    disabled={busy || page <= 1}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                    className="rounded-lg border border-[var(--line)] px-2.5 py-1 hover:bg-[var(--hover)] disabled:opacity-50"
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    data-testid="btn-dtb-next-page"
                    disabled={busy || page >= totalPages}
                    onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                    className="rounded-lg border border-[var(--line)] px-2.5 py-1 hover:bg-[var(--hover)] disabled:opacity-50"
                  >
                    下一页
                  </button>
                </div>
              </div>
            )}
          </div>
        ))}
      </section>
    </div>
  );
}
