import type { BatchPreview, ZoneCEntityDetail, ZoneCFileDetail } from '../lib/semanticsApi';
import { object, records } from './semanticBrowser';

export type Baselines = Record<
  string,
  Pick<ZoneCFileDetail, 'commit_sha' | 'structured_doc' | 'yaml_content'>
>;
type Document = Record<string, unknown>;

function definitions(documents: Document[]) {
  const pending = new Map<string, string>();
  const formal = new Map<string, Document>();
  const references = new Map<string, Set<string>>();
  function link(owner: unknown, values: unknown, kind: string) {
    if (!Array.isArray(values)) return;
    for (const ref of values) {
      const owners = references.get(ref) ?? new Set<string>();
      owners.add(`${owner} · ${kind}`);
      references.set(ref, owners);
    }
  }
  for (const doc of documents) {
    const ext = object(object(doc.annotations).semantica);
    for (const item of records(ext.pending_metrics)) {
      pending.set(String(item.ref), String(item.business_formula));
      link(item.ref, item.depends_on_metrics, '依赖');
    }
    for (const scenario of records(ext.scenarios)) {
      link(scenario.ref, scenario.overview_metrics, '概览');
      for (const [index, group] of records(scenario.metric_groups).entries()) {
        link(scenario.ref, group.metrics, `分组:${String(group.name ?? group.title ?? index)}`);
      }
    }
    for (const scope of [doc, ...records(doc.datasets)]) {
      for (const metric of records(scope.metrics)) {
        const data = object(records(metric.nonportable_extensions)[0]?.data);
        if (typeof data.ref !== 'string') continue;
        formal.set(data.ref, metric);
        link(data.ref, data.depends_on_metrics, '依赖');
      }
    }
  }
  return { pending, formal, references };
}

// The server parses both edit modes and validates untouched peers. Compare the actual
// edited documents here, since promotions contains historical definitions only.
export function checkPending(bases: Baselines, preview: BatchPreview, selected?: ZoneCEntityDetail) {
  const before = definitions(Object.values(bases).map((base) => object(base.structured_doc)));
  if (selected && !before.pending.has(selected.entity_ref)) {
    before.pending.set(selected.entity_ref, String(selected.structured_payload.business_formula));
  }
  // Include split promotions where the ontology holding the original pending metric was not loaded in baselines.
  const promoted = object(object(preview.impact_summary).promotions);
  for (const [ref, entry] of Object.entries(promoted)) {
    const record = object(entry);
    if (!before.pending.has(ref) && typeof record.business_formula === 'string') {
      before.pending.set(ref, record.business_formula);
    }
  }
  const after = definitions(
    (preview.files_summary ?? [])
      .filter((f) => f.operation !== 'delete')
      .map((f) => object(f.structured_doc)),
  );
  const promotions: { ref: string; formula: string; metric: Document; references: string[] }[] = [];
  for (const [ref, formula] of before.pending) {
    if (after.pending.has(ref)) {
      if (after.pending.get(ref) !== formula)
        return { error: `${ref} 的业务公式已改变，请保留原公式 · ${formula}` };
      continue;
    }
    const metric = after.formal.get(ref);
    if (!metric || !object(metric.expression).sql)
      return { error: `请保留待绑定指标 ${ref}，或按原标识补齐语义模型。` };
    const references = [...(before.references.get(ref) ?? [])];
    const lost = references.filter((owner) => !after.references.get(ref)?.has(owner));
    if (lost.length) return { error: `${ref} 转正须保留原引用 · ${lost.join('、')}` };
    promotions.push({ ref, formula, metric, references });
  }
  return { promotions };
}
