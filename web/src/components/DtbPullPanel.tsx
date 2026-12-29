import { PageControls } from './ui/PageControls';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { Toolbar } from './ui/Toolbar';
import { KeyRound, Play, RefreshCw } from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import { SelectField, TextField } from './ui/FormControls';
import { useDraftDismissal } from './useDraftDismissal';
import { Link } from 'react-router-dom';
import { buildWorkbenchPath } from '../lib/routes';
import type { ProjectItem } from '../lib/projectsApi';
import {
  confirmDtbPullImport,
  fetchDtbPullOverview,
  resumeDtbPullBatch,
  triggerDtbPull,
  updateDtbPullConfig,
  type CircuitBreakerDetail,
  type DtbIntegrityChecks,
  type DtbPullBatchItem,
  type DtbPullConfigItem,
  type UpdateDtbPullConfigInput,
  type DtbPullOverviewData,
} from '../lib/warehouseApi';
import { AccessibleModal } from './AccessibleModal';
import { PageHeader } from './ui/PageHeader';
import { StatusBadge } from './ui/StatusBadge';
import { ActionBanner, RequestStateView, toErrorState, usePanelFeedback } from './RequestStateView';

const thresholds = [
  { key: 'max_table_drop_ratio', label: '表数跌落比例', fallback: 0.10 },
  { key: 'max_column_drop_ratio', label: '总列数跌落比例', fallback: 0.15 },
  { key: 'max_single_table_column_drop_ratio', label: '单表列数跌落比例', fallback: 0.50 },
] as const;

type RatioKey = typeof thresholds[number]['key'];

function ratioDraft(config?: DtbPullConfigItem) {
  return Object.fromEntries(thresholds.map(({ key, fallback }) => [key, String(config?.[key] ?? fallback)])) as Record<RatioKey, string>;
}

function matchesConfig(saved: DtbPullConfigItem, input: UpdateDtbPullConfigInput) {
  const scopes = (values: string[]) => JSON.stringify([...new Set(values)].sort());
  return !!saved.scope_hash && !saved.scope_approval_required && saved.enabled === input.enabled &&
    saved.cron_expr === input.cron_expr && saved.timezone === input.timezone &&
    thresholds.every(({ key }) => saved[key] === input[key]) &&
    saved.auto_deliver_and_publish === input.auto_deliver_and_publish &&
    saved.max_deletions === input.max_deletions && saved.include_lineage === input.include_lineage &&
    saved.sync_dim_index === input.sync_dim_index && (saved.dim_index_source ?? null) === input.dim_index_source &&
    scopes(saved.catalog_whitelist ?? []) === scopes(input.catalog_whitelist);
}

interface DtbPullPanelProps {
  project: ProjectItem;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
}

const STATUS_META: Record<
  string,
  { label: string; tone: 'green' | 'info' | 'amber' | 'danger' }
> = {
  succeeded: { label: '拉取完成', tone: 'green' },
  polling: { label: '轮询中', tone: 'info' },
  downloading: { label: '下载中', tone: 'info' },
  submitted: { label: '已提交', tone: 'info' },
  needs_reconcile: { label: '提交未知（待核对）', tone: 'amber' },
  failed: { label: '失败', tone: 'danger' },
};

function isCircuitBreaker(batch: DtbPullBatchItem) {
  return batch.failure_category === 'circuit_breaker' || batch.error_code === 'CIRCUIT_BREAKER_TRIGGERED' ||
    !!batch.integrity_checks?.circuit_breaker_detail || !!batch.integrity_checks?.circuit_breaker_reason;
}

function collectionStatus(batch: DtbPullBatchItem) {
  if (isCircuitBreaker(batch)) return { tone: 'amber', label: '采集完成，交付暂停' } as const;
  if (batch.failure_category === 'truncated_or_count_mismatch') {
    return { tone: 'danger', label: '采集不完整' } as const;
  }
  return STATUS_META[batch.status];
}

function pullFeedback(batch: DtbPullBatchItem) {
  const prefix = `批次 ${batch.batch_id}`;
  if (isCircuitBreaker(batch)) return { kind: 'error', text: `${prefix} 触发熔断，暂停交付。请核对批次详情与采集范围。` } as const;
  if (batch.failure_category === 'truncated_or_count_mismatch') {
    return { kind: 'error', text: `${prefix} 来源截断或总数不一致，暂停交付。` } as const;
  }
  const failed = batch.status === 'failed' || batch.status === 'needs_reconcile' || batch.failure_category || batch.error_code;
  if (failed) return { kind: 'error', text: `${prefix} 需核对，详见批次记录。` } as const;
  const status = batch.status === 'succeeded'
    ? batch.snapshot_status === 'imported' ? '只读快照已交付，检索版本请核对构建结果' : '已完成采集，请核对交付状态'
    : STATUS_META[batch.status]?.label ?? '状态待核对';
  return { kind: 'ok', text: `${prefix} · ${status}` } as const;
}

export function dropSummary(reason?: string | null) {
  // Only display the structured warehouse drop comparison. Raw gateway errors may contain private details.
  if (reason === 'tables=0') return '快照未包含任何表';
  const delMatch = /^删除候选 (\d+) 张，超过上限 (\d+)$/.exec(reason ?? '');
  if (delMatch) return `删除候选 ${delMatch[1]} 张，超过上限 ${delMatch[2]} 张`;
  const match = /^baseline=(dtb_[\w-]+) (tables|columns|[\w-]+\.[\w-]+\.[\w-]+)=(\d+)->(\d+) max_drop=(0(?:\.\d+)?|1(?:\.0+)?)$/.exec(reason ?? '');
  if (!match) return null;
  const [, id, metric, before, after, ratio] = match;
  return formatDrop({
    baseline_batch_id: id, before: Number(before), after: Number(after), max_drop_ratio: Number(ratio),
    metric: metric === 'tables' || metric === 'columns' ? metric : 'single_table_columns', table_fqn: metric,
  });
}

