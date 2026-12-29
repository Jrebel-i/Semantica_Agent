import { useLayoutEffect, useRef, useState, type ChangeEvent } from 'react';
import type { InboxRow } from '../../lib/distillationApi';
import { clearEvidenceDrafts, hasDirtyEvidenceDrafts } from '../MigrationEvidence';
import { useUnsavedChanges } from '../UnsavedChanges';

// Embedded editors own their controlled values. Capture the initial value before
// React commits the first edit, so reverting an existing hint clears the guard.
export function useEmbeddedDraft(projectId: string, row?: InboxRow) {
  const kind = row?.work_kind;
  const id = row?.work_id;
  const initial = useRef<string | undefined>(undefined);
  const [dirty, setDirty] = useState(false);
  useLayoutEffect(() => {
    initial.current = undefined;
    setDirty(false);
  }, [projectId, kind, id]);
  useUnsavedChanges(dirty);

  function track(event: ChangeEvent<HTMLDivElement>) {
    const input = event.target;
    if (!(input instanceof HTMLTextAreaElement)) return;
    // Migration evidence exclusions have their own per-run draft store.
    if (kind === 'migration' && !input.closest('fieldset')?.querySelector('input[type="radio"]')) return;
    initial.current ??= input.defaultValue;
    setDirty(input.value !== initial.current);
  }

  function canLeave() {
    const evidence = kind === 'migration' && id && hasDirtyEvidenceDrafts(projectId, id);
    if (!dirty && !evidence) return true;
    if (!window.confirm('离开当前事项将放弃未保存的内容，继续吗？')) return false;
    if (evidence) clearEvidenceDrafts(projectId, id);
    return true;
  }
  return { track, canLeave };
}
