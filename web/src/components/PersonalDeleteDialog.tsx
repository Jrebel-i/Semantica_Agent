import { Pencil, Trash2 } from 'lucide-react';
import type { ReactNode } from 'react';
import { AccessibleModal } from './AccessibleModal';
import { Button } from './ui/Button';
import { IconButton } from './ui/IconButton';
import { Notice } from './ui/Notice';

export function PersonalItemActions({ id, name, edit, remove }: {
  id: string; name: string; edit: () => void; remove: () => void;
}) {
  return <>
    <Button size="sm" data-testid={`btn-edit-${id}`} aria-label={`编辑 ${name}`} onClick={edit}
      leadingIcon={<Pencil size={15} />}>编辑</Button>
    <IconButton size="sm" label={`删除 ${name}`} data-testid={`btn-delete-${id}`} onClick={remove}
      className="text-[var(--danger)]"><Trash2 size={16} /></IconButton>
  </>;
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
  return <AccessibleModal open={open} tone="danger" title={title} description={description} onClose={() => !submitting && cancel()}
    footer={<>
      <Button data-initial-focus data-testid={'btn-cancel-delete-' + kind} disabled={submitting} onClick={cancel}>取消保留</Button>
      <Button variant="danger" data-testid={'btn-confirm-delete-' + kind} loading={submitting} onClick={() => void confirm()}>
        {submitting ? '删除中…' : '确认删除'}
      </Button>
    </>}>
    <Notice tone="warning" data-testid={kind + '-delete-confirm-modal'}>{children}</Notice>
  </AccessibleModal>;
}
