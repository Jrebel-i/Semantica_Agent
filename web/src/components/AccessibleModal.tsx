import { X } from 'lucide-react';
import { useLayoutEffect, useId, useRef, type ReactNode } from 'react';
import { getFocusableElements, trapTabFocus } from '../lib/focus';

const stack: HTMLElement[] = [];

interface AccessibleModalProps {
  open: boolean;
  title: string;
  description?: string;
  onClose: () => void;
  children: ReactNode;
  maxWidthClass?: string;
  testId?: string;
}

export function AccessibleModal({
  open,
  title,
  description,
  onClose,
  children,
  maxWidthClass = 'max-w-lg',
  testId,
}: AccessibleModalProps) {
  const titleId = useId();
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useLayoutEffect(() => {
    if (!open) {
      return;
    }
    triggerRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;

    const dialog = dialogRef.current;
    if (dialog) {
      stack.push(dialog);
      const focusables = getFocusableElements(dialog);
      (focusables.find(el => el.hasAttribute('data-initial-focus')) ?? focusables[0] ?? dialog).focus();
    }

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || stack.at(-1) !== dialog) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        onCloseRef.current();
        return;
      }
      if (event.key === 'Tab' && dialogRef.current) {
        trapTabFocus(dialogRef.current, event);
      }
    };

    window.addEventListener('keydown', handleKeyDown, true);
    return () => {
      window.removeEventListener('keydown', handleKeyDown, true);
      const top = stack.at(-1) === dialog;
      if (dialog) stack.splice(stack.indexOf(dialog), 1);
      if (top && triggerRef.current?.isConnected) {
        triggerRef.current.focus();
      }
    };
  }, [open]);

  if (!open) {
    return null;
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div
        className="fixed inset-0 bg-[#141d18]/35 backdrop-blur-[2px]"
        aria-hidden="true"
        onMouseDown={event => event.preventDefault()}
        onClick={() => onCloseRef.current()}
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        data-testid={testId}
        className={`relative z-10 flex max-h-[85dvh] w-full ${maxWidthClass} flex-col overflow-hidden rounded-[17px] border border-[var(--line)] bg-[var(--sheet)] text-[var(--ink)] shadow-xl`}
      >
        <div className="sticky top-0 z-10 flex shrink-0 items-start justify-between gap-3 border-b border-[var(--line)] bg-[var(--sheet)] px-5 pb-3 pt-5">
          <div className="min-w-0">
            <h2 id={titleId} className="text-[18px] font-semibold">
              {title}
            </h2>
            {description && (
              <p className="mt-0.5 text-[13px] text-[var(--muted)]">{description}</p>
            )}
          </div>
          <button
            type="button"
            onClick={() => onCloseRef.current()}
            className="shrink-0 rounded-lg p-1.5 text-[var(--muted)] hover:bg-[var(--hover)]"
            aria-label="关闭弹窗"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="min-h-0 overflow-y-auto px-5 pb-5 pt-4">{children}</div>
      </div>
    </div>
  );
}
