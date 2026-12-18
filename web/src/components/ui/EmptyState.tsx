import type { ReactNode } from 'react';

export function EmptyState({ icon, title, description, action }: { icon?: ReactNode; title: string; description?: string; action?: ReactNode }) {
  return <div className="wb-empty flex flex-col items-center justify-center gap-2 py-9 text-center text-[var(--muted)]">
    {icon && <div className="text-[var(--accent)]">{icon}</div>}
    <strong className="text-[var(--ink)]">{title}</strong>
    {description && <p className="text-sm">{description}</p>}
    {action}
  </div>;
}
