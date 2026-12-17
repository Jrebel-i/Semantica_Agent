import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { fetchZoneADocumentDetail } from '../lib/documentsApi';
import {
  fetchScenarios, type ScenarioCatalog, type ScenarioDetail, type ScenarioDocument, type ScenarioTarget,
} from '../lib/semanticsApi';
import { ScenarioEditor } from './ScenarioEditor';
import type { ScenarioSelection, ZoneCDraftSummary } from '../lib/semanticsApi';
import { AccessibleModal } from './AccessibleModal';

type Props = {
  projectId: string;
  warehouse: boolean;
  drafts?: ZoneCDraftSummary[];
  archived?: boolean;
  onSaved?: () => void;
  onMetric?: (ref: string) => void;
  commit?: string;
  snapshot?: string;
  target?: string;
  docId?: string;
  versionId?: string;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};
const button = 'rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 text-[var(--accent)] hover:bg-[var(--tint)] disabled:opacity-40';
const card = 'space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--sheet)] p-4';
const subtle = 'text-xs text-[var(--muted)]';
const link = 'font-medium text-[var(--accent)] hover:underline';
const heading = 'mb-2 text-base font-semibold';

export function ScenarioReverse(props: Props) {
  const [open, setOpen] = useState(false);
  return <>
    <button type="button" className={button} onClick={() => setOpen(true)}>查看所属场景</button>
    <AccessibleModal open={open} title="所属业务场景" maxWidthClass="max-w-3xl" onClose={() => setOpen(false)}>
      <ScenarioPanel {...props} />
    </AccessibleModal>
  </>;
}

function Original({ projectId, doc, onUnauthorized }: Props & { doc: ScenarioDocument }) {
  const [content, setContent] = useState('正在读取原文…');
  useEffect(() => {
    const request = new AbortController();
    void fetchZoneADocumentDetail(projectId, doc.doc_id, {versionId: doc.version_id}, request.signal).then(res => {
      if (request.signal.aborted) return;
      if (res.kind === 'unauthorized') onUnauthorized?.(res);
      const data = res.data;
      if (res.kind === 'forbidden') setContent('无权查看原文');
      else if (!res.ok && res.httpStatus !== 404) setContent('原文加载失败');
      else if (!data || data.project_id !== projectId || data.doc_id !== doc.doc_id ||
          data.is_deprecated || data.active_version.version_id !== doc.version_id) setContent('指定版本不可用');
      else setContent(data.lines.map(line => line.text).join('\n'));
    });
    return () => request.abort();
  }, [projectId, doc, onUnauthorized]);
  return <article className={card}>
    <h3 className={heading}>{doc.name}</h3><p className={subtle}>{doc.version_id}</p>
    <pre className="whitespace-pre-wrap font-sans leading-7">{content}</pre>
  </article>;
}

type Destination = ScenarioTarget | ScenarioDocument;
function Details({ row, visit }: { row: ScenarioDetail; visit: (asset: Destination, id:string) => void }) {
  function assetButton(asset: Destination, id:string) {
    return <button key={id} type="button" className={link} data-location={id} onClick={() => visit(asset,id)}>
      {asset.name}{'version_id' in asset && ' · ' + asset.version_id}
      {'binding_status' in asset && asset.binding_status === 'pending_binding' && <span className="block text-xs text-[var(--muted)]">待绑定，不能取数 · {asset.pending_reason}</span>}
    </button>;
  }
  return <article className="space-y-4">
    <header className={card}>
      <h3 className="text-xl font-semibold">{row.display_name}</h3>
      <p className={subtle}>{row.ref} · {row.file_path}</p>
      <p>{row.description}</p>
      {row.knowledge_refs?.map(k=><p key={k.ref}>{k.purpose==='background'?'背景专题':'口径解释'} · {k.ref}</p>)}
      {row.unavailable && <p role="status">部分引用在指定版本中缺失、已撤回或无权查看。</p>}
      <h4 className={heading}>原文出处</h4>
      {row.documents.map(d => <div key={d.doc_id}>{assetButton(d,d.doc_id)}</div>)}
      {!row.documents.length && <p className={subtle}>暂无可见原文</p>}
    </header>
    {!!row.overview.length && <section>
      <h4 className={heading}>概览指标</h4>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
        {row.overview.map(m => <div className={card} key={m.ref}>
          {assetButton(m,'overview-'+m.ref)}
          {m.binding_status === 'pending_binding' && <p>本项未取数</p>}
          <p>{m.description}</p><p className={subtle}>单位 · {m.unit || '未标注'}</p>
        </div>)}
      </div>
    </section>}
    {!!row.groups.length && <section className={card}>
      <h4 className={heading}>分组指标 · {row.metric_count}</h4>
      {row.groups.map((group,i) => <div key={i} className="flex flex-wrap gap-3 border-t border-[var(--line)] pt-3">
        <span>{group.name}</span>{group.metrics.map(m => assetButton(m,i+'-'+m.ref))}
      </div>)}
    </section>}
    {!!row.concepts.length && <section className={card}>
      <h4 className={heading}>相关概念</h4>
      <div className="flex flex-wrap gap-4">{row.concepts.map(c => assetButton(c,c.ref))}</div>
    </section>}
    {!!row.questions.length && <section className={card}>
      <h4 className={heading}>常见问题</h4>{row.questions.map((q,i) => <p key={i}>{q}</p>)}
    </section>}
  </article>;
}

