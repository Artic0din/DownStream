export type IconName =
  | 'series'
  | 'down'
  | 'key'
  | 'gear'
  | 'back'
  | 'chev'
  | 'check'
  | 'x'
  | 'alert'
  | 'stop'
  | 'play'
  | 'pause'
  | 'retry'
  | 'ask'
  | 'search'
  | 'up'
  | 'bang'
  | 'clock'
  | 'file'
  | 'tray'
  | 'shield'
  | 'sync'
  | 'trash'
  | 'cal'
  | 'catchup'
  | 'stats'
  | 'chip'
  | 'cloud'
  | 'copy'
  | 'plus'
  | 'lang'
  | 'folder'
  | 'home'
  | 'library'
  | 'bell'
  | 'grid'
  | 'list'
  | 'sliders';

export interface IconProps {
  name: IconName;
  className?: string;
}

export function Icon({ name, className }: IconProps) {
  const classes = className ? `ic ${className}` : 'ic';
  return (
    <svg className={classes} aria-hidden="true">
      <use href={`#i-${name}`} />
    </svg>
  );
}
