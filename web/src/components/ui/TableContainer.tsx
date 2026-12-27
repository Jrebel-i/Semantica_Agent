import type { ComponentProps } from 'react';

export interface TableContainerProps extends ComponentProps<'div'> {
  stickyHeader?: boolean;
}

export function TableContainer({ stickyHeader = false, className = '', ...props }: TableContainerProps) {
  return <div role="region" aria-label="表格" tabIndex={0} data-sticky={stickyHeader}
    className={`wb-table min-w-0 overflow-auto scroll-smooth rounded-xl border border-[var(--line)] bg-[var(--sheet)] ${className}`}
    {...props} />;
}