// Store both the workbench scroller and any containing dialog or page scrollers.
function remember(element: HTMLElement, id: string) {
  const offsets = new Map<HTMLElement, number>();
  for (let node: HTMLElement | null = element; node; node = node.parentElement) offsets.set(node,node.scrollTop);
  return () => {
    for (const [node, top] of offsets) node.scrollTop = top;
    Array.from(element.querySelectorAll<HTMLElement>('[data-location]'))
      .find(el => el.dataset.location === id)?.focus({ preventScroll: true });
  };
}

export function ScenarioPanel(props: Props) {
  const {projectId, commit, snapshot, target, docId, versionId} = props;
  const key = JSON.stringify([projectId, commit, snapshot, target, docId, versionId]);
  return <PinnedScenarios key={key} {...props} />;
}

function PinnedScenarios(props: Props) {
  const { projectId, warehouse, target, docId, versionId, onUnauthorized } = props;
  const [editing, setEditing] = useState<ScenarioSelection>();
  const [input,setInput] = useState('');
  const [query,setQuery] = useState<{search:string; page:number; detail?:string}>({search:'',page:1});
  const [catalog,setCatalog] = useState<ScenarioCatalog>();
  const [failure,setFailure] = useState('');
  const [row,setRow] = useState<ScenarioDetail>();
  const [asset,setAsset] = useState<Destination>();
  const [selected,setSelected] = useState('');
  const scope = useRef<HTMLElement>(null);
  const pin = useRef({commit_sha:props.commit,a_snapshot_ref:props.snapshot});
  const history = useRef<Array<() => void>>([]);
  const returning = useRef(false);
  useLayoutEffect(() => {
    if (returning.current) {
      history.current.pop()?.();
      returning.current=false;
    } else if (row) scope.current?.querySelector('button')?.focus();
  }, [row,asset]);
  useEffect(() => {
    const request = new AbortController();
    setFailure('');
    if (!query.detail) setCatalog(undefined);
    const fixed = pin.current;
    void fetchScenarios(projectId, {
      ...fixed, target_ref:target, doc_id:docId, version_id:versionId,
      page:query.detail ? '1' : String(query.page), search:query.search, scenario_ref:query.detail,
    }, request.signal).then(res => {
      if (request.signal.aborted) return;
      if (res.kind === 'unauthorized') onUnauthorized?.(res);
      const data = res.data;
      if (res.kind === 'forbidden' || res.kind === 'unauthorized') setFailure('无权浏览业务场景');
      else if (res.code === 'SCENARIO_SOURCE_UNAVAILABLE') setFailure('指定版本的原文暂时不可用');
      else if (res.httpStatus === 404) setFailure('指定版本不可用');
      else if (!res.ok || !data || data.project_id !== projectId || !Array.isArray(data.items?.items) ||
        (fixed.commit_sha && data.commit_sha !== fixed.commit_sha) ||
        (fixed.a_snapshot_ref && data.a_snapshot_ref !== fixed.a_snapshot_ref)) setFailure('业务场景加载失败');
      else if (query.detail) {
        const detail = data.items.items.find(item => item.ref === query.detail);
        if (!detail) setFailure('指定版本不可用');
        else {
          setCatalog(previous => previous && {...data,items:previous.items});
          setRow(detail);
        }
      } else {
        pin.current={commit_sha:data.commit_sha,a_snapshot_ref:data.a_snapshot_ref};
        setCatalog(data);
      }
    });
    return () => request.abort();
  },[projectId,query,target,docId,versionId,onUnauthorized]);

  if (failure) return <div role="alert" className={card}><p>{failure}</p>
    <button type="button" className={button} onClick={() => setQuery({...query})}>重试</button>
    {query.detail && <button type="button" className={button} onClick={() => {
      history.current.pop();
      setQuery({search:query.search,page:query.page});
    }}>返回列表</button>}</div>;
  if (!catalog) return <p role="status">正在加载业务场景…</p>;
  const { items, commit_sha, a_snapshot_ref } = catalog;
  return <section ref={scope} aria-label="场景目录" className="space-y-4 break-words text-sm [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center gap-3">
      {row && <button type="button" className={button} onClick={() => {
        returning.current=true;
        if (asset) setAsset(undefined);
        else setRow(undefined);
      }}>{asset ? '返回场景' : '返回列表'}</button>}
      <span className={subtle}>{catalog.is_head ? '当前提交' : '历史提交'} · C {commit_sha} · A {a_snapshot_ref}</span>
      <span className="rounded-lg bg-[var(--tint)] px-2 py-1 text-xs text-[var(--accent)]">
        {catalog.build_state ? '构建 · '+catalog.build_state : '暂无构建'} · {catalog.published ? '当前发布' : '未在当前发布中'}
      </span>
    </div>
    {!target && !docId && !asset && catalog.is_head && !props.archived && props.onSaved && (
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className={button} onClick={() => setEditing(row ? {scenario_ref: row.ref} : {})}>
          {row ? '编辑场景' : '新建场景'}
        </button>
        {props.drafts?.filter(d => d.layer === 'scenario' && d.status === 'pending_review').map(d => (
          <button key={d.proposal_id} type="button" className={button}
            onClick={() => setEditing({proposal_id: d.proposal_id})}>
            继续草稿 · {d.commit_message || d.file_path} · 修订 {d.revision}
          </button>
        ))}
        {editing && <ScenarioEditor projectId={projectId} selection={editing}
          commit={commit_sha} snapshot={a_snapshot_ref} onUnauthorized={onUnauthorized}
          onClose={() => setEditing(undefined)} onSaved={props.onSaved} onMetric={props.onMetric} />}
      </div>
    )}
    {asset ? ('doc_id' in asset ? <Original {...props} doc={asset}/> : <article className={card}>
      <h3 className={heading}>{asset.name}</h3>
      <p className={subtle}>{asset.ref} · {commit_sha}</p><p>{asset.description}</p>
      {asset.binding_status === 'pending_binding' && <p>待绑定，不能取数 · {asset.pending_reason}</p>}
      {asset.unit && <p>单位 · {asset.unit}</p>}
      {warehouse && !!asset.tables.length && <section>
        <h4 className={heading}>同版映射物理表</h4>{asset.tables.map(t => <p key={t} className="font-mono">{t}</p>)}
      </section>}
    </article>) : row ? <Details row={row} visit={(destination,id) => {
      history.current.push(remember(scope.current!,id));
      setAsset(destination);
    }}/> : <>
      <form className="flex flex-wrap gap-2" onSubmit={event => {
        event.preventDefault(); setQuery({search:input.trim(),page:1});
      }}>
        <input type="search" aria-label="搜索业务场景" maxLength={120} placeholder="按名称、稳定键或同义词搜索"
          className="min-w-0 flex-1 rounded-lg border border-[var(--line)] bg-[var(--paper)] px-3 py-2"
          value={input} onChange={e=>setInput(e.target.value)} />
        <button className={button}>搜索</button>
      </form>
      {!items.total && <p className={card}>{query.search ? '未找到匹配的业务场景' : target || docId ? '该版本暂无所属场景' : '当前版本暂无业务场景'}</p>}
      <div className="grid gap-3 md:grid-cols-2">
        {items.items.map(item => <button key={item.ref} type="button" data-location={item.ref}
          aria-pressed={item.ref===selected} className={card+' text-left hover:border-[var(--accent)] aria-pressed:border-[var(--accent)]'}
          onClick={() => {
            history.current.push(remember(scope.current!,item.ref));
            setSelected(item.ref); setQuery({...query,detail:item.ref});
          }}>
          <span className="block text-base font-semibold text-[var(--accent)]">{item.display_name}</span>
          <span className={subtle+' block'}>{item.ref}</span>
          <span className="block">{item.description}</span>
          <span className={subtle+' block'}>文档 {item.documents.length} · 指标 {item.metric_count} · 概念 {item.concepts.length}{item.unavailable && ' · 引用待核对'}</span>
        </button>)}
      </div>
      {items.total_pages>1 && <nav className="flex flex-wrap items-center justify-center gap-3" aria-label="场景翻页">
        <button type="button" className={button} disabled={items.page===1} onClick={()=>setQuery({search:query.search,page:items.page-1})}>上一页</button>
        <span>第 {items.page} 页 · 共 {items.total} 项</span>
        <button type="button" className={button} disabled={items.page>=items.total_pages} onClick={()=>setQuery({search:query.search,page:items.page+1})}>下一页</button>
      </nav>}
    </>}
  </section>;
}
