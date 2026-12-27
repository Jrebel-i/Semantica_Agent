import { useUnsavedChanges } from './UnsavedChanges';
import { useEffect, useLayoutEffect, useState } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import { patchDistillationDraft, type DistillationProposalDetail } from '../lib/distillationApi';
import { fetchScenarioEditor } from '../lib/semanticsApi';
import { fetchZoneCFiles, previewRevision, type BatchChange, type BatchPreview } from '../lib/semanticsApi';
import { button, field } from './ScenarioForm';

export function ScenarioImpact({ impact }: {impact?: Record<string, unknown>}) {
  const affected = impact?.affected_entities;
  const refs = Array.isArray(affected) ? affected.filter(ref => String(ref).startsWith('scenario:')) : [];
  return <div className="break-all text-xs">
    <p>受影响场景 · {refs.join('、') || '无'}</p>
  </div>;
}

export function RevisionPreview({data}: {data: BatchPreview}) {
  return <section aria-label="送审预览" className="my-3 min-w-0 space-y-2 rounded-xl border border-[var(--line)] p-3 text-xs">
    <p className="break-all">手工变更 · 基准 {data.base_c_commit}</p>
    <ScenarioImpact impact={data.impact_summary} />
    {data.issues?.map((i,index) => <p key={index} role="alert" className="break-all">{i.file_path} · {i.path} · {i.message}</p>)}
    {data.files_summary?.map(f => <div key={f.file_path}>
      <p className="break-all">{f.operation} · {f.file_path}</p>
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-[var(--sheet)] p-2">{f.diff_text}</pre>
    </div>)}
  </section>;
}

export function ScenarioDelivery({detail, refresh}: {detail:Pick<DistillationProposalDetail,'delivery'|'committed_sha'|'status'|'approved_by_username'|'commit_status'|'impact_summary'>; refresh:()=>void}) {
  const changes=detail.impact_summary?.changed_keys;
  const kinds=new Set(Array.isArray(changes) ? changes.map(change=>change.kind) : []);
  const row = detail.delivery;
  if (!row) return null;
  const evidenceOnly = detail.commit_status === 'evidence_only';
  const active=row.effective===true && row.current_release && row.state==='succeeded' &&
    (evidenceOnly || (detail.committed_sha && row.current_commit===(row.build_commit || detail.committed_sha)));
  const progress=active?'已生效':row.state==='failed'?'构建失败':
    row.state==='queued'?'构建已排队':row.state==='running'?'构建中':detail.committed_sha?'已提交':
    detail.status==='approved'?'已批准':detail.status==='rejected'?'已驳回':'待审校';
  return <section aria-label="交付进度" className="space-y-2 break-all rounded-xl bg-[var(--tint)] p-3 text-xs">
    <h4 className="font-semibold">交付进度 · {progress}</h4>
    <div className="grid gap-2 sm:grid-cols-2">
      <p>审批 · {detail.status === 'approved' ? '已批准' : detail.status === 'rejected' ? '已驳回' : '待审校'} {detail.approved_by_username}</p>
      <p>Git 提交 · {evidenceOnly ? '沿用原提交' : detail.committed_sha || detail.commit_status || '未提交'}</p>
      <p>构建 · {row.state || '未登记'} {row.stage} {row.job_id} {row.failure}</p>
      {evidenceOnly && row.published_release && <p>本次发布 · {row.published_release}</p>}
      <p>当前发布 · {row.current_release || '暂无'} {row.current_commit}</p>
    </div>
    {row.build_commit && row.build_commit !== detail.committed_sha && <p>合并构建的提交 {row.build_commit}</p>}
    {kinds.has('scenario') && <>
      <p>场景随所属本体发布，可检索和浏览。取数资格按成员分别核验。</p>
      <ScenarioImpact impact={detail.impact_summary} />
    </>}
    {kinds.has('pending_metric') && <p>待绑定指标发布后仅供检索和解释，不能取数。</p>}
    {!!detail.impact_summary?.promotions && <p>指标转正须通过依赖和物理资格核验，发布后生效。</p>}
    <button className={button} onClick={refresh}>刷新交付状态</button>
  </section>;
}

type Assignment = Pick<DistillationProposalDetail, 'project_id' | 'proposal_id' | 'current_revision' | 'status' | 'impact_summary'>;

export function AssignOntology({detail,refresh,onDenied,busy}:{detail:Assignment;refresh:()=>void;onDenied:(result:ApiResult<unknown>)=>void;busy:boolean}) {
  const [paths,setPaths]=useState<string[]>([]);
  const [path,setPath]=useState('');
  const [error,setError]=useState('');
  const [pending,setPending]=useState(false);
  const [guard]=useState(()=>new RequestGenerationGuard());
  const metric=detail.impact_summary?.unassigned_metric as Record<string,string>;
  useEffect(()=>()=>guard.abort(),[guard]);
  async function request(assign:boolean) {
    const {signal}=guard.next();
    setPending(true);
    setError('');
    const res=assign ? await patchDistillationDraft(detail.project_id,detail.proposal_id,{
      expected_revision:detail.current_revision,ontology_path:path,summary_note:'绑定归属本体',
    },signal) : await fetchScenarioEditor(detail.project_id,{},signal);
    if(signal.aborted) return;
    setPending(false);
    if([401,403].includes(res.httpStatus)) return onDenied(res);
    if(!res.ok || !res.data || res.data.project_id!==detail.project_id) return setError(res.message);
    if('ontologies' in res.data) {
      const options=Object.keys(res.data.ontologies);
      setPaths(options);
      if(!options.length) setError('尚无可选本体，请先建立真实本体。');
    } else refresh();
  }
  return <fieldset disabled={pending || busy} className="space-y-2 rounded-xl bg-[var(--tint)] p-3 text-sm">
    <legend>待归属本体 · {metric.display_name}</legend>
    <p>{metric.ref} · {metric.business_formula}</p><p>{metric.pending_reason}</p>
    {detail.status==='pending_review' && (paths.length ? <>
      <label>归属本体<select className={field} value={path} onChange={e=>setPath(e.target.value)}>
        <option value="">请选择本体</option>{paths.map(p=><option key={p}>{p}</option>)}
      </select></label>
      <button className={button} disabled={!path} onClick={()=>void request(true)}>沿用原标识送审</button>
    </> : <button className={button} onClick={()=>void request(false)}>选择归属本体</button>)}
    {error && <p role="alert">{error}</p>}
  </fieldset>;
}

