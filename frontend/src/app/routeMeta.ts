export interface RouteMeta {
  readonly label: string;
  readonly screen: string;
  readonly skipCheckSync?: boolean;
}

const ROUTE_RULES: ReadonlyArray<readonly [RegExp, RouteMeta]> = [
  [/^\/$/, { label: 'Home', screen: 'home' }],
  [/^\/series$/, { label: 'Series', screen: 'series' }],
  [/^\/series\/\d+(?:\/(?:episodes(?:\/\d+)?|setup))?$/, { label: 'Series', screen: 'detail' }],
  [/^\/movies(?:\/\d+)?$/, { label: 'Movies', screen: 'series detail movies' }],
  [/^\/schedule$/, { label: 'Schedule', screen: 'schedule' }],
  [
    /^\/downloads(?:\/waiting|\/log\/[\w-]+)?$/,
    { label: 'Downloads', screen: 'downloads' },
  ],
  [/^\/downloads\/catchup$/, { label: 'Catch-Up', screen: 'catchup' }],
  [/^\/downloads\/upgrades$/, { label: 'Upgrades', screen: 'upgrades' }],
  [/^\/downloads\/stats$/, { label: 'Stats', screen: 'stats' }],
  [/^\/downloads\/languages$/, { label: 'Languages', screen: 'languages' }],
  [/^\/services$/, { label: 'Services', screen: 'services' }],
  [/^\/services\/devices$/, { label: 'Devices', screen: 'devices' }],
  [
    /^\/settings(?:\/(?:connections|downloads|automation|availability|maintenance|account|display))?$/,
    { label: 'Settings', screen: 'settings' },
  ],
  [/^\/settings\/quality(?:\/(?:new|\d+))?$/, { label: 'Quality', screen: 'quality' }],
  [
    /^\/settings\/profiles(?:\/\d+|\/new\/[^/]+)?$/,
    { label: 'Download Profiles', screen: 'quality' },
  ],
  [/^\/settings\/audio$/, { label: 'Audio', screen: 'audio' }],
  [/^\/settings\/options$/, { label: 'Options', screen: 'options' }],
  [/^\/settings\/downloader(?:\/yaml)?$/, { label: 'Downloader', screen: 'downloader' }],
  [/^\/settings\/backups$/, { label: 'Backups', screen: 'backups' }],
  [/^\/settings\/notifications$/, { label: 'Notifications', screen: 'notifications' }],
  [/^\/inbox$/, { label: 'Inbox', screen: 'inbox' }],
];

const DEFAULT_META: RouteMeta = {
  label: 'Home',
  screen: 'home',
};

const SETTINGS_PART_LABELS: Readonly<Record<string, string>> = {
  '/settings/connections': 'Connections',
  '/settings/downloads': 'Downloads',
  '/settings/automation': 'Automation',
  '/settings/availability': 'Availability',
  '/settings/maintenance': 'Maintenance',
  '/settings/account': 'Account & Security',
  '/settings/display': 'Display',
};

export function resolveRouteMeta(pathname: string): RouteMeta {
  const normalized = pathname.endsWith('/') && pathname.length > 1
    ? pathname.slice(0, -1)
    : pathname;
  for (const [pattern, meta] of ROUTE_RULES) {
    if (pattern.test(normalized)) {
      const partLabel = SETTINGS_PART_LABELS[normalized];
      return partLabel ? { ...meta, label: partLabel } : meta;
    }
  }
  return DEFAULT_META;
}
