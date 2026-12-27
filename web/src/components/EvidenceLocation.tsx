import type {components} from '../api/schema.generated';

type Location = Pick<components['schemas']['SearchHit'], 'source_path'|'anchor'|'start_line'|'end_line'>;

export function EvidenceLocation({item}: {item: Location}) {
  const {source_path, anchor, start_line, end_line} = item;
  const location = [source_path,anchor].filter(value=>typeof value==='string' && value.trim()).join(' · ');
  if (!location) return null;
  const release='release_id' in item && typeof item.release_id==='string' ? item.release_id.trim() : '';
  const lines=typeof start_line==='number' ? ` · L${start_line}${typeof end_line==='number'?`–L${end_line}`:''}` : '';
  return <span className="mt-1 block text-[13px] leading-5 text-[var(--sub)] [overflow-wrap:anywhere]">
    <span className="font-medium">知识来源{release && ` · 发布版本 ${release}`}</span>
    <span className="block font-mono text-[var(--ink)]">{location}{lines}</span>
    {lines && <span className="text-[12px]">在对应发布的源文件中按行号定位</span>}
  </span>;
}
