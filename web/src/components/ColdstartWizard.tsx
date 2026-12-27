import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { components } from '../api/schema.generated';
import { RequestGenerationGuard, reportUnauthorized, type ApiRequestOptions } from '../lib/apiClient';
import { listBuilds, type BuildPage } from '../lib/buildsApi';
import { confirmGrains, fetchZoneBCatalogTree, listTemplates, loadGrains, loadTable, startColdstart } from '../lib/coldstartApi';
import { buildWorkbenchPath } from '../lib/routes';
import { isValidGrainResult, type GrainAction, type GrainDeclarationItem, type ZoneBCatalogTableEntry } from '../lib/warehouseApi';
import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField, TextField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';
import { FeedbackScan } from './FeedbackScan';
import { ColumnEditor, GroupPreview, grainErrorReasons } from './ZoneBGrainPanel';

type Schema = components['schemas'];
type Props = {
  project: Schema['ProjectItem'];
  canScan: boolean;
  canReadKnowledge?: boolean;
  canReadBuilds?: boolean;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
  onDenied: () => void;
  onScanned: () => void;
  promotionSlot?: ReactNode;
};
type CatalogRow = Pick<ZoneBCatalogTableEntry, 'catalog_name' | 'database_name' | 'table_name' | 'table_layer' | 'table_comment' | 'table_fqn'>;
type Table = CatalogRow & { layer: string; grain?: GrainDeclarationItem };
type Proof = { label: 'D2 已确认' | 'B1 原始粒度'; columns: string[] };
function proof(grain?: GrainDeclarationItem): Proof | null {
  if (grain?.state === 'CONFIRMED') return { label: 'D2 已确认', columns: grain.columns };
  if (grain?.raw_grain_candidates.length) return { label: 'B1 原始粒度', columns: grain.raw_grain_candidates };
  return null;
}

const text = (value: unknown) => typeof value === 'string';
const nullableText = (value: unknown) => value === null || text(value);
const count = (value: number) => Number.isSafeInteger(value) && value >= 0;
const strings = (value: unknown) => Array.isArray(value) && value.every(text);
const groups = (value: unknown) => Array.isArray(value) && value.every(strings);
const dictionary = (value: unknown) => !!value && typeof value === 'object' && !Array.isArray(value);
function validPage(page: BuildPage | Schema['TemplatePage']) {
  return [page.page, page.page_size, page.total, page.total_pages].every(count) && page.page > 0 && page.page_size > 0 &&
    page.total_pages === Math.ceil(page.total / page.page_size) && Array.isArray(page.items) &&
    page.items.length <= Math.min(page.page_size, page.total);
}
function catalogRows(tree: Schema['ZoneBCatalogTreeData']): Table[] | null {
  const { catalogs = [], batch_id, total_tables, queryable_count, lineage_only_count } = tree;
  if (!Array.isArray(catalogs) || (batch_id !== undefined && !nullableText(batch_id)) ||
      (tree.personal_key_required !== undefined && typeof tree.personal_key_required !== 'boolean') ||
      (tree.snapshot_at_utc !== undefined && !nullableText(tree.snapshot_at_utc)) ||
      ![total_tables, queryable_count, lineage_only_count].every(count)) return null;
  const rows: Table[] = [];
  for (const catalog of catalogs) {
    if (!catalog || !text(catalog.catalog_name) || !count(catalog.database_count) || !count(catalog.table_count) ||
        (catalog.databases !== undefined && !Array.isArray(catalog.databases))) return null;
    for (const db of catalog.databases ?? []) {
      if (!db || !text(db.database_name) || !count(db.table_count) || (db.tables !== undefined && !Array.isArray(db.tables))) return null;
      for (const t of db.tables ?? []) {
        if (!t || ![t.table_name, t.table_layer, t.table_comment, t.table_fqn, t.query_policy, t.b1_sha256].every(text) ||
            t.catalog_name !== catalog.catalog_name || t.database_name !== db.database_name || !t.table_fqn ||
            ![t.column_count, t.partition_count, t.unknown_seq_count, t.diff_count, t.diagnostic_count].every(count)) return null;
        const { catalog_name, database_name, table_name, table_layer, table_comment, table_fqn } = t;
        rows.push({ catalog_name, database_name, table_name, table_layer, table_comment, table_fqn, layer: describeLayer(t) });
      }
    }
  }
  return rows;
}

