import { JoinEvidence } from './JoinEvidence';
import { ArrowLeft, ChevronRight, Plus, Search } from 'lucide-react';
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import { fetchMappingLedger, type MappingAsset, type MappingLedger } from '../lib/semanticsApi';
import { MappingEditor } from './MappingEditor';

const tabs = { binding: '概念绑定', dataset: '数据集', join: '表关联' };
type Tab = keyof typeof tabs;
export const mappingStatuses: Record<string, string> = {
  pending_binding: '待绑定，不能取数',
  deprecated: '已废弃', valid: '正常', unverified: '待核验', dangling: '悬空', incompatible: '不兼容', unbound: '未绑定',
};
const link = 'text-left font-medium text-[var(--accent)] hover:underline';
const button = 'rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-1.5 hover:bg-[var(--hover)]';
const codeBlock = 'max-h-96 overflow-auto rounded-xl bg-[var(--rail)] p-3 text-xs';
type PanelProps = {
  projectId: string;
  commitSha?: string | null;
  batchId?: string | null;
  entityRef?: string | null;
  archived: boolean;
  onSaved: () => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};

export function MappingLedgerPanel(props: PanelProps) {
  const { projectId, commitSha, batchId, onUnauthorized } = props;
  const guard = useRef(new RequestGenerationGuard()).current;
  const [ledger, setLedger] = useState<MappingLedger>();
  const [failure, setFailure] = useState<ApiResult<unknown>>();
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    const { generation, signal } = guard.next();
    setFailure(undefined);
    setLedger(undefined);
    void fetchMappingLedger(projectId, { commit_sha: commitSha, batch_id: batchId }, signal)
      .then(result => {
        if (!guard.isCurrent(generation)) return;
        const data = result.data;
        if (result.ok && data?.project_id === projectId && Array.isArray(data.items)
          && (!commitSha || commitSha === data.commit_sha) && (!batchId || batchId === data.batch_id)) {
          setLedger(data);
        } else {
          setFailure(result);
        }
      });
    return () => guard.abort();
  }, [projectId, commitSha, batchId, retry, guard]);

  useEffect(() => {
    if (failure?.kind === 'unauthorized') onUnauthorized?.(failure);
  }, [failure, onUnauthorized]);

  if (failure) {
    const denied = failure.kind === 'forbidden' || failure.kind === 'unauthorized';
    return (
      <div role="alert" className="space-x-2 text-sm">
        <span>{denied ? '无权查看该版本的语义资产' : '无法加载指定版本，请核对批次与提交。'}</span>
        <button className={link} onClick={() => setRetry(retry + 1)}>重试</button>
      </div>
    );
  }
  if (!ledger) return <p role="status" className="text-sm">正在加载版本与引用…</p>;
  return <LedgerView {...props} ledger={ledger} onDenied={setFailure} />;
}

type ViewProps = PanelProps & { ledger: MappingLedger; onDenied: (result: ApiResult<unknown>) => void };

