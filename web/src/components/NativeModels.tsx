/// <reference types="vite/client" />
import { useUnsavedChanges } from './UnsavedChanges';
import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard } from '../lib/apiClient';
import { createDistillationProposal } from '../lib/distillationApi';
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
const control =
  'rounded-lg border border-[var(--line)] bg-[var(--sheet)] px-3 py-2 text-sm disabled:opacity-50';
const input = control + ' w-full min-w-0';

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
  const [message, setMessage] = useState('');
  async function read() {
    const { generation, signal } = guard.next();
    setMessage('正在核对发布…');
    setResult(null);
    setOther(null);
    const res = await readPublishedModels(projectId, release.trim(), signal);
    if (!guard.isCurrent(generation)) return;
    if (res.ok && compare.trim()) {
      const previous = await readPublishedModels(projectId, compare.trim(), signal);
      if (!guard.isCurrent(generation)) return;
      if (previous.kind === 'unauthorized') onUnauthorized?.(previous);
      if (!previous.ok) return setMessage(previous.message);
      setOther(previous.data);
    }
    if (!guard.isCurrent(generation)) return;
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    setMessage(res.ok ? '' : res.message);
    setResult(res.ok ? res.data : null);
  }
  return (
    <section className="space-y-3 rounded-xl border border-[var(--line)] bg-[var(--sheet)] p-4">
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
        <button className={control}>读取发布</button>
        <span role="status" className="text-xs">
          {message}
        </span>
      </form>
      {result && (
        <>
          <p className="break-all font-mono text-xs">
            {result.release_id} · {result.commit_sha}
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
              {result.evidence_base_sha256 && result.evidence_manifest.filter(r => r.entity_ref === asset.entity_ref).map(row =>
                <ReplaceEvidence key={row.entity_ref + row.section_anchor} projectId={projectId} release={result.release_id} row={row} base={result.evidence_base_sha256!} />)}
              {typeof asset.definition.markdown === 'string' ? <TopicPreview text={asset.definition.markdown} /> :
                <pre className="overflow-auto p-2 text-xs">{JSON.stringify(asset.definition, null, 2)}</pre>}
            </details>
          ))}
        </>
      )}
    </section>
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
  topicOnly,
  projectId,
  detail,
  knowledgeOnly,
  close,
  onUnauthorized,
}: Props & {
  topicOnly?: boolean;
  detail: ZoneCEntityDetail | null;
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
      : topicOnly ? [{file_path:'knowledge/air/adp_flow.md',operation:'create',yaml_content:'# '}] : sample.slice(0, knowledgeOnly ? 1 : 3),
  );
  const [form, setForm] = useState(false);
  const [preview, setPreview] = useState<BatchPreview | null>(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const [extraPath, setExtraPath] = useState('');
  const [baseline, setBaseline] = useState(files);
  const filesChanged = files !== baseline && JSON.stringify(files) !== JSON.stringify(baseline);
  useUnsavedChanges(!sent && (!!extraPath || filesChanged));
  const isMovedTopic = !!detail?.file_path.endsWith('.md') && files.some((f) => f.operation === 'delete' && f.file_path === detail.file_path);
  function moveTopic() {
    if (!detail || !detail.file_path.endsWith('.md') || isMovedTopic) return;
    const current = files[0];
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
    if (files.some((f) => f.file_path === target)) {
      setMessage('该文件已在当前批次中');
      return;
    }
    const { generation, signal } = guard.next();
    setBusy(true);
    setMessage('');
    const res = await fetchZoneCFiles(projectId, { path: target }, signal);
    if (!guard.isCurrent(generation)) return;
    setBusy(false);
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    const content = res.data?.selected_file?.yaml_content;
    if (!res.ok || typeof content !== 'string') {
      setMessage(res.message || '未找到目标文件');
      return;
    }
    setPreview(null);
    setExtraPath('');
    setFiles([...files, { file_path: target, operation: 'update', yaml_content: content }]);
  }
  function update(i: number, patch: Partial<BatchChange>) {
    setFiles(files.map((f, j) => (i === j ? { ...f, ...patch } : f)));
    setPreview(null);
    setMessage('');
  }
  function importYaml(index: number, file: File) {
    const { generation } = guard.next();
    setBusy(true);
    setPreview(null);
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
    const { generation, signal } = guard.next();
    setBusy(true);
    setMessage('');
    setPreview(null);
    const res = await previewRevision(projectId, files, signal);
    if (!guard.isCurrent(generation)) return;
    setBusy(false);
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    const data = res.data;
    if (!res.ok || !data) return setMessage(res.message);
    if (!data.valid)
      return setMessage(
        data.issues?.map((i) => [i.file_path, i.path, i.message].join(' · ')).join('\n') || '校验失败',
      );
    if (detail && data.base_commits?.[detail.file_path] !== detail.commit_sha)
      return setMessage('文件已更新，当前输入已保留。请重新加载并核对差异。');
    if (next !== form) {
      const summaries = data.files_summary ?? [];
      if (
        !files.every((file) =>
          summaries.some((f) => f.file_path === file.file_path && f.structured_doc && f.normalized_yaml),
        )
      )
        return setMessage('缺少完整文档，无法切换编辑模式。');
      const converted = files.map(({ file_path, operation }) => {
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
    const res = await createDistillationProposal(
      projectId,
      {
        title: detail ? ('修订 ' + detail.display_name).slice(0, 256) : '导入 Ossie 原生模型',
        source: 'manual',
        summary: '',
        decision_rationale: '',
        files,
        preview_manifest_sha256: preview.manifest_sha256,
      },
      signal,
    );
    if (!guard.isCurrent(generation)) return;
    setBusy(false);
    if (res.kind === 'unauthorized') onUnauthorized?.(res);
    if (!res.ok || !res.data) {
      setPreview(null);
      setMessage(res.message);
      return;
    }
    setSent(true);
    setMessage('草稿已送审 · ' + res.data.proposal_id + ' · 尚未发布');
  }
  return (
    <AccessibleModal
      open
      maxWidthClass="max-w-4xl"
      title="编辑原生模型"
      description={
        detail
          ? '修改完整源文件，核对差异后再送审。'
          : '已载入示例，可粘贴 YAML 替换。请核对三段表名和物理列。'
      }
      onClose={() => {
        if (!busy) close();
      }}
    >
      <div className="space-y-3">
        <div className="flex flex-wrap gap-2">
          <button
            className={control}
            disabled={busy || sent || form || files.some(f => f.file_path.endsWith('.md'))}
            onClick={() => void validate(true)}
          >
            表单
          </button>
          <button
            className={control}
            disabled={busy || sent || !form}
            onClick={() => void validate(false)}
          >
            YAML
          </button>
          {!form && <button className={control} disabled={busy || sent} onClick={()=>{
            setPreview(null);
            setFiles([...files,{file_path:'knowledge/air/adp_flow.md',operation:'create',yaml_content:'# '}]);
          }}>添加专题</button>}
          {detail?.file_path.endsWith('.md') && !form && !isMovedTopic && (
            <button className={control} disabled={busy || sent} onClick={moveTopic}>
              移动/改键
            </button>
          )}
          <button className={control} disabled={busy || sent} onClick={() => void validate()}>
            预览校验
          </button>
        </div>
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
            <button
              type="button"
              className={control}
              disabled={busy || sent || !extraPath.trim()}
              onClick={() => void attachExistingFile()}
            >
              添加已有文件
            </button>
          </div>
        )}
        {preview && <ScopePreview preview={preview} />}
        <fieldset disabled={busy || sent} className="space-y-3">
          {files.map((file, i) => (
            <section key={i} className="space-y-2 rounded-xl border border-[var(--line)] p-3">
              <div className="flex items-center gap-2">
                <input
                  className={input}
                  aria-label={'文件路径 ' + (i + 1)}
                  readOnly={(!!detail && i===0) || form || file.operation === 'delete'}
                  value={file.file_path}
                  onChange={(e) => update(i, { file_path: e.target.value })}
                />
                <span className="shrink-0 font-mono text-xs text-[var(--muted)]">
                  {file.operation}
                </span>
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
                  {form ? (
                    <div className="grid gap-2 md:grid-cols-2">
                      <Fields
                        value={file.structured_doc}
                        path=""
                        change={(v) => update(i, { structured_doc: v as Record<string, unknown> })}
                      />
                    </div>
                  ) : (
                    <textarea
                      className={input + ' font-mono'}
                      aria-label={file.file_path}
                      rows={10}
                      value={file.yaml_content ?? ''}
                      onChange={(e) => update(i, { yaml_content: e.target.value })}
                    />
                  )}
                </>
              )}
            </section>
          ))}
        </fieldset>
        {preview?.files_summary?.map((f) => (
          <details key={f.file_path}>
            <summary className="cursor-pointer break-all text-sm">核对差异 · {f.file_path}</summary>
            <pre className="overflow-auto text-xs">{f.diff_text}</pre>
          </details>
        ))}
        <p role="status" className="whitespace-pre-wrap break-all text-sm">
          {busy ? '处理中…' : message}
        </p>
        <button
          className={control}
          disabled={!preview?.manifest_sha256 || sent || busy}
          onClick={() => void submit()}
        >
          保存草稿并送审
        </button>
      </div>
    </AccessibleModal>
  );
}
