/// <reference types="vite/client" />
import { Button } from './ui/Button';
import { Panel } from './ui/Panel';
import { Notice } from './ui/Notice';
import { StatusBadge } from './ui/StatusBadge';
import { Toolbar } from './ui/Toolbar';
import { fileFolder, groupBy } from './semanticBrowser';
import { checkPending, type Baselines } from './pendingMetrics';
import { RevisionConflict } from './RevisionConflict';
import { useUnsavedChanges } from './UnsavedChanges';
import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import { createDistillationProposal, pendingProposalMessage, proposalReceiptPending } from '../lib/distillationApi';
import {
  fetchZoneCFiles,
  previewRevision,
  readPublishedModels,
  type BatchChange,
  type BatchPreview,
  type PublishedCatalog,
  type ZoneCEntityDetail,
} from '../lib/semanticsApi';
import { AccessibleModal } from './AccessibleModal';
import { EvidenceList, ReplaceEvidence } from './EvidenceRelease';
import { TopicPreview } from './KnowledgeTopics';
import ontology from './adp/ontology/air.ontology.yaml?raw';
import model from './adp/semantic_models/air_order.semantic_model.yaml?raw';
import mapping from './adp/mappings/air_order.mapping.yaml?raw';

const sample: BatchChange[] = [
  { operation: 'create', file_path: 'ontology/air.ontology.yaml', yaml_content: ontology },
  {
    operation: 'create',
    file_path: 'semantic_models/air_order.semantic_model.yaml',
    yaml_content: model,
  },
  { operation: 'create', file_path: 'mappings/air_order.mapping.yaml', yaml_content: mapping },
];
const control = 'wb-field min-h-[36px] min-w-0 flex-1 py-1';
const input = 'wb-field min-h-[36px] min-w-0 py-2';

type Props = {
  projectId: string;
  onUnauthorized?: (info: { code: string; message: string; requestId: string | null }) => void;
};

function useGuard() {
  const guard = useRef(new RequestGenerationGuard()).current;
  useEffect(() => () => guard.abort(), [guard]);
  return guard;
}

export function PublishedModels({ projectId, onUnauthorized }: Props) {
  const guard = useGuard();
  const [release, setRelease] = useState('');
  const [compare, setCompare] = useState('');
  const [other, setOther] = useState<PublishedCatalog | null>(null);
  const [result, setResult] = useState<PublishedCatalog | null>(null);
  const byAsset = result?.evidence_base_sha256
    ? groupBy(result.evidence_manifest, row => row.entity_ref)
    : null;
  const [message, setMessage] = useState('');
  async function read() {
    const { generation, signal } = guard.next();
    setMessage('正在核对发布…');
    setResult(null);
    setOther(null);
    const res = await readPublishedModels(projectId, release.trim(), signal);
    if (!guard.isCurrent(generation)) return;
    if (res.ok && release.trim() && res.data?.release_id !== release.trim()) return setMessage('返回的发布号不匹配');
    if (res.ok && compare.trim()) {
      const previous = await readPublishedModels(projectId, compare.trim(), signal);
      if (!guard.isCurrent(generation)) return;
      if (previous.kind === 'unauthorized') onUnauthorized?.(previous);
      if (!previous.ok) return setMessage(previous.message);
      if (previous.data?.release_id !== compare.trim()) return setMessage('对比发布号不匹配');
      setOther(previous.data);
    }
    if (!guard.isCurrent(generation)) return;
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    setMessage(res.ok ? '' : res.message);
    setResult(res.ok ? res.data : null);
  }
  return (
    <Panel className="space-y-3">
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          void read();
        }}
      >
        <strong className="text-sm">生效版本</strong>
        <input
          aria-label="发布号"
          className={control}
          placeholder="留空读取当前发布"
          value={release}
          onChange={(e) => {
            guard.abort();
            setRelease(e.target.value);
            setResult(null);
            setMessage('');
          }}
        />
        <input aria-label="对比发布号" placeholder="可选，核对另一份证据清单" className={control}
          value={compare} onChange={e => { guard.abort(); setCompare(e.target.value); setResult(null); setMessage(''); }} />
        <Button type="submit">读取发布</Button>
        <span role="status" className="text-xs">
          {message}
        </span>
      </form>
      {result && (
        <>
          <p className="break-all font-mono text-xs">
            已发布证据 · release_id {result.release_id} · {result.commit_sha}
          </p>
          <div className="grid gap-3 md:grid-cols-2">
            <EvidenceList catalog={result} />
            {other && <EvidenceList catalog={other} />}
          </div>
          {result.items.map((asset) => (
            <details key={asset.entity_ref}>
              <summary className="cursor-pointer break-all text-sm">
                {asset.display_name} · {asset.entity_ref}
              </summary>
              {byAsset?.get(asset.entity_ref)?.map(row =>
                <ReplaceEvidence key={row.entity_ref + row.section_anchor} projectId={projectId} release={result.release_id} row={row} base={result.evidence_base_sha256!} />)}
              {typeof asset.definition.markdown === 'string' ? <TopicPreview text={asset.definition.markdown} /> :
                <pre tabIndex={0} className="max-h-80 overflow-auto rounded-lg bg-[var(--rail)] p-3 text-[13px]">{JSON.stringify(asset.definition, null, 2)}</pre>}
            </details>
          ))}
        </>
      )}
    </Panel>
  );
}