function validJob(job: Schema['BuildItem']) {
  return !!job && job.storage_backend === 'postgresql' && !!job.job_id && !!job.status &&
    [job.job_id, job.status, job.mode, job.stage, job.trigger_reason, job.created_at].every(text) &&
    [job.graph_count, job.graph_total, job.chunk_count, job.chunk_total, job.reused_chunks].every(count) &&
    (job.document_mode == null || ['bootstrap', 'continuous', 'frozen'].includes(job.document_mode)) &&
    (job.integrity == null || ['verified', 'pending', 'failed'].includes(job.integrity)) &&
    (job.online_recall == null || typeof job.online_recall === 'boolean') &&
    [job.a_version, job.b_version, job.c_commit, job.release_id, job.failure].every(nullableText);
}
function validDiff(diff: Schema['BuildDiff']) {
  return !!diff && [diff.job_id, diff.base_release_id, diff.c_commit, diff.a_snapshot, diff.rules_version,
    diff.policy_version, diff.generated_at, diff.gate].every(text) &&
    [diff.base_snapshot_id, diff.target_snapshot_id, diff.scope_hash].every(nullableText) &&
    dictionary(diff.counts) && Object.values(diff.counts).every(count) && dictionary(diff.disabled) && Object.values(diff.disabled).every(strings) &&
    strings(diff.affected) && strings(diff.documents) && typeof diff.impact_known === 'boolean' && typeof diff.stale === 'boolean' &&
    (diff.next_cursor === null || count(diff.next_cursor)) && Array.isArray(diff.entries) && diff.entries.every(item => item &&
      [item.table_ref, item.diff_type, item.risk].every(text) && [item.reasons, item.evidence, item.paths, item.fields].every(strings));
}
function validImpact(impact: Schema['AssetImpact']) {
  return !!impact && text(impact.ref) && ['hidden', 'quarantine', 'recovered'].includes(impact.status) &&
    Array.isArray(impact.causes) && impact.causes.every(reason => reason && nullableText(reason.recovery_basis) &&
      [reason.id, reason.ref, reason.definition_sha256, reason.cause_code, reason.trigger_evidence, reason.reason].every(text));
}
function buildSummary(page: BuildPage) {
  if ((page.impacts_verified !== undefined && typeof page.impacts_verified !== 'boolean') ||
      (page.impacts !== undefined && (!Array.isArray(page.impacts) || !page.impacts.every(validImpact))) ||
      !validPage(page) || page.page !== 1 || !page.items.every(validJob) ||
      (page.current !== null && !validJob(page.current)) || (page.report !== null && !validDiff(page.report)) ||
      !nullableText(page.active_job_id) || page.active_job_id === '') return null;
  return { active_job_id: page.active_job_id, current: page.current && { release_id: page.current.release_id } };
}

