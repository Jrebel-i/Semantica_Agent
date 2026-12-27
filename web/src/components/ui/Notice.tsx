import type { ComponentProps, ReactNode } from 'react';
import { AlertTriangle, CheckCircle2, CircleAlert, Info } from 'lucide-react';

const tones = {
  info: [Info, 'wb-note-info'], warning: [AlertTriangle, 'wb-note-amber'],
  danger: [CircleAlert, 'wb-note-bad'], success: [CheckCircle2, 'wb-note-success'],
} as const;

export interface NoticeProps extends Omit<ComponentProps<'div'>, 'title'> {
  tone?: keyof typeof tones;
  title?: ReactNode;
  action?: ReactNode;
  icon?: boolean;
}

export function Notice({ tone = 'info', title, action, icon = true, children, className = '', ...props }: NoticeProps) {
  const [Icon, color] = tones[tone];
  return <div role={tone === 'danger' ? 'alert' : 'status'} {...props}
    className={`wb-note ${color} flex flex-wrap items-start gap-2 text-[13px] ${className}`}>
    {icon && <Icon size={17} aria-hidden className="mt-0.5 shrink-0" />}
    <div className="min-w-0 flex-1">{title && <div className="font-semibold">{title}</div>}{children}</div>
    {action}
  </div>;
}
