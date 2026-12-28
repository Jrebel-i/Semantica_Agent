import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { Notice } from './ui/Notice';
import { Toolbar } from './ui/Toolbar';
import { PageControls } from './ui/PageControls';
import { StatusBadge } from './ui/StatusBadge';
import { EmptyState } from './ui/EmptyState';
import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import type { ProjectItem } from '../lib/projectsApi';
import { useUnsavedChanges } from './UnsavedChanges';
import {
  fetchGrainDeclarations, isValidGrainPage, isValidGrainResult, writeGrainDeclarations,
  type GrainAction, type GrainDeclarationItem, type GrainPage, type GrainQuery, type GrainResult,
  type GrainState, type ZoneBTableDetailData,
} from '../lib/warehouseApi';

interface Props {
  project: ProjectItem;
  target?: ZoneBTableDetailData | null;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
  onDenied?: (result: ApiResult<unknown>) => void;
  onWritingChange?: (writing: boolean) => void;
  onDirtyChange?: (dirty: boolean) => void;
}

const states: Record<GrainState, string> = {
  UNCONFIRMED: '待确认', CONFIRMED: '已确认', REVOKED: '已撤销', INVALID: '已损坏',
};
export const grainErrorReasons: Record<string, string> = {
  GRAIN_SNAPSHOT_CHANGED: '快照已变更，请刷新后核对', GRAIN_COLUMNS_INVALID: '请核对列名',
  GRAIN_B1_CONFLICT: '与 B1 原生粒度冲突', GRAIN_DUPLICATE_TABLE: '表名重复',
  GRAIN_REVOKE_INVALID: '请核对声明和撤销理由',
  GRAIN_DECLARATION_INVALID: '原已确认声明已损坏，请先人工撤销后再重新确认',
};
const field = 'wb-field min-h-9 w-auto min-w-0 max-w-full';
const initial: GrainQuery = { page: 1, page_size: 50 };

function snapshot({ table_fqn, batch_id, scope_hash, schema_core_hash }: GrainDeclarationItem) {
  return { table_fqn, batch_id, scope_hash, schema_core_hash };
}

function draftKey({ table_fqn, batch_id, scope_hash, schema_core_hash }: GrainAction['items'][number]) {
  return JSON.stringify([table_fqn, batch_id, scope_hash, schema_core_hash]);
}

function revokeDraftKey(row: GrainDeclarationItem) {
  return JSON.stringify([draftKey(row), row.declaration_id ?? '']);
}

function editable(row: GrainDeclarationItem) {
  return !row.raw_grain_candidates.length && ['UNCONFIRMED', 'REVOKED', 'INVALID'].includes(row.state);
}

export function parseGrainColumns(raw: string): string[] {
  return raw.split(',').map(name => name.trim());
}

export function validateGrainColumns(
  columns: string[],
  availableColumns?: ReadonlySet<string> | null,
): { ok: boolean; error: string | null } {
  if (!columns.length || !columns.every(Boolean) || new Set(columns).size !== columns.length) {
    return { ok: false, error: '列名不能为空或重复' };
  }
  if (availableColumns && availableColumns.size > 0) {
    const unknown = columns.filter(col => !availableColumns.has(col));
    if (unknown.length > 0) {
      return { ok: false, error: `未知物理列：${unknown.join(', ')}` };
    }
  }
  return { ok: true, error: null };
}

function valid(columns: string[]) {
  return validateGrainColumns(columns).ok;
}

type Group = { columns: string[]; tables: GrainDeclarationItem[]; topic?: string };

