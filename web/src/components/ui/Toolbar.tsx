import type { ComponentProps, ReactNode } from 'react';

export interface ToolbarProps extends ComponentProps<'div'> {
  actions?: ReactNode;
  selectionBar?: ReactNode;
}

export function Toolbar({ children, actions, selectionBar, className = '', ...props }: ToolbarProps) {
  return <div className={`flex min-w-0 flex-wrap items-center gap-3 ${className}`} {...props}>
    <div className="flex min-w-0 max-w-full flex-wrap items-center gap-2">{children}</div>
    {actions && <div className="ml-auto flex max-w-full flex-wrap items-center gap-2">{actions}</div>}
    {selectionBar && <div className="flex min-w-0 basis-full flex-wrap items-center gap-2 rounded-lg bg-[var(--tint)] px-3 py-2 text-[var(--accent)]">{selectionBar}</div>}
  </div>;
}