function LedgerView({ ledger, entityRef, archived, onSaved, onDenied }: ViewProps) {
  const { items, commit_sha, batch_id } = ledger;
  const byRef = useMemo(() => new Map(items.map(i => [i.ref, i])), [items]);
  const initial = entityRef && byRef.get(entityRef);
  const [tab, setTab] = useState<Tab>(initial && initial.kind === 'join' ? 'join'
    : initial && (initial.kind === 'dataset' || initial.kind === 'field') ? 'dataset' : 'binding');
  const [query, setQuery] = useState('');
  const [ref, setRef] = useState(entityRef);
  const [editor, setEditor] = useState<MappingAsset | 'new'>();
  const list = useRef<HTMLDivElement>(null);
  const scroll = useRef(0);
  const trigger = useRef<HTMLButtonElement>(null);
  const writable = !archived && !ledger.read_only && !!batch_id;
  const title = (item: MappingAsset) => {
    if (item.kind === 'binding') return byRef.get(String(item.payload?.concept_ref))?.name ?? item.name;
    if (item.kind === 'join') return `${item.payload?.from} → ${item.payload?.to}`;
    if (item.kind === 'field') return `${item.dataset}.${item.field}`;
    return item.name;
  };
  const rows = items.filter(i => i.kind === tab);
  const term = query.trim().toLowerCase();
  const visible = !term ? rows : rows.filter(i =>
    [title(i), i.ref, i.table_ref, i.column, i.field, i.dataset, i.yaml_content,
      ...(i.sources ?? []).map(r => byRef.get(r)?.table_ref),
    ].join(' ').toLowerCase().includes(term));
  const selected = ref ? byRef.get(ref) : visible[0];

  function select(next?: string) {
    setRef(next);
    if (next && !ref && list.current) scroll.current = list.current.scrollTop;
  }
  function goBack() {
    select(undefined);
    requestAnimationFrame(() => {
      if (list.current) list.current.scrollTop = scroll.current;
      trigger.current?.focus({ preventScroll: true });
    });
  }
  const version = (
    <p className="text-xs text-[var(--muted)]" title={commit_sha}>
      C · {commit_sha.slice(0, 10)}　{batch_id ? 'B1 · ' + batch_id : '暂无 B1 快照'}{ledger.read_only && '　只读'}
    </p>
  );
  const detail = selected ? (
    <AssetDetail key={selected.ref} asset={selected} ledger={ledger} byRef={byRef}
      title={title} onSelect={select} onDenied={onDenied} onRemap={writable ? setEditor : undefined} />
  ) : ref ? <p role="alert">该版本中没有可查看的目标。</p> : null;

  return (
    <section data-testid="zone-c-mapping-view"
      className="grid min-w-0 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] text-[13px] [overflow-wrap:anywhere] lg:grid-cols-[35%_minmax(0,1fr)]">
      <div className={`min-w-0 space-y-3 p-4 lg:block lg:border-r lg:border-[var(--line)] ${ref ? 'hidden' : ''}`}>
        <div className="flex flex-wrap gap-1">
          {(Object.keys(tabs) as Tab[]).map(t => (
            <button key={t} data-testid={`tab-mapping-${t}s`} aria-pressed={t === tab}
              className="rounded-lg px-2 py-1.5 font-medium hover:bg-[var(--hover)] aria-pressed:bg-[var(--tint)] aria-pressed:text-[var(--accent)]"
              onClick={() => { setTab(t); setQuery(''); select(undefined); }}>
              {tabs[t]} <span className="text-xs">{items.filter(i => i.kind === t).length}</span>
            </button>
          ))}
        </div>
        {tab === 'binding' && writable && (
          <button className={`${link} inline-flex items-center gap-1`} data-testid="mapping-new" onClick={() => setEditor('new')}>
            <Plus size={15} />新建绑定
          </button>
        )}
        <label className="flex items-center gap-2 rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2">
          <Search size={15} className="text-[var(--muted)]" />
          <input type="search" className="min-w-0 flex-1 bg-transparent" placeholder="搜索概念、表或字段" aria-label="搜索映射"
            data-testid="mapping-search" value={query} onChange={e => { setQuery(e.target.value); select(undefined); }} />
        </label>
        <div ref={list} className="max-h-[55dvh] space-y-1 overflow-auto">
          {visible.map(item => (
            <button key={item.ref} data-testid={`mapping-${tab}-${item.ref}`} aria-current={item.ref === selected?.ref}
              className="flex w-full items-center justify-between gap-2 rounded-xl p-3 text-left hover:bg-[var(--hover)] aria-[current=true]:bg-[var(--tint)]"
              onClick={e => { trigger.current = e.currentTarget; select(item.ref); }}>
              <span className="min-w-0">
                <span className="text-[15px] font-medium">{title(item)}</span>
                <span className="mt-1 block text-xs text-[var(--muted)]">
                  {tab === 'binding' ? `${item.dataset}.${item.field}` : item.table_ref ?? item.ref}
                  {item.status && item.status !== 'valid' && ' · ' + (mappingStatuses[item.status] ?? '待核验')}
                </span>
              </span>
              <ChevronRight size={16} className="shrink-0 text-[var(--muted)]" />
            </button>
          ))}
          {!visible.length && <p className="p-3 text-[var(--muted)]">{term ? '没有匹配项，请更换关键词。' : '暂无' + tabs[tab]}</p>}
        </div>
      </div>
      <article className={`min-w-0 space-y-4 p-4 lg:block lg:p-5 ${ref ? '' : 'hidden'}`}>
        <button data-testid="mapping-back" className={`${link} inline-flex items-center gap-1 lg:hidden`} onClick={goBack}>
          <ArrowLeft size={15} />返回映射列表
        </button>
        {version}
        {detail}
      </article>
      {editor && <MappingEditor ledger={ledger} target={editor} onClose={() => setEditor(undefined)} onSaved={onSaved} onDenied={onDenied} />}
    </section>
  );
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[5.5rem_minmax(0,1fr)] gap-2 border-b border-[var(--line)] py-2.5">
      <dt className="text-[var(--muted)]">{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function AssetDetail({ asset, ledger, byRef, title, onSelect, onDenied, onRemap }: {
  asset: MappingAsset;
  ledger: MappingLedger;
  byRef: Map<string, MappingAsset>;
  title: (item: MappingAsset) => string;
  onSelect: (ref: string) => void;
  onDenied: ViewProps['onDenied'];
  onRemap?: (item: MappingAsset) => void;
}) {
  const [raw, setRaw] = useState(false);
  const [impact, setImpact] = useState<{ label: string; refs: string[] }>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const guard = useRef(new RequestGenerationGuard()).current;
  useEffect(() => () => guard.abort(), [guard]);
  const { payload = {}, kind, status, reverse_refs = [] } = asset;
  const layer = asset.file_path.startsWith('ontology/') ? 'ontology' : asset.file_path.startsWith('semantic_models/') ? 'semantic' : 'mapping';
  const direct = reverse_refs.filter(ref => byRef.get(ref)?.kind === 'metric');
  const directRefs = new Set(direct);
  const indirect = asset.affected_metrics?.filter(ref => !directRefs.has(ref));
  const fields = kind === 'dataset' ? ledger.items.filter(i => i.kind === 'field' && i.dataset === asset.dataset) : [];
  const pair = (p: { from: string; to: string }) => `${payload.from}.${p.from} = ${payload.to}.${p.to}`;
  async function inspect(template: boolean) {
    const { generation, signal } = guard.next();
    setLoading(true);
    setError(false);
    setImpact(undefined);
    const result = await fetchMappingLedger(ledger.project_id, {
      commit_sha: ledger.commit_sha, batch_id: ledger.batch_id,
      entity_ref: template ? 'template:' + layer : asset.ref,
    }, signal);
    if (!guard.isCurrent(generation)) return;
    setLoading(false);
    if (result.kind === 'forbidden' || result.kind === 'unauthorized') return onDenied(result);
    const data = result.data;
    if (!result.ok || data?.project_id !== ledger.project_id || data.commit_sha !== ledger.commit_sha
      || data.batch_id !== ledger.batch_id || !Array.isArray(data.impact_refs)) return setError(true);
    setImpact({ label: template ? layer + ' 模型升级影响' : '删除影响', refs: data.impact_refs });
  }

  function links(refs: string[] = []) {
    return refs.length ? (
      <div className="flex flex-wrap gap-x-4 gap-y-1">
        {refs.map(ref => {
          const item = byRef.get(ref);
          return item ? (
            <button key={ref} className={link} title={ref} onClick={() => onSelect(ref)}>
              {title(item)}{item.kind === 'binding' && ` · ${item.dataset}.${item.field}`} →
            </button>
          ) : <span key={ref}>引用不可用</span>;
        })}
      </div>
    ) : '无';
  }

  function remap(item: MappingAsset) {
    return onRemap && item.columns?.some(c => c !== item.column) && (
      <button className={link} data-testid={'mapping-remap-' + item.ref} onClick={() => onRemap(item)}>更换物理列</button>
    );
  }

  return (
    <div data-testid="mapping-detail" className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-base font-semibold">{title(asset)}</h3>
        <button className={button} data-testid="mapping-yaml" aria-pressed={raw} onClick={() => setRaw(!raw)}>
          {raw ? '查看详情' : '查看 YAML'}
        </button>
      </div>
      <p className="font-mono text-xs text-[var(--muted)]">{asset.file_path} · {asset.ref}</p>
      {kind !== 'mapping' && (
        <div className={`rounded-lg px-3 py-2 ${status === 'valid' ? 'bg-[var(--rail)]' : 'bg-amber-500/10 text-amber-900 dark:text-amber-200'}`}>
          <strong>{mappingStatuses[status] ?? '待核验'}</strong>
          {!asset.sql_eligible && ' · 不可用于自动生成 SQL'}
          {asset.issues?.map((issue, i) => <p key={i}>{issue}</p>)}
        </div>
      )}
      {raw ? <pre className={codeBlock}>{asset.yaml_content}</pre> : (
        <>
          <dl>
            {kind === 'join' && (
              <>
                {asset.join_proof && <Fact label="已审证明"><JoinEvidence proof={asset.join_proof} /></Fact>}
                {!asset.join_proof && asset.join_scope && <Fact label="待核验范围">
                  <details>
                    <summary className={link}>查看质量报告所需范围</summary>
                    <pre className={codeBlock}>{JSON.stringify(asset.join_scope, null, 2)}</pre>
                  </details>
                </Fact>}
                <Fact label="关联方向">{title(asset)}</Fact>
                <Fact label="声明基数">{String(payload.cardinality)} · {payload.is_default_join ? '默认路径' : '备选路径'}</Fact>
                <Fact label="关联键">{Array.isArray(payload.join_keys) && payload.join_keys.map(pair).join(' AND ')}</Fact>
                {payload.partition_alignment != null && (
                  <Fact label="快照对齐">{pair(payload.partition_alignment as { from: string; to: string })}</Fact>
                )}
              </>
            )}
            {kind === 'binding' && <Fact label="逻辑字段">{asset.dataset}.{asset.field}</Fact>}
            {asset.table_ref && <Fact label="来源表"><code>{asset.table_ref}</code></Fact>}
            {asset.column && <Fact label="物理列"><div className="flex flex-wrap gap-3">{asset.column}{kind === 'field' && remap(asset)}</div></Fact>}
            {Array.isArray(payload.composite_keys) && <Fact label="标识键">{payload.composite_keys.join(' + ')}</Fact>}
            {Array.isArray(payload.grain) && <Fact label="数据粒度">{payload.grain.join(' + ')}</Fact>}
            {kind === 'binding' && <Fact label="角色">{String(payload.role_alias ?? 'default')}</Fact>}
            {typeof payload.filter_predicate === 'string' && <Fact label="必选条件"><code>{payload.filter_predicate}</code></Fact>}
            {fields.map(item => (
              <Fact key={item.ref} label={item.field ?? item.name}>
                <div className="flex flex-wrap justify-between gap-2">
                  <button className={link} onClick={() => onSelect(item.ref)}>
                    {item.column}{item.status !== 'valid' && ' · ' + (mappingStatuses[item.status] ?? '待核验')} →
                  </button>
                  {remap(item)}
                </div>
              </Fact>
            ))}
            <Fact label="来源">{links(asset.sources)}</Fact>
            <Fact label="反向依赖">
              <div className="space-y-1">
                <p>直接关联指标 · {direct.length}</p>
                {links(direct)}
                {reverse_refs.length > direct.length && links(reverse_refs.filter(ref => !directRefs.has(ref)))}
              </div>
            </Fact>
            {!!indirect?.length && <Fact label="间接受影响">{links(indirect)}</Fact>}
          </dl>
          <div className="flex flex-wrap gap-2">
            <button className={button} data-testid="mapping-delete-impact" onClick={() => void inspect(false)}>预览删除影响</button>
            <button className={button} data-testid="mapping-template-impact" onClick={() => void inspect(true)}>预览模型升级影响</button>
          </div>
          {loading && <p role="status">正在核对下游引用…</p>}
          {error && <p role="alert">无法核对该版本的影响，请重试。</p>}
          {impact && (
            <section className="space-y-2 rounded-lg bg-[var(--rail)] p-3" data-testid="mapping-impact">
              <h4 className="font-semibold">{impact.label} · {impact.refs.length}</h4>
              {links(impact.refs)}
            </section>
          )}
        </>
      )}
    </div>
  );
}
