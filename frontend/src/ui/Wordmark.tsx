export interface WordmarkProps {
  decorative?: boolean;
  className?: string;
}

export function Wordmark({ decorative = false, className }: WordmarkProps) {
  const classes = className ? `wordmark ${className}` : 'wordmark';
  if (decorative) {
    return <span className={classes} aria-hidden="true" />;
  }
  return <span className={classes} role="img" aria-label="DownStream" />;
}
