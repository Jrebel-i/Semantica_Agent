import { useLayoutEffect, useState } from 'react';
import { AccessibleModal } from './AccessibleModal';
import { useUnsavedChanges } from './UnsavedChanges';

// Keep the editor mounted beneath the confirmation so focus and draft values survive cancellation.
export function useDraftDismissal(dirty: boolean, busy: boolean, discard: () => void) {
  const [confirming, setConfirming] = useState(false);
  const [discarding, setDiscarding] = useState(false);
  useUnsavedChanges(dirty);
  // Close the confirmation first. The editor is then topmost and can restore its trigger.
  useLayoutEffect(() => {
    if (discarding) {
      setDiscarding(false);
      discard();
    }
  }, [discarding, discard]);
  function dismiss() {
    if (busy) return;
    if (dirty) setConfirming(true);
    else discard();
  }
  const confirmation = (
    <AccessibleModal open={confirming && dirty} title="放弃未保存的更改？" onClose={() => setConfirming(false)}>
      <div className="flex flex-wrap justify-end gap-3 text-sm">
        <button type="button" data-initial-focus onClick={() => setConfirming(false)}>继续编辑</button>
        <button type="button" disabled={busy} className="rounded-lg bg-[var(--primary)] px-3 py-2 text-white"
          onClick={() => { setConfirming(false); setDiscarding(true); }}>放弃更改</button>
      </div>
    </AccessibleModal>
  );
  return { dismiss, confirmation };
}
