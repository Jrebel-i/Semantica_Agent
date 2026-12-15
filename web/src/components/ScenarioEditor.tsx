import { useEffect, useRef, useState } from 'react';
import {
  createZoneCDraft, fetchScenarioEditor, validateZoneCDraft, previewRevision, type BatchPreview, type BatchChange,
  type ScenarioEditorData, type ScenarioSelection, type ZoneCDraftSummary,
} from '../lib/semanticsApi';
import { RevisionPreview } from './ScenarioReview';
import { AccessibleModal } from './AccessibleModal';
import { button, field, ScenarioForm, type Entry, type Manifest } from './ScenarioForm';

type Props = {
  projectId: string;
  selection: ScenarioSelection;
  commit: string;
  snapshot: string;
  onSaved: () => void;
  onClose: () => void;
  onMetric?: (ref:string) => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};

const empty: Manifest = {
  layer: 'scenario', template_version: 1,
  scenarios: [{ ref:'', display_name:'', description:'' }],
};

export function ScenarioEditor(props: Props) {
  const { projectId, selection, commit, snapshot, onClose, onUnauthorized } = props;
  const [data,setData] = useState<ScenarioEditorData>();
  const [reload,setReload] = useState<ScenarioSelection>(selection);
  const [path,setPath] = useState('');
  const [doc,setDoc] = useState(empty);
  const [yaml,setYaml] = useState('');
  const [source,setSource] = useState(false);
  const [dirty,setDirty] = useState(false);
  const [formChanged,setFormChanged] = useState(false);
  const [busy,setBusy] = useState(false);
  const [preview,setPreview] = useState<{deleting:boolean; data:BatchPreview}>();
  const [message,setMessage] = useState('');
  const [error,setError] = useState('');
  const [conflict,setConflict] = useState<Partial<ZoneCDraftSummary>>();
  const active = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    void fetchScenarioEditor(projectId,reload,controller.signal).then(res => {
      if (controller.signal.aborted) return;
      setBusy(false);
      if (res.kind === 'unauthorized') onUnauthorized?.(res);
      const loaded = res.data;
      if (!res.ok || !loaded || loaded.project_id !== projectId) {
        setError(res.message || '场景加载失败');
        return;
      }
      if (reload === selection && !reload.proposal_id && (loaded.base_commit !== commit || loaded.a_snapshot_ref !== snapshot)) {
        setError('目录基准已变化，请刷新页面后重新打开');
        return;
      }
      setData(loaded);
      setPath(loaded.file_path || 'scenarios/');
      setDoc(loaded.structured_doc as Manifest | null ?? empty);
      setYaml(loaded.yaml_content);
      setSource(false);
      setDirty(false);
      setFormChanged(false);
      setError('');
      setConflict(undefined);
      setMessage('');
    });
    return () => controller.abort();
  },[projectId,commit,snapshot,reload,selection,onUnauthorized]);

  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = true; };
    window.addEventListener('beforeunload',warn);
    return () => window.removeEventListener('beforeunload',warn);
  },[dirty]);

  const locked = !!data?.scenario_ref;
  const index = locked ? doc.scenarios.findIndex(s => s.ref === data?.scenario_ref) : 0;
  const entry = doc.scenarios[index];
  const removed = locked && (index < 0 || data?.operation === 'delete');
  function modify() {
    setDirty(true);
    setMessage('');
    setError('');
  }
  function change(next: Entry) {
    modify();
    setFormChanged(true);
    setDoc({...doc, scenarios:doc.scenarios.map((s,i) => i === index ? next : s)});
  }
  function leave(metric?: string) {
    if (busy) return;
    if (dirty && !window.confirm(metric
      ? '场景有未保存修改。放弃修改并打开原指标？'
      : '场景有未保存修改，确定放弃？')) return;
    onClose();
    if (metric) props.onMetric?.(metric);
  }

  async function convert() {
    if (!data) return;
    if (source && !yaml && !locked && doc === empty) {
      setSource(false);
      setError('');
      return;
    }
    if (!source && !formChanged && (yaml || !locked)) {
      setSource(true);
      return;
    }
    const controller = active.current;
    setBusy(true);
    const res = await validateZoneCDraft(projectId, {
      filePath:path, snapshot:data.a_snapshot_ref,
      ...(source ? {yamlContent:yaml} : {structuredDoc:doc}),
    });
    if (controller?.signal.aborted) return;
    setBusy(false);
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    const parsed = res.data;
    if (!res.ok || !parsed?.valid || !parsed.structured_doc || !parsed.normalized_yaml) {
      setError(parsed?.issues?.map(item => item.path + ' · ' + item.message).join('\n') || res.message);
      return;
    }
    const next = parsed.structured_doc as Manifest;
    if (!next.scenarios?.length || (locked && !next.scenarios.some(s => s.ref === data.scenario_ref)) ||
      (!locked && next.scenarios.length !== 1)) {
      setError('scenarios · 请保留原场景稳定键，每次仅编辑一个场景');
      return;
    }
    if (source) setDoc(next);
    else setYaml(parsed.normalized_yaml);
    setFormChanged(false);
    setError('');
    setSource(!source);
    return next;
  }

  async function save(deleting = false, confirmed = false) {
    if (!data || data.stale || busy) return;
    if (deleting && !confirmed && !window.confirm('提交删除场景申请？未保存修改将丢弃，引用的指标、概念和文档会保留。')) return;
    const controller = active.current;
    let ref = data.scenario_ref || entry.ref;
    if (!deleting && source && !locked) {
      const parsed = await convert();
      if (!parsed || controller?.signal.aborted) return;
      setSource(true);
      ref = parsed.scenarios[0].ref;
    }
    const operation = deleting ? 'delete' : data.operation === 'create' ? 'create' : 'update';
    setBusy(true);
    setMessage('');
    if (!confirmed) {
      const file:BatchChange={file_path:path,operation};
      if (deleting) {
        const original=data.structured_doc as Manifest;
        const remaining=original.scenarios.filter(s=>s.ref!==ref);
        if (remaining.length) {
          file.operation='update';
          file.structured_doc={...original,scenarios:remaining};
        }
      } else if (source || (!formChanged && yaml)) file.yaml_content=yaml;
      else file.structured_doc=doc;
      const checked=await previewRevision(projectId,[file],data.a_snapshot_ref,controller?.signal);
      if (controller?.signal.aborted) return;
      setBusy(false);
      if (checked.kind === 'unauthorized') onUnauthorized?.(checked);
      if (!checked.ok || !checked.data) return setError(checked.message);
      if (checked.data.base_c_commit !== data.base_commit) return setError('基准已变化，请刷新目录');
      setError('');
      setPreview({data:checked.data,deleting});
      return;
    }
    setPreview(undefined);
    const res = await createZoneCDraft(projectId, {
      filePath:path, baseCommit:data.base_commit, operation,
      scenario:{scenario_ref:ref,proposal_id:data.proposal_id,expected_revision:data.revision,a_snapshot_ref:data.a_snapshot_ref},
      ...(deleting ? {} : source || (!formChanged && yaml) ? {yamlContent:yaml} : {structuredDoc:doc}),
    });
    if (controller?.signal.aborted) return;
    setBusy(false);
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    if (!res.ok || !res.data) {
      if (res.httpStatus === 409) {
        const details = res.data as unknown as {current?:ZoneCDraftSummary} | null;
        setConflict(details?.current ?? {});
      }
      setError(res.message);
      return;
    }
    const saved = res.data;
    setData({...data,proposal_id:saved.proposal_id,revision:saved.revision,scenario_ref:ref,operation});
    setDirty(false);
    setError('');
    setConflict(undefined);
    setMessage((deleting ? '删除申请已保存' : '场景草稿已保存') + ' · 修订 ' + saved.revision + ' · 待人工审校');
    props.onSaved();
  }

  return <AccessibleModal open title="场景草稿" maxWidthClass="max-w-3xl" testId="scenario-editor" onClose={() => leave()}>
    {data && <p className="my-3 break-all text-xs text-[var(--muted)]">基准 {data.base_commit} · 修订 {data.revision} · 保存不会提交或发布</p>}
    {data?.stale && <p role="alert">基准已变化，此稿仅供查看。请按最新提交重新编辑。</p>}
    {removed && <p>该场景已申请删除，等待人工审校。</p>}
    {data && !removed && <fieldset disabled={busy || data.stale || !!preview} className="min-w-0 space-y-4">
      <label className="block">场景文件
        <input className={field} value={path} disabled={locked} placeholder="scenarios/air/adp.yaml"
          onChange={e => { modify(); setPath(e.target.value); }} />
      </label>
      <div className="flex gap-2">
        <button className={button} aria-pressed={!source} disabled={!source} onClick={() => void convert()}>表单</button>
        <button className={button} aria-pressed={source} disabled={source} onClick={() => void convert()}>YAML</button>
      </div>
      {source ? <textarea aria-label="场景 YAML" spellCheck={false} className={field + ' min-h-80 font-mono'}
        value={yaml} onChange={e => { modify(); setYaml(e.target.value); }} /> :
        <ScenarioForm entry={entry} change={change} choices={data.choices} locked={locked} onMetric={leave} />}
      <div className="flex flex-wrap justify-between gap-2">
        <button className="rounded-lg bg-[var(--primary)] px-4 py-2 text-white" onClick={() => void save()}>保存场景草稿</button>
        {data.operation === 'update' && <button className={button} onClick={() => void save(true)}>申请删除场景</button>}
      </div>
    </fieldset>}
    {preview && <div>
      <RevisionPreview data={preview.data} />
      <button className={button} disabled={busy} onClick={()=>setPreview(undefined)}>返回修改</button>
      {preview.data.valid && <button className={button} disabled={busy} onClick={()=>void save(preview.deleting,true)}>确认送审</button>}
    </div>}
    {message && <p className="break-all text-xs">在知识审校中选择手工变更，查看 {data?.proposal_id}</p>}
    {busy && <p role="status">处理中…</p>}
    {message && <p role="status" className="mt-3 text-[var(--accent)]">{message}</p>}
    {error && <p role="alert" className="mt-3 whitespace-pre-wrap text-red-700 dark:text-red-300">{error}</p>}
    {conflict && <section className="mt-3 space-y-2">
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="min-w-0">我的输入<pre className="overflow-auto text-xs">{source ? yaml : JSON.stringify(doc,null,2)}</pre></div>
        <div className="min-w-0">最新修订<pre className="overflow-auto text-xs">{conflict.yaml_content ?? '基准已变化，请刷新目录'}</pre></div>
      </div>
      <button className={button} disabled={busy} onClick={() => {
        if (window.confirm('放弃当前输入并加载最新修订？')) {
          setReload(conflict.proposal_id ? {proposal_id:conflict.proposal_id} : data?.operation === 'update' ? {scenario_ref:data.scenario_ref} : {});
        }
      }}>重载最新修订</button>
    </section>}
  </AccessibleModal>;
}
