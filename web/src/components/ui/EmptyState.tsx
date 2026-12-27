import type { ReactNode } from 'react';

export interface EmptyStateProps {
  icon?: ReactNode;
  title: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
}

export function EmptyState({ icon, title, description, action }: EmptyStateProps) {
  return <div className="wb-empty flex flex-col items-center justify-center gap-2">
    {icon && <div aria-hidden className="mb-1 grid size-11 place-items-center rounded-2xl bg-[var(--tint2)] text-[var(--accent)]">{icon}</div>}
    <strong className="text-[15px] font-semibold text-[var(--ink)]">{title}</strong>
    {description && <div className="max-w-md leading-relaxed">{description}</div>}
    {action && <div className="mt-2 flex flex-wrap justify-center gap-2">{action}</div>}
  </div>;
}