function templateSummary(page: Schema['TemplatePage']) {
  if (!validPage(page)) return null;
  const items = [];
  for (const t of page.items) {
    if (!t || ![t.template_id, t.template_hash, t.b_batch_id, t.normalized_template, t.status].every(text) ||
        !count(t.frequency) || !count(t.distinct_source_count) || !strings(t.tables) || !strings(t.columns) ||
        ![t.joins, t.filters, t.aggregations].every(groups)) return null;
    const { template_id, frequency, tables, columns, aggregations, pre_aggregated_metrics = {}, anti_double_agg_warnings = [], b3_evidence_unavailable = false } = t;
    if (!dictionary(pre_aggregated_metrics) || !Object.values(pre_aggregated_metrics).every(strings) ||
        !strings(anti_double_agg_warnings) || typeof b3_evidence_unavailable !== 'boolean') return null;
    items.push({ template_id, frequency, tables, columns, aggregations, pre_aggregated_metrics, anti_double_agg_warnings, b3_evidence_unavailable });
  }
  return { items, page: page.page, total: page.total, total_pages: page.total_pages };
}
const line = 'flex flex-wrap items-center gap-2';
const link = 'text-[var(--accent)] underline underline-offset-4';
const note = 'text-sm text-[var(--muted)]';
const steps = ['确定主题与发布范围', '采集 SQL 线索或按表引导', '指标转正与发布'];
const facets = { catalog_name: 'Catalog', database_name: '数据库', layer: '表层' };
type Facet = keyof typeof facets;
const facetKeys = Object.keys(facets) as Facet[];

const selectable = (selected: boolean) => 'min-w-0 whitespace-normal ' + (selected
  ? 'border-[var(--accent)] bg-[var(--tint)] font-semibold text-[var(--accent)] ring-1 ring-[var(--accent)]' : '');
function describeLayer(table: Pick<CatalogRow, 'table_name' | 'table_layer'>) {
  if (table.table_layer?.trim()) return table.table_layer;
  const prefix = /^(ods|dwd|dws|dim|ads|dwm|stg)_/i.exec(table.table_name)?.[1];
  return prefix ? `${prefix.toUpperCase()}（前缀推断）` : '未标注';
}

function useScope({ project: { project_id: id, status }, canReadKnowledge = true, onUnauthorized }: Props) {
  const [tables, setTables] = useState<Table[]>([]);
  const [batch, setBatch] = useState('');
  const [message, setMessage] = useState('');
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  const guard = useRef(new RequestGenerationGuard());
  useEffect(() => {
    if (!canReadKnowledge) return;
    const requests = guard.current;
    const { signal } = requests.next();
    setLoading(true);
    setMessage('');
    setTables([]);
    async function read() {
      const tree = await fetchZoneBCatalogTree(id, {}, signal);
      if (signal.aborted || reportUnauthorized(tree, onUnauthorized)) return;
      const data = tree.data;
      const rows = tree.ok && data?.project_id === id ? catalogRows(data) : null;
      if (!rows || !data) {
        setMessage(tree.httpStatus === 403 ? '无权查看 B 区目录。' : 'B 区目录读取失败。');
        return;
      }
      if (!data.batch_id || !rows.length) return setMessage('暂无 B 区快照，请先确认导入 DTB 数据。');
      setBatch(data.batch_id);
      if (status !== 'active') return setTables(rows);
      const grains = await loadGrains(id, data.batch_id, signal);
      if (signal.aborted || reportUnauthorized(grains, onUnauthorized)) return;
      if (!grains.ok) setMessage(grains.httpStatus === 403 ? '无权读取粒度声明。' : '粒度声明读取失败或快照已变化，请刷新范围。');
      const byName = new Map(grains.data?.map(g => [g.table_fqn, g]));
      setTables(rows.map(item => ({ ...item, grain: byName.get(item.table_fqn) })));
    }
    void read().finally(() => { if (!signal.aborted) setLoading(false); });
    return () => requests.abort();
  }, [id, status, canReadKnowledge, revision, onUnauthorized]);
  return { tables, batch, loading, message, refresh: () => setRevision(n => n + 1) };
}