function safeIdentifier(value: string | null | undefined, pattern: RegExp) {
  return value && pattern.test(value) ? value : null;
}

function formatDrop({ metric, before, after, baseline_batch_id, table_fqn, max_drop_ratio }: CircuitBreakerDetail) {
  const safeBefore = typeof before === 'number' && Number.isFinite(before) && before >= 0 ? before : null;
  const safeAfter = typeof after === 'number' && Number.isFinite(after) && after >= 0 ? after : null;
  if (metric === 'tables' && safeBefore === 0 && safeAfter === 0) return '快照未包含任何表 · 表数 0 → 0';
  const safeBaseline = safeIdentifier(baseline_batch_id, /^dtb_[\w-]+$/) ?? '未知';
  const safeTable = safeIdentifier(table_fqn, /^[\p{L}\p{N}_-]+\.[\p{L}\p{N}_-]+\.[\p{L}\p{N}_-]+$/u);
  const label = metric === 'tables' ? '表数' : metric === 'columns' ? '总列数' : safeTable ? `${safeTable} 列数` : '单表列数';
  const ratio = typeof max_drop_ratio === 'number' && Number.isFinite(max_drop_ratio) && max_drop_ratio >= 0 && max_drop_ratio <= 1
    ? max_drop_ratio.toLocaleString('zh-CN', { style: 'percent', maximumFractionDigits: 12 })
    : '未知';
  return `基准批次 ${safeBaseline} · ${label} ${safeBefore ?? '未知'} → ${safeAfter ?? '未知'} · 跌落上限 ${ratio}`;
}

function DropEvidence({ checks, compact = false }: { checks?: DtbIntegrityChecks; compact?: boolean }) {
  const comparison = checks?.circuit_breaker_detail ? formatDrop(checks.circuit_breaker_detail) : dropSummary(checks?.circuit_breaker_reason);
  const isDeletionLimit = !checks?.circuit_breaker_detail && !!comparison?.startsWith('删除候选');
  return <>
    {comparison && <p className="min-w-0 font-mono [overflow-wrap:anywhere]">{comparison}</p>}
    <p>{!compact && (isDeletionLimit ? '触发删除数量上限熔断，本批次未交付，' : '触发跌落比例熔断，本批次未交付，')}禁止手动放行，请核实上游来源、授权范围或阈值后重新拉取。</p>
  </>;
}

function scheduleTime(utc: string, timeZone: string) {
  if (!timeZone || timeZone === 'UTC') return null;
  try {
    return new Intl.DateTimeFormat('zh-CN', { timeZone, dateStyle: 'short', timeStyle: 'short', hour12: false }).format(new Date(utc));
  } catch {
    return null;
  }
}

function BuildDelivery({ batch, projectId, compact = false }: { batch: DtbPullBatchItem; projectId: string; compact?: boolean }) {
  const pipeline = buildWorkbenchPath({ projectId, view: 'builds', subView: 'pipeline' });
  const state = batch.build_status;
  const labels: Record<DtbPullBatchItem['build_status'], string> = {
    not_triggered: '候选构建未触发', pending_dispatch: '等待调度',
    queued: batch.build_task_id ? '构建已排队' : '构建结果待核对', running: '正在构建',
    failed: '构建失败', paused: '构建已暂停', superseded: '构建已被替代', unchanged: '快照内容未变，复用发布',
    published: '已发布',
  };
  const publication = (state === 'published' || state === 'unchanged') && batch.build_release_id;
  const current = publication && batch.build_is_current === true;
  const label = current ? '当前生效发布' : publication && batch.build_is_current === false ? '历史发布' : '发布号';
  return <>
    <StatusBadge tone={state === 'failed' ? 'danger' : state === 'paused' ? 'amber'
      : state === 'not_triggered' || state === 'superseded' ? 'neutral' : 'info'}>
      {labels[state] ?? '构建状态待核对'}
    </StatusBadge>
    {publication && <StatusBadge className="min-w-0 max-w-full whitespace-normal [overflow-wrap:anywhere]" tone={current ? 'green' : 'neutral'}>
      {label} · {publication}
    </StatusBadge>}
    {!compact && batch.build_job_id && <span className="min-w-0 font-mono">构建事件 · {batch.build_job_id}</span>}
    {!compact && batch.build_task_id && <span className="min-w-0 font-mono">执行任务 · {batch.build_task_id}</span>}
    {batch.build_error_code && <span>构建错误码 · {batch.build_error_code}</span>}
    {(batch.build_task_id || batch.build_job_id) && <Link className="rounded text-[var(--accent)] underline underline-offset-2 focus-visible:ring-2"
      to={batch.build_task_id ? `${pipeline}?job_id=${encodeURIComponent(batch.build_task_id)}` : pipeline}>
      {batch.build_task_id ? '查看构建任务' : compact ? '查看双轨构建' : '生效版本请查看双轨构建。'}
    </Link>}
  </>;
}

