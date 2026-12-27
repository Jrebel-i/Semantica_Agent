import type { ComponentProps, ReactNode } from 'react';

const colors = { green: 'wb-chip-success', amber: 'wb-chip-amber', danger: 'wb-chip-bad', neutral: 'wb-chip-gray', info: 'wb-chip-info' };
export interface StatusBadgeProps extends ComponentProps<'span'> {
  tone: keyof typeof colors;
  dot?: boolean;
  icon?: ReactNode;
}

export function StatusBadge({ tone, dot, icon, children, className = '', ...props }: StatusBadgeProps) {
  return <span className={`wb-chip ${colors[tone]} ${className}`} {...props}>
    {dot && <span aria-hidden className="size-1.5 rounded-full bg-current" />}{icon}{children}
  </span>;
}
