import { Panel } from './ui/Panel';
import { Toolbar } from './ui/Toolbar';
import { Notice } from './ui/Notice';
import { EmptyState } from './ui/EmptyState';
import { StatusBadge } from './ui/StatusBadge';
import { TextField } from './ui/FormControls';
import { Button } from './ui/Button';
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import {
  fetchScenarios, type ScenarioCatalog, type ScenarioDetail, type ScenarioTarget,
} from '../lib/semanticsApi';
import { groupPaths } from './semanticBrowser';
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
  scenarioRef?: string;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};
const card = 'wb-card space-y-3';
const subtle = 'text-xs text-[var(--muted)]';
const link = 'font-medium text-[var(--accent)] hover:underline';
const heading = 'mb-2 text-base font-semibold';

export function ScenarioReverse(props: Props) {
  const [open, setOpen] = useState(false);
  return <>
    <Button type="button" onClick={() => setOpen(true)}>查看所属场景</Button>
    <AccessibleModal open={open} title="所属业务场景" maxWidthClass="max-w-3xl" onClose={() => setOpen(false)}>
      <ScenarioPanel {...props} />
    </AccessibleModal>
  </>;
}

type Destination = ScenarioTarget;
function Details({ row, visit }: { row: ScenarioDetail; visit: (asset: Destination, id:string) => void }) {
  function assetButton(asset: Destination, id:string) {
    return <button key={id} type="button" className={link} data-location={id} onClick={() => visit(asset,id)}>
      {asset.name}
      {'binding_status' in asset && asset.binding_status === 'pending_binding' && <span className="block text-xs text-[var(--muted)]">待绑定，不能取数 · {asset.pending_reason}</span>}
    </button>;
  }
  return <article className="space-y-4">
    <Panel variant="subtle" className="space-y-2">
      <h3 className="text-xl font-semibold">{row.display_name}</h3>
      <p className={subtle}>{row.ref} · {row.file_path}</p>
      <p>{row.description}</p>
      {row.knowledge_refs?.map(k=><p key={k.ref}>{k.purpose==='background'?'背景专题':'口径解释'} · {k.ref}</p>)}
      {row.unavailable && <p role="status">部分引用在指定版本中缺失、已撤回或无权查看。</p>}
    </Panel>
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
    {!!row.groups.length && <Panel className="space-y-3">
      <h4 className={heading}>分组指标 · {row.metric_count}</h4>
      {row.groups.map((group,i) => <div key={i} className="flex flex-wrap gap-3 border-t border-[var(--line)] pt-3">
        <span>{group.name}</span>{group.metrics.map(m => assetButton(m,i+'-'+m.ref))}
      </div>)}
    </Panel>}
    {!!row.concepts.length && <Panel className="space-y-3">
      <h4 className={heading}>相关概念</h4>
      <div className="flex flex-wrap gap-4">{row.concepts.map(c => assetButton(c,c.ref))}</div>
    </Panel>}
    {!!row.questions.length && <Panel className="space-y-3">
      <h4 className={heading}>常见问题</h4>{row.questions.map((q,i) => <p key={i}>{q}</p>)}
    </Panel>}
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
  const {projectId, commit, snapshot, target} = props;
  const key = JSON.stringify([projectId, commit, snapshot, target, props.scenarioRef]);
  return <PinnedScenarios key={key} {...props} />;
}

