import type { ReactNode } from 'react';

type Tone = 'info' | 'warning' | 'danger';
export function Notice({ tone = 'info', children }: { tone?: Tone; children: ReactNode }) {
  const className = tone === 'warning' ? 'wb-note wb-note-amber' : tone === 'danger' ? 'wb-note wb-note-bad' : 'wb-note';
  return <div className={className} role={tone === 'danger' ? 'alert' : 'status'}>{children}</div>;
}
