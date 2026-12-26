import { Pencil, Trash2 } from 'lucide-react';
import type { ReactNode } from 'react';
import { AccessibleModal } from './AccessibleModal';

export function PersonalItemActions({ id, edit, remove }: { id: string; edit: () => void; remove: () => void }) {
  return (
    <>
      <button type="button" data-testid={`btn-edit-${id}`} onClick={edit}
        className="inline-flex items-center gap-1 rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-2.5 py-1.5 text-[12px] hover:bg-[var(--hover)]">
        <Pencil className="h-3.5 w-3.5" />
        <span>编辑</span>
      </button>
      <button type="button" data-testid={`btn-delete-${id}`} onClick={remove}
        className="inline-flex items-center gap-1 rounded-[9px] border border-red-500/30 px-2.5 py-1.5 text-[12px] text-red-700 hover:bg-red-500/10 dark:text-red-300">
        <Trash2 className="h-3.5 w-3.5" />
        <span>删除</span>
      </button>
    </>
  );
}

type Props = {
  kind: 'env' | 'skill';
  open: boolean;
  title: string;
  description: string;
  submitting: boolean;
  cancel: () => void;
  confirm: () => Promise<void>;
  children: ReactNode;
};

export function PersonalDeleteDialog({ kind, open, title, description, submitting, cancel, confirm, children }: Props) {
  return <AccessibleModal open={open} title={title} description={description} onClose={() => !submitting && cancel()}>
    <div data-testid={kind + '-delete-confirm-modal'} className="space-y-4 text-[13px]">
      <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3">{children}</div>
      <div className="flex justify-end gap-2">
        <button type="button" data-testid={'btn-cancel-delete-' + kind} disabled={submitting}
          onClick={cancel} className="rounded-[9px] border border-[var(--line)] px-3 py-1.5">取消保留</button>
        <button type="button" data-testid={'btn-confirm-delete-' + kind} disabled={submitting}
          onClick={() => void confirm()} className="rounded-[9px] bg-red-600 px-4 py-1.5 font-medium text-white">
          {submitting ? '删除中…' : '确认删除'}
        </button>
      </div>
    </div>
  </AccessibleModal>;
}
