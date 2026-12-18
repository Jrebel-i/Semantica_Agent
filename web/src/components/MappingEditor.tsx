import { useEffect, useRef, useState } from 'react';
import { RequestGenerationGuard, type ApiResult } from '../lib/apiClient';
import {
  createZoneCDraft, previewMappingChange,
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
  const [busy, setBusy] = useState(false);
  useUnsavedChanges(!saved && (dataset !== (remap ? target.dataset ?? '' : '') ||
    field !== (remap ? target.field ?? '' : '') || !!(column || concept || role || predicate || keys.some(Boolean))));
  const guard = useRef(new RequestGenerationGuard()).current;
  useEffect(() => () => guard.abort(), [guard]);

  const { items, batch_id, commit_sha, project_id } = ledger;
  const fields = items.filter(item => item.kind === 'field' && item.dataset === dataset);
  const source = fields.find(item => item.field === field);
  const duplicate = !remap && !!concept && items.some(item =>
    item.kind === 'binding' && item.dataset === dataset && item.payload?.concept_ref === concept &&
      (item.payload?.role_alias ?? 'default') === (role.trim() || 'default'));
  const identity = items.find(item => item.ref === concept)?.payload?.identify_by;
  const identifiers = Array.isArray(identity) && identity.length > 1 ? identity.map(String) : [];
  const complete = dataset && field && !duplicate && (remap ? column :
    concept && (!identifiers.length || keys[0] === field) && identifiers.every((_, i) => keys[i]) && new Set(keys).size === identifiers.length);

  async function submit() {
    if (!batch_id || !complete || busy || saved) return;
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
      description={`B1 · ${batch_id}　C · ${commit_sha.slice(0, 10)}`} onClose={() => !busy && onClose()}>
      <div className="space-y-4 text-[13px] [overflow-wrap:anywhere]">
        <fieldset className="grid min-w-0 gap-3 sm:grid-cols-2" disabled={busy || !!saved}
          onChange={() => { setPreview(undefined); setError(''); }}>
          {remap ? (
            <>
              <div className="sm:col-span-2">
                仅修改 <code>{dataset}.{field} 的 expression.sql</code>。原列 {target.column} 在审批发布前保持不变。
              </div>
              <label className="sm:col-span-2">新物理列
                <select data-testid="mapping-column" className={input} value={column} onChange={e => setColumn(e.target.value)}>
                  <option value="">请选择 B1 列</option>
                  {target.columns?.filter(c => c !== target.column).map(c => <option key={c}>{c}</option>)}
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
        {error && <p role="alert" className="text-red-700 dark:text-red-300">{error}</p>}
        {saved && <p role="status" data-testid="mapping-saved">已保存待审草稿 · {saved.proposal_id}，尚未提交或发布。</p>}
        <div className="flex justify-end gap-3">
          <button disabled={busy} onClick={onClose}>关闭</button>
          {!saved && (
            <button className={primary} data-testid={preview ? 'mapping-save' : 'mapping-preview'}
              disabled={!complete || busy} onClick={() => void submit()}>
              {busy ? '处理中…' : preview ? '保存待审草稿' : '预览 YAML'}
            </button>
          )}
        </div>
      </div>
    </AccessibleModal>
  );
}
