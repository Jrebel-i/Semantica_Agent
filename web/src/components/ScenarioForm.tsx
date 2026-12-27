import { useId } from 'react';
import { TextField, TextareaField } from './ui/FormControls';
import { Panel } from './ui/Panel';
import { Button } from './ui/Button';
import type { ScenarioEditorData } from '../lib/semanticsApi';

type Group = { name: string; metrics: string[] };
export type Entry = {
  ref: string;
  display_name: string;
  description: string;
  ai_context?: {synonyms?:string[]; examples?:string[]; instructions?:string};
  knowledge_refs?: {ref:string;purpose:'background'|'explanation'}[];
  concept_refs?: string[];
  metric_groups?: Group[];
  overview_metrics?: string[];
};
export type Manifest = { annotations?: { semantica: {schema_version: 1; scenarios?: Entry[]; pending_metrics?: unknown[]} } } & Record<string,unknown>;
export const entries = (doc:Manifest) => doc.annotations?.semantica.scenarios ?? [];
export const withEntries = (doc:Manifest, scenarios:Entry[]):Manifest => ({...doc,
  annotations:{semantica:{schema_version:1,...doc.annotations?.semantica,scenarios}},
});
type Choice = ScenarioEditorData['choices'][number];
export const button = 'rounded-lg border border-[var(--line)] px-3 py-2 text-[var(--accent)] hover:bg-[var(--tint)] disabled:opacity-40';
export const field = 'block w-full min-w-0 rounded-lg border border-[var(--line)] bg-[var(--paper)] p-2';

function Order<T>({ items, index, label, change }: {
  items: T[]; index: number; label: string; change: (items: T[]) => void;
}) {
  const move = (to: number) => {
    const next = [...items];
    next.splice(to, 0, ...next.splice(index, 1));
    change(next);
  };
  const name = label + '第 ' + (index + 1) + ' 项';
  return <div className="flex flex-wrap gap-1 text-xs">
    <Button size="sm" aria-label={'上移' + name} disabled={!index} onClick={() => move(index - 1)}>上移</Button>
    <Button size="sm" aria-label={'下移' + name} disabled={index === items.length - 1} onClick={() => move(index + 1)}>下移</Button>
    <Button size="sm" aria-label={'移除' + name} onClick={() => change(items.filter((_, i) => i !== index))}>移除</Button>
  </div>;
}

// A scenario editor owns exactly one array element, even when given a whole YAML file.
export function sameScenarioContext(before: Manifest, after: Manifest, index: number) {
  const withoutEntry = (doc: Manifest) => withEntries(doc, entries(doc).filter((_, i) => i !== index));
  const canonical = (doc: Manifest) => JSON.stringify(withoutEntry(doc), (_,value) =>
    value && typeof value==='object' && !Array.isArray(value)
      ? Object.fromEntries(Object.entries(value).sort(([a],[b]) => a.localeCompare(b))) : value);
  return index >= 0 && entries(after).length===entries(before).length && canonical(before)===canonical(after);
}

function References({ label, choices, selected, change, onMetric }: {
  label: string; choices: Choice[]; selected: string[]; change: (refs:string[]) => void;
  onMetric?: (ref:string) => void;
}) {
  return <section className="min-w-0 space-y-2">
    <label>{label}
      <select className="wb-field min-h-[36px] min-w-0" value="" onChange={e => change([...selected, e.target.value])}>
        <option value="" disabled>选择{label}</option>
        {choices.filter(c => !selected.includes(c.ref)).map(c => (
          <option key={c.ref} value={c.ref}>{c.name} · {c.ref} {c.version}</option>
        ))}
      </select>
    </label>
    {selected.map((ref, i) => {
      const choice = choices.find(c => c.ref === ref);
      return <div key={ref} className="flex flex-wrap items-center justify-between gap-1">
        <span className="break-all">{choice?.name ?? ref} {choice?.version}</span>
        {onMetric && choice && <button className="text-[var(--accent)] underline" onClick={() => onMetric(ref)}>编辑原指标</button>}
        <Order label={label} items={selected} index={i} change={change} />
      </div>;
    })}
  </section>;
}

export function ScenarioForm({ entry, choices, locked, change, onMetric }: {
  entry: Entry; choices: Choice[]; locked: boolean; change: (entry: Entry) => void;
  onMetric: (ref: string) => void;
}) {
  const id = useId();
  const groups = entry.metric_groups ?? [];
  const update = (changes: Partial<Entry>) => change({ ...entry, ...changes });
  const metrics = choices.filter(c => c.ref.startsWith('metric:'));
  const grouped = new Set(groups.flatMap(g => g.metrics));
  const setGroups = (metric_groups: Group[]) => update({ metric_groups });
  const edit = (i: number, data: Partial<Group>) => setGroups(groups.map((g,j) => i === j ? {...g,...data} : g));
  return <div className="grid min-w-0 gap-4">
    <TextField id={`${id}-ref`} label="稳定键" disabled={locked} value={entry.ref} mono
      placeholder="scenario:air__adp" onValue={ref => update({ref})} />
    <TextField id={`${id}-name`} label="场景名称" value={entry.display_name} onValue={display_name => update({display_name})} />
    <TextareaField id={`${id}-description`} label="场景说明" value={entry.description} onValue={description => update({description})} />
    <div className="grid min-w-0 gap-4 md:grid-cols-2">
      <References label="背景专题" choices={choices.filter(c => c.ref.startsWith('knowledge:'))}
        selected={entry.knowledge_refs?.map(k=>k.ref) ?? []}
        change={refs=>update({knowledge_refs:refs.map(ref=>entry.knowledge_refs?.find(k=>k.ref===ref) ?? {ref,purpose:'background'})})} />
      <References label="概念" choices={choices.filter(c => c.ref.startsWith('concept:'))} selected={entry.concept_refs ?? []}
        change={concept_refs => update({concept_refs})} />
    </div>
    {groups.map((group,i) => <Panel key={i} className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <TextField id={`${id}-group-${i}`} label={`分组名称 ${i+1}`} value={group.name} onValue={name => edit(i,{name})} />
        <Order label="分组" items={groups} index={i} change={setGroups} />
      </div>
      <References label={'分组 ' + (i+1) + ' 指标'} choices={metrics} selected={group.metrics}
        change={refs => edit(i,{metrics:refs})} onMetric={onMetric} />
    </Panel>)}
    <Button onClick={() => setGroups([...groups,{name:'',metrics:[]}])}>添加分组</Button>
    <References label="概览" choices={metrics.filter(c => grouped.has(c.ref))} selected={entry.overview_metrics ?? []}
      change={overview_metrics => update({overview_metrics})} />
    {entry.overview_metrics?.some(ref => !grouped.has(ref)) &&
      <p role="alert">概览存在未分组的指标。请重新加入分组，或从概览移除。</p>}
  </div>;
}
