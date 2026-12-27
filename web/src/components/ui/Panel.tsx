import type { ComponentProps, ReactNode } from 'react';
import { PageHeader } from './PageHeader';

export interface PanelProps extends Omit<ComponentProps<'section'>, 'title'> {
  variant?: 'card' | 'section' | 'subtle';
  title?: ReactNode;
  description?: ReactNode;
  badge?: ReactNode;
  actions?: ReactNode;
  padded?: boolean;
}

const variants = { card: 'wb-card', section: '', subtle: 'rounded-xl bg-[var(--tint2)]' };

export function Panel({ variant = 'card', title, description, badge, actions, children,
  padded = variant !== 'section', className = '', ...props }: PanelProps) {
  return <section className={`min-w-0 ${variants[variant]} ${padded ? 'p-4 sm:p-5' : 'p-0'} ${className}`} {...props}>
    {(title || description || badge || actions) && <div className="mb-3">
      <PageHeader as="h2" compact title={title} subtitle={description} badge={badge} actions={actions} />
    </div>}
    {children}
  </section>;
}
