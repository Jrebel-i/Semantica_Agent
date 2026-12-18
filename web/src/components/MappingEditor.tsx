import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import {
  createZoneCDraft, previewMappingChange, fetchMappingLedger,
  type MappingAsset, type MappingLedger, type MappingPreview, type ZoneCDraftSummary,
} from '../lib/semanticsApi';
import { useUnsavedChanges } from './UnsavedChanges';
import { AccessibleModal } from './AccessibleModal';

const input = 'mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] px-2 py-2';
const primary = 'rounded-lg bg-[var(--primary)] px-4 py-2 font-medium text-white disabled:opacity-50';

export function MappingEditor({ ledger, target, onClose, onDenied, onSaved }: {
  ledger: MappingLedger;
  target: MappingAsset | 'new';
  onClose: () => void;
  onDenied: (result: ApiResult<unknown>) => void;
  onSaved: () => void;
}) {
  const remap = target !== 'new';
  const [dataset, setDataset] = useState(remap ? target.dataset ?? '' : '');
  const [field, setField] = useState(remap ? target.field ?? '' : '');
  const [column, setColumn] = useState('');
  const [concept, setConcept] = useState('');
  const [role, setRole] = useState('');
  const [predicate, setPredicate] = useState('');
  const [keys, setKeys] = useState<string[]>([]);
  const [preview, setPreview] = useState<MappingPreview>();
  const [saved, setSaved] = useState<ZoneCDraftSummary>();
  const [error, setError] = useState('');
  const [base, setBase] = useState(ledger);
  const [conflict, setConflict] = useState<MappingLedger>();
  const [busy, setBusy] = useState(false);
  const dirty = !saved && (dataset !== (remap ? target.dataset ?? '' : '') ||
    field !== (remap ? target.field ?? '' : '') || !!(column || concept || role || predicate || keys.some(Boolean)));
  useUnsavedChanges(dirty);
  function close() {
    if (!busy && (!dirty || window.confirm('放弃未保存的映射修改？'))) onClose();
  }
  const guard = useRef(new RequestGenerationGuard()).current;
  useEffect(() => () => guard.abort(), [guard]);

  const { items, batch_id, commit_sha, project_id } = base;
  const fields = items.filter(item => item.kind === 'field' && item.dataset === dataset);
  const source = fields.find(item => item.field === field);
  const duplicate = !remap && !!concept && items.some(item =>
    item.kind === 'binding' && item.dataset === dataset && item.payload?.concept_ref === concept &&
      (item.payload?.role_alias ?? 'default') === (role.trim() || 'default'));
  const identity = items.find(item => item.ref === concept)?.payload?.identify_by;
  const identifiers = Array.isArray(identity) && identity.length > 1 ? identity.map(String) : [];
  const refreshed = conflict?.items.find(item => item.kind === 'field' && item.ref === source?.ref && item.dataset === dataset && item.field === field);
  const missingConcept = !!concept && !items.some(item => item.kind === 'concept' && item.ref === concept);
  const validColumn = source?.columns?.includes(column) && column !== source.column;
  const complete = source && field && !duplicate && (remap ? validColumn :
    concept && !missingConcept && (!identifiers.length || keys[0] === field) &&
    identifiers.every((_, i) => fields.some(item => item.field === keys[i])) && new Set(keys).size === identifiers.length);

  async function submit() {
    if (!batch_id || !complete || busy || saved || conflict || base.read_only) return;
    const { generation, signal } = guard.next();
    setBusy(true);
    setError('');
    const version = { batch_id, commit_sha };
    const result = preview
      ? await createZoneCDraft(project_id, {
          filePath: preview.file_path, baseCommit: preview.base_commit,
          yamlContent: preview.yaml_content, mappingVersion: version,
        })
      : await previewMappingChange(project_id, {
          ...version, dataset, field,
          ...(remap ? { action: 'remap', column } : {
            action: 'bind', concept_ref: concept,
            ...(role.trim() && { role_alias: role.trim() }),
            ...(predicate.trim() && { filter_predicate: predicate.trim() }),
            ...(keys.length && { composite_keys: keys }),
          }),
        }, signal);
    if (!guard.isCurrent(generation)) return;
    if (result.httpStatus === 409) {
      setPreview(undefined);
      const latest = await fetchMappingLedger(project_id, {}, signal);
      if (!guard.isCurrent(generation)) return;
      setBusy(false);
      if (latest.kind==='unauthorized' || latest.kind==='forbidden') return onDenied(latest);
      if (!latest.ok || latest.data?.project_id !== project_id || !Array.isArray(latest.data.items) ||
          !latest.data.commit_sha || !latest.data.batch_id || latest.data.read_only) {
        setError('映射基准冲突，无法读取最新可编辑台账。输入已保留，请重试预览。');
        return;
      }
      setConflict(latest.data);
      setError('映射基准冲突，已保留输入。请核对差异后重新预览。');
      return;
    }
    setBusy(false);
    if (result.kind === 'forbidden' || result.kind === 'unauthorized') return onDenied(result);
    if (!result.ok || !result.data) {
      setError([result.message, ...result.fieldErrors.map(e => e.loc.join('.') + ' ' + e.msg)].join(' · '));
    } else if ('impact_refs' in result.data) {
      setPreview(result.data);
    } else {
      setSaved(result.data);
      onSaved();
    }
  }

  const fieldOptions = fields.map(item => (
    <option key={item.ref} value={item.field ?? ''}>{item.field} → {item.column}</option>
  ));
  return (
    <AccessibleModal open maxWidthClass="max-w-2xl" title={remap ? '更换物理列' : '新建概念绑定'}
      description={`B1 · ${batch_id}　C · ${commit_sha.slice(0, 10)}`} onClose={close}>
      <div className="space-y-4 text-[13px] [overflow-wrap:anywhere]">
        <fieldset className="grid min-w-0 gap-3 sm:grid-cols-2" disabled={busy || !!saved || !!conflict}
          onChange={() => { setPreview(undefined); setError(''); }}>
          {remap ? (
            <>
              <div className="sm:col-span-2">
                仅修改 <code>{dataset}.{field} 的 expression.sql</code>。原列 {source?.column} 在审批发布前保持不变。
              </div>
              <label className="sm:col-span-2">新物理列
                <select data-testid="mapping-column" className={input} value={column} onChange={e => setColumn(e.target.value)}>
                  <option value="">请选择 B1 列</option>
                  {column && !validColumn && <option value={column} disabled>{column} · 请重新选择</option>}
                  {source?.columns?.filter(c => c !== source.column).map(c => <option key={c}>{c}</option>)}
                </select>
              </label>
            </>
          ) : (
            <>
              <label className="min-w-0 sm:col-span-2">概念
                <select className={input} data-testid="mapping-concept" value={concept}
                  onChange={e => { setConcept(e.target.value); setKeys([]); }}>
                  <option value="">请选择概念</option>
                  {items.filter(i => i.kind === 'concept').map(i =>
                    <option key={i.ref} value={i.ref}>{i.name} · {i.ref}</option>)}
                </select>
              </label>
              <label className="min-w-0">数据集
                <select className={input} data-testid="mapping-dataset" value={dataset}
                  onChange={e => { setDataset(e.target.value); setField(''); setKeys([]); }}>
                  <option value="">请选择数据集</option>
                  {items.filter(i => i.kind === 'dataset').map(i =>
                    <option key={i.ref} value={i.dataset ?? ''}>{i.name}</option>)}
                </select>
              </label>
              <label className="min-w-0">逻辑字段
                <select className={input} data-testid="mapping-field" value={field} disabled={!dataset}
                  onChange={e => setField(e.target.value)}>
                  <option value="">请选择字段</option>{fieldOptions}
                </select>
              </label>
              <label className="sm:col-span-2">角色别名（可选）
                <input className={input} placeholder="default" maxLength={128} value={role}
                  onChange={e => setRole(e.target.value)} />
              </label>
              {identifiers.map((name, index) => (
                <label key={name} className="min-w-0">标识键 {index + 1} · {name}
                  <select className={input} value={keys[index] ?? ''} disabled={!dataset}
                    onChange={e => { const next = keys.slice(); next[index] = e.target.value; setKeys(next); }}>
                    <option value="">按标识顺序选择字段</option>{fieldOptions}
                  </select>
                </label>
              ))}
              <label className="sm:col-span-2">过滤谓词（可选）
                <input className={input} data-testid="mapping-predicate" maxLength={1000} value={predicate}
                  onChange={e => setPredicate(e.target.value)} />
              </label>
              {duplicate && <p role="alert" className="sm:col-span-2">该概念已绑定此数据集，请选择其他数据集或概念。</p>}
            </>
          )}
        </fieldset>
        {source && <p className="text-[var(--muted)]">来源表 · {source.table_ref}</p>}
        {preview && (
          <section className="space-y-2">
            <h3 className="font-semibold">影响范围 · {preview.impact_refs.length}</h3>
            <p>{preview.impact_refs.map(ref => items.find(i => i.ref === ref)?.name ?? ref).join('、') || '无下游引用'}</p>
            <h3 className="font-medium">{preview.file_path}</h3>
            <pre className="max-h-60 overflow-auto rounded-lg bg-[var(--rail)] p-3 text-xs">{preview.yaml_content}</pre>
          </section>
        )}
        {conflict && <section className="space-y-2 rounded-lg bg-[var(--rail)] p-3">
          <h3 className="font-semibold">核对台账差异 · {dataset}.{field}</h3>
          <p>编辑基准 · {batch_id} · {commit_sha} · {source?.table_ref}.{source?.column}</p>
          <p>最新基准 · {conflict.batch_id} · {conflict.commit_sha} · {refreshed ? `${refreshed.table_ref}.${refreshed.column}` : '原字段已移除'}</p>
          <p>我的修改 · {remap ? column : [concept,role || 'default',predicate,...keys].join(' · ')}</p>
          {remap && refreshed && !refreshed.columns?.includes(column) && <p>目标列已不可用，采用后请重新选择。</p>}
          {!remap && conflict.items.filter(i=>i.kind==='binding' && i.dataset===dataset && i.payload?.concept_ref===concept).map(i=>
            <p key={i.ref}>最新绑定 · {i.ref} · {String(i.payload?.role_alias ?? 'default')} · {String(i.payload?.filter_predicate ?? '')}</p>)}
          <button className={primary} disabled={remap && !refreshed} onClick={()=>{
            setBase(conflict);
            setConflict(undefined);
            setError('');
          }}>确认采用最新基准</button>
        </section>}
        {!conflict && !remap && (missingConcept || (field && !source)) && <p role="alert">原概念或字段已移除，请重新选择。</p>}
        {error && <p role="alert" className="text-red-700 dark:text-red-300">{error}</p>}
        {saved && <p role="status" data-testid="mapping-saved">已保存待审草稿 · {saved.proposal_id}，尚未提交或发布。</p>}
        <div className="flex justify-end gap-3">
          <button disabled={busy} onClick={close}>关闭</button>
          {!saved && (
            <button className={primary} data-testid={preview ? 'mapping-save' : 'mapping-preview'}
              disabled={!complete || busy || !!conflict} onClick={() => void submit()}>
              {busy ? '处理中…' : preview ? '保存待审草稿' : '预览 YAML'}
            </button>
          )}
        </div>
      </div>
    </AccessibleModal>
  );
}