function CandidateGroup({ group: { columns, tables, topic }, confirm, inspect }: {
  group: Group;
  inspect?: (name: string) => void;
  confirm: (items: GrainAction['items']) => void;
}) {
  const [checked, setChecked] = useState<string[]>([]);
  const [verified, setVerified] = useState(!topic);
  const chosen = tables.filter(row => checked.includes(row.table_fqn));
  function send(rows: GrainDeclarationItem[]) {
    confirm(rows.map(row => ({ ...snapshot(row), columns })));
  }
  return (
    <fieldset className="min-w-0 space-y-2 py-3">
      <legend className="max-w-full font-mono font-medium">候选列 {columns.join(', ')}</legend>
      {topic && <p className="text-[var(--muted)]">{topic} · 影响 {tables.length} 张表</p>}
      <div className="grid max-h-60 min-w-0 gap-1 overflow-y-auto min-[721px]:grid-cols-2">
        {tables.map(({ table_fqn: name }) => (
          <div key={name} className="flex flex-wrap items-center gap-2">
          <label className="flex min-w-0 items-start gap-2 py-1 font-mono text-[13px]">
            <input type="checkbox" className="mt-1 shrink-0 accent-[var(--primary)]" checked={checked.includes(name)}
              onChange={e => {
                if (topic) setVerified(false);
                setChecked(e.target.checked ? [...checked, name] : checked.filter(item => item !== name));
              }} />
            <span>{name}</span>
          </label>
          {inspect && <Button size="sm" variant="ghost" className="text-[var(--accent)]" onClick={() => inspect(name)}>核对列</Button>}
          </div>
        ))}
      </div>
      {columns.some(column => /^(id|pk|code)$/i.test(column.trim())) &&
        <p className="text-[var(--warning)]">泛化列名在不同表可能含义不同，请逐表核对列语义后再确认</p>}
      {topic && <label className="flex items-center gap-2"><input type="checkbox" checked={verified}
        onChange={e => setVerified(e.target.checked)} />已核对{chosen.length ? '勾选表' : '整组'}的候选列语义一致</label>}
      <div className="flex flex-wrap gap-2">
        <Button variant="primary" disabled={!verified || !chosen.length || chosen.length > 200} onClick={() => send(chosen)}>确认勾选（{chosen.length}）</Button>
        <Button disabled={!verified || tables.length > 200 || (!!topic && !!chosen.length)} onClick={() => send(tables)}>整组确认（{tables.length}）</Button>
      </div>
    </fieldset>
  );
}

export function GroupPreview({ rows, confirm, topicFor, inspect }: {
  rows: GrainDeclarationItem[];
  topicFor?: (name: string) => string;
  inspect?: (name: string) => void;
  confirm: (items: GrainAction['items']) => void;
}) {
  const [open, setOpen] = useState(false);
  const groups = new Map<string, Group>();
  for (const row of rows) {
    if (row.state !== 'UNCONFIRMED' || !editable(row)) continue;
    for (const columns of row.inferred_grain_candidates) {
      if (!valid(columns)) continue;
      const topic = topicFor?.(row.table_fqn);
      const key = JSON.stringify([topic, columns]);
      const group = groups.get(key) ?? { columns, tables: [], topic };
      group.tables.push(row);
      groups.set(key, group);
    }
  }
  if (!groups.size) return null;
  return (
    <div className="space-y-3 border-y border-[var(--line)] py-3">
      <Button aria-expanded={open} onClick={() => setOpen(!open)}>按相同候选粒度分组预览</Button>
      {open && <>
        <p className="text-[13px] text-[var(--muted)]">{topicFor ? '仅列出筛选范围内的待确认表。请核对列含义，每次最多确认 200 张表。' : '仅列出本页待确认表。整组确认使用组内全部表和所示候选列，不采用逐表编辑的列。'}</p>
        {Array.from(groups, ([key, group]) => <CandidateGroup key={key} group={group} confirm={confirm} inspect={inspect} />)}
      </>}
    </div>
  );
}

function RevokeForm({
  label = '撤销声明',
  reason,
  onReasonChange,
  onCancel,
  revoke,
}: {
  label?: string;
  reason: string;
  onReasonChange: (value: string) => void;
  onCancel: () => void;
  revoke: (reason: string) => void;
}) {
  const [open, setOpen] = useState(() => reason.length > 0);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const shouldRestoreFocus = useRef(false);

  useEffect(() => {
    if (reason.length > 0 && !open) setOpen(true);
  }, [reason, open]);

  useEffect(() => {
    if (open) {
      inputRef.current?.focus();
    } else if (shouldRestoreFocus.current) {
      shouldRestoreFocus.current = false;
      triggerRef.current?.focus();
    }
  }, [open]);

  function handleCancel() {
    shouldRestoreFocus.current = true;
    onCancel();
    setOpen(false);
  }

  if (!open) {
    return (
      <Button
        ref={triggerRef}
        variant="danger"
        onClick={() => setOpen(true)}
      >
        {label}
      </Button>
    );
  }
  return (
    <div
      className="space-y-2 text-[13px]"
      onKeyDown={e => {
        if (e.key === 'Escape') {
          e.stopPropagation();
          handleCancel();
        }
      }}
    >
      <p className="text-[var(--danger)]">撤销后将即时阻断依赖该粒度证明的已发布指标取数，重新确认不会复活旧发布</p>
      <div className="flex flex-wrap gap-2">
        <input
          ref={inputRef}
          className={field}
          aria-label="撤销理由"
          placeholder="撤销理由（必填）"
          value={reason}
          onChange={e => onReasonChange(e.target.value)}
        />
        <Button variant="danger" disabled={!reason.trim()} onClick={() => revoke(reason.trim())}>确认撤销</Button>
        <Button onClick={handleCancel}>取消</Button>
      </div>
    </div>
  );
}

