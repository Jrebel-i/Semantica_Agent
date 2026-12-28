import { IconButton } from './ui/IconButton';
import { X } from 'lucide-react';
import { useLayoutEffect, useId, useRef, useState, type ReactNode } from 'react';
import { getFocusableElements, trapTabFocus } from '../lib/focus';

type StackEntry = {
  dialog: HTMLElement;
  elevated: boolean;
};

const stack: StackEntry[] = [];
const stackListeners = new Set<() => void>();
const Z_INDEX_CLASSES = ['z-50', 'z-[60]', 'z-[70]', 'z-[80]', 'z-[90]', 'z-[100]'] as const;

function notifyStackListeners() {
  for (const listener of stackListeners) {
    listener();
  }
}

function getStackLevel(dialog: HTMLElement | null, elevated: boolean): number {
  if (!dialog) {
    return elevated ? 1 : 0;
  }
  let level = 0;
  for (let i = 0; i < stack.length; i += 1) {
    const entry = stack[i];
    level = i === 0 ? (entry.elevated ? 1 : 0) : Math.max(level + 1, entry.elevated ? 1 : 0);
    if (entry.dialog === dialog) {
      return level;
    }
  }
  return elevated ? 1 : 0;
}

function canFocusElement(element: HTMLElement | null): element is HTMLElement {
  if (!element || !element.isConnected) return false;
  if (element.matches(':disabled')) return false;
  if (element.closest('[hidden], [inert], [aria-hidden="true"], [aria-disabled="true"]')) {
    return false;
  }
  return true;
}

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
  /** Optional Tailwind z-index class override (defaults to dynamic stack z-50/z-[60]/z-[70]/...). */
  zIndexClass?: string;
  /** Forces minimum elevated stacking level (1 => z-[60]) even when opened independently. */
  elevated?: boolean;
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
  zIndexClass,
  elevated = false,
}: AccessibleModalProps) {
  const titleId = useId();
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const elevatedRef = useRef(elevated);
  elevatedRef.current = elevated;
  const [, setStackTick] = useState(0);

  useLayoutEffect(() => {
    if (!open) return;
    const update = () => setStackTick((n) => n + 1);
    stackListeners.add(update);
    return () => {
      stackListeners.delete(update);
    };
  }, [open]);

  useLayoutEffect(() => {
    if (!open) {
      return;
    }
    triggerRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;

    const dialog = dialogRef.current;
    if (dialog) {
      stack.push({ dialog, elevated: elevatedRef.current });
      notifyStackListeners();
      const focusables = getFocusableElements(dialog);
      (focusables.find(el => el.hasAttribute('data-initial-focus')) ?? focusables[0] ?? dialog).focus();
    }

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || stack.at(-1)?.dialog !== dialog) return;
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
      const top = stack.at(-1)?.dialog === dialog;
      if (dialog) {
        const idx = stack.findIndex((entry) => entry.dialog === dialog);
        if (idx !== -1) {
          stack.splice(idx, 1);
          notifyStackListeners();
        }
      }
      if (top) {
        const trigger = triggerRef.current;
        let restored = false;
        if (canFocusElement(trigger)) {
          trigger.focus();
          restored = document.activeElement === trigger;
        }
        if (!restored) {
          const remainingTop = stack.at(-1)?.dialog;
          if (remainingTop?.isConnected) {
            const focusables = getFocusableElements(remainingTop);
            (focusables[0] ?? remainingTop).focus();
          }
        }
      }
    };
  }, [open]);

  useLayoutEffect(() => {
    if (!open || !dialogRef.current) return;
    const entry = stack.find((item) => item.dialog === dialogRef.current);
    if (entry && entry.elevated !== elevated) {
      entry.elevated = elevated;
      notifyStackListeners();
    }
  }, [open, elevated]);

  if (!open) {
    return null;
  }

  const stackLevel = getStackLevel(dialogRef.current, elevated);
  const autoZIndexClass = stackLevel < Z_INDEX_CLASSES.length ? Z_INDEX_CLASSES[stackLevel] : '';
  const resolvedZIndexClass = zIndexClass ?? autoZIndexClass;
  const fallbackZStyle =
    !zIndexClass && stackLevel >= Z_INDEX_CLASSES.length ? { zIndex: 50 + stackLevel * 10 } : undefined;

  return (
    <div
      className={`fixed inset-0 ${resolvedZIndexClass} flex items-center justify-center p-2 sm:p-5`}
      style={fallbackZStyle}
    >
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
        className={`relative z-10 flex max-h-[94dvh] sm:max-h-[85dvh] w-full ${maxWidthClass} flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--surface-raised)] text-[var(--ink)] shadow-surface-lg`}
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
