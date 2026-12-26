export const labels = {
  ontology: '本体模型',
  semantic_models: '语义模型',
  mappings: '映射模型',
  knowledge: '知识专题',
  contract: '模型契约',
};
export type Tab = keyof typeof labels;
export type Folder = Exclude<Tab, 'contract'>;
export function fileFolder(path: string): Folder | null {
  // Match validate_zone_c_path and the Markdown topic grammar before using a deep link.
  if (/^ontology\/[A-Za-z][A-Za-z0-9_]*\.ontology\.yaml$/.test(path)) return 'ontology';
  if (/^semantic_models\/[A-Za-z][A-Za-z0-9_]*\.semantic_model\.yaml$/.test(path)) return 'semantic_models';
  if (/^mappings\/[A-Za-z][A-Za-z0-9_]*\.mapping\.yaml$/.test(path)) return 'mappings';
  if (/^knowledge\/[a-z][a-z0-9]*(?:_[a-z0-9]+)*\/[a-z][a-z0-9]*(?:_[a-z0-9]+)*\.md$/.test(path))
    return 'knowledge';
  return null;
}
export function allowed(tab: Tab, knowledgeOnly: boolean) {
  return !knowledgeOnly || (tab !== 'mappings' && tab !== 'semantic_models');
}
export function groupBy<T>(items: T[], keyOf: (item: T) => string) {
  const groups = new Map<string, T[]>();
  for (const item of items) {
    const key = keyOf(item);
    const group = groups.get(key);
    if (group) group.push(item);
    else groups.set(key, [item]);
  }
  return groups;
}
export function groupPaths<T extends { file_path: string }>(items: T[]) {
  return Array.from(groupBy(items, item => item.file_path));
}

export type View = {
  tab: Tab | 'scenarios';
  path: string;
  entry: string;
  page: number;
  filter: string;
  modelName?: string;
  search: string;
  binding: string;
  repository: boolean;
  ledger: boolean;
  commit: string;
  batch: string;
  snapshot: string;
};
export function initialView(params: URLSearchParams, knowledgeOnly: boolean, subView?: string | null): View {
  const query = params.get('tab') || (subView === 'mapping' ? 'mappings' : subView);
  const path = params.get('path') || '';
  const folder = fileFolder(path);
  const entry = params.get('entity_ref') || '';
  const commit = params.get('commit_sha') || '';
  if (path && !folder) return initialView(new URLSearchParams(), knowledgeOnly, subView);
  const batch = knowledgeOnly ? '' : params.get('batch_id') || '';
  const scenario = !path && (query === 'scenarios' || entry.startsWith('scenario:'));
  const ledger =
    !knowledgeOnly &&
    !path &&
    !scenario &&
    (query === 'mapping' || (!!entry && (!!commit || query === 'mappings' || !!batch)));
  const tab = ledger
    ? 'mappings'
    : (folder ??
      (scenario
        ? 'scenarios'
        : query === 'contracts'
          ? 'contract'
          : query === 'metrics'
            ? 'semantic_models'
            : query === 'segments'
              ? 'mappings'
              : ((Object.keys(labels) as Tab[]).find((key) => key === query) ?? 'ontology')));
  const valid =
    (tab === 'scenarios' || allowed(tab, knowledgeOnly)) &&
    !(knowledgeOnly && query === 'mapping' && !folder);
  const page = Number(params.get('page'));
  return {
    tab: valid ? tab : 'ontology',
    path: valid && folder ? path : '',
    entry: valid && tab !== 'contract' && (!scenario || entry.startsWith('scenario:')) ? entry : '',
    ledger,
    page: Number.isSafeInteger(page) && page > 0 ? page : 1,
    filter: '',
    search: '',
    binding: '',
    repository: false,
    commit,
    batch: valid ? batch : '',
    snapshot: params.get('a_snapshot_ref') || '',
  };
}
type Position = { focus: string; offsets: number[] };
export type History = { current: View; stack: Array<Position & { view: View }>; restore?: Position };
export function descend(history: History, current: View, focus: string, offsets: number[]): History {
  return { current, stack: [...history.stack, { view: history.current, focus, offsets }] };
}
export function back(history: History): History {
  const last = history.stack.at(-1);
  if (!last) return history;
  return {
    current: last.view,
    stack: history.stack.slice(0, -1),
    restore: { focus: last.focus, offsets: last.offsets },
  };
}

type Doc = Record<string, unknown>;
export function object(value: unknown): Doc {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Doc) : {};
}
export function records(value: unknown): Doc[] {
  return Array.isArray(value) ? value.map(object) : [];
}
function extension(value: Doc) {
  return object(records(value.nonportable_extensions)[0]?.data ?? object(value.annotations).semantica);
}
export type Entry = { key: string; title: string; value: Doc; owner: string; ref: string };
export function sections(doc: Doc) {
  const groups = new Map<string, Entry[]>();
  function add(label: string, items: unknown, owner = '') {
    for (const value of records(items)) {
      const rows = groups.get(label) ?? [];
      const data = extension(value);
      const ref = String(data.ref ?? value.ref ?? '');
      const title = String(
        data.display_name ?? value.display_name ?? value.name ?? value.concept ?? value.concept_ref ?? ref,
      );
      rows.push({ key: ref || `${label}-${rows.length}`, title, value, owner, ref });
      groups.set(label, rows);
    }
  }
  const data = extension(doc);
  add('概念定义', doc.ontology);
  add('业务规则', data.rules);
  add('业务场景', data.scenarios);
  add('待绑定指标', data.pending_metrics);
  add('指标', doc.metrics, String(doc.name));
  for (const dataset of records(doc.datasets)) add('指标', dataset.metrics, String(dataset.name));
  add('数据集', doc.datasets);
  for (const dataset of records(doc.datasets)) add('字段', dataset.fields, String(dataset.name));
  add('表关联', doc.relationships);
  add('概念映射', doc.concept_mappings);
  add('概念绑定', data.bindings);
  add('筛选切片', data.segments);
  return Array.from(groups, ([label, rows]) => ({ label, rows }));
}
