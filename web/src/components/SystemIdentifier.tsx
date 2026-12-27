import { Copy } from 'lucide-react';
import { useState } from 'react';
import { IconButton } from './ui/IconButton';
import { operationText } from './operationLabels';

export function SystemIdentifier({ label, value }: { label: string; value?: string | null }) {
  const [feedback, setFeedback] = useState('');
  const text = operationText(value ?? '');
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setFeedback('已复制');
    } catch {
      setFeedback('复制失败，请手动选择编号');
    }
  }
  return <div className="min-w-0 text-[13px]">
    <dt className="text-[var(--muted)]">{label}</dt>
    <dd className="flex flex-wrap items-center gap-x-1">
      <code className="select-all break-all">{text || '—'}</code>
      {text && text === value && <IconButton size="sm" label={`复制${label}`} onClick={() => void copy()}><Copy size={15} /></IconButton>}
      <span aria-live="polite" className="text-[12px] text-[var(--sub)]">{feedback}</span>
    </dd>
  </div>;
}