export function ColumnEditor({ row, value, availableColumns, edit, confirm }: {
  row: GrainDeclarationItem;
  value: string;
  availableColumns?: ReadonlySet<string> | null;
  edit: (value: string) => void;
  confirm: (columns: string[]) => void;
}) {
  const columns = parseGrainColumns(value);
  const check = validateGrainColumns(columns, availableColumns);
  return (
    <>
      <div className="flex flex-wrap gap-2">
        {row.inferred_grain_candidates.map(candidate => (
          <Button key={JSON.stringify(candidate)} variant="ghost" size="sm" className="min-w-0 whitespace-normal bg-[var(--tint2)] text-left font-mono text-[var(--accent)]"
            onClick={() => edit(candidate.join(', '))}>采用建议 {candidate.join(', ')}</Button>
        ))}
      </div>
      <div className="flex flex-wrap gap-2">
        <input aria-label="粒度列" className={`${field} grow font-mono`} value={value} placeholder="粒度列，多个列名用英文逗号分隔"
          aria-invalid={!!value && !check.ok} onChange={e => edit(e.target.value)} />
        <Button variant="primary" disabled={!check.ok} onClick={() => confirm(columns)}>
          {row.state === 'INVALID' ? '重新确认' : '确认粒度'}
        </Button>
      </div>
      {value && !check.ok && <p className="text-[13px] text-[var(--danger)]">{check.error}</p>}
    </>
  );
}

export function ZoneBGrainPanel(props: Props) {
  const { project, target } = props;
  if (project.type !== 'warehouse') return null;
  return (
    <Declarations
      key={JSON.stringify([
        project.project_id,
        project.status,
        target?.table_fqn ?? null,
        target?.batch_id ?? null,
        target?.schema_core_hash ?? null,
      ])}
      {...props}
    />
  );
}