// Only edit leaves of server-validated documents. Preserve sibling entries and value types.
function Fields({
  value,
  path,
  change,
}: {
  value: unknown;
  path: string;
  change: (next: unknown) => void;
}) {
  if (Array.isArray(value))
    return (
      <>
        {value.map((v, i) => (
          <Fields
            key={i}
            value={v}
            path={path + '[' + i + ']'}
            change={(next) => change(value.map((x, j) => (i === j ? next : x)))}
          />
        ))}
      </>
    );
  if (value && typeof value === 'object')
    return (
      <>
        {Object.entries(value).map(([key, v]) => (
          <Fields
            key={key}
            value={v}
            path={path ? path + '.' + key : key}
            change={(next) => change({ ...value, [key]: next })}
          />
        ))}
      </>
    );
  if (typeof value !== 'string')
    return (
      <p className="break-all text-xs">
        {path} · {String(value)}
      </p>
    );
  return (
    <label className="block min-w-0 break-all text-xs">
      {path}
      <textarea
        data-field-path={path}
        className={input}
        rows={value.includes('\n') ? 4 : 1}
        value={value}
        onChange={(e) => change(e.target.value)}
      />
    </label>
  );
}

function ScopePreview({ preview }: { preview: BatchPreview }) {
  const [selected, setSelected] = useState('');
  const assets = preview.impact_summary?.scoped_assets;
  const affected = preview.impact_summary?.affected_metrics;
  const pending = preview.impact_summary?.pending_expansions;
  const candidates = Array.isArray(pending) ? pending : [];
  const rows = (Array.isArray(assets) ? assets : []).filter(
    (row): row is { ref: string; scope: string; detail: string } =>
      row && typeof row.ref === 'string' && typeof row.scope === 'string' && typeof row.detail === 'string',
  );
  if (!rows.length && !candidates.length && !(Array.isArray(affected) && affected.length)) return null;
  const metrics = rows.filter((row) => row.ref.startsWith('metric:'));
  return (
    <section className="space-y-2 break-all rounded-xl border border-[var(--line)] p-3 text-sm">
      {candidates.length > 0 && (
        <div role="status" className="space-y-1">
          <strong>派生口径待核实</strong>
          <p>可保存至审校台。修订并通过等价校验后才能批准和发布。</p>
          {candidates.map((item) => (
            <p key={item.ref}>
              {item.ref} · {item.reason} · 原业务依赖 {item.depends_on_metrics.join('、')}
            </p>
          ))}
        </div>
      )}
      {metrics.length > 0 && (
        <label className="block">
          指标作用域
          <select className={input} value={selected} onChange={(e) => setSelected(e.target.value)}>
            <option value="">全部受影响指标</option>
            {metrics.map((r) => (
              <option value={r.ref} key={r.ref}>{r.scope} · {r.ref}</option>
            ))}
          </select>
        </label>
      )}
      {rows.filter((r) => !selected || !r.ref.startsWith('metric:') || r.ref === selected).map((r) => (
        <div key={r.ref} className="border-t border-[var(--line)] pt-2">
          <strong>{r.scope}</strong> · {r.ref}
          <p className="font-mono text-xs">{r.detail}</p>
        </div>
      ))}
      {Array.isArray(affected) && <p>本次影响 · {affected.join('、') || '无关联指标'}</p>}
    </section>
  );
}

