import type { PendingItemRecord } from '../lib/reviewGates';
import { PENDING_STATUS_META } from '../lib/reviewLabels';
import { EvidenceExcerptCard } from './EvidenceExcerptCard';
import { StatusBadge } from './ui/StatusBadge';

export function FrozenEvidence({ item, testId }: { item: Record<string, unknown>; testId?: string }) {
  return <EvidenceExcerptCard compact testId={testId}
    excerpt={String(item.excerpt ?? '')} sourceType={String(item.source_type ?? '')}
    docId={String(item.doc_id ?? '')} targetRef={String(item.target_ref ?? '')}
    versionId={String(item.version_id ?? '')}
    startLine={typeof item.start_line === 'number' ? item.start_line : undefined}
    endLine={typeof item.end_line === 'number' ? item.end_line : undefined}
    scope={String(item.scope ?? '')} effectiveFrom={String(item.effective_from ?? '')}
    effectiveTo={String(item.effective_to ?? '')} />;
}

export function QuarantinedSources({ items }: { items?: PendingItemRecord[] | null }) {
  const sources = items?.filter(item => item.required === false && item.status === 'QUARANTINED');
  if (!sources?.length) return null;
  const { tone, label, hint } = PENDING_STATUS_META.QUARANTINED;
  return <ul aria-label="隔离来源" className="space-y-2">
    {sources.map((item, index) => <li key={item.item_id ?? index} className="flex flex-wrap items-center gap-2 rounded-lg bg-[var(--tint2)] p-3">
      <StatusBadge tone={tone}>{label}</StatusBadge>
      {item.target_ref && <code className="text-xs">{item.target_ref}</code>}
      {item.description && <span>{item.description}</span>}
      {!item.target_ref && !item.description && <span>{item.item_id}</span>}
      <span className="text-xs text-[var(--sub)]">{hint}</span>
    </li>)}
  </ul>;
}
