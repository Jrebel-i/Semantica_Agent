type PageControlsProps = {
  page: number;
  totalPages: number;
  setPage: (update: (current: number) => number) => void;
  prefix: string;
  busy?: boolean;
  total?: number;
};

export function PageControls({ page, totalPages, setPage, prefix, total, busy }: PageControlsProps) {
  if (!(totalPages > 1)) return null;
  const button = 'rounded-lg border border-[var(--line)] px-2.5 py-1 hover:bg-[var(--hover)] disabled:opacity-50';
  return (
    <div className="flex items-center justify-between text-[12px] text-[var(--muted)]">
      <span>{total !== undefined && `共 ${total} 条 · `}第 {page} / {totalPages} 页</span>
      <div className="flex items-center gap-2">
        <button type="button" data-testid={`btn-${prefix}-prev-page`} disabled={busy || page <= 1}
          onClick={() => setPage(p => Math.max(1, p - 1))} className={button}>
          上一页
        </button>
        <button type="button" data-testid={`btn-${prefix}-next-page`} disabled={busy || page >= totalPages}
          onClick={() => setPage(p => Math.min(totalPages, p + 1))} className={button}>
          下一页
        </button>
      </div>
    </div>
  );
}
