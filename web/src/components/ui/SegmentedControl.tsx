import type { KeyboardEvent } from 'react';

export function SegmentedControl({ options, value, onChange, label }: { options: Array<{ value: string; label: string }>; value: string; onChange: (value: string) => void; label: string }) {
  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const next = event.key === 'ArrowRight' ? (index + 1) % options.length : event.key === 'ArrowLeft' ? (index + options.length - 1) % options.length : -1;
    if (next < 0) return;
    event.preventDefault();
    onChange(options[next].value);
    event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>('button')[next]?.focus();
  }
  return <div className="wb-segment" role="group" aria-label={label}>
    {options.map((option, index) => <button key={option.value} type="button" className="wb-segment-btn" aria-pressed={value === option.value}
      onClick={() => onChange(option.value)} onKeyDown={event => handleKeyDown(event, index)}>{option.label}</button>)}
  </div>;
}
