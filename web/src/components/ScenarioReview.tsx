import { useEffect, useState } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import type { DistillationProposalDetail } from '../lib/distillationApi';
import { fetchZoneCFiles, previewRevision, type BatchChange, type BatchPreview } from '../lib/semanticsApi';
import { button, field } from './ScenarioForm';

export function ScenarioImpact({ impact }: {impact?: Record<string, unknown>}) {
  const affected = impact?.affected_entities;
  const refs = Array.isArray(affected) ? affected.filter(ref => String(ref).startsWith('scenario:')) : [];
  const documents = impact?.scenario_document_versions;
  return <div className="break-all text-xs">
    <p>受影响场景 · {refs.join('、') || '无'}</p>
    {documents && typeof documents === 'object' ? Object.entries(documents).map(([id, version]) =>
      <p key={id}>原文 {id} · {String(version)}</p>) : null}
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

export function ScenarioDelivery({detail, refresh}: {detail:DistillationProposalDetail; refresh:()=>void}) {
  const row = detail.delivery;
  if (!row) return null;
  const active=row.effective===true && detail.committed_sha && row.current_release && row.state==='succeeded' &&
    row.current_commit===(row.build_commit || detail.committed_sha);
  const progress=active?'已生效':row.state==='failed'?'构建失败':
    row.state==='running'?'构建中':detail.committed_sha?'已提交':
    detail.status==='approved'?'已批准':detail.status==='rejected'?'已驳回':'待审校';
  return <section aria-label="交付进度" className="space-y-2 break-all rounded-xl bg-[var(--tint)] p-3 text-xs">
    <h4 className="font-semibold">交付进度 · {progress}</h4>
    <div className="grid gap-2 sm:grid-cols-2">
      <p>审批 · {detail.status === 'approved' ? '已批准' : detail.status === 'rejected' ? '已驳回' : '待审校'} {detail.approved_by_username}</p>
      <p>提交 · {detail.committed_sha || detail.commit_status || '未提交'}</p>
      <p>构建 · {row.state || '未登记'} {row.stage} {row.job_id} {row.failure}</p>
      <p>当前发布 · {row.current_release || '暂无'} {row.current_commit}</p>
    </div>
    {row.build_commit && row.build_commit !== detail.committed_sha && <p>合并构建的提交 {row.build_commit}</p>}
    {detail.files.some(f=>f.file_path.startsWith('scenarios/')) && <>
      <p>场景仅交付管理清单，不生成 SQL 或在线检索条目。</p>
      <ScenarioImpact impact={detail.impact_summary} />
    </>}
    <button className={button} onClick={refresh}>刷新交付状态</button>
  </section>;
}

type JointProps = {
  detail: DistillationProposalDetail;
  edits: Record<string,string>;
  busy: boolean;
  onDenied: (result: ApiResult<unknown>) => void;
  submit: (files: BatchChange[], digest: string) => void;
};

export function JointRevision({detail, edits, busy, submit, onDenied}:JointProps) {
  const [path,setPath] = useState('');
  const [extra,setExtra] = useState<BatchChange[]>([]);
  const [error,setError] = useState('');
  const [pending,setPending] = useState(false);
  const [preview,setPreview] = useState<{data:BatchPreview; edits:JointProps['edits']}>();
  const [controller] = useState(() => new RequestGenerationGuard());
  useEffect(() => () => controller.abort(),[controller]);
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
    if (!/^(scenarios|ontology|semantic)\//.test(path.trim())) return setError('请选择场景、概念或指标文件');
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
    const result = await previewRevision(detail.project_id,files,undefined,signal);
    if (!accept(signal, result)) return;
    if (!result.ok || !result.data) return setError(result.message);
    if (result.data.base_c_commit!==detail.base_c_commit) return setError('项目基准已变化，请先核对最新文件并更新草稿');
    setPreview({data:result.data,edits});
  }
  const data = preview?.edits === edits ? preview.data : undefined;
  return <fieldset disabled={pending || busy} className="min-w-0 space-y-2 rounded-xl border border-[var(--line)] p-3 text-xs">
    <legend>联合修改场景与目标</legend>
    <div className="flex flex-wrap gap-2">
      <input className={field} aria-label="关联文件路径" placeholder="semantic/air.yaml" value={path} onChange={e=>setPath(e.target.value)} />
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
    <button className={button} onClick={()=>void check()}>预览整份修订</button>
    {data && <RevisionPreview data={data} />}
    {data?.valid && <button className={button} onClick={()=>{
      setPreview(undefined);
      submit(files,data.manifest_sha256);
    }}>联合送审</button>}
  </fieldset>;
}