function TableDetail({ id, batch, name, onUnauthorized, grain, confirm }: Pick<Props, 'onUnauthorized'> & {
  id: string; batch: string; name: string; grain?: GrainDeclarationItem; confirm: (items: GrainAction['items']) => void;
}) {
  const [draft, setDraft] = useState('');
  const [columns, setColumns] = useState<Schema['ZoneBColumnDetail'][] | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    const requests = new RequestGenerationGuard();
    const { signal } = requests.next();
    void loadTable(id, batch, name, signal).then(result => {
      if (signal.aborted || reportUnauthorized(result, onUnauthorized)) return;
      const detail = result.data;
      if (!result.ok || detail?.project_id !== id || detail.table_fqn !== name || detail.batch_id !== batch) {
        setError(result.httpStatus === 403 ? '无权读取表详情。' : '无法核对表详情，请刷新范围。');
      } else setColumns(detail.columns ?? []);
    });
    return () => requests.abort();
  }, [id, batch, name, onUnauthorized]);
  return <aside className="max-h-56 overflow-y-auto rounded-lg bg-[var(--tint)] p-3">
    <h4 className="font-semibold">{name} · 物理列</h4>
    {error || (columns ? columns.map(c => <p key={c.column_name}>{c.column_name} · {c.data_type} {c.column_business_comment || c.column_comment || c.comment}</p>) : '正在读取列信息…')}
    {columns?.length && grain && !grain.raw_grain_candidates.length && ['UNCONFIRMED', 'REVOKED'].includes(grain.state) ?
      <ColumnEditor row={grain} value={draft} edit={setDraft} availableColumns={new Set(columns.map(c => c.column_name))}
        confirm={selected => confirm([{ table_fqn: name, batch_id: batch, scope_hash: grain.scope_hash,
          schema_core_hash: grain.schema_core_hash, columns: selected }])}/> : null}
  </aside>;
}

function ScopePreview({ id, batch, tables, active, refresh, onUnauthorized, busy, setBusy }: Pick<Props, 'onUnauthorized'> & {
  id: string; batch: string; tables: Table[]; active: boolean; refresh: () => void;
  busy: boolean; setBusy: (value: boolean) => void;
}) {
  const [name, inspect] = useState('');
  const [notice, setNotice] = useState('');
  const guard = useRef(new RequestGenerationGuard());
  useEffect(() => {
    const requests = guard.current;
    return () => requests.abort();
  }, []);
  const topics = new Map(tables.map(t => [t.table_fqn, [t.catalog_name, t.database_name, t.layer].join(' / ')]));
  async function confirm(items: GrainAction['items']) {
    if (busy || !active || !items.length || items.length > 200) return;
    setBusy(true);
    setNotice('');
    const { signal } = guard.current.next();
    const result = await confirmGrains(id, batch, items, signal);
    if (signal.aborted) return;
    setBusy(false);
    if (reportUnauthorized(result, onUnauthorized)) return;
    if (result.httpStatus === 403) return setNotice('无权确认粒度，请检查知识资产权限。');
    const rows = result.data?.items;
    if (!result.ok || !Array.isArray(rows)) {
      setNotice('无法确认声明提交结果，请核对刷新后的快照和列。');
    } else {
      const results = new Map(rows.filter(isValidGrainResult).map(row => [row.table_fqn, row]));
      const failed = items.flatMap(({ table_fqn }) => {
        const row = results.get(table_fqn);
        if (row?.state === 'CONFIRMED' && !row.error_code) return [];
        const code = row?.error_code;
        return [`${table_fqn}（${code && Object.hasOwn(grainErrorReasons, code) ? code : '未知原因'}）`];
      });
      const success = items.length - failed.length;
      setNotice(`已确认 ${success} 张表` + (failed.length ? `，失败 ${failed.length} 张表：${failed.join('、')}。` : '，') +
        (success ? '需重新发布才能使用新证明。' : '请核对刷新后的快照和列。'));
    }
    inspect('');
    refresh();
  }
  return <div className="space-y-3">
    <div className="max-h-52 divide-y divide-[var(--line)] overflow-y-auto">
      {tables.map(t => {
        const evidence = proof(t.grain);
        return <div key={t.table_fqn} className={line + ' py-2'}>
        <Button variant="ghost" className="max-w-full whitespace-normal text-left font-mono text-[var(--accent)] underline" aria-expanded={name === t.table_fqn} onClick={() => inspect(name === t.table_fqn ? '' : t.table_fqn)}>{t.table_fqn}</Button>
        <span className={note}>{t.layer} · {evidence ? `${evidence.label} ${evidence.columns.join(', ')}` : t.grain ? '待核对' : '粒度未知'} {t.table_comment}</span>
      </div>;
      })}
    </div>
    {name && topics.has(name) && <fieldset className="min-w-0" disabled={busy}>
      <TableDetail key={name} id={id} batch={batch} name={name} onUnauthorized={onUnauthorized}
        grain={active ? tables.find(t => t.table_fqn === name)?.grain : undefined} confirm={confirm}/>
    </fieldset>}
    {notice && <Notice>{notice}</Notice>}
    {active && <fieldset className="min-w-0" disabled={busy}>
      <GroupPreview rows={tables.flatMap(t => t.grain ? [t.grain] : [])} topicFor={fqn => topics.get(fqn)!} inspect={inspect} confirm={confirm}/>
    </fieldset>}
  </div>;
}

