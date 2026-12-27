import { IconButton } from './ui/IconButton';
import { X } from 'lucide-react';
import { useLayoutEffect, useId, useRef, type ReactNode } from 'react';
import { getFocusableElements, trapTabFocus } from '../lib/focus';

const stack: HTMLElement[] = [];

export interface AccessibleModalProps {
  footer?: ReactNode;
  tone?: 'default' | 'danger';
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
  footer,
  tone = 'default',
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
    <div className="fixed inset-0 z-50 flex items-center justify-center p-2 sm:p-5">
      <div
        className="fixed inset-0 bg-black/40 backdrop-blur-[3px]"
        aria-hidden="true"
        onMouseDown={event => event.preventDefault()}
        onClick={() => onCloseRef.current()}
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? `${titleId}-description` : undefined}
        tabIndex={-1}
        data-testid={testId}
        className={`relative z-10 flex max-h-[94dvh] sm:max-h-[85dvh] w-full ${maxWidthClass} flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--surface-raised)] text-[var(--ink)] shadow-[var(--shadow-lg)]`}
      >
        <div className={`flex shrink-0 items-center justify-between gap-3 border-b border-[var(--line)] px-4 py-3 sm:px-5 ${tone === 'danger' ? 'bg-[var(--rose)] text-[var(--danger)]' : ''}`}>
          <div className="min-w-0">
            <h2 id={titleId} className="text-[18px] font-semibold">
              {title}
            </h2>
            {description && (
              <p id={`${titleId}-description`} className="mt-1 text-[13px] text-[var(--sub)]">{description}</p>
            )}
          </div>
          <IconButton label="关闭弹窗" onClick={() => onCloseRef.current()}><X size={18} /></IconButton>
        </div>
        <div className="min-h-0 overflow-y-auto overscroll-contain p-4 sm:p-5">{children}</div>
        {footer && <div className="flex max-h-[35dvh] shrink-0 flex-wrap items-center justify-end gap-2 overflow-auto border-t border-[var(--line)] bg-[var(--tint2)] px-4 py-3 sm:px-5">{footer}</div>}
      </div>
    </div>
  );
}
