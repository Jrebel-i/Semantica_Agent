import { Button } from './ui/Button';
import { useEffect, useState } from 'react';

interface AuditItem {
  label: string;
  value?: string | null;
  testId?: string;
  mono?: boolean;
  copyable?: boolean;
}

interface ReviewAuditDetailsProps {
  title?: string;
  subtitle?: string;
  items: AuditItem[];
  defaultOpen?: boolean;
  showEmpty?: boolean;
}

function CopyValue({ label, value }: { label: string; value: string }) {
  const [feedback, setFeedback] = useState('');
  useEffect(() => {
    if (!feedback) return;
    const timer = window.setTimeout(() => setFeedback(''), 1800);
    return () => window.clearTimeout(timer);
  }, [feedback]);

  async function copy() {
    try {
      if (!navigator.clipboard?.writeText) return setFeedback('请手动复制');
      await navigator.clipboard.writeText(value);
      setFeedback('已复制');
    } catch {
      setFeedback('请手动复制');
    }
  }

  return (
    <Button size="sm" variant="ghost" className="px-2 text-xs" onClick={copy} aria-label={`复制${label}`}>
      <span aria-live="polite">{feedback || '复制'}</span>
    </Button>
  );
}

export function ReviewAuditDetails({
  title = '技术与审计溯源', subtitle = '提案编号、冻结快照与校验指纹',
  items, defaultOpen = false, showEmpty = false,
}: ReviewAuditDetailsProps) {
  const [open, setOpen] = useState(defaultOpen);
  useEffect(() => {
    setOpen(defaultOpen);
  }, [defaultOpen]);
  const visible = items.filter(item => showEmpty || item.value?.trim());
  if (!visible.length) return null;

  return (
    <details className="wb-audit-box" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>
        <strong>{title}</strong>
        {subtitle && <span className="ml-2 text-xs text-[var(--sub)]">{subtitle}</span>}
      </summary>
      <dl>
        {visible.map(({ label, value, testId, mono = true, copyable = true }, index) => (
          <div key={testId ?? `${label}-${index}`} className="min-w-0">
            <dt className="flex min-h-7 items-center justify-between gap-1 text-[var(--sub)]">
              {label}
              {copyable && value?.trim() && <CopyValue key={value} label={label} value={value} />}
            </dt>
            <dd data-testid={testId} className={mono ? 'font-mono' : undefined}>
              {value?.trim() ? value : '—'}
            </dd>
          </div>
        ))}
      </dl>
    </details>
  );
}