export function DtbPullPanel(props: DtbPullPanelProps) {
  if (props.project.type !== 'warehouse') return null;
  return <ProjectPullPanel key={props.project.project_id} {...props} />;
}

function ProjectPullPanel({ project, onUnauthorized }: DtbPullPanelProps) {
  const [overview, setOverview] = useState<DtbPullOverviewData | null>(null);
  const [overviewStale, setOverviewStale] = useState(false);
  const { loading, setLoading, loadError, setLoadError, banner, setBanner } = usePanelFeedback();

  const [page, setPage] = useState(1);
  const pageSize = 5;

  // Config form state synced from server overview
  const [enabled, setEnabled] = useState(false);
  const [cronExpr, setCronExpr] = useState('0 2 * * *');
  const [timezone, setTimezone] = useState('UTC');
  const [whitelistText, setWhitelistText] = useState('hive');
  const [maxDeletions, setMaxDeletions] = useState('0');
  const [ratios, setRatios] = useState(() => ratioDraft());
  const [autoDeliver, setAutoDeliver] = useState(true);
  const [needsApproval, setNeedsApproval] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [includeLineage, setIncludeLineage] = useState(true);
  const [syncDimIndex, setSyncDimIndex] = useState(false);
  const [dimIndexSource, setDimIndexSource] = useState('');
  const [editingConfig, setEditingConfig] = useState(false);
  const [savingConfig, setSavingConfig] = useState(false);
  const [triggering, setTriggering] = useState(false);
  const [terminateId, setTerminateId] = useState<string | null>(null);
  const [pendingBatchId, setPendingBatchId] = useState<string | null>(null);

  const guardRef = useRef(new RequestGenerationGuard());
  const config = overview?.config;
  const [uncertain, setUncertain] = useState<UpdateDtbPullConfigInput | null>(null);
  const [superseded, setSuperseded] = useState<string | null>(null);
  const dirty = editingConfig && !!config && (
    enabled !== config.enabled || cronExpr !== config.cron_expr || timezone !== config.timezone ||
    whitelistText !== config.catalog_whitelist?.join(', ') || maxDeletions !== String(config.max_deletions ?? 0) ||
    thresholds.some(({ key, fallback }) => ratios[key] === '' || Number(ratios[key]) !== (config[key] ?? fallback)) ||
    autoDeliver !== (config.auto_deliver_and_publish ?? true) ||
    includeLineage !== config.include_lineage || syncDimIndex !== config.sync_dim_index ||
    dimIndexSource !== (config.dim_index_source ?? '') || confirmed
  );

  const denied = useCallback((res: ApiResult<unknown>) => {
    if (res.kind !== 'unauthorized' && res.kind !== 'forbidden') return false;
    setUncertain(null);
    setSuperseded(null);
    setTerminateId(null);
    setWhitelistText('');
    setDimIndexSource('');
    setCronExpr('');
    setTimezone('');
    setOverview(null);
    setOverviewStale(false);
    setEditingConfig(false);
    setBanner(null);
    setLoadError({ code: res.code, message: '当前身份无权访问拉取计划。', requestId: res.requestId, kind: 'forbidden' });
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    return true;
  }, [onUnauthorized]);

  const syncFormFromOverview = useCallback((next: DtbPullOverviewData) => {
    setEnabled(next.config.enabled);
    setRatios(ratioDraft(next.config));
    setAutoDeliver(next.config.auto_deliver_and_publish ?? true);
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

  const loadOverview = useCallback(async (pending?: UpdateDtbPullConfigInput) => {
    const { generation, signal } = guardRef.current.next();
    setLoading(true);
    setLoadError(null);
    const res = await fetchDtbPullOverview(project.project_id, { page, pageSize }, signal);
    if (!guardRef.current.isCurrent(generation) || res.aborted) {
      return;
    }
    setLoading(false);
    if (denied(res)) return;
    if (res.ok && res.data) {
      const latest = res.data.latest_collection_batch;
      if (res.data.project_id !== project.project_id || res.data.project_type !== 'warehouse' ||
          (latest && (latest.project_id !== project.project_id || latest.scope_hash !== res.data.config?.scope_hash)) ||
          res.data.config?.project_id !== project.project_id || res.data.items?.some(batch => batch.project_id !== project.project_id)) {
        if (pending) {
          setBanner({ kind: 'error', text: '未能确认回读配置所属项目，请重新核对保存结果。' });
          return;
        }
        setOverview(null);
        setOverviewStale(true);
        setLoadError({ code: 'INVALID_RESPONSE', message: '无法核对批次所属项目，请刷新。', requestId: res.requestId, kind: 'error' });
        return;
      }
      setOverviewStale(false);
      setOverview(res.data);
      if (pending) {
        const saved = res.data.config;
        if (!saved.scope_hash) return;
        setUncertain(null);
        setConfirmed(false);
        setNeedsApproval(!!saved.scope_approval_required);
        if (!matchesConfig(saved, pending)) {
          setBanner({ kind: 'error', text: `回读配置与草稿不一致（范围摘要 ${saved.scope_hash}），请核对后再保存。` });
          return;
        }
        setBanner({ kind: 'ok', text: `回读确认配置已生效（范围摘要 ${saved.scope_hash}）。` });
        setEditingConfig(false);
      }
      syncFormFromOverview(res.data);
      return;
    } else {
      setOverviewStale(true);
      setLoadError({ ...toErrorState(res), message: '批次暂不可用，请重试。' });
    }
  }, [denied, page, project.project_id, syncFormFromOverview]);

  useEffect(() => {
    const guard = guardRef.current;
    void loadOverview();
    return () => guard.abort();
  }, [loadOverview, project.project_id]);

  const cancelConfig = () => {
    if (savingConfig) return;
    if (overview && !uncertain) syncFormFromOverview(overview);
    if (!uncertain) setBanner(null);
    setEditingConfig(false);
  };
  const editor = useDraftDismissal(dirty, savingConfig || (loading && !!uncertain), cancelConfig);

  const handleSaveConfig = async (event: FormEvent) => {
    event.preventDefault();
    if (uncertain || savingConfig || loading || !config || project.status !== 'active') return;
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
    const input: UpdateDtbPullConfigInput = {
      enabled,
      cron_expr: cronExpr.trim(),
      timezone: timezone.trim(),
      catalog_whitelist: whitelist,
      max_deletions: Number(maxDeletions),
      max_table_drop_ratio: Number(ratios.max_table_drop_ratio),
      max_column_drop_ratio: Number(ratios.max_column_drop_ratio),
      max_single_table_column_drop_ratio: Number(ratios.max_single_table_column_drop_ratio),
      auto_deliver_and_publish: autoDeliver,
      confirm_scope_change: needsApproval && confirmed,
      include_lineage: includeLineage,
      sync_dim_index: syncDimIndex,
      dim_index_source: syncDimIndex ? dimIndexSource.trim() : null,
    };
    const res = await updateDtbPullConfig(project.project_id, input);
    if (!guardRef.current.isCurrent(generation)) return;
    setSavingConfig(false);
    if (!res.ok && res.code === 'SCOPE_CONFIRMATION_REQUIRED') {
      setNeedsApproval(true);
      setConfirmed(false);
    }

    if (denied(res)) return;
    if (!res.ok && res.httpStatus >= 400 && res.httpStatus < 500 && res.httpStatus !== 408) {
      setBanner({ kind: 'error', text: `配置未保存，请核对范围、熔断阈值、Cron、时区和维值来源。(${res.code})` });
      return;
    }
    if (!res.ok || res.data?.project_id !== project.project_id || !matchesConfig(res.data, input)) {
      setUncertain(input);
      setBanner({ kind: 'error', text: '未能确认保存结果，须回读配置和范围摘要后才能再次保存。' });
      await loadOverview(input);
      return;
    }
    setBanner({
      kind: 'ok',
      text: `已保存 DTB 拉取配置与授权范围（摘要 ${res.data.scope_hash.slice(0, 12)}）。`,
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
        latest_collection_batch: null,
        latest_succeeded_batch_id: null,
        active_batch_id: null,
      });
      if (page === 1) await loadOverview();
      else setPage(1);
    } else if (overview && overview.config.auto_deliver_and_publish !== saved.auto_deliver_and_publish) {
      setOverview((current) => current && {
        ...current,
        config: saved,
        items: (current.items ?? []).map((item) => ({ ...item, manual_recovery_allowed: false })),
        latest_collection_batch: current.latest_collection_batch
          ? { ...current.latest_collection_batch, manual_recovery_allowed: false }
          : current.latest_collection_batch,
      });
      await loadOverview();
    } else {
      setOverview((current) => current && { ...current, config: saved });
    }
  };

  const handleTriggerPull = async () => {
    setTriggering(true);
    setBanner(null);
    const { generation } = guardRef.current.next();
    const res = await triggerDtbPull(project.project_id, '工作台手动拉取');
    if (!guardRef.current.isCurrent(generation)) return;
    setTriggering(false);

    if (denied(res)) return;
    if (!res.ok || res.data?.project_id !== project.project_id || res.data.scope_hash !== config?.scope_hash) {
      setBanner({ kind: 'error', text: `未确认拉取结果，请核对批次。(${res.code})` });
      await loadOverview();
      return;
    }
    setBanner(pullFeedback(res.data));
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
    if (!guardRef.current.isCurrent(generation)) return;
    setPendingBatchId(null);

    if (denied(res)) return;
    const preventImport = res.code === 'SNAPSHOT_STALE' || res.httpStatus === 409;
    if (preventImport || !res.ok || res.data?.project_id !== project.project_id || res.data.batch_id !== batch.batch_id || res.data.scope_hash !== batch.scope_hash) {
      const stale = res.code === 'SNAPSHOT_STALE';
      if (stale) setSuperseded(batch.batch_id);
      setBanner({ kind: 'error', text: stale ? '该候选快照已过期，请核对最新授权范围和批次。'
        : res.code === 'SNAPSHOT_NOT_DELIVERED' ? '尚未交付，核对最新批次后可重试（SNAPSHOT_NOT_DELIVERED）。'
        : `未确认批次处理结果，请核对交付状态。(${res.code})` });
      if (preventImport) {
        if (page === 1) await loadOverview();
        else setPage(1);
      } else if (reconcileAction !== 'confirm_import' || res.httpStatus < 400 || res.httpStatus >= 500) await loadOverview();
      return;
    }
    setBanner(reconcileAction === 'mark_failed_to_retry' && res.data.status === 'failed'
      ? { kind: 'ok', text: `已终止批次 ${batch.batch_id}，可重新发起全量拉取。` }
      : pullFeedback(res.data));
    await loadOverview();
  };

  const header = <PageHeader title="DTB 定时拉取" subtitle={project.name} />;
  if (loading && !overview) {
    return (
      <div className="space-y-5">
        {header}
        <RequestStateView state={{ kind: 'loading', label: `正在加载 ${project.project_id} 的 DTB 拉取配置与批次…` }} />
      </div>
    );
  }

  const errorNotice = loadError && (
    <RequestStateView state={{ ...loadError, onRetry: () => void loadOverview() }} />
  );
  if (loadError && (!overview || loadError.kind === 'forbidden')) return <div className="space-y-5">
    {header}
    {errorNotice}
  </div>;

  const unverified = !!loadError || overviewStale;
  const staleText = loading && overviewStale ? '正在重新核对…' : '待核对';
  const batches = overview?.items ?? [];
  const latest = unverified ? undefined : overview?.latest_collection_batch ?? (overview?.page === 1 ? batches[0] : undefined);
  const latestStatus = latest && collectionStatus(latest);
  const terminate = batches.find(batch => batch.batch_id === terminateId && batch.status === 'needs_reconcile');
  const localSchedule = config?.next_trigger_at_utc && scheduleTime(config.next_trigger_at_utc, config.timezone);
  const blocked = latest && isCircuitBreaker(latest);
  const checks = latest?.integrity_checks;
  const truncated = latest?.failure_category === 'truncated_or_count_mismatch';
  const complete = latest?.status === 'succeeded' && checks?.attachment_complete &&
    checks.pagination_contiguous && checks.total_count_matched && checks.business_status_ok &&
    checks.scope_authorized && checks.snapshot_immutable_staged;
  const total = overview?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const approvedSources = config?.approved_dim_index_sources ?? [];
  const busy = loading || triggering || savingConfig || !!pendingBatchId;
  const archived = project.status !== 'active';

  const notice = <ActionBanner banner={banner} testId="dtb-pull-banner" />;

  return (
    <div data-testid="dtb-pull-panel" className="min-w-0 space-y-5 tabular-nums [overflow-wrap:anywhere] [&_button:focus-visible]:ring-2">
      <PageHeader title="DTB 定时拉取" subtitle={`${project.name} · 定时和手动拉取均采集授权范围内的全量元数据。`} actions={
        <Button data-testid="btn-refresh-dtb-overview" disabled={busy} loading={loading}
          leadingIcon={<RefreshCw size={16} aria-hidden />} onClick={() => void loadOverview()}>刷新批次</Button>
      } />
      <Panel padded={false} className="grid grid-cols-2 gap-px overflow-hidden bg-[var(--line)] text-[13px] leading-5 text-[var(--sub)] 2xl:grid-cols-4 [&>section]:min-w-0 [&>section]:space-y-2 [&>section]:bg-[var(--paper)] [&>section]:p-4 [&_h2]:text-sm [&_h2]:font-semibold [&_h2]:text-[var(--ink)]">
        <section aria-label="计划与执行身份">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2>计划与执行身份</h2>
            {unverified && <StatusBadge tone="amber">{staleText}</StatusBadge>}
          </div>
          <div>
            <p>Cron · <span className="font-mono text-[var(--ink)]">{config?.cron_expr || '未知'}</span> · {config?.timezone || '未知'}</p>
            {archived ? '归档项目已暂停调度'
              : config?.scope_approval_required ? '等待范围核准'
              : config?.enabled === false ? '定时未开启'
              : config?.next_trigger_at_utc ? <>
                {localSchedule && <span className="block">下次计划 · {localSchedule} {config.timezone}</span>}
                <span>{localSchedule ? 'UTC · ' : '下次计划：'}{config.next_trigger_at_utc}</span>
              </> : '下次计划待确认'}
          </div>
          <StatusBadge data-testid="dtb-pull-key-status" tone={config?.pull_key_bound ? 'green' : 'amber'}
            className="whitespace-normal" icon={<KeyRound size={14} aria-hidden />}>
            {config?.pull_key_bound ? 'Service Pull Key 已绑定' : '未绑定项目 Service Pull Key (412)'}
          </StatusBadge>
          <p className="text-xs text-[var(--muted)]">拉取使用项目 Service Pull Key；个人取样使用个人凭据。</p>
          <p className="flex flex-wrap gap-2"><span>自动交付并发布</span><strong className="text-[var(--ink)]">
            {config?.auto_deliver_and_publish === true ? '开启' : config?.auto_deliver_and_publish === false ? '手动模式' : '未知'}
          </strong></p>
          <div className="flex flex-wrap gap-2 pt-1">
            <Button size="sm" data-testid="btn-edit-dtb-config" aria-haspopup="dialog"
              disabled={busy || archived || unverified || !overview}
              onClick={() => {
                if (!overview) return;
                syncFormFromOverview(overview);
                setBanner(null);
                setEditingConfig(true);
              }}>拉取设置</Button>
            <Button size="sm" variant="primary" loading={triggering} leadingIcon={<Play size={16} aria-hidden />}
              data-testid="btn-trigger-dtb-pull"
              disabled={busy || archived || unverified || !config?.pull_key_bound || config.scope_approval_required || !!overview?.active_batch_id}
              onClick={() => void handleTriggerPull()}>{triggering ? '拉取中…' : '立即手动拉取'}</Button>
          </div>
        </section>
        <section aria-label="最近采集">
          <h2>最近采集</h2>
          <div className="space-y-1">
            <p className="text-[var(--muted)]">最近批次</p>
            <p className="min-w-0 select-all font-mono text-sm text-[var(--ink)] [overflow-wrap:anywhere]">
              {latest?.batch_id ?? (unverified ? staleText : total === 0 ? '暂无采集' : '待核对')}
            </p>
            {latestStatus && <StatusBadge tone={latestStatus.tone}>{latestStatus.label}</StatusBadge>}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <span>拉取完整性</span>
            <StatusBadge data-testid="dtb-latest-integrity-badge" tone={truncated || blocked ? 'danger' : complete ? 'green' : 'neutral'}>
              {unverified ? staleText : blocked ? '采集触发熔断，暂停交付' : truncated ? '截断或总数不一致' : complete ? '完整' : '未知'}
            </StatusBadge>
          </div>
          {blocked && <div className="space-y-1 rounded-lg bg-[var(--rail)] p-2 text-xs leading-5">
            <DropEvidence checks={checks} compact />
          </div>}
          {!unverified && overview?.active_batch_id && <p>在途批次 · {overview.active_batch_id}</p>}
        </section>
        <section aria-label="最新已交付批次 · B_latest">
          <h2>最新已交付批次 · B_latest</h2>
          <p aria-label="当前在线 B_latest" className="min-w-0 select-all font-mono text-sm text-[var(--accent)] [overflow-wrap:anywhere]">
            {unverified ? staleText : config?.current_batch_id === null ? '尚未交付' : config?.current_batch_id ?? '未知'}
          </p>
          <p>授权代次 · <strong aria-label="授权代次" className="text-[var(--ink)]">{config?.scope_epoch ?? '未知'}</strong></p>
          <p>授权范围：{config?.catalog_whitelist?.join('、') || '未知'}</p>
          <p>删除候选上限：{config?.max_deletions === 0 ? '未启用' : config?.max_deletions ?? '未知'} · 维值索引 · {config?.sync_dim_index ? '同步已批准的枚举' : '未开启同步'}</p>
        </section>
        <section aria-label="关联构建与生效发布">
          <h2>关联构建与生效发布</h2>
          <p>最近采集批次的构建结果</p>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            {latest ? <BuildDelivery compact batch={latest} projectId={project.project_id} /> : unverified ? staleText : total > 0 ? '待核对' : '暂无关联构建'}
          </div>
          <p className="rounded-lg bg-[var(--tint2)] p-2 text-xs leading-5">问数按 B_latest 核验表列。检索使用已生效发布中的快照，构建失败时保留原发布。</p>
        </section>
      </Panel>

      {!editingConfig && notice}

      <AccessibleModal
        open={editingConfig}
        title="定时拉取设置"
        onClose={editor.dismiss}
        maxWidthClass="max-w-3xl"
      >
        <form
          data-testid="dtb-pull-config-form"
          onSubmit={(e) => void handleSaveConfig(e)}
          className="space-y-4"
        >
          {notice}
          {uncertain && <Button disabled={loading} onClick={() => void loadOverview(uncertain)}>重新核对保存结果</Button>}
          <fieldset disabled={archived || busy || !!uncertain} className="min-w-0 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-[15px] font-semibold">授权范围与拉取策略</h3>
              <span className="font-mono text-[12px] text-[var(--muted)]">
                采集范围摘要 · {config?.scope_hash.slice(0, 12) ?? '-'}
              </span>
            </div>

            <div className="grid gap-3.5 grid-cols-2">
              <TextField
                id="dtb-whitelist-input" data-testid="input-dtb-whitelist"
                label="授权库表范围白名单（逗号分隔 `catalog` 或 `catalog.database`）" mono
                value={whitelistText} onValue={value => { setWhitelistText(value); setConfirmed(false); }}
                placeholder="例如 hive.air_dw, hive.hotel_dw"
              />

              <div className="grid grid-cols-2 gap-2.5">
                <TextField
                  id="dtb-cron-input" data-testid="input-dtb-cron" label="定时 Cron 表达式" mono
                  value={cronExpr} onValue={setCronExpr}
                />
                <TextField
                  id="dtb-tz-input" data-testid="input-dtb-timezone" label="调度时区" mono
                  value={timezone} onValue={setTimezone}
                />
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
                <span>采集任务血缘</span>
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
              <SelectField
                id="dtb-dim-source" data-testid="input-dtb-dim-source" label="已批准维度枚举数据源标识（仅允许平台管理员预置白名单）" mono
                required
                value={approvedSources.includes(dimIndexSource) ? dimIndexSource : ''}
                onChange={(e) => {
                  setDimIndexSource(e.target.value);
                  setConfirmed(false);
                }}
              >
                <option value="">请选择已批准的数据源，或关闭同步</option>
                {approvedSources.map((source) => <option key={source}>{source}</option>)}
              </SelectField>
            )}

            <fieldset className="space-y-2">
              <legend className="text-[13px] font-semibold">熔断阈值（0–1，按小数填写）</legend>
              <div className="grid gap-3 grid-cols-3">
                {thresholds.map(({ key, label }) => (
                  <TextField key={key} id={`dtb-${key}`} label={label} type="number" min={0} max={1} step="any" required
                    value={ratios[key]} onValue={value => setRatios(current => ({ ...current, [key]: value }))} />
                ))}
              </div>
              <label className="inline-flex items-center gap-2 text-[13px]">
                <input type="checkbox" checked={autoDeliver} onChange={event => setAutoDeliver(event.target.checked)} />
                自动交付并发布
              </label>
              <p className="text-xs text-[var(--sub)]">仅对比相同授权范围。熔断后无法手动放行，请核实来源和范围后重新拉取。</p>
            </fieldset>
            <TextField id="dtb-deletions" label="删除候选表数上限" type="number" min={0} required
              value={maxDeletions} onValue={setMaxDeletions} className="max-w-40" />
            {needsApproval && (
              <label className="flex items-start gap-2 text-[13px] text-[var(--warning)]">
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
                仅对相同范围的完整快照推断删除候选。填 0 关闭删除数量上限，三项比例熔断仍生效。
              </span>
              <Button className="ml-auto" onClick={editor.dismiss}>取消</Button>
              <Button type="submit" variant="primary" loading={savingConfig} data-testid="btn-save-dtb-config"
                disabled={savingConfig || archived || (needsApproval && !confirmed)}>
                {savingConfig ? '保存中…' : '保存拉取配置'}
              </Button>
            </div>
          </fieldset>
        </form>
      </AccessibleModal>
      {editor.confirmation}
      <AccessibleModal open={!!terminate} tone="danger" title="终止拉取批次" onClose={() => setTerminateId(null)}>
        <p className="min-w-0 [overflow-wrap:anywhere]">批次 {terminateId} 的提交结果仍待核对。确认后将标记为失败并解锁重新拉取，请先核对上游任务状态。</p>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setTerminateId(null)}>取消</Button>
          <Button variant="danger" disabled={busy || archived || !!loadError || !terminate} onClick={() => {
            if (!terminate) return;
            setTerminateId(null);
            void handleBatchAction(terminate, 'mark_failed_to_retry');
          }}>确认终止</Button>
        </div>
      </AccessibleModal>

      <Panel variant="section" title="元数据拉取批次流水" badge={<StatusBadge tone="neutral">共 {total} 条批次</StatusBadge>}>

        {errorNotice ?? (loading ? (
          <RequestStateView state={{ kind: 'loading', label: '正在刷新当前范围的批次…' }} />
        ) : total === 0 ? (
          <div data-testid="dtb-batches-empty">
            <EmptyState title="当前范围暂无 DTB 元数据拉取记录。" description="确认项目已绑定 Service Pull Key 与白名单范围后点击「立即手动拉取」。" />
          </div>
        ) : batches.length === 0 ? (
          <div data-testid="dtb-batches-empty-page" className="space-y-3">
            <EmptyState
              title={`当前第 ${page} 页暂无记录（共 ${total} 条批次）`}
              description="当前页已超出可用范围，可返回有效页继续查看批次记录。"
              action={<Button size="sm" disabled={busy} onClick={() => setPage(totalPages)}>返回第 {totalPages} 页</Button>}
            />
            <PageControls prefix="dtb" page={page} totalPages={totalPages} setPage={setPage} busy={busy} />
          </div>
        ) : (
          <div data-testid="dtb-batches-list" className="space-y-3">
            {batches.map((batch) => {
              const meta = collectionStatus(batch);
              const checks = batch.integrity_checks;
              const truncated = batch.failure_category === 'truncated_or_count_mismatch';
              const fuseTripped = isCircuitBreaker(batch);
              const current = batch.batch_id === config?.current_batch_id && batch.scope_hash === config?.scope_hash;
              const canImport = !current && !fuseTripped && batch.manual_recovery_allowed === true && batch.batch_id !== superseded &&
                !batch.failure_category && !batch.error_code &&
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
                  className="wb-card space-y-3 p-5 text-[13px]"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      <span className="min-w-0 select-all font-mono text-[13px] font-semibold [overflow-wrap:anywhere]">{batch.batch_id}</span>
                      <StatusBadge dot tone={meta?.tone ?? 'neutral'} data-testid={`dtb-batch-status-${batch.batch_id}`}>
                        {meta?.label ?? '状态未知'}
                      </StatusBadge>
                      {batch.scope_changed && <StatusBadge tone="amber">范围已变更</StatusBadge>}
                      {!batch.deletion_inference_allowed && (
                        <StatusBadge tone="neutral" data-testid={`dtb-batch-no-del-${batch.batch_id}`}>禁止推断删表</StatusBadge>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                      {canImport && (
                        <Button variant="primary" disabled={busy || archived} loading={pendingBatchId === batch.batch_id}
                          onClick={() => void handleBatchAction(batch, 'confirm_import')}>
                          {pendingBatchId === batch.batch_id ? '核验中…' : '人工核对并放行导入'}
                        </Button>
                      )}
                      {isResumable && (
                        <Button variant="primary" data-testid={`btn-resume-dtb-batch-${batch.batch_id}`}
                          disabled={busy || archived} loading={pendingBatchId === batch.batch_id}
                          onClick={() => void handleBatchAction(batch, 'continue_poll')}>
                          {pendingBatchId === batch.batch_id ? '轮询中…' : '继续轮询'}
                        </Button>
                      )}
                      {batch.status === 'needs_reconcile' && (
                        <Button variant="danger" data-testid={`btn-reconcile-dtb-batch-${batch.batch_id}`}
                          disabled={busy || archived} onClick={() => setTerminateId(batch.batch_id)}>
                          终止并解锁重拉
                        </Button>
                      )}
                    </div>
                  </div>

                  <div className="grid gap-3 rounded-lg bg-[var(--tint2)] p-3 tabular-nums text-[var(--sub)] grid-cols-3 xl:grid-cols-5">
                    <span>
                      表字段行数：<strong className="text-[var(--ink)]">{batch.table_row_count}</strong>
                      {batch.table_expected_total != null && ` / 预期 ${batch.table_expected_total}`}
                      （页数 {batch.table_pages_received}
                      {batch.table_pages_expected != null ? `/${batch.table_pages_expected}` : ''}）
                    </span>
                    {batch.include_lineage && (
                      <span>
                        任务行数：<strong className="text-[var(--ink)]">{batch.task_row_count ?? '未知'}</strong>
                        {batch.task_expected_total != null && ` / 预期 ${batch.task_expected_total}`}
                      </span>
                    )}
                    {!batch.include_lineage && <span>血缘未采集</span>}
                    {batch.status === 'succeeded' && <span>
                      <span>快照规模</span> · {batch.table_fqns?.length ?? '未知'} 张表 · {checks?.total_columns ?? '未知'} 列
                    </span>}
                    <span>变更表数：{batch.changed_table_count}</span>
                    <span>
                      {batch.trigger_mode === 'scheduled' ? '定时拉取' : '手动拉取'}
                      {batch.triggered_by_user_id ? ` · ${batch.triggered_by_user_id}` : ''} · {batch.started_at_utc}
                    </span>
                  </div>

                  <div className="space-y-2">
                    <Toolbar>
                    {batch.snapshot_status === 'staged_readonly' && <StatusBadge tone={fuseTripped ? 'danger' : 'amber'}>
                      {fuseTripped ? '已触发熔断，暂停交付' : canImport ? '只读暂存，待核验交付'
                        : config?.auto_deliver_and_publish === true && !batch.error_code && !batch.failure_category &&
                          batch.batch_id === overview?.latest_succeeded_batch_id && batch.batch_id !== superseded &&
                          batch.scope_hash === config.scope_hash && !config.scope_approval_required
                          ? '只读暂存，等待自动交付' : '只读暂存，当前不可交付'}
                    </StatusBadge>}
                    {batch.snapshot_status === 'imported' && <StatusBadge tone="green">
                      {current ? '已交付（B_latest）' : '只读快照已交付'}
                    </StatusBadge>}
                    {batch.snapshot_status === 'rejected' && <StatusBadge tone="danger">快照已拒绝</StatusBadge>}
                    <BuildDelivery batch={batch} projectId={project.project_id} />
                    </Toolbar>
                    {batch.manifest_sha256 && (
                      <p className="min-w-0 font-mono text-[12px] text-[var(--sub)] [overflow-wrap:anywhere]">清单 SHA-256 · <span className="select-all">{batch.manifest_sha256}</span></p>
                    )}
                    {truncated && <Notice tone="danger">来源截断或总数不一致，禁止推断删表和交付。请核对分页与预期总数后重新拉取。</Notice>}
                    {fuseTripped && <Notice tone="warning"><DropEvidence checks={checks} /></Notice>}
                    {batch.failure_category === 'deletion_limit_exceeded' && (
                      <Notice tone="warning">删除候选表数超过上限，已暂停交付。请核对范围和清单。</Notice>
                    )}
                    {[
                      { label: '变更表', tables: batch.changed_tables },
                      { label: '删除候选', tables: batch.deletion_candidates },
                    ].map(({ label, tables }) => tables && tables.length > 0 && (
                      <details key={label}>
                        <summary className="cursor-pointer rounded text-[var(--accent)] focus-visible:ring-2">{label}（{tables.length}）</summary>
                        <ul className="min-w-0 max-h-44 overflow-auto font-mono [overflow-wrap:anywhere]">
                          {tables.map((table) => <li className="select-all" key={table}>{table}</li>)}
                        </ul>
                      </details>
                    ))}
                  </div>

                  {batch.table_artifact_sha256 && <p className="font-mono text-[12px] text-[var(--muted)]">
                    sha256: {batch.table_artifact_sha256.slice(0, 12)}…
                  </p>}
                  <div className="flex flex-wrap items-center gap-2 border-t border-[var(--line)] pt-3">
                    <strong>完整性核对</strong>
                    {(
                      [
                        ['业务状态', checks?.business_status_ok],
                        ['附件完整', checks?.attachment_complete],
                        ['分页连续', checks?.pagination_contiguous],
                        ['总数一致', checks?.total_count_matched],
                        ['范围授权', checks?.scope_authorized],
                        ['只读暂存', checks?.snapshot_immutable_staged],
                      ] as const
                    ).map(([label, ok]) => (
                      <StatusBadge key={label} tone={ok == null ? 'neutral' : ok ? 'green' : 'amber'}>
                        {label} · {ok == null ? '未知' : ok ? '通过' : '未核验通过'}
                      </StatusBadge>
                    ))}
                  </div>

                  {(batch.failure_stage || batch.error_message) && (
                    <Notice role="note" data-testid={`dtb-batch-error-${batch.batch_id}`}
                      tone={batch.status === 'needs_reconcile' ? 'warning' : 'danger'}>
                      <div className="min-w-0 break-words">
                        <span>
                          阶段：{batch.failure_stage ?? batch.current_stage} · 分类：
                          {batch.failure_category ?? '-'} · 错误码：{batch.error_code ?? '-'}
                        </span>
                        {batch.failure_category === 'auth_error' && <p>请核对项目拉取凭据和授权范围后重试。</p>}
                      </div>
                    </Notice>
                  )}
                </article>
              );
            })}

            <PageControls prefix="dtb" page={page} totalPages={totalPages} setPage={setPage} busy={busy} />
          </div>
        ))}
      </Panel>
    </div>
  );
}
