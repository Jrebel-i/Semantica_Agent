import { useEffect, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { buildWorkbenchPath, sanitizeWorkbenchSearch } from '../lib/routes';
import { PageHeader } from './ui/PageHeader';
import { AssetImpacts } from './AssetImpacts';
import { RequestGenerationGuard, type ApiRequestOptions } from '../lib/apiClient';
import { readBuildDiff, type BuildDiff, type BuildPage } from '../lib/buildsApi';
import { RequestStateView, type RequestViewState } from './RequestStateView';

import { Button } from './ui/Button';
import { EmptyState } from './ui/EmptyState';
import { SelectField } from './ui/FormControls';
import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { SplitPane } from './ui/SplitPane';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';
const changes: Record<string, string> = { UNCHANGED: '未变', ADDED: '新增', MODIFIED: '修改', REMOVED: '删除' };
const gates: Record<string, string> = { blocked: '全局阻断', failed: '构建失败', ready: '待发布', published: '已发布' };

function Values({ title, rows }: { title: string; rows: string[] }) {
  return (
    <div>
      <h4 className="font-semibold">{title}</h4>
      {rows.length ? (
        <ul className="max-h-44 list-disc space-y-1 overflow-auto pl-5">
          {rows.map((row, index) => <li key={index}>{row}</li>)}
        </ul>
      ) : <p className="text-[var(--muted)]">暂无记录</p>}
    </div>
  );
}

export function BuildImpact({ report }: { report: BuildDiff }) {
  return (
    <Panel className="space-y-3" title={`影响范围 · ${report.job_id}`} badge={
      <StatusBadge tone={report.gate === 'published' ? 'green' : report.gate === 'ready' ? 'info' : 'danger'}>
        {gates[report.gate] ?? report.gate}
      </StatusBadge>
    }>
      {report.stale && <Notice tone="warning">报告已过期，仅供追溯。</Notice>}
      {!report.impact_known && <Notice tone="warning">影响范围未知，以下仅列出已确认的对象。</Notice>}
      <div className="grid gap-4 md:grid-cols-2">
      {report.documents.length > 0 && <Values title="A 区文档变更" rows={report.documents} />}
      <Values title="受影响对象" rows={report.affected} />
      {report.target_snapshot_id && <Values title="禁用的 SQL 路径及原因"
        rows={Object.entries(report.disabled).map(([ref, reasons]) => `${ref} · ${reasons.join('、')}`)} />}
      </div>
    </Panel>
  );
}

function Tables({ report }: { report: BuildDiff }) {
  const [selection, setSelection] = useState<BuildDiff['entries'][number] | null>(null);
  const source = useRef<HTMLButtonElement | null>(null);
  const back = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (selection) back.current?.focus();
    else source.current?.focus();
  }, [selection]);

  if (!report.entries.length) return <EmptyState title="当前筛选下没有匹配的表。" />;
  return (
    <SplitPane mobileShowDetail={!!selection} masterWidth="34%" master={
      <div className="max-h-[65dvh] space-y-2 p-1">
        {report.entries.map(entry => (
          <Button key={entry.table_ref} aria-pressed={entry === selection}
            className={`w-full flex-col items-start whitespace-normal py-3 text-left ${entry === selection ? 'bg-[var(--tint)]' : ''}`}
            onClick={event => {
              source.current = event.currentTarget;
              setSelection(entry);
            }}>
            <strong className="block">{entry.table_ref}</strong>
            <StatusBadge tone={entry.risk === 'L3' ? 'danger' : entry.risk === 'L2' ? 'amber' : 'neutral'}>
              {changes[entry.diff_type] ?? entry.diff_type} · {entry.risk}
            </StatusBadge>
          </Button>
        ))}
      </div>
    } detail={selection ? (
        <Panel className="space-y-3">
          <Button ref={back} size="sm" onClick={() => setSelection(null)}>返回表列表</Button>
          <h3 className="font-semibold">{selection.table_ref} · {selection.risk}</h3>
          <Values title="字段变化" rows={selection.fields} />
          <Values title="判定原因" rows={selection.reasons} />
          <Values title="证据" rows={selection.evidence} />
          <Values title="影响路径" rows={selection.paths} />
        </Panel>
      ) : <EmptyState title="选择一张表查看字段、证据和影响路径。" />} />
  );
}

interface Props {
  projectId: string;
  canAlign: boolean;
  warehouse?: boolean;
  onUnauthorized?: ApiRequestOptions['onUnauthorized'];
}

export function BuildDiffPanel(props: Props) {
  const [params] = useSearchParams();
  const jobId = params.get('job_id') ?? '';
  return <Comparison key={jobId} {...props} jobId={jobId} />;
}

