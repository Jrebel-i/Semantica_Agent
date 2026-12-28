import { Notice } from './ui/Notice';
import { Panel } from './ui/Panel';
import { Button } from './ui/Button';
import { useEffect, useRef, useState } from 'react';
import {
  createZoneCDraft, fetchScenarioEditor, validateZoneCDraft, previewRevision, type BatchPreview, type BatchChange,
  type ScenarioEditorData, type ScenarioSelection, type ZoneCDraftSummary,
} from '../lib/semanticsApi';
import { useUnsavedChanges } from './UnsavedChanges';
import { RevisionPreview } from './ScenarioReview';
import { AccessibleModal } from './AccessibleModal';
import { entries, sameScenarioContext, withEntries, ScenarioForm, type Entry, type Manifest } from './ScenarioForm';

type Props = {
  projectId: string;
  selection: ScenarioSelection;
  commit: string;
  snapshot?: string;
  ownerPath?: string;
  onSaved: () => void;
  onClose: () => void;
  onMetric?: (ref:string) => void;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};

const blank:Entry = {ref:'', display_name:'', description:''};
const empty = withEntries({},[blank]);

export function ScenarioEditor(props: Props) {
  const { projectId, selection, commit, snapshot, onClose, onUnauthorized } = props;
  const [data,setData] = useState<ScenarioEditorData>();
  const savedProposal = useRef(selection.proposal_id);
  const [reload,setReload] = useState<ScenarioSelection>(selection);
  const [path,setPath] = useState('');
  const [doc,setDoc] = useState(empty);
  const [yaml,setYaml] = useState('');
  const [source,setSource] = useState(false);
  const [dirty,setDirty] = useState(false);
  useUnsavedChanges(dirty);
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
    const target = savedProposal.current ? { proposal_id: savedProposal.current } : reload;
    void fetchScenarioEditor(projectId,target,controller.signal).then(res => {
      if (controller.signal.aborted) return;
      setBusy(false);
      if (res.kind === 'unauthorized') onUnauthorized?.(res);
      const loaded = res.data;
      if (!res.ok || !loaded || loaded.project_id !== projectId) {
        setError(res.message || '场景加载失败');
        return;
      }
      if (target.proposal_id && loaded.proposal_id !== target.proposal_id) {
        setError('返回的场景草稿与所选提案不符');
        return;
      }
      if (target === selection && !target.proposal_id && ((commit && loaded.base_commit !== commit) ||
          (snapshot && loaded.a_snapshot_ref !== snapshot) || (props.ownerPath && loaded.file_path!==props.ownerPath) ||
          (selection.scenario_ref && loaded.scenario_ref!==selection.scenario_ref))) {
        setError('目录基准已变化，请刷新页面后重新打开');
        return;
      }
      setData(loaded);
      setPath(loaded.file_path);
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
  },[projectId,commit,snapshot,reload,selection,onUnauthorized,props.ownerPath]);

  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = true; };
    window.addEventListener('beforeunload',warn);
    return () => window.removeEventListener('beforeunload',warn);
  },[dirty]);

  const locked = !!data?.scenario_ref;
  const scenarios = entries(doc);
  const index = locked ? scenarios.findIndex(s => s.ref === data?.scenario_ref) : scenarios.length-1;
  const entry = scenarios[index];
  const removed = locked && (index < 0 || data?.operation === 'delete');
  function modify() {
    setDirty(true);
    setMessage('');
    setError('');
  }
  function change(next: Entry) {
    modify();
    setFormChanged(true);
    setDoc(withEntries(doc, scenarios.map((s,i) => i === index ? next : s)));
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
      filePath:path,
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
    if (!sameScenarioContext(doc,next,index) || (locked && entries(next)[index]?.ref !== data.scenario_ref)) {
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

  async function switchOntology(selected:string) {
    if (!data || selected===path) return;
    const base=data.ontologies[selected] as Manifest;
    // Parse the current YAML against its original file before moving only the new entry.
    const current=source ? await convert() : doc;
    if (!current) return;
    setDoc(withEntries(base,[...entries(base),entries(current)[index]]));
    setPath(selected);
    setYaml('');
    setSource(false);
    setFormChanged(true);
    modify();
  }

  async function save(deleting = false, confirmed = false) {
    if (!data || data.stale || busy) return;
    if (deleting && !confirmed && !window.confirm('提交删除场景申请？未保存修改将丢弃，引用的指标、概念和文档会保留。')) return;
    const controller = active.current;
    let ref = data.scenario_ref || entry.ref;
    if (!deleting && source && !confirmed) {
      const parsed = await convert();
      if (!parsed || controller?.signal.aborted) return;
      setSource(true);
      ref = entries(parsed)[index].ref;
    }
    const operation = deleting ? 'delete' : data.operation === 'create' ? 'create' : 'update';
    setBusy(true);
    setMessage('');
    if (!confirmed) {
      const file:BatchChange={file_path:path,operation:'update'};
      if (deleting) {
        const original=data.structured_doc as Manifest;
        file.structured_doc=withEntries(original, entries(original).filter(s=>s.ref!==ref));
      } else if (source || (!formChanged && yaml)) file.yaml_content=yaml;
      else file.structured_doc=doc;
      const checked=await previewRevision(projectId,[file],controller?.signal);
      if (controller?.signal.aborted) return;
      setBusy(false);
      if (checked.kind === 'unauthorized') onUnauthorized?.(checked);
      if (checked.httpStatus === 409 || (checked.ok && checked.data?.base_c_commit !== data.base_commit)) {
        setConflict({base_commit:checked.data?.base_c_commit, yaml_content:checked.data?.files_summary?.find(f=>f.file_path===path)?.diff_text});
        return setError('基准已变化，请重载最新修订并复核输入');
      }
      if (!checked.ok || !checked.data) return setError(checked.message);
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
    if (!saved.proposal_id || !saved.revision) return setError('场景草稿回执不完整，请核实保存结果');
    savedProposal.current = saved.proposal_id;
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
      <label className="block">所属本体
        {locked ? <input className="wb-field min-h-[36px]" value={path} readOnly /> :
          <select className="wb-field min-h-[36px]" value={path} onChange={e => void switchOntology(e.target.value)}>
            <option disabled value="">请选择已建立的本体</option>
            {Object.keys(data.ontologies).map(p=><option key={p} value={p}>{p}</option>)}
          </select>}
      </label>
      {!path && <p>请先选择真实本体，再添加场景。</p>}
      {path && <>
      <div className="wb-segment" role="group" aria-label="场景编辑模式">
        <Button variant="ghost" size="sm" className="wb-segment-btn" aria-pressed={!source} disabled={!source} onClick={() => void convert()}>表单</Button>
        <Button variant="ghost" size="sm" className="wb-segment-btn" aria-pressed={source} disabled={source} onClick={() => void convert()}>YAML</Button>
      </div>
      {source ? <textarea aria-label="场景 YAML" spellCheck={false} className="wb-field min-h-80 max-h-[55vh] overflow-auto py-2 font-mono"
        value={yaml} onChange={e => { modify(); setYaml(e.target.value); }} /> :
        <ScenarioForm entry={entry} change={change} choices={data.choices} locked={locked} onMetric={leave} />}
      <div className="flex flex-wrap justify-between gap-2">
        <Button variant="primary" onClick={() => void save()}>保存场景草稿</Button>
        {data.operation === 'update' && <Button variant="danger" onClick={() => void save(true)}>申请删除场景</Button>}
      </div></>}
    </fieldset>}
    {preview && <div>
      <RevisionPreview data={preview.data} />
      <Button disabled={busy} onClick={()=>setPreview(undefined)}>返回修改</Button>
      {preview.data.valid && <Button variant="primary" disabled={busy} onClick={()=>void save(preview.deleting,true)}>确认送审</Button>}
    </div>}
    {message && <p className="break-all text-xs">在知识审校中选择手工变更，查看 {data?.proposal_id}</p>}
    {busy && <p role="status">处理中…</p>}
    {message && <p role="status" className="mt-3 text-[var(--accent)]">{message}</p>}
    {error && <Notice tone="danger" className="mt-3 whitespace-pre-wrap">{error}</Notice>}
    {conflict && <Panel variant="subtle" title="对照场景修订" className="mt-3 space-y-2">
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="min-w-0">我的输入<pre tabIndex={0} className="max-h-80 overflow-auto rounded-lg bg-[var(--rail)] p-3 text-[13px] leading-relaxed">{source ? yaml : JSON.stringify(doc,null,2)}</pre></div>
        <div className="min-w-0">最新修订 {conflict.base_commit} · 重载后请人工复核<pre tabIndex={0} className="max-h-80 overflow-auto rounded-lg bg-[var(--rail)] p-3 text-[13px] leading-relaxed">{conflict.yaml_content ?? '基准已变化，请刷新目录'}</pre></div>
      </div>
      <Button disabled={busy} onClick={() => {
        if (window.confirm('放弃当前输入并加载最新修订？')) {
          const proposalId = savedProposal.current || conflict.proposal_id || data?.proposal_id;
          setReload(proposalId ? {proposal_id:proposalId} : data?.operation === 'update' ? {scenario_ref:data.scenario_ref} : {});
        }
      }}>重载最新修订</Button>
    </Panel>}
  </AccessibleModal>;
}
