import type { ComponentProps } from 'react';

export interface IconButtonProps extends ComponentProps<'button'> {
  label: string;
  variant?: 'ghost' | 'border' | 'danger';
  size?: 'sm' | 'md';
  active?: boolean;
}

const variants = { ghost: '', border: 'wb-btn-border', danger: 'wb-btn-danger' };

export function IconButton({ label, title = label, active, type = 'button', size = 'md',
  variant = 'ghost', className = '', ...props }: IconButtonProps) {
  return <button type={type} title={title} aria-pressed={active} {...props} aria-label={label}
    className={`wb-icon-btn ${variants[variant]} ${size === 'sm' ? 'size-[32px]' : 'size-[36px]'} ${className}`} />;
}
