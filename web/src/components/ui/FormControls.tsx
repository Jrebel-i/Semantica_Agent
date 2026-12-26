type Field = {
  id: string;
  label: string;
  size?: 'small' | 'medium' | 'large';
  roomy?: boolean;
  mono?: boolean;
  children?: React.ReactNode;
};

function fieldClasses(size: Field['size'] = 'small', roomy = size === 'large', mono?: boolean) {
  const labelClass = size === 'large' ? 'block text-[13px] font-medium' : 'block text-[12px] font-medium';
  const inputClass = [
    'mt-1 w-full rounded-[9px] border border-[var(--line)] bg-[var(--paper)] px-3',
    roomy ? 'py-2' : 'py-1.5',
    mono && 'font-mono',
    size === 'small' ? 'text-[12px]' : 'text-[13px]',
  ].filter(Boolean).join(' ');
  return { labelClass, inputClass };
}

type SelectFieldProps = Field & Pick<React.ComponentProps<'select'>, 'required' | 'value' | 'onChange'>;

export function SelectField({ id, label, size, roomy, mono, ...select }: SelectFieldProps) {
  const { labelClass, inputClass } = fieldClasses(size, roomy, mono);
  return (
    <div>
      <label htmlFor={id} className={labelClass}>{label}</label>
      <select id={id} className={inputClass} {...select} />
    </div>
  );
}

type TextFieldProps = Field & Pick<React.ComponentProps<'input'>,
  'autoComplete' | 'disabled' | 'maxLength' | 'placeholder' | 'required'> & {
  value: string;
  onValue: (value: string) => void;
  type?: 'text' | 'password';
};

export function TextField({
  id, label, value, onValue, type = 'text', size, roomy, mono, children, ...input
}: TextFieldProps) {
  const { labelClass, inputClass } = fieldClasses(size, roomy, mono);
  return (
    <div>
      <label htmlFor={id} className={labelClass}>{label}</label>
      <input id={id} type={type} value={value} onChange={event => onValue(event.target.value)}
        className={inputClass} {...input} />
      {children}
    </div>
  );
}

export function FormError({ message, testId, strong }: { message: string | null; testId?: string; strong?: boolean }) {
  if (!message) return null;
  const border = strong ? 'border-red-500/35' : 'border-red-500/30';
  return (
    <div role="alert" data-testid={testId}
      className={`rounded-xl border ${border} bg-red-500/10 px-3 py-2 text-[12px] text-red-900 dark:text-red-200`}>
      {message}
    </div>
  );
}

type FormActionsProps = {
  onCancel: () => void;
  submitId: string;
  cancelId?: string;
  pending?: boolean;
  submitDisabled?: boolean;
  compact?: boolean;
  padding?: 'pt-1' | 'pt-2';
  children: React.ReactNode;
};

export function FormActions({
  onCancel, submitId, cancelId, pending, submitDisabled = pending, compact, padding = compact ? 'pt-1' : undefined, children,
}: FormActionsProps) {
  const cancel = compact
    ? 'rounded-[9px] border border-[var(--line)] px-3.5 py-1.5 text-[12px] hover:bg-[var(--hover)]'
    : 'rounded-[9px] border border-[var(--line)] px-3 py-1.5 text-[13px]';
  const submit = compact
    ? 'rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[12px] font-medium text-white hover:bg-[var(--primary-hover)] disabled:opacity-55'
    : 'rounded-[9px] bg-[var(--primary)] px-4 py-1.5 text-[13px] font-medium text-white';
  return (
    <div className={'flex justify-end gap-2' + (padding ? ' ' + padding : '')}>
      <button type="button" data-testid={cancelId} disabled={pending} onClick={onCancel} className={cancel}>
        取消
      </button>
      <button type="submit" data-testid={submitId} disabled={submitDisabled} className={submit}>{children}</button>
    </div>
  );
}
