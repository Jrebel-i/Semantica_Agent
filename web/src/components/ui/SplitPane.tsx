import type { ComponentProps, ReactNode } from 'react';

export interface SplitPaneProps extends Omit<ComponentProps<'div'>, 'children'> {
  master: ReactNode;
  detail: ReactNode;
  masterWidth?: '28%' | '31%' | '34%';
}

export function SplitPane({ master, detail, masterWidth = '31%',
  className = '', style, ...props }: SplitPaneProps) {
  return <div className={`wb-split min-h-0 min-w-0 flex-1 ${className}`}
    style={{ ...style, ['--master-width' as string]: masterWidth }} {...props}>
    <div className="min-h-0 min-w-0 overflow-auto scroll-smooth">{master}</div>
    <div className="min-h-0 min-w-0 overflow-auto scroll-smooth">{detail}</div>
  </div>;
}
