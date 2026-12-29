import { useRef } from 'react';

export function useDetailFocus() {
  const filter = useRef<HTMLInputElement>(null);
  const origin = useRef<HTMLButtonElement | null>(null);

  function restore() {
    // Paging or refreshing the list may have removed the original button.
    const row = origin.current;
    (row?.isConnected ? row : filter.current)?.focus();
  }

  return { filter, origin, restore };
}
