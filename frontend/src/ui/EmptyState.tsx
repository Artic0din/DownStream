import type { ReactNode } from 'react';
import { Icon, type IconName } from './Icon';

export interface EmptyStateProps {
  icon: IconName;
  title: string;
  text?: string | undefined;
  action?: ReactNode;
  bad?: boolean;
}

export function EmptyState({
  icon,
  title,
  text,
  action,
  bad = false,
}: EmptyStateProps) {
  return (
    <div className="empty">
      <span className={bad ? 'eicon bad' : 'eicon'}>
        <Icon name={icon} />
      </span>
      <h2>{title}</h2>
      {text ? <p>{text}</p> : null}
      {action}
    </div>
  );
}
