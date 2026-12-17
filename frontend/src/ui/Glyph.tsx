import { Icon, type IconName } from './Icon';

export type GlyphTone = 'ok' | 'warn' | 'bad' | 'neutral';

export interface GlyphProps {
  icon: IconName;
  tone?: GlyphTone;
  large?: boolean;
  className?: string;
}

export function Glyph({ icon, tone = 'neutral', large = false, className }: GlyphProps) {
  const classes = [
    'glyph',
    tone === 'neutral' ? '' : tone,
    large ? 'lg' : '',
    className ?? '',
  ]
    .filter(Boolean)
    .join(' ');
  return (
    <span className={classes} aria-hidden="true">
      <Icon name={icon} />
    </span>
  );
}
