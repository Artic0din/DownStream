import type { ReactNode } from 'react';
import { Glyph, type GlyphTone } from './Glyph';
import type { IconName } from './Icon';

export interface BannerProps {
  tone: GlyphTone;
  icon: IconName;
  title: ReactNode;
  text?: ReactNode;
  action?: ReactNode;
  className?: string;
}

export function Banner({
  tone,
  icon,
  title,
  text,
  action,
  className,
}: BannerProps) {
  const classes = className ? `group callout ${className}` : 'group callout';
  return (
    <div
      className={classes}
      role={tone === 'bad' ? 'alert' : 'status'}
      tabIndex={-1}
    >
      <div className="banner">
        <Glyph tone={tone} large icon={icon} />
        <div>
          <div className="t">{title}</div>
          {text ? <div className="s">{text}</div> : null}
        </div>
        {action ?? <span />}
      </div>
    </div>
  );
}
