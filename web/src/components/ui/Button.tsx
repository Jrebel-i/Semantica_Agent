import { Loader2 } from 'lucide-react';
import type { ComponentProps, ReactNode } from 'react';

export interface ButtonProps extends ComponentProps<'button'> {
  variant?: 'primary' | 'secondary' | 'ghost' | 'danger';
  size?: 'sm' | 'md' | 'lg';
  loading?: boolean;
  leadingIcon?: ReactNode;
  trailingIcon?: ReactNode;
}

const variants = { primary: 'wb-btn-primary', secondary: 'wb-btn-border', ghost: '', danger: 'wb-btn-danger' };
const sizes = { sm: 'min-h-[32px] px-3 py-1', md: '', lg: 'min-h-[40px] px-4 text-[14px]' };

export function Button({ variant = 'secondary', size = 'md', type = 'button', loading, disabled,
  leadingIcon, trailingIcon, className = '', children, ...props }: ButtonProps) {
  return <button type={type} aria-busy={loading} {...props} disabled={disabled || loading}
    className={`wb-btn ${variants[variant]} ${sizes[size]} ${className}`}>
    {loading ? <Loader2 size={16} className="animate-spin" aria-hidden /> : leadingIcon}
    {children}{trailingIcon}
  </button>;
}