function Release({ project, onUnauthorized, summary }: Pick<Props, 'project' | 'onUnauthorized'> & { summary: boolean }) {
  const [history, setHistory] = useState<ReturnType<typeof buildSummary>>(null);
  const [readError, setReadError] = useState('');
  const [busy, setBusy] = useState(true);
  const [notice, setNotice] = useState('');
  const [revision, setRevision] = useState(0);
  const [locked, setLocked] = useState(false);
  const guard = useRef(new RequestGenerationGuard());
  const id = project.project_id;
  useEffect(() => {
    const requests = guard.current;
    const { signal } = requests.next();
    setBusy(true);
    setReadError('');
    setHistory(null);
    void listBuilds(id, 1, signal).then(result => {
      if (signal.aborted) return;
      setBusy(false);
      if (reportUnauthorized(result, onUnauthorized)) return;
      const next = result.ok && result.data ? buildSummary(result.data) : null;
      if (!next) {
        setLocked(true);
        return setReadError(result.httpStatus === 403 ? '无权读取构建状态，请检查构建权限。' : '发布状态读取失败，请刷新。');
      }
      setHistory(next);
      setLocked(false);
    });
    return () => requests.abort();
  }, [id, revision, onUnauthorized]);
  const disabled = !history || busy || locked || project.status !== 'active' || !!history?.current || !!history?.active_job_id;
  async function publish() {
    if (disabled) return;
    setBusy(true);
    setNotice('');
    const { signal } = guard.current.next();
    const result = await startColdstart(id, signal, onUnauthorized);
    if (signal.aborted) return;
    setBusy(false);
    setLocked(true);
    if (result.httpStatus === 403) return setNotice('无权触发 R0，请检查构建权限。');
    if (result.httpStatus === 401) return;
    setRevision(n => n + 1);
    if (result.httpStatus === 409) return setNotice(result.code === 'COLDSTART_NOT_READY'
      ? 'R0 输入冲突，请核对 A、C 区为空且 B1 已获批导入并可查询。'
      : 'R0 发布冲突，可能已有发布或构建正在进行。');
    if (!result.ok || !result.data || !validJob(result.data)) return setNotice('无法确认 R0 提交结果，请核对发布状态。');
    setNotice(`R0 已提交 · ${result.data.job_id} · ${result.data.status}。`);
  }
  return <Panel variant="subtle" className="space-y-3">
    <Toolbar actions={<Button size="sm" disabled={busy} onClick={() => setRevision(n => n + 1)}>刷新发布状态</Button>}>
      <strong>当前发布 · {history ? history.current?.release_id ?? (history.active_job_id ? '正在构建' : '尚未发布') : '待核对'}</strong>
      {history?.active_job_id && <StatusBadge tone="info" className="whitespace-normal">构建中 · {history.active_job_id}</StatusBadge>}
    </Toolbar>
    {!summary && <>
      <p className={note}>首次发布要求 A、C 区为空。R0 使用已导入的完整 B 区，主题筛选只限定本次建模范围。无需先确认全仓粒度。</p>
      <Button variant="primary" disabled={disabled} onClick={publish}>触发 R0 纯 B 区冷启动发布</Button>
    </>}
    {readError && <Notice tone="danger">{readError}</Notice>}
    {notice && <Notice tone={notice.startsWith('R0 已提交') ? 'success' : 'warning'}>{notice}</Notice>}
  </Panel>;
}

