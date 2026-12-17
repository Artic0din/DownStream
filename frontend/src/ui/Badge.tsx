export type BadgeVariant = 'dot' | 'plain';

export interface BadgeProps {
  count: number | null | undefined;
  variant?: BadgeVariant;
  className?: string;
}

export function Badge({ count, variant = 'dot', className }: BadgeProps) {
  if (!count || count <= 0) {
    return null;
  }
  const baseClass = variant === 'dot' ? 'dot num' : 'n num';
  const classes = className ? `${baseClass} ${className}` : baseClass;
  return (
    <span className={classes} aria-hidden="true">
      {' '}
      {count}
    </span>
  );
}