function Declarations({ project, target, onUnauthorized, onDenied, onWritingChange, onDirtyChange }: Props) {
  const [query, setQuery] = useState<GrainQuery>(() => target ? {
    ...initial, database: target.database_name, table_name: target.table_name, page_size: 200,
  } : initial);
  const [single, setSingle] = useState(target);
  const [denied, setDenied] = useState(false);
  const [archivedLock, setArchivedLock] = useState(() => project.status !== 'active');
  const [page, setPage] = useState<GrainPage | null>(null);
  const [error, setError] = useState<string>();
  const [receipt, setReceipt] = useState<{ failures: GrainResult[]; count: number; id: string | null }>();
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [revokeDrafts, setRevokeDrafts] = useState<Record<string, string>>({});
  const [revokedIds, setRevokedIds] = useState<Record<string, true>>({});
  const [writing, setWriting] = useState(false);
  const lock = useRef<AbortController | null>(null);
  const guard = useRef(new RequestGenerationGuard());
  const callbacks = useRef({ onDenied, onUnauthorized, onWritingChange, onDirtyChange });
  callbacks.current = { onDenied, onUnauthorized, onWritingChange, onDirtyChange };
  const active = project.status === 'active' && !archivedLock;
  const hasDirtyDrafts = !denied && !archivedLock && (
    Object.values(drafts).some(value => value.length > 0) ||
    Object.values(revokeDrafts).some(value => value.length > 0)
  );
  useUnsavedChanges(hasDirtyDrafts);

  const singleAvailableColumns = single?.columns?.length
    ? new Set(single.columns.map(col => col.column_name))
    : null;

  useEffect(() => {
    callbacks.current.onWritingChange?.(writing);
  }, [writing]);

  useEffect(() => {
    callbacks.current.onDirtyChange?.(hasDirtyDrafts);
  }, [hasDirtyDrafts]);

  useEffect(() => () => {
    lock.current?.abort();
    callbacks.current.onWritingChange?.(false);
    callbacks.current.onDirtyChange?.(false);
  }, []);

  function fail(res: ApiResult<unknown>) {
    const forbidden = res.httpStatus === 401 || res.httpStatus === 403;
    const isArchived = !res.ok && res.httpStatus === 409 && res.code === 'PROJECT_ARCHIVED';
    if (forbidden || isArchived) {
      setDenied(forbidden);
      if (isArchived) setArchivedLock(true);
      setSingle(null);
      setQuery(initial);
      setReceipt(undefined);
      setDrafts({});
      setRevokeDrafts({});
      setRevokedIds({});
      if (forbidden) {
        if (callbacks.current.onDenied) callbacks.current.onDenied(res);
        else if (res.httpStatus === 401) callbacks.current.onUnauthorized?.(res);
      }
    }
    if (forbidden || res.httpStatus === 409) setPage(null);
    const message = res.ok ? '粒度声明响应不完整，请刷新核对' : `${res.code} · ${res.message}`;
    setError(`HTTP ${res.httpStatus} · ${message} · request_id ${res.requestId ?? '未知'}`);
  }

  function reload(next: GrainQuery = query, reset = false) {
    if (archivedLock) return;
    if (
      reset &&
      hasDirtyDrafts &&
      !window.confirm('当前有未提交的粒度草稿，确认放弃并重置吗？')
    ) {
      return;
    }
    guard.current.abort();
    setPage(null);
    setError(undefined);
    setDenied(false);
    if (reset) {
      setSingle(null);
      setDrafts({});
      setRevokeDrafts({});
      setReceipt(undefined);
    }
    setQuery({ ...next });
  }

  useEffect(() => {
    if (denied || archivedLock) return;
    const current = guard.current;
    const { generation, signal } = current.next();
    void fetchGrainDeclarations(project.project_id, query, signal).then(res => {
      if (!current.isCurrent(generation) || res.aborted) return;
      if (!res.ok || !isValidGrainPage(res.data)) return fail(res);
      const data = res.data;
      if (query.page > Math.max(1, data.total_pages)) {
        setQuery({ ...query, page: Math.max(1, data.total_pages) });
        return;
      }
      if (single) {
        // table_name is a substring filter. Never show a nearby match as the selected table.
        const match = data.items.find(row => row.table_fqn === single.table_fqn);
        if (!match && query.page < data.total_pages) {
          setQuery({ ...query, page: query.page + 1 });
          return;
        }
        if (!match || match.batch_id !== single.batch_id || match.schema_core_hash !== single.schema_core_hash) {
          setError(`当前表与目录快照不匹配，请返回刷新目录 · request_id ${res.requestId ?? '未知'}`);
          return;
        }
        setPage({ ...initial, items: [match], total: 1, total_pages: 1 });
      } else setPage(data);
    });
    return () => current.abort();
  }, [project.project_id, query, single, denied, archivedLock]);

  async function submit(action: GrainAction['action'], items: GrainAction['items']) {
    if (!active || lock.current || !items.length || items.length > 200) return;
    const controller = new AbortController();
    lock.current = controller;
    setWriting(true);
    setReceipt(undefined);
    setError(undefined);
    const res = await writeGrainDeclarations(project.project_id, {
      action, expected_batch_id: items[0].batch_id, items,
    }, controller.signal);
    if (controller.signal.aborted) return;
    lock.current = null;
    setWriting(false);
    if (!res.ok || !Array.isArray(res.data?.items) || !res.data.items.every(isValidGrainResult)) {
      if (res.httpStatus === 401 || res.httpStatus === 403) {
        return fail(res);
      }
      const unknownWriteOutcome =
        res.ok ||
        res.code === 'INVALID_RESPONSE' ||
        res.code === 'NETWORK_ERROR' ||
        res.httpStatus === 0 ||
        res.httpStatus >= 500;
      if (unknownWriteOutcome) {
        setPage(null);
        const detail = res.ok ? '响应结构异常' : `${res.code} · ${res.message}`;
        setError(
          `HTTP ${res.httpStatus} · 写入结果未知，请重新加载核对（${detail}） · request_id ${res.requestId ?? '未知'}`,
        );
        return;
      }
      return fail(res);
    }
    const results = res.data.items;
    const expected = action === 'confirm' ? 'CONFIRMED' : 'REVOKED';
    const failures = results.filter(row => row.error_code || row.state !== expected);
    for (const item of items) {
      const matched = results.find(row => row.table_fqn === item.table_fqn);
      if (!matched) {
        failures.push({ table_fqn: item.table_fqn });
      } else if (
        action === 'revoke' &&
        !matched.error_code &&
        matched.state === 'REVOKED' &&
        item.declaration_id &&
        matched.declaration_id !== item.declaration_id
      ) {
        failures.push({ table_fqn: item.table_fqn });
      }
    }
    const staleTables = new Set(
      failures
        .filter(row => row.error_code === 'GRAIN_SNAPSHOT_CHANGED')
        .map(row => row.table_fqn),
    );
    const failedTables = new Set(failures.map(row => row.table_fqn));
    setReceipt({ failures, count: items.length, id: res.requestId });
    setDrafts(previous => {
      const next = { ...previous };
      for (const item of items) {
        if (!failedTables.has(item.table_fqn) || staleTables.has(item.table_fqn)) {
          delete next[draftKey(item)];
        }
      }
      return next;
    });
    if (action === 'revoke') {
      setRevokeDrafts(previous => {
        const next = { ...previous };
        for (const item of items) {
          if (!failedTables.has(item.table_fqn) || staleTables.has(item.table_fqn)) {
            delete next[JSON.stringify([draftKey(item), item.declaration_id ?? ''])];
          }
        }
        return next;
      });
      setRevokedIds(previous => {
        const next = { ...previous };
        for (const item of items) {
          const matched = results.find(
            row =>
              row.table_fqn === item.table_fqn &&
              !row.error_code &&
              row.state === 'REVOKED' &&
              row.declaration_id === item.declaration_id,
          );
          if (item.declaration_id && matched && !failedTables.has(item.table_fqn)) {
            next[item.declaration_id] = true;
          }
        }
        return next;
      });
    }
    reload();
  }

  function filter(change: Partial<GrainQuery>) {
    reload({ ...query, ...change, page: 1 });
  }
  const rows = page?.items ?? [];

  if (archivedLock) {
    return (
      <div className="min-w-0 space-y-3 text-[14px] text-[var(--ink)] [overflow-wrap:anywhere]">
        <Notice tone="warning">
          项目已归档，当前仅支持在数仓目录只读查看快照，不可读取或修改人工粒度声明。
        </Notice>
        {error && <Notice tone="danger">{error}</Notice>}
      </div>
    );
  }

  return (
    <fieldset disabled={writing} className="min-w-0 space-y-4 text-[14px] text-[var(--ink)] [overflow-wrap:anywhere]">
      {denied ? null : single ? <Button onClick={() => reload(initial, true)}>查看全部表</Button> : (
        <Toolbar className="rounded-xl bg-[var(--tint2)] p-3" actions={
          <Button onClick={() => reload(initial, true)}>清除筛选</Button>
        }>
          <input className={field} aria-label="库名" placeholder="库名(精确匹配)" value={query.database ?? ''}
            onChange={e => filter({ database: e.target.value })} />
          <input className={field} aria-label="表名" placeholder="搜索表名" value={query.table_name ?? ''}
            onChange={e => filter({ table_name: e.target.value })} />
          <select className={field} aria-label="粒度状态" value={query.state ?? ''}
            onChange={e => filter({ state: (e.target.value || undefined) as GrainState | undefined })}>
            <option value="">全部状态</option>
            {Object.entries(states).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
          <select className={field} aria-label="每页表数" value={query.page_size}
            onChange={e => filter({ page_size: Number(e.target.value) })}>
            {[50, 100, 200].map(n => <option key={n} value={n}>每页 {n} 表</option>)}
          </select>
        </Toolbar>
      )}
      {error && <Notice tone="danger" action={<Button onClick={() => reload()}>重试加载</Button>}>{error}</Notice>}
      {receipt && (receipt.failures.length ? (
        <Notice tone="danger" action={<Button onClick={() => reload()}>刷新列表</Button>}>
          <p>提交 {receipt.count} 表，{receipt.failures.length} 项失败或结果未知 · request_id {receipt.id ?? '未知'}</p>
          <ul>{receipt.failures.map(({ table_fqn, error_code }, index) => (
            <li key={index}><code>{table_fqn}</code> · {error_code ? `${error_code} ${grainErrorReasons[error_code] ?? ''}` : '未收到有效回执'}</li>
          ))}</ul>
        </Notice>
      ) : <Notice tone="success">已成功处理 {receipt.count} 表 · request_id {receipt.id ?? '未知'}</Notice>)}
      {writing && <p role="status">正在提交粒度声明…</p>}
      {!page && !error && <p role="status">正在读取粒度声明…</p>}
      {page && !rows.length && <EmptyState title="暂无匹配表，请清除筛选或核对已交付的数仓批次。" />}
      {page && !single && <Toolbar actions={
        <PageControls prefix="zone-b-grain" page={page.page} totalPages={page.total_pages} busy={writing}
          setPage={update => reload({ ...query, page: update(page.page) })} />
      }>
        <StatusBadge tone="neutral">共 {page.total} 表</StatusBadge>
      </Toolbar>}
      {rows.some(editable) && <Notice tone="warning">候选列仅作静态推断建议，未确认不生效，且不能替代 JOIN 唯一性证明。</Notice>}
      {active && !single && rows.length > 0 && <GroupPreview rows={rows} confirm={items => void submit('confirm', items)} />}
      <div className="space-y-3">
        {rows.map(row => {
          const rKey = revokeDraftKey(row);
          return (
            <Panel key={row.table_fqn} role="article" aria-label={row.table_fqn} className="space-y-2 text-[13px]"
              title={<code>{row.table_fqn}</code>}
              badge={row.raw_grain_candidates.length ? <StatusBadge tone="neutral">B1 只读</StatusBadge> : (
                <StatusBadge tone={row.state === 'CONFIRMED' ? 'green' : row.state === 'INVALID' ? 'danger' : 'amber'}>
                  {states[row.state]}
                </StatusBadge>
              )}>
              {row.raw_grain_candidates.length ? (
                <p><span>B1 原生粒度（只读不可覆盖）</span> · <code>{row.raw_grain_candidates.join(', ')}</code></p>
              ) : row.state === 'CONFIRMED' ? (
                <>
                  <p>已确认人工粒度证明 · 生效列 <code>{row.columns.join(', ')}</code> · 版本 {row.version ?? '未知'} · 声明 ID {row.declaration_id ?? '未知'}</p>
                  {active && row.declaration_id && (
                    <RevokeForm
                      reason={revokeDrafts[rKey] ?? ''}
                      onReasonChange={value => setRevokeDrafts(prev => ({ ...prev, [rKey]: value }))}
                      onCancel={() => setRevokeDrafts(prev => {
                        const next = { ...prev };
                        delete next[rKey];
                        return next;
                      })}
                      revoke={reason => void submit('revoke', [
                        { ...snapshot(row), declaration_id: row.declaration_id, reason },
                      ])}
                    />
                  )}
                </>
              ) : (
                <>
                  {row.state === 'INVALID' && (
                    <p>声明已损坏，SQL 资格已关闭{row.declaration_id ? ` · 声明 ID ${row.declaration_id}` : ''}</p>
                  )}
                  {active && row.state === 'INVALID' && row.declaration_id && (
                    revokedIds[row.declaration_id] ? (
                      <p className="text-[13px] text-[var(--accent)]">
                        损坏声明（{row.declaration_id}）已人工撤销，请直接填写新粒度列并点击「重新确认」完成恢复。
                      </p>
                    ) : (
                      <div className="space-y-1">
                        <p className="text-[13px] text-[var(--sub)]">
                          若该表存在损坏的已确认声明，须先人工撤销后再重新确认新粒度。
                        </p>
                        <RevokeForm
                          label="撤销损坏声明"
                          reason={revokeDrafts[rKey] ?? ''}
                          onReasonChange={value => setRevokeDrafts(prev => ({ ...prev, [rKey]: value }))}
                          onCancel={() => setRevokeDrafts(prev => {
                            const next = { ...prev };
                            delete next[rKey];
                            return next;
                          })}
                          revoke={reason => void submit('revoke', [
                            { ...snapshot(row), declaration_id: row.declaration_id, reason },
                          ])}
                        />
                      </div>
                    )
                  )}
                  {active && editable(row) ? (
                    <ColumnEditor
                      row={row}
                      value={drafts[draftKey(row)] ?? ''}
                      availableColumns={single && single.table_fqn === row.table_fqn ? singleAvailableColumns : null}
                      edit={value => setDrafts(prev => ({ ...prev, [draftKey(row)]: value }))}
                      confirm={columns => void submit('confirm', [{ ...snapshot(row), columns }])}
                    />
                  ) : (
                    <code>{row.inferred_grain_candidates.map(candidate => candidate.join(', ')).join(' / ')}</code>
                  )}
                </>
              )}
            </Panel>
          );
        })}
      </div>
    </fieldset>
  );
}
