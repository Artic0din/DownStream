import { Link } from '@tanstack/react-router';
import type { MouseEventHandler, ReactNode } from 'react';
import { Icon } from './Icon';

export interface GoRowProps {
  label: string;
  subtitle?: ReactNode;
  trail?: ReactNode;
  to?: string;
  href?: string;
  onClick?: MouseEventHandler<HTMLElement>;
  className?: string;
  ariaLabel?: string;
}

export function GoRow({
  label,
  subtitle,
  trail,
  to,
  href,
  onClick,
  className,
  ariaLabel,
}: GoRowProps) {
  const classes = className ? `cell go ${className}` : 'cell go';
  const content = (
    <>
      {subtitle ? (
        <div>
          <div className="t">{label}</div>
          <div className="s">{subtitle}</div>
        </div>
      ) : (
        <span>{label}</span>
      )}
      <span className="trail">
        {trail}
        <Icon name="chev" className="chev" />
      </span>
    </>
  );

  if (to !== undefined) {
    return (
      <Link
        className={classes}
        to={to}
        onClick={onClick}
        aria-label={ariaLabel}
      >
        {content}
      </Link>
    );
  }

  if (href !== undefined) {
    return (
      <a
        className={classes}
        href={href}
        onClick={onClick}
        aria-label={ariaLabel}
      >
        {content}
      </a>
    );
  }

  return (
    <button
      type="button"
      className={classes}
      onClick={onClick}
      aria-label={ariaLabel}
    >
      {content}
    </button>
  );
}