function PinnedScenarios(props: Props) {
  const { projectId, warehouse, target, onUnauthorized } = props;
  const [editing, setEditing] = useState<ScenarioSelection>();
  const searchId = useId();
  const [input,setInput] = useState('');
  const [query,setQuery] = useState<{search:string; page:number; detail?:string}>({search:'',page:1,detail:props.scenarioRef});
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
      ...fixed, target_ref:target,
      page:query.detail ? '1' : String(query.page), search:query.search, scenario_ref:query.detail,
    }, request.signal).then(res => {
      if (request.signal.aborted) return;
      if (res.kind === 'unauthorized') onUnauthorized?.(res);
      const data = res.data;
      const suffix = res.requestId ? ` (request_id: ${res.requestId})` : '';
      if (res.kind === 'forbidden' || res.kind === 'unauthorized') setFailure('无权浏览业务场景' + suffix);
      else if (res.httpStatus === 404) setFailure('指定版本不可用' + suffix);
      else if (!res.ok || !data || data.project_id !== projectId || !Array.isArray(data.items?.items) ||
        (fixed.commit_sha && data.commit_sha !== fixed.commit_sha) ||
        (fixed.a_snapshot_ref && data.a_snapshot_ref !== fixed.a_snapshot_ref)) setFailure('业务场景加载失败' + suffix);
      else if (query.detail) {
        const detail = data.items.items.find(item => item.ref === query.detail);
        if (!detail) setFailure('指定版本不可用' + suffix);
        else {
          pin.current={commit_sha:data.commit_sha,a_snapshot_ref:data.a_snapshot_ref};
          setCatalog(previous => previous ? {...data,items:previous.items} : data);
          setRow(detail);
        }
      } else {
        pin.current={commit_sha:data.commit_sha,a_snapshot_ref:data.a_snapshot_ref};
        setCatalog(data);
      }
    });
    return () => request.abort();
  },[projectId,query,target,onUnauthorized]);

  if (failure) return <Notice tone="danger"><p>{failure}</p>
    <Button type="button" onClick={() => setQuery({...query})}>重试</Button>
    {query.detail && <Button type="button" onClick={() => {
      history.current.pop();
      setQuery({search:query.search,page:query.page});
    }}>返回列表</Button>}</Notice>;
  if (!catalog) return <p role="status">正在加载业务场景…</p>;
  const { items, commit_sha, a_snapshot_ref } = catalog;
  return <section ref={scope} aria-label="场景目录" className="space-y-4 break-words text-sm [overflow-wrap:anywhere]">
    <Toolbar>
      {row && <Button type="button" onClick={() => {
        returning.current=true;
        if (asset) setAsset(undefined);
        else {
          if (!history.current.length && props.scenarioRef) setQuery({search:'',page:1});
          setRow(undefined);
        }
      }}>{asset ? '返回场景' : '返回列表'}</Button>}
      <span className={subtle}>{catalog.is_head ? '当前提交' : '历史提交'} · C {commit_sha} · A {a_snapshot_ref}</span>
      <StatusBadge tone={catalog.published ? 'green' : 'neutral'}>
        {catalog.build_state ? '构建 · '+catalog.build_state : '暂无构建'} · {catalog.published ? '当前发布' : '未在当前发布中'}
      </StatusBadge>
    </Toolbar>
    {!target && !asset && catalog.is_head && !props.archived && props.onSaved && (
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="primary" data-location="edit-scenario" onClick={() => setEditing(row ? {scenario_ref: row.ref} : {})}>
          {row ? '编辑场景' : '新建场景'}
        </Button>
        {props.drafts?.filter(d => d.layer === 'scenario' && d.status === 'pending_review').map(d => (
          <Button className="max-w-full whitespace-normal text-left" key={d.proposal_id} type="button"
            onClick={() => setEditing({proposal_id: d.proposal_id})}>
            继续草稿 · {d.commit_message || d.file_path} · 修订 {d.revision}
          </Button>
        ))}
        {editing && <ScenarioEditor projectId={projectId} selection={editing}
          commit={commit_sha} snapshot={a_snapshot_ref} onUnauthorized={onUnauthorized}
          onClose={() => setEditing(undefined)} onSaved={props.onSaved} onMetric={props.onMetric} />}
      </div>
    )}
    {asset ? <article className={card}>
      <h3 className={heading}>{asset.name}</h3>
      <p className={subtle}>{asset.ref} · {commit_sha}</p><p>{asset.description}</p>
      {asset.binding_status === 'pending_binding' && <p>待绑定，不能取数 · {asset.pending_reason}</p>}
      {asset.unit && <p>单位 · {asset.unit}</p>}
      {warehouse && !!asset.tables.length && <section>
        <h4 className={heading}>同版映射物理表</h4>{asset.tables.map(t => <p key={t} className="font-mono">{t}</p>)}
      </section>}
    </article> : row ? <Details row={row} visit={(destination,id) => {
      history.current.push(remember(scope.current!,id));
      setAsset(destination);
    }}/> : <>
      <h3 className={heading}>场景搜索 · 全项目</h3>
      <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
        event.preventDefault(); setQuery({search:input.trim(),page:1});
      }}>
        <div className="min-w-0 flex-1">
          <TextField id={searchId} type="search" label="搜索业务场景" size="medium" maxLength={120}
            placeholder="按名称、稳定键或同义词搜索" value={input} onValue={setInput} />
        </div>
        <Button type="submit">搜索</Button>
      </form>
      {!items.total && <EmptyState title={query.search ? '未找到匹配的业务场景' : target ? '该版本暂无所属场景' : '当前版本暂无业务场景'} />}
      {groupPaths(items.items).map(([path,hits]) => <section key={path} className="space-y-2">
        <h4 className="font-mono text-xs">{path}</h4>
        <div className="grid gap-3 md:grid-cols-2">
        {hits.map(item => <button key={item.ref} type="button" data-location={item.ref}
          aria-pressed={item.ref===selected} className={card+' text-left hover:border-[var(--accent)] aria-pressed:border-[var(--accent)]'}
          onClick={() => {
            history.current.push(remember(scope.current!,item.ref));
            setSelected(item.ref); setQuery({...query,detail:item.ref});
          }}>
          <span className="block text-base font-semibold text-[var(--accent)]">{item.display_name}</span>
          <span className={subtle+' block'}>{item.ref}</span>
          <span className="block">{item.description}</span>
          <span className={subtle+' block'}>专题 {item.knowledge_refs?.length ?? 0} · 指标 {item.metric_count} · 概念 {item.concepts.length}{item.unavailable && ' · 引用待核对'}</span>
        </button>)}
        </div>
      </section>)}
      {items.total_pages>1 && <nav className="flex flex-wrap items-center justify-center gap-3" aria-label="场景翻页">
        <Button type="button" disabled={items.page===1} onClick={()=>setQuery({search:query.search,page:items.page-1})}>上一页</Button>
        <span>第 {items.page} 页 · 共 {items.total} 项</span>
        <Button type="button" disabled={items.page>=items.total_pages} onClick={()=>setQuery({search:query.search,page:items.page+1})}>下一页</Button>
      </nav>}
    </>}
  </section>;
}
