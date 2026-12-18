import type { ReactNode } from 'react';

type Tone = 'green' | 'amber' | 'danger' | 'neutral';
const toneClass: Record<Tone, string> = { green: 'wb-chip', amber: 'wb-chip wb-chip-amber', danger: 'wb-chip wb-chip-bad', neutral: 'wb-chip wb-chip-gray' };
export function StatusBadge({ tone, children }: { tone: Tone; children: ReactNode }) {
  return <span className={toneClass[tone]}>{children}</span>;
}