function Templates({ project, onDenied, onUnauthorized, summary }: Pick<Props, 'project' | 'onDenied' | 'onUnauthorized'> & { summary: boolean }) {
  const [frequency, setFrequency] = useState('1');
  const [query, setQuery] = useState({ page: 1, min_frequency: 1 });
  const [data, setData] = useState<ReturnType<typeof templateSummary>>(null);
  const [error, setError] = useState(false);
  const guard = useRef(new RequestGenerationGuard());
  useEffect(() => {
    const requests = guard.current;
    const { signal } = requests.next();
    setData(null);
    setError(false);
    void listTemplates(project.project_id, { ...query, page_size: summary ? 1 : 10 }, signal, onUnauthorized).then(result => {
      if (signal.aborted) return;
      if ([401, 403].includes(result.httpStatus)) return onDenied();
      const next = result.ok && result.data ? templateSummary(result.data) : null;
      if (!next || next.page !== query.page) return setError(true);
      setData(next);
    });
    return () => requests.abort();
  }, [project.project_id, query, summary, onDenied, onUnauthorized]);
  return <section className="space-y-3">
    <Toolbar actions={<Button size="sm" onClick={() => setQuery({ ...query })}>刷新模板</Button>}>
      <h4 className="font-semibold">已发现模板 {data?.total ?? '—'}</h4>
      {!summary && <form className="flex flex-wrap items-end gap-2" onSubmit={e => {
        e.preventDefault();
        setQuery({ page: 1, min_frequency: Number(frequency) });
      }}>
        <TextField id="template-frequency" label="模板频次下限" type="number" required min={1} value={frequency} onValue={setFrequency} className="w-24" />
        <Button type="submit" size="sm">筛选模板</Button>
      </form>}
    </Toolbar>
    {error ? <Notice tone="danger">模板读取失败，请重试。</Notice> : !data && <p role="status">正在读取模板…</p>}
    {!summary && data && <>
      {!data.items.length && <EmptyState title="当前发布下暂无符合条件的模板。"/>}
      {data.items.map(t => <article key={t.template_id} className="space-y-1 rounded-xl border border-[var(--line)] p-3">
        <h5 className="font-medium">频次 {t.frequency} · {t.tables.join('、')}</h5>
        <p>字段 · {t.columns.join('、') || '无'}</p>
        <p>聚合 · {t.aggregations.map(parts => parts.join(' · ')).join('、') || '无'}</p>
        {Object.entries(t.pre_aggregated_metrics ?? {}).map(([table, names]) => <p key={table}>预聚合指标 · {table} · {names.join('、')}</p>)}
        {t.anti_double_agg_warnings?.map((warning, i) => <p key={i} role="alert" className="border-l-2 border-[var(--danger)] pl-2 font-semibold text-[var(--danger)]">防二次聚合 · {warning}</p>)}
        {t.b3_evidence_unavailable && <p className="font-medium text-[var(--danger)]">B3 证据不可用，已降级。请人工核对加工逻辑后再聚合。</p>}
      </article>)}
      {data.total_pages > 1 && <div className={line}>
        <Button size="sm" disabled={data.page <= 1} onClick={() => setQuery({ ...query, page: data.page - 1 })}>模板上一页</Button>
        {data.page} / {data.total_pages}
        <Button size="sm" disabled={data.page >= data.total_pages} onClick={() => setQuery({ ...query, page: data.page + 1 })}>模板下一页</Button>
      </div>}
    </>}
  </section>;
}

