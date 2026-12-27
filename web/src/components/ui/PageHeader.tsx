import type { ReactNode } from 'react';
import { Toolbar } from './Toolbar';

export interface PageHeaderProps {
  title: ReactNode;
  as?: 'h1' | 'h2';
  eyebrow?: ReactNode;
  back?: ReactNode;
  badge?: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  compact?: boolean;
}

export function PageHeader({ title, as: Heading = 'h1', eyebrow, back, badge, subtitle, actions, compact }: PageHeaderProps) {
  return <Toolbar actions={actions}>
    {back}
    <div className="min-w-0">
      {eyebrow && <div className="mb-1 text-[12px] font-medium text-[var(--accent)]">{eyebrow}</div>}
      <div className="flex flex-wrap items-center gap-2">
        {title && <Heading className={`font-semibold tracking-tight ${compact ? 'text-[16px] leading-6' : 'text-[24px] leading-[34px]'}`}>{title}</Heading>}
        {badge}
      </div>
      {subtitle && <div className="mt-1 text-[13px] leading-5 text-[var(--sub)]">{subtitle}</div>}
    </div>
  </Toolbar>;
}
