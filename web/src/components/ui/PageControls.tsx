import { ChevronLeft, ChevronRight } from 'lucide-react';
import { Button } from './Button';
import { Toolbar } from './Toolbar';

export type PageControlsProps = {
  page: number;
  totalPages: number;
  setPage: (update: (current: number) => number) => void;
  prefix: string;
  busy?: boolean;
  total?: number;
};

export function PageControls({ page, totalPages, setPage, prefix, total, busy }: PageControlsProps) {
  if (!(totalPages > 1)) return null;
  return <Toolbar className="border-t border-[var(--line-soft)] pt-3 text-[13px] text-[var(--sub)]" aria-busy={busy} actions={<>
    <Button size="sm" leadingIcon={<ChevronLeft size={14} />} data-testid={`btn-${prefix}-prev-page`}
      disabled={busy || page <= 1} onClick={() => setPage(p => Math.max(1, p - 1))}>上一页</Button>
    <Button size="sm" trailingIcon={<ChevronRight size={14} />} data-testid={`btn-${prefix}-next-page`}
      disabled={busy || page >= totalPages} onClick={() => setPage(p => Math.min(totalPages, p + 1))}>下一页</Button>
  </>}>
    <span aria-live="polite">{total !== undefined && `共 ${total} 条 · `}第 {page} / {totalPages} 页</span>
  </Toolbar>;
}
