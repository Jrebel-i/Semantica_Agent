import type { AriaAttributes, ComponentProps, ReactNode } from 'react';
import { Button } from './Button';
import { Notice } from './Notice';

type Field = Pick<AriaAttributes, 'aria-describedby' | 'aria-invalid'> & {
  id: string;
  label: string;
  size?: 'small' | 'medium' | 'large';
  roomy?: boolean;
  mono?: boolean;
  hint?: ReactNode;
  error?: ReactNode;
  children?: ReactNode;
  className?: string;
};

function fieldParts({ id, label, size = 'small', roomy = size === 'large', mono, hint, error,
  children, className = '', 'aria-describedby': describedBy, 'aria-invalid': invalid, ...native }: Field) {
  const description = [describedBy, hint && `${id}-hint`, error && `${id}-error`].filter(Boolean).join(' ');
  const height = size === 'large' ? 'min-h-[40px] text-[14px]' : size === 'medium' ? 'min-h-[36px]' : 'min-h-[32px]';
  return {
    label: <label htmlFor={id} className="mb-1 block text-[13px] font-medium">{label}</label>,
    control: {
      ...native, id, 'aria-describedby': description || undefined, 'aria-invalid': error ? true : invalid,
      className: `wb-field ${height} ${roomy ? 'py-2' : 'py-1'} ${mono ? 'font-mono' : ''} ${className}`,
    },
    children,
    help: <>
      {hint && <div id={`${id}-hint`} className="mt-1 text-[12px] text-[var(--muted)]">{hint}</div>}
      {error && <div id={`${id}-error`} role="alert" className="mt-1 text-[13px] text-[var(--danger)]">{error}</div>}
    </>,
  };
}

export type SelectFieldProps = Field & Omit<ComponentProps<'select'>, 'size'>;
export function SelectField(props: SelectFieldProps) {
  const { label, control, children, help } = fieldParts(props);
  return <div>{label}<select {...control}>{children}</select>{help}</div>;
}

type TextControl = Field & { value: string; onValue: (value: string) => void };
export type TextFieldProps = TextControl & Omit<ComponentProps<'input'>, 'size' | 'onChange' | 'value'>;
export type TextareaFieldProps = TextControl & Omit<ComponentProps<'textarea'>, 'onChange' | 'value'>;

export function TextField({ value, onValue, type = 'text', ...props }: TextFieldProps) {
  const { label, control, children, help } = fieldParts(props);
  return <div>{label}<input {...control} type={type} value={value} onChange={e => onValue(e.target.value)} />{help}{children}</div>;
}

export function TextareaField({ value, onValue, rows = 4, ...props }: TextareaFieldProps) {
  const { label, control, children, help } = fieldParts(props);
  return <div>{label}<textarea {...control} rows={rows} value={value} onChange={e => onValue(e.target.value)} />{help}{children}</div>;
}

export function FormError({ message, testId, strong }: { message: string | null; testId?: string; strong?: boolean }) {
  return message ? <Notice tone="danger" data-testid={testId} className={strong ? 'font-semibold' : ''}>{message}</Notice> : null;
}

export type FormActionsProps = {
  onCancel: () => void;
  submitId: string;
  cancelId?: string;
  pending?: boolean;
  submitDisabled?: boolean;
  compact?: boolean;
  padding?: 'pt-1' | 'pt-2';
  children: ReactNode;
};

export function FormActions({ onCancel, submitId, cancelId, pending, submitDisabled = pending, compact,
  padding = compact ? 'pt-1' : undefined, children }: FormActionsProps) {
  const size = compact ? 'sm' : 'md';
  return <div className={`flex flex-wrap justify-end gap-2 ${padding ?? ''}`}>
    <Button size={size} data-testid={cancelId} disabled={pending} onClick={onCancel}>取消</Button>
    <Button size={size} variant="primary" type="submit" data-testid={submitId} aria-busy={pending} disabled={submitDisabled}>{children}</Button>
  </div>;
}
