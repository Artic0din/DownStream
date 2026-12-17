export type ProgressVariant = 'bar' | 'line';

export interface ProgressBarProps {
  value?: number;
  max?: number;
  variant?: ProgressVariant;
  busy?: boolean;
  label?: string;
  className?: string;
}

export function ProgressBar({
  value = 0,
  max = 100,
  variant = 'bar',
  busy = false,
  label,
  className,
}: ProgressBarProps) {
  if (busy) {
    const classes = className ? `bar busy ${className}` : 'bar busy';
    return (
      <div className={classes} role="progressbar" aria-label={label}>
        <i />
      </div>
    );
  }

  const safeMax = Number.isFinite(max) && max > 0 ? max : 100;
  const numericValue = Number.isFinite(value) ? value : 0;
  const clamped = Math.min(safeMax, Math.max(0, numericValue));
  const classes = className ? `${variant} ${className}` : variant;

  return (
    <progress
      className={classes}
      value={clamped}
      max={safeMax}
      aria-valuenow={clamped}
      aria-valuemin={0}
      aria-valuemax={safeMax}
      aria-label={label}
    />
  );
}