function Comparison({ projectId, jobId, canAlign, warehouse, onUnauthorized }: Props & { jobId: string }) {
  const isWarehouse = !!warehouse;
  const [query, setQuery] = useState({ jobId, risk: '', cursors: [0] });
  const [page, setPage] = useState<BuildPage | null>(null);
  const [state, setState] = useState<RequestViewState>({ kind: 'loading' });
  const guard = useRef(new RequestGenerationGuard());
  const unauthorized = useRef(onUnauthorized);
  unauthorized.current = onUnauthorized;

  useEffect(() => {
    const requests = guard.current;
    const { generation, signal } = requests.next();
    setPage(null);
    setState({ kind: 'loading', label: '正在读取快照差异…' });
    void readBuildDiff(projectId, query.jobId, query.risk, query.cursors.at(-1)!, signal, isWarehouse ? 2 : undefined).then(result => {
      if (!requests.isCurrent(generation)) return;
      if (result.ok && result.data) {
        if (query.jobId && result.data.report && result.data.report.job_id !== query.jobId) {
          setState({ kind: 'error', message: '报告与所选构建不符，请重新核对。', onRetry: () => setQuery({ ...query }) });
          return;
        }
        setPage(result.data);
        return;
      }
      if (result.kind === 'unauthorized') unauthorized.current?.(result);
      setState({
        kind: result.kind === 'forbidden' || result.kind === 'unauthorized' ? result.kind : 'error',
        message: result.message, code: result.code, requestId: result.requestId,
        onRetry: () => setQuery({ ...query }),
      });
    });
    return () => requests.abort();
  }, [projectId, query, isWarehouse]);

  if (!page) return <div className="space-y-4"><PageHeader title="快照差异" /><RequestStateView state={state} /></div>;
  const report = page.report;
  const job = query.jobId ? page.items.find(item => item.job_id === query.jobId) : page.items[0];
  const next = report?.next_cursor;
  function alignmentLink(entity?: string) {
    if (!canAlign || !report?.target_snapshot_id) return null;
    const params = new URLSearchParams({ job_id: report.job_id, b_version: report.target_snapshot_id });
    if (entity) params.set('entity_ref', entity);
    const search = sanitizeWorkbenchSearch(params.toString());
    if (search !== '?' + params.toString()) return null;
    return <Link className="inline-block font-medium text-[var(--accent)] underline"
      to={buildWorkbenchPath({ projectId, view: 'distillation', subView: 'alignment' }) + search}>
      {entity ? `核对 ${entity}` : '进入 B-C 对齐审校'}
    </Link>;
  }
  return (
    <section className="space-y-4 text-[13px] [overflow-wrap:anywhere]">
      <PageHeader title="快照差异" actions={
        <Button onClick={() => setQuery({ jobId, risk: '', cursors: [0] })}>刷新快照差异</Button>
      } />
      <p className="text-[var(--sub)]">快照差异仅用于历史构建追溯，日常 B-C 变更请在 B-C 对齐工作台处理。</p>
      <Panel aria-label="当前生效发布影响" title="当前生效发布影响" className="space-y-3">
        <p>当前生效 B · {page.current?.b_version ?? '暂无快照'} · 发布号 {page.current?.release_id ?? '未发布'}</p>
        <AssetImpacts items={page.impacts} verified={page.impacts_verified}
          rootCauseGroups={page.root_cause_groups} rootCauseCount={page.root_cause_count} />
      </Panel>
      {job?.failure && <Notice tone="danger">{job.failure}</Notice>}
      {!report ? (
        <RequestStateView state={{ kind: 'empty', title: '暂无可比较的快照',
          description: '请核对基准发布和候选来源的完整性，待构建完成后刷新。' }} />
      ) : (
        <>
          <Panel title={`候选构建对比报告 · ${report.job_id} / ${report.target_snapshot_id ?? '无 B 批次'}`} className="space-y-3">
            <p>基准发布 · {report.base_release_id}</p>
            <h3 className="text-[15px] font-semibold">
              基准 B · {report.base_snapshot_id ?? '未知'} → 候选 B · {report.target_snapshot_id ?? '未知'}
            </h3>
            <div className="grid grid-cols-2 gap-2 tabular-nums sm:grid-cols-4">
              {Object.entries(changes).map(([key, label]) => (
                <p key={key} className="rounded-lg bg-[var(--rail)] p-3">{label} {report.counts[key] ?? '未知'}</p>
              ))}
            </div>
            <details>
              <summary className="cursor-pointer">输入版本与发布策略</summary>
              <p>范围摘要 · {report.scope_hash ?? '未知'}</p>
              <p>A 区 · {report.a_snapshot}</p>
              <p>C 提交 · {report.c_commit}</p>
              <p>规则 · {report.rules_version}　策略 · {report.policy_version}</p>
              <p>生成时间 · {new Date(report.generated_at).toLocaleString()}</p>
            </details>
          </Panel>
          <BuildImpact report={report} />
          <Notice role="note" tone="warning">缺少表关联证明、证据已撤回或受损定义未重验时禁止取数。批准和提交后，须重新构建并核对生效发布的恢复依据。</Notice>
          {canAlign && report.target_snapshot_id && <nav aria-label="候选对齐审校" className="flex flex-wrap gap-3">
            {alignmentLink()}
            {[...new Set([...report.affected, ...Object.keys(report.disabled)])].map(ref => <span key={ref}>{alignmentLink(ref)}</span>)}
          </nav>}
          <Toolbar actions={
            <nav aria-label="快照差异分页" className="flex gap-2">
              <Button disabled={query.cursors.length === 1}
                onClick={() => setQuery({ ...query, cursors: query.cursors.slice(0, -1) })}>上一页</Button>
              <Button disabled={next == null}
                onClick={() => next != null && setQuery({ ...query, jobId: report.job_id, cursors: [...query.cursors, next] })}>
                下一页
              </Button>
            </nav>
          }>
            <SelectField id="build-diff-risk" label="风险等级" value={query.risk}
              onChange={event => setQuery({ jobId: report.job_id, risk: event.target.value, cursors: [0] })}>
              <option value="">全部</option>
              <option value="L1">L1 无损</option>
              <option value="L2">L2 需重验</option>
              <option value="L3">L3 失效</option>
            </SelectField>
          </Toolbar>
          <Tables report={report} />
        </>
      )}
    </section>
  );
}
