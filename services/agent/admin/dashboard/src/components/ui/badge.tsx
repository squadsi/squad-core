import { cn } from '@/lib/utils'

interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  variant?: 'default' | 'success' | 'warning' | 'error' | 'primary'
}

export function Badge({ className, variant = 'default', children, ...props }: BadgeProps) {
  return (
    <span
      className={cn(
        'inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold',
        variant === 'default' && 'bg-gray-100 text-gray-600',
        variant === 'success' && 'bg-success-50 text-success-600',
        variant === 'warning' && 'bg-warning-50 text-warning-600',
        variant === 'error' && 'bg-error-50 text-error-600',
        variant === 'primary' && 'bg-primary-50 text-primary-600',
        className
      )}
      {...props}
    >
      {children}
    </span>
  )
}
