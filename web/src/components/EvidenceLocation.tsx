import type {components} from '../api/schema.generated';

type Location = Pick<components['schemas']['SearchHit'], 'source_path'|'anchor'|'start_line'|'end_line'>;

export function EvidenceLocation({item}: {item: Location}) {
  const {source_path, anchor, start_line, end_line} = item;
  if (typeof source_path !== 'string' || typeof anchor !== 'string') return null;
  return <span className="text-xs text-[var(--muted)] [overflow-wrap:anywhere]">
    {source_path} · {anchor}
    {typeof start_line === 'number' && typeof end_line === 'number' && ` · L${start_line}–L${end_line}`}
  </span>;
}
