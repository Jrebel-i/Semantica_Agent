type Entry = Record<string, unknown>;
type Props = {
  doc: Entry;
  target: number;
  dimensions: string[];
  update: (doc: Entry) => void;
};

const input = 'mt-1 w-full rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2';
const box = 'grid min-w-0 gap-2 rounded-xl border border-[var(--line)] p-3 sm:grid-cols-2';

function change(entry: Entry, field: string, value: unknown): Entry {
  const result = { ...entry, [field]: value };
  if (value == null || value === '') delete result[field];
  return result;
}

function Retirement({ entry, update }: { entry: Entry; update: (entry: Entry) => void }) {
  const deprecated = entry.deprecated as Entry | undefined;
  const override = entry.overrides as Entry | undefined;
  return (
    <div className="col-span-full space-y-2">
      {override && <p className="break-all">覆盖 {String(override.target_ref)} · 基准 {String(override.base_sha256)}</p>}
      <label className="flex items-center gap-2">
        <input type="checkbox" checked={!!deprecated}
          onChange={e => update(change(entry, 'deprecated', e.target.checked ? { reason: '' } : null))} />
        废弃并保留历史
      </label>
      {deprecated && <div className="grid gap-2 sm:grid-cols-2">
        <label>废弃理由<input className={input} value={String(deprecated.reason ?? '')}
          onChange={e => update({ ...entry, deprecated: { ...deprecated, reason: e.target.value } })} /></label>
        <label>替代项稳定键（可选）<input className={input} value={String(deprecated.replacement_ref ?? '')}
          onChange={e => update({ ...entry, deprecated: change(deprecated, 'replacement_ref', e.target.value) })} /></label>
      </div>}
    </div>
  );
}

export function SemanticFields({ doc, target, dimensions, update }: Props) {
  const rows = (key: string): Entry[] => Array.isArray(doc[key]) ? doc[key] as Entry[] : [];
  function replace(key: string, index: number, entry: Entry) {
    const group = rows(key).slice();
    group[index] = entry;
    update({ ...doc, [key]: group });
  }
  const key = doc.layer === 'semantic' ? 'metrics' : 'concepts';
  const selected = rows(key)[target];
  const roles = (selected?.dimension_roles ?? {}) as Entry;
  const mapping = doc.layer === 'mapping';
  const group = mapping ? 'segments' : 'rules';
  const label = mapping ? '筛选切片' : '业务规则';
  return (
    <>
      {selected && <fieldset className={box}>
        <legend>定义与生命周期</legend>
        {key === 'metrics' && <>
          <label>指标单位<input className={input} value={String(selected.unit ?? '')}
            onChange={e => replace(key, target, change(selected, 'unit', e.target.value))} /></label>
          {[...new Set(dimensions)].map(dim => (
            <label className="min-w-0 break-all" key={dim}>分组角色 · {dim}
              <input className={input} placeholder="多个角色时必填" value={String(roles[dim] ?? '')}
                onChange={e => {
                  const next = change(roles, dim, e.target.value);
                  replace(key, target, change(selected, 'dimension_roles', Object.keys(next).length ? next : null));
                }} />
            </label>
          ))}
        </>}
        <Retirement entry={selected} update={next => replace(key, target, next)} />
      </fieldset>}
      {mapping && rows('concept_mappings').map((entry, i) => (
        <label className="block break-all" key={i}>角色别名 · {String(entry.ref)} · {String(entry.dataset)}.{String(entry.field)}
          <input className={input} placeholder="default" value={String(entry.role_alias ?? '')}
            onChange={e => replace('concept_mappings', i, change(entry, 'role_alias', e.target.value))} />
        </label>
      ))}
      {doc.layer !== 'semantic' && <>
        {rows(group).map((entry, i) => {
          const edit = (next: Entry) => replace(group, i, next);
          const field = (name: string, title: string, list = false) => (
            <label key={name} className={list ? 'col-span-full' : ''}>{title}
              {list ? <textarea rows={2} className={input}
                value={Array.isArray(entry[name]) ? entry[name].join('\n') : ''}
                onChange={e => edit(change(entry, name, e.target.value ? e.target.value.split('\n') : null))} />
                : <input className={input} value={String(entry[name] ?? '')}
                  onChange={e => edit(change(entry, name, e.target.value))} />}
            </label>
          );
          return <fieldset key={i} className={box}>
            <legend>{label} {i + 1}</legend>
            {field('ref', label + '稳定键')}
            {field('display_name', label + '名称')}
            {mapping ? <>
              {field('dataset', '逻辑数据集')}
              {field('filter_predicate', '筛选谓词')}
            </> : <>
              {field('description', '规则说明')}
              {field('scope', '适用范围')}
              {field('concept_refs', '关联概念（每行一个稳定键）', true)}
              {field('effective_from', '生效日期 YYYY-MM-DD')}
              {field('effective_to', '截止日期 YYYY-MM-DD')}
              {field('exceptions', '例外（每行一条）', true)}
            </>}
            <Retirement entry={entry} update={edit} />
          </fieldset>;
        })}
        <button className="rounded-lg border border-[var(--line)] px-3 py-2 text-[var(--accent)]" type="button"
          onClick={() => replace(group, rows(group).length, { ref: mapping ? 'segment:' : 'rule:' })}>
          新增{label}
        </button>
      </>}
    </>
  );
}
