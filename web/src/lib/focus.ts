const FOCUSABLE_SELECTOR = [
  'details > summary:first-of-type',
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(', ');

export function getFocusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (el) => el.tabIndex >= 0 && !el.matches(':disabled, summary:not(details > summary:first-of-type)') &&
      !el.closest('[hidden], [inert], [aria-hidden="true"], [aria-disabled="true"]') &&
      !el.closest('details:not([open]) :not(summary)') &&
      getComputedStyle(el).visibility !== 'hidden' && isDisplayed(el, container),
  );
}

function isDisplayed(element: HTMLElement, container: HTMLElement) {
  for (let node: HTMLElement | null = element; node && node !== container; node = node.parentElement) {
    if (getComputedStyle(node).display === 'none') return false;
  }
  return true;
}

export function trapTabFocus(container: HTMLElement, event: Pick<KeyboardEvent, 'shiftKey' | 'preventDefault'>) {
  const elements = getFocusableElements(container);
  if (!elements.length) {
    event.preventDefault();
    return;
  }
  const first = elements[0];
  const last = elements[elements.length - 1];
  const active = document.activeElement;
  if (!elements.includes(active as HTMLElement) || active === (event.shiftKey ? first : last)) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
  }
}