export function ColdstartWizard(props: Props) {
  const { project, canScan, canReadKnowledge = true, canReadBuilds = true } = props;
  if (project.type !== 'warehouse') return null;
  return <Wizard key={`${project.project_id}:${project.status}:${canScan}:${canReadKnowledge}:${canReadBuilds}`} {...props}/>;
}

function Wizard(props: Props) {
  const { project, canScan, canReadKnowledge = true, canReadBuilds = true, onUnauthorized, onDenied, onScanned, promotionSlot } = props;
  const [step, setStep] = useState(0);
  const [writing, setWriting] = useState(false);
  const [sql, setSql] = useState(true);
  const [revision, setRevision] = useState(0);
  const [filter, setFilter] = useState({ catalog_name: '', database_name: '', layer: '', keyword: '' });
  const { tables, batch, loading, message, refresh } = useScope(props);
  const scope = tables.filter(t => facetKeys.every(k => !filter[k] || t[k] === filter[k]) &&
    `${t.table_fqn} ${t.table_comment}`.toLowerCase().includes(filter.keyword.trim().toLowerCase()));
  const eligible = scope.flatMap(t => {
    const evidence = proof(t.grain);
    return evidence ? [{ name: t.table_fqn, evidence }] : [];
  });
  const confirmed = eligible.filter(item => item.evidence.label === 'D2 已确认').length;
  const active = project.status === 'active';
  const projectId = project.project_id;
  const semantics = buildWorkbenchPath({ projectId, view: 'knowledge', subView: 'semantics' });
  return <section className="min-w-0 space-y-4 text-[var(--ink)] [overflow-wrap:anywhere]">
    <div className={line}>
      <StatusBadge tone="info" aria-live="polite">第 {step + 1} / {steps.length} 步</StatusBadge>
      <progress className="h-2 min-w-0 flex-1 accent-[var(--accent)]" aria-label="冷启动步骤" aria-valuetext={steps[step]} max={steps.length} value={step + 1}/>
    </div>
    <nav aria-label="冷启动步骤" className="grid gap-2 md:grid-cols-3">
      {steps.map((label, i) => <Button key={label} aria-current={step === i ? 'step' : undefined}
        className={selectable(step === i)} onClick={() => setStep(i)}>{i + 1} · {label}</Button>)}
    </nav>
    {!active && <p>{project.status === 'archived' ? '归档项目' : '当前项目'}只读，暂不提供粒度声明和模板，无法发布或扫描。</p>}
    {!canReadBuilds && <p>无权查看构建状态或触发 R0。</p>}
    {!canReadKnowledge ? <p>无权查看 B 区目录和粒度，请检查知识资产权限。</p> : <>
    {loading ? <p>正在读取 B 区范围…</p> : <p className={note}>主题范围 {scope.length} / {tables.length} 张表
      {active && !message && ` · D2 已确认 ${confirmed} 张 · B1 原始粒度 ${eligible.length - confirmed} 张`}</p>}
    {message && <Notice tone={message.startsWith('暂无') ? 'info' : 'danger'}>{message}</Notice>}
    <div hidden={step !== 0} className="space-y-3">
      <h3 className="font-semibold">选择首批主题表</h3>
      <p className={note}>建议先选同一业务主题的 10–20 张核心表。候选粒度仅供参考，确认前请核对列语义。粒度声明不能替代 JOIN 唯一性证明。如需优先聚焦高频核心表，可先在第二步发现模板后按高频表筛选。</p>
      <fieldset disabled={writing} className="grid min-w-0 items-end gap-3 sm:grid-cols-2 xl:grid-cols-[repeat(4,minmax(0,1fr))_auto]">
        {facetKeys.map(k => <SelectField key={k} id={`scope-${k}`} label={facets[k]} value={filter[k]} onChange={e => setFilter({ ...filter, [k]: e.target.value })}>
          <option value="">全部</option>
          {Array.from(new Set(tables.map(t => t[k]))).sort().map(v => <option key={v}>{v}</option>)}
        </SelectField>)}
        <TextField id="scope-keyword" label="表关键词" placeholder="表名或注释" value={filter.keyword} onValue={keyword => setFilter({ ...filter, keyword })}/>
        <Button size="sm" disabled={loading} onClick={refresh}>刷新范围</Button>
      </fieldset>
      <ScopePreview key={JSON.stringify([filter, batch])} id={projectId} batch={batch} tables={scope} active={active} refresh={refresh}
        busy={writing} setBusy={setWriting} onUnauthorized={onUnauthorized}/>
    </div>
    </>}
    {canReadBuilds && <div hidden={step === 1}><Release project={project} onUnauthorized={onUnauthorized} summary={step === 2}/></div>}
    {step === 1 && <>
      <Toolbar role="group" aria-label="线索采集方式">
        <Button className={selectable(sql)} aria-pressed={sql} onClick={() => setSql(true)}>上传或粘贴历史 SQL</Button>
        <Button className={selectable(!sql)} aria-pressed={!sql} onClick={() => setSql(false)}>暂无历史 SQL · 按表引导</Button>
      </Toolbar>
      {sql ? <>
        <FeedbackScan channel="coldstart" project={project} canScan={canScan} onUnauthorized={onUnauthorized} onDenied={onDenied}
          onScanned={() => { setRevision(n => n + 1); onScanned(); }}/>
        {active && <Templates key={revision} project={project} onDenied={onDenied} onUnauthorized={onUnauthorized} summary={false}/>}
      </> : canReadKnowledge && active && <div className="space-y-3">
        <h3 className="font-semibold">按已有粒度建立指标草稿</h3>
        {!loading && !eligible.length && <Button onClick={() => setStep(0)}>返回第一步确认粒度</Button>}
        <p>先选已有业务域，或在本体模型中新建真实业务本体。按下列粒度定义指标、聚合方式与物理映射，再提交审校。</p>
        <a className={link} href={semantics + '?tab=ontology'}>新建/查看首个业务本体</a>
        {eligible.map(({ name, evidence }) => <div key={name} className={line}>
          <span>{name} · {evidence.label} {evidence.columns.join('、')}</span>
          <a className={link} href={semantics + '?tab=semantic_models&table=' + encodeURIComponent(name)}>进入语义模型新建草稿</a>
        </div>)}
      </div>}
    </>}
    {step === 2 && <>
      <h3 className="font-semibold">待归属指标转正</h3>
      {active && <Templates project={project} onDenied={onDenied} onUnauthorized={onUnauthorized} summary/>}
      {promotionSlot ?? <p>核对业务域、指标口径与映射证据。暂时无法归属的指标可保留待归属状态，完成审校后再构建发布。</p>}
      <div className={line}>
        <a className={link} href={buildWorkbenchPath({ projectId, view: 'distillation', subView: 'all' })}>前往演进工作台</a>
        {canReadBuilds && <a className={link} href={buildWorkbenchPath({ projectId, view: 'builds', subView: 'pipeline' })}>查看发布构建</a>}
      </div>
    </>}
    <Toolbar className="border-t border-[var(--line)] pt-3" actions={step < 2 && <Button variant="primary" onClick={() => setStep(step + 1)}>下一步</Button>}>
      {step > 0 && <Button onClick={() => setStep(step - 1)}>上一步</Button>}
    </Toolbar>
  </section>;
}