export function NativeEditor({
  pending,
  initialFolder,
  topicOnly,
  projectId,
  detail,
  knowledgeOnly,
  close,
  onUnauthorized,
}: Props & {
  pending?: ZoneCEntityDetail;
  initialFolder?: 'semantic_models' | 'mappings';
  topicOnly?: boolean;
  detail: (Pick<ZoneCEntityDetail,'file_path'|'source_file_yaml'|'display_name'|'commit_sha'> & {structured_doc: Record<string,unknown>}) | null;
  knowledgeOnly: boolean;
  close: () => void;
}) {
  const guard = useGuard();
  const [files, setFiles] = useState<BatchChange[]>(() =>
    detail
      ? [
          {
            file_path: detail.file_path,
            operation: 'update',
            yaml_content: detail.source_file_yaml,
          },
        ]
      : topicOnly ? [{file_path:'knowledge/air/adp_flow.md',operation:'create',yaml_content:'# '}]
      : knowledgeOnly ? [sample[0]]
      : initialFolder ? sample.filter(f=>fileFolder(f.file_path)===initialFolder) : sample,
  );
  const [form, setForm] = useState(false);
  const [preview, setPreview] = useState<BatchPreview | null>(null);
  const [issues, setIssues] = useState<BatchPreview['issues']>();
  const editors = useRef<HTMLFieldSetElement>(null);
  function locate(index: number, path: string) {
    const section = editors.current?.children[index];
    if (!(section instanceof HTMLElement)) return;
    const matches = Array.from(section.querySelectorAll<HTMLTextAreaElement>('textarea'))
      .filter(field => field.dataset.fieldPath === path || field.dataset.fieldPath === undefined);
    const pathInput = path === `files[${index}].file_path` ? section.querySelector('input') : null;
    const target = pathInput ?? (matches.length === 1 ? matches[0] : section);
    target.focus();
    target.scrollIntoView?.({ block: 'center' });
  }
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const submission = useRef<{
    id: string;
    payload: Parameters<typeof createDistillationProposal>[1];
  } | null>(null);
  const [extraPath, setExtraPath] = useState('');
  const [baseline, setBaseline] = useState(files);
  const filesChanged = files !== baseline && JSON.stringify(files) !== JSON.stringify(baseline);
  const dirty = !sent && (!!extraPath || filesChanged);
  useUnsavedChanges(dirty);
  const [bases,setBases] = useState<Baselines>(() => detail ? {[detail.file_path]:{
    commit_sha:detail.commit_sha, yaml_content:detail.source_file_yaml, structured_doc:detail.structured_doc,
  }} : {});
  const [conflict,setConflict] = useState<BatchPreview>();
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (issues?.length || conflict || preview || message) feedback.current?.focus();
  }, [issues, conflict, preview, message]);
  const promotions = preview ? checkPending(bases,preview,pending).promotions : undefined;
  const inapplicable = (path:string) => knowledgeOnly && !['ontology','knowledge'].includes(fileFolder(path) ?? '');
  const isMovedTopic = !!detail?.file_path.endsWith('.md') && files.some((f) => f.operation === 'delete' && f.file_path === detail.file_path);
  function moveTopic() {
    if (!detail || !detail.file_path.endsWith('.md') || isMovedTopic) return;
    const current = files[0];
    submission.current = null;
    setIssues(undefined);
    setPreview(null);
    setMessage('');
    setFiles([
      { file_path: detail.file_path, operation: 'delete' },
      { file_path: detail.file_path, operation: 'create', yaml_content: current?.yaml_content ?? detail.source_file_yaml },
      ...files.slice(1),
    ]);
  }
  async function attachExistingFile() {
    const target = extraPath.trim();
    if (!target) return;
    if (inapplicable(target)) return setMessage('纯知识项目仅允许本体和知识专题');
    if (files.some((f) => f.file_path === target)) {
      setMessage('该文件已在当前批次中');
      return;
    }
    const { generation, signal } = guard.next();
    setBusy(true);
    setMessage('');
    const res = await fetchZoneCFiles(projectId, { folder: fileFolder(target) ?? undefined, path: target }, signal);
    if (!guard.isCurrent(generation)) return;
    setBusy(false);
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    const content = res.data?.selected_file?.yaml_content;
    const selected = res.data?.selected_file;
    if (!res.ok || selected?.file_path !== target || (selected.project_id && selected.project_id!==projectId) || !selected.commit_sha || typeof content !== 'string') {
      setMessage(res.message || '未找到目标文件');
      return;
    }
    submission.current = null;
    setIssues(undefined);
    setPreview(null);
    setExtraPath('');
    setBases({...bases,[target]:selected});
    setConflict(undefined);
    setFiles([...files, { file_path: target, operation: 'update', yaml_content: content }]);
  }
  function addFile(item: BatchChange) {
    submission.current = null;
    setIssues(undefined);
    setMessage('');
    setPreview(null);
    setConflict(undefined);
    setFiles([...files, item]);
  }
  function removeFile(index:number) {
    const file=files[index];
    if (!window.confirm(`从本次草稿移除 ${file.file_path} 并放弃该文件的修改？`)) return;
    submission.current = null;
    setIssues(undefined);
    setFiles(files.filter((_,i)=>i!==index));
    if (file.operation==='update') {
      const next={...bases};
      delete next[file.file_path];
      setBases(next);
    }
    setPreview(null);
    setConflict(undefined);
    setMessage('');
  }
  function update(i: number, patch: Partial<BatchChange>) {
    const current = files[i];
    const nextFile = { ...current, ...patch };
    const changed = JSON.stringify(current) !== JSON.stringify(nextFile);
    if (changed) {
      submission.current = null;
      setPreview(null);
    }
    setIssues(undefined);
    setConflict(undefined);
    setFiles(files.map((f, j) => (i === j ? nextFile : f)));
    setMessage('');
  }
  function importYaml(index: number, file: File) {
    const { generation } = guard.next();
    setBusy(true);
    const reader = new FileReader();
    reader.onloadend = () => {
      if (!guard.isCurrent(generation)) return;
      setBusy(false);
      if (reader.error || typeof reader.result !== 'string') {
        setMessage('文件读取失败，原输入已保留');
        return;
      }
      update(index, { yaml_content: reader.result });
    };
    reader.readAsText(file);
  }
  async function validate(next = form) {
    if (files.some(f=>inapplicable(f.file_path))) return setMessage('纯知识项目仅允许本体和知识专题');
    setIssues(undefined);
    setConflict(undefined);
    const { generation, signal } = guard.next();
    setBusy(true);
    setMessage('');
    setPreview(null);
    const res = await previewRevision(projectId, files, signal);
    if (!guard.isCurrent(generation)) return;
    setBusy(false);
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    const data = res.data;
    if (!res.ok || !data) {
      if (res.httpStatus===409) setConflict({valid:false, manifest_sha256:'', manifest_version:'v1'});
      return setMessage(res.message);
    }
    const paths=Object.keys(bases);
    const changed=paths.filter(path=>Object.hasOwn(data.base_commits ?? {},path) && data.base_commits?.[path]!==bases[path].commit_sha);
    const issues=data.valid ? '' : data.issues?.map(i=>[i.file_path,i.path,i.message].join(' · ')).join('\n') || '校验失败';
    setIssues(data.valid ? [] : data.issues);
    if (changed.length || paths.some(path=>!Object.hasOwn(data.base_commits ?? {},path))) {
      setConflict(data);
      return setMessage(
        `${changed.length ? '基准冲突 · ' + changed.join('、') : '需核对基准版本'}。当前输入已保留。${data.issues?.length ? '' : issues ? `\n${issues}` : ''}`
      );
    }
    if (!data.valid) {
      return setMessage(data.issues?.length ? '校验未通过，请修正后重新预览。' : issues);
    }
    const preservation=checkPending(bases,data,pending);
    if (preservation.error) return setMessage(preservation.error);
    if (next !== form) {
      const summaries = data.files_summary ?? [];
      if (
        !files.every((file) =>
          file.operation==='delete' || file.file_path.endsWith('.md') ||
          summaries.some((f) => f.file_path === file.file_path && f.structured_doc && f.normalized_yaml),
        )
      )
        return setMessage('缺少完整文档，无法切换编辑模式。');
      const converted = files.map(({ file_path, operation },i) => {
        if (operation==='delete' || file_path.endsWith('.md')) return files[i];
        const f = summaries.find((item) => item.file_path === file_path)!;
        return {
          file_path,
          operation,
          ...(next ? { structured_doc: f.structured_doc } : { yaml_content: f.normalized_yaml }),
        };
      });
      if (!filesChanged) setBaseline(converted);
      setFiles(converted);
      setForm(next);
    }
    setPreview(data);
  }
  async function submit() {
    if (!preview?.manifest_sha256 || busy || sent) return;
    const { generation, signal } = guard.next();
    setBusy(true);
    const pendingSubmission = submission.current ?? {
      id: crypto.randomUUID(),
      payload: {
        title: detail ? ('修订 ' + detail.display_name).slice(0, 256) : '导入 Ossie 原生模型',
        source: 'manual' as const,
        summary: '',
        decision_rationale: '',
        files,
        preview_manifest_sha256: preview.manifest_sha256,
      },
    };
    submission.current = pendingSubmission;
    const res = await createDistillationProposal(
      projectId,
      pendingSubmission.payload,
      signal,
      pendingSubmission.id,
    );
    if (!guard.isCurrent(generation)) return;
    if (proposalReceiptPending(res, projectId)) {
      setBusy(false);
      setMessage(pendingProposalMessage);
      return;
    }
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    if (!res.ok || !res.data) {
      submission.current = null;
      setPreview(null);
      if (res.httpStatus===409) {
        setConflict({...preview,files_summary:[]});
        setMessage('基准冲突，当前输入已保留。请核对最新差异。');
      } else setMessage(res.message);
      setBusy(false);
      return;
    }
    setBusy(false);
    submission.current = null;
    setSent(true);
    setMessage('草稿已送审 · ' + res.data.proposal_id + ' · 尚未发布');
  }
  return (
    <AccessibleModal
      open
      maxWidthClass="max-w-4xl"
      title="编辑原生模型"
      footer={<>
        <Button disabled={busy || sent} onClick={() => void validate()}>预览校验</Button>
        <Button variant="primary" disabled={!preview?.manifest_sha256 || sent || busy} onClick={() => void submit()}>
          保存草稿并送审
        </Button>
      </>}
      description={
        detail
          ? '修改完整源文件，核对差异后再送审。'
          : topicOnly ? '填写专题路径、一级标题和正文段落。'
          : '已载入示例。可移除不需要的文件，替换路径和定义后预览完整候选树。'
      }
      onClose={() => {
        if (!busy && (!dirty || window.confirm('放弃未保存的草稿修改？'))) close();
      }}
    >
      <div className="space-y-3">
        {pending && <section className="space-y-1 rounded-lg bg-[var(--tint)] p-3 text-sm">
          <p>待绑定指标 · {pending.display_name} · {pending.entity_ref}</p>
          <p>业务公式 · {String(pending.structured_payload.business_formula)}</p>
          {!knowledgeOnly && <p>补齐绑定时，添加语义模型文件，沿用原指标标识和业务依赖，并从本体的 pending_metrics 移除该条目。保留原场景引用。</p>}
        </section>}
        {promotions?.map(({ref,formula,metric,references})=><section key={ref} className="space-y-2 rounded-lg bg-[var(--rail)] p-3">
          <p>已按原标识核对候选树引用 · {ref}</p>
          <p>原业务公式 · {formula}</p>
          <p>保留引用 · {references.join('、') || '本批无直接引用'}</p>
          <p>候选正式指标 · 请人工核对计算口径</p>
          <pre tabIndex={0} className="max-h-80 overflow-auto rounded-lg bg-[var(--rail)] p-3 text-[13px] leading-relaxed">{JSON.stringify(metric,null,2)}</pre>
        </section>)}
        <Toolbar>
          <div role="group" aria-label="编辑模式" className="wb-segment">
            <Button variant="ghost" size="sm" className="wb-segment-btn" aria-pressed={form}
              disabled={busy || sent || form || files.every(f => f.file_path.endsWith('.md'))}
              onClick={() => void validate(true)}>
              表单
            </Button>
            <Button variant="ghost" size="sm" className="wb-segment-btn" aria-pressed={!form}
              disabled={busy || sent || !form} onClick={() => void validate(false)}>
              YAML
            </Button>
          </div>
          {!form && sample.map((item,i)=> knowledgeOnly && i>0 ? null : <Button key={item.file_path}
            disabled={busy || sent} onClick={() => addFile(item)}>
            添加{['本体','语义','映射'][i]}文件
          </Button>)}
          {!form && <Button disabled={busy || sent} onClick={() => addFile({
            file_path: 'knowledge/air/adp_flow.md', operation: 'create', yaml_content: '# ',
          })}>添加专题</Button>}
          {detail?.file_path.endsWith('.md') && !form && !isMovedTopic && (
            <Button disabled={busy || sent} onClick={moveTopic}>
              移动/改键
            </Button>
          )}
        </Toolbar>
        {!form && (
          <div className="flex flex-wrap items-center gap-2">
            <input
              aria-label="关联已有文件路径"
              className={control + ' min-w-[220px] flex-1'}
              placeholder="输入已有引用文件路径（如 ontology/air.ontology.yaml）"
              disabled={busy || sent}
              value={extraPath}
              onChange={(e) => setExtraPath(e.target.value)}
            />
            <Button
              type="button"
              disabled={busy || sent || !extraPath.trim()}
              onClick={() => void attachExistingFile()}
            >
              添加已有文件
            </Button>
          </div>
        )}
        <fieldset ref={editors} disabled={busy || sent} className="min-w-0 space-y-3">
          {files.map((file, i) => (
            <Panel key={i} tabIndex={-1} className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <input
                  className={control}
                  aria-label={'文件路径 ' + (i + 1)}
                  readOnly={form || file.operation !== 'create'}
                  value={file.file_path}
                  onChange={(e) => update(i, { file_path: e.target.value })}
                />
                <StatusBadge tone={file.operation === 'delete' ? 'danger' : 'neutral'}>
                  {file.operation === 'delete' ? '删除' : file.operation === 'create' ? '新建' : '修改'}
                </StatusBadge>
                {!form && files.length>1 && (!detail || i>(isMovedTopic ? 1 : 0)) && (
                  <Button type="button" variant="danger" size="sm" aria-label={`移除文件 ${i+1}`} onClick={()=>removeFile(i)}>移除</Button>
                )}
              </div>
              {file.operation === 'delete' ? (
                <p className="text-xs text-[var(--muted)]">将随本批原子删除旧路径</p>
              ) : (
                <>
                  {!form && (
                    <label className="block text-xs">
                      导入 {file.file_path.endsWith('.md')?'Markdown':'YAML'} · {i + 1}
                      <input
                        type="file"
                        className="ml-2 max-w-full"
                        accept=".yaml,.md"
                        onChange={(e) => {
                          const selected = e.target.files?.[0];
                          if (selected) importYaml(i, selected);
                          e.target.value = '';
                        }}
                      />
                    </label>
                  )}
                  {file.file_path.endsWith('.md') && <TopicPreview text={file.yaml_content ?? ''} />}
                  {form && !file.file_path.endsWith('.md') ? (
                    <div className="grid gap-2 md:grid-cols-2">
                      <Fields
                        value={file.structured_doc}
                        path=""
                        change={(v) => update(i, { structured_doc: v as Record<string, unknown> })}
                      />
                    </div>
                  ) : (
                    <textarea
                      className={input + ' max-h-[55vh] overflow-auto font-mono leading-relaxed'}
                      spellCheck={false} wrap="off"
                      aria-label={file.file_path}
                      rows={10}
                      value={file.yaml_content ?? ''}
                      onChange={(e) => update(i, { yaml_content: e.target.value })}
                    />
                  )}
                </>
              )}
            </Panel>
          ))}
        </fieldset>
        <div ref={feedback} tabIndex={-1} className="space-y-3 empty:hidden [overflow-wrap:anywhere]">
          {preview && <ScopePreview preview={preview} />}
          {!!issues?.length && <Notice tone="danger" title="校验问题">
            {issues.map((issue, i) => {
              const index = files.findIndex(file => file.file_path === issue.file_path);
              const unique = index >= 0 && files.every((file, j) => j === index || file.file_path !== issue.file_path);
              return <div key={i} className="mt-2 space-y-1 [overflow-wrap:anywhere]">
                <p>{[issue.file_path, issue.path, issue.message].filter(Boolean).join(' · ')}</p>
                {unique && <Button size="sm" className="max-w-full whitespace-normal text-left"
                  aria-label={`定位 ${issue.file_path} · ${issue.path ?? ''}`}
                  disabled={busy} onClick={() => locate(index, issue.path ?? '')}>
                  定位到文件 {index + 1}
                </Button>}
              </div>;
            })}
          </Notice>}
          {conflict && Object.keys(bases).length>0 && <RevisionConflict projectId={projectId} files={files} bases={bases}
            onUnauthorized={onUnauthorized} autoRead={!conflict.valid} adopt={latest=>{
              setBases(latest);
              setConflict(undefined);
              setPreview(null);
              setMessage('已采用最新基准，人工输入保持不变，请重新预览校验。');
            }}/>}
          {(conflict ?? preview)?.files_summary?.map((f) => (
            <details key={f.file_path} open={!!conflict || undefined} className="min-w-0 rounded-xl border border-[var(--line)] p-3">
              <summary className="cursor-pointer break-all text-sm">核对差异 · {f.file_path}</summary>
              <pre tabIndex={0} className="max-h-80 overflow-auto rounded-lg bg-[var(--rail)] p-3 text-[13px] leading-relaxed">{f.diff_text}</pre>
            </details>
          ))}
          {(busy || message) && <Notice tone={busy ? 'info' : sent ? 'success' : 'warning'} className="whitespace-pre-wrap break-all">
            {busy ? '处理中…' : message}
          </Notice>}
        </div>
      </div>
    </AccessibleModal>
  );
}