type JointProps = {
  detail: DistillationProposalDetail;
  edits: Record<string,string>;
  extra?: BatchChange[];
  onChangeExtra?: (next: BatchChange[]) => void;
  draftPath?: string;
  onChangeDraftPath?: (next: string) => void;
  busy: boolean;
  onDenied: (result: ApiResult<unknown>) => void;
  submit: (files: BatchChange[], digest: string) => void;
};

export function JointRevision({detail, edits, busy, submit, onDenied, extra: controlledExtra, onChangeExtra,
  draftPath, onChangeDraftPath}:JointProps) {
  const [localPath,setLocalPath] = useState('');
  const [localExtra,setLocalExtra] = useState<BatchChange[]>([]);
  const path = draftPath ?? localPath;
  const extra = controlledExtra ?? localExtra;
  const setPath = onChangeDraftPath ?? setLocalPath;
  const setExtra = onChangeExtra ?? setLocalExtra;
  const [error,setError] = useState('');
  const [pending,setPending] = useState(false);
  useUnsavedChanges(extra.length > 0 || !!path.trim());
  const [preview,setPreview] = useState<{data:BatchPreview; edits:JointProps['edits']}>();
  const [controller] = useState(() => new RequestGenerationGuard());
  // Undo or replacement of the controlled draft also invalidates pending reads and previews.
  useLayoutEffect(() => {
    setPending(false);
    setPreview(undefined);
    setError('');
    return () => controller.abort();
  },[controller,extra,path]);
  const files:BatchChange[] = detail.files.map(f => f.operation === 'delete'
    ? {file_path:f.file_path,operation:'delete'}
    : {file_path:f.file_path,operation:f.operation === 'create' ? 'create':'update',yaml_content:edits[f.file_path] ?? f.yaml_content});
  files.push(...extra);
  function beginRequest() {
    setPending(true);
    setPreview(undefined);
    setError('');
    return controller.next();
  }

  function accept(signal: AbortSignal, result: ApiResult<unknown>) {
    if (signal.aborted) return false;
    setPending(false);
    if (result.httpStatus !== 401 && result.httpStatus !== 403) return true;
    onDenied(result);
    return false;
  }

  async function add() {
    if (!/^(ontology|semantic_models|mappings|knowledge)\//.test(path.trim())) return setError('请选择模型或专题文件');
    if (files.some(f => f.file_path === path.trim())) return setError('文件已在本修订中');
    const {signal} = beginRequest();
    const result = await fetchZoneCFiles(detail.project_id,{path:path.trim()},signal);
    if (!accept(signal, result)) return;
    const file = result.data?.selected_file;
    if (!result.ok || !file || file.file_path !== path.trim() || file.project_id !== detail.project_id) {
      setError('请填写当前项目已有的场景、概念或指标文件路径');
      return;
    }
    setExtra([...extra,{file_path:file.file_path,operation:'update',yaml_content:file.yaml_content}]);
    setPath('');
  }
  async function check() {
    const {signal} = beginRequest();
    const result = await previewRevision(detail.project_id,files,signal);
    if (!accept(signal, result)) return;
    if (!result.ok || !result.data) return setError(result.message);
    if (result.data.base_c_commit!==detail.base_c_commit) return setError('项目基准已变化，请先核对最新文件并更新草稿');
    setPreview({data:result.data,edits});
  }
  const data = preview?.edits === edits ? preview.data : undefined;
  return <fieldset disabled={pending || busy} className="min-w-0 space-y-2 rounded-xl border border-[var(--line)] p-3 text-xs">
    <legend>联合修改场景与目标</legend>
    <div className="flex flex-wrap gap-2">
      <input className={field} aria-label="关联文件路径" placeholder="semantic_models/air_order.semantic_model.yaml" value={path} onChange={e=>setPath(e.target.value)} />
      <button className={button} disabled={!path.trim()} onClick={()=>void add()}>加入现有文件</button>
    </div>
    {extra.map(f=><div key={f.file_path}>
      <label className="break-all">{f.file_path}
        <textarea className={field+' min-h-48 font-mono'} value={f.yaml_content ?? ''} onChange={e=>{
          setExtra(extra.map(row=>row===f?{...f,yaml_content:e.target.value}:row));
          setPreview(undefined);
        }} />
      </label>
      <button className={button} onClick={()=>{setExtra(extra.filter(row=>row!==f));setPreview(undefined);}}>移出修订</button>
    </div>)}
    {error && <p role="alert">{error}</p>}
    <button className={button} disabled={!!path.trim()} onClick={()=>void check()}>预览整份修订</button>
    {data && <RevisionPreview data={data} />}
    {data?.valid && <button className={button} onClick={()=>{
      setPreview(undefined);
      submit(files,data.manifest_sha256);
    }}>联合送审</button>}
  </fieldset>;
}
