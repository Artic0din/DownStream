import type { ConfigSnapshot, SessionPayload } from '../../api/index';

export type SettingsPart =
  | 'connections'
  | 'downloads'
  | 'automation'
  | 'availability'
  | 'maintenance'
  | 'account'
  | 'display';

export interface SettingsScreenProps {
  part?: SettingsPart;
}

export interface SonarrInstance {
  name: string;
  url: string;
  api_key?: string;
  api_key_set?: boolean;
  downloads?: string;
  quality_ladder?: string;
  library_sonarr_root?: string;
  library_local_root?: string;
}

export interface WorkerEntry {
  name: string;
  url: string;
  api_key?: string;
  api_key_set?: boolean;
  downloads?: string;
  max_concurrent?: number;
  enabled?: boolean;
}

export interface ServiceDefaultEntry {
  worker?: string;
  ladder?: string;
  options?: Record<string, unknown>;
  service_options?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface QualityLadderSummary {
  name: string;
  profile?: unknown;
  [key: string]: unknown;
}

export interface SettingsValues {
  sonarr_url?: string;
  sonarr_api_key?: string;
  sonarr_api_key_set?: boolean;
  sonarr_downloads?: string;
  sonarr_name?: string;
  sonarr_public_url?: string;
  sonarrs?: SonarrInstance[];
  radarr_url?: string;
  radarr_api_key?: string;
  radarr_api_key_set?: boolean;
  radarr_downloads?: string;
  downloader_mode?: string;
  downloader_url?: string;
  downloader_api_key?: string;
  downloader_api_key_set?: boolean;
  downloader_downloads?: string;
  downloader_command?: string;
  cookies_dir?: string;
  cache_dir?: string;
  downloader_config_dir?: string;
  workers?: WorkerEntry[];
  downloads?: string;
  min_free_gb?: number;
  tmdb_api_key?: string;
  tmdb_api_key_set?: boolean;
  country?: string;
  timezone?: string;
  movie_audio?: string;
  movie_subtitles?: string;
  quality_ladder?: string;
  audio_accept?: string;
  service_priority?: string[];
  sync_every_hours?: number;
  auto_days?: number;
  burst_every_seconds?: number;
  burst_minutes?: number;
  late_warning_hours?: number;
  downloads_at_once?: number;
  release_learn?: boolean;
  download_from?: string;
  download_to?: string;
  download_window_bursts?: boolean;
  download_only?: boolean;
  leftovers_days?: number;
  after_download_url?: string;
  movies_recheck_days?: number;
  movies_recheck_mode?: string;
  movies_recheck_scope?: string;
  movies_recheck_services?: string[];
  tv_recheck_days?: number;
  tv_recheck_mode?: string;
  tv_recheck_scope?: string;
  tv_recheck_services?: string[];
  history_days?: number;
  history_keep?: number;
  debug?: boolean;
  backup_every_days?: number;
  proxy_auth_header?: string;
  proxy_auth_from?: string;
  [key: string]: unknown;
}

export interface SettingsConfig extends ConfigSnapshot {
  settings: SettingsValues;
  defaults?: Record<string, unknown>;
  service_defaults?: Record<string, ServiceDefaultEntry>;
  series?: Record<string, Record<string, unknown> | undefined>;
  quality_ladders?: QualityLadderSummary[];
}

export interface SettingsUiConfigResponse {
  config: SettingsConfig;
  services?: string[];
  service_names?: Record<string, string>;
  dl_options?: unknown[];
  backups?: { error?: string; [key: string]: unknown };
  [key: string]: unknown;
}

export interface HealthItem {
  ok?: boolean;
  version?: string | null;
  services?: number;
  error?: string;
}

export interface SettingsHealth {
  sonarr?: HealthItem;
  radarr?: HealthItem;
  downloader?: HealthItem;
  [key: string]: HealthItem | undefined;
}

export interface RecheckRunInfo {
  mode: string;
  checked: number;
  skipped: number;
  failed: number;
  total: number;
}

export interface RecheckLastInfo {
  mode: string;
  finished_at: number;
  checked: number;
  skipped: number;
  failed: number;
  error?: string;
}

export interface RecheckLibraryState {
  running?: RecheckRunInfo | null;
  last?: RecheckLastInfo | null;
  connected?: boolean;
  services?: string[];
}

export type RechecksMap = Record<string, RecheckLibraryState>;

export interface SettingsDraft {
  fields: Record<string, unknown>;
  routes: Record<string, string>;
  fieldErrors: Array<readonly [string, string]>;
  baseConfig: SettingsConfig;
}

export interface SettingsWarmCache {
  saved: SettingsUiConfigResponse;
  me: SessionPayload | null;
  health: SettingsHealth | null;
  runs: RechecksMap | null;
}

export const MASK = '••••••••••';

export const KEY_FIELDS = new Set<string>([
  'sonarr_api_key',
  'radarr_api_key',
  'downloader_api_key',
  'tmdb_api_key',
]);

export const BOOL_FIELDS = new Set<string>([
  'release_learn',
  'download_window_bursts',
  'download_only',
  'debug',
]);

export const NUM_FIELDS = new Set<string>([
  'sync_every_hours',
  'auto_days',
  'burst_every_seconds',
  'burst_minutes',
  'late_warning_hours',
  'downloads_at_once',
  'min_free_gb',
  'leftovers_days',
  'history_days',
  'history_keep',
  'movies_recheck_days',
  'tv_recheck_days',
]);

export const LIST_FIELDS = new Set<string>([
  'service_priority',
  'movies_recheck_services',
  'tv_recheck_services',
]);

export const TESTED_FIELDS: Record<'sonarr' | 'radarr' | 'downloader', readonly string[]> = {
  sonarr: ['sonarr_url', 'sonarr_api_key'],
  radarr: ['radarr_url', 'radarr_api_key'],
  downloader: ['downloader_mode', 'downloader_url', 'downloader_api_key', 'downloader_command'],
};

export const TEST_URLS: Record<'sonarr' | 'radarr' | 'downloader', string> = {
  sonarr: '/api/sonarr/test',
  radarr: '/api/radarr/test',
  downloader: '/api/downloader/test',
};

export const MODE_FIELDS: Record<'remote' | 'local', readonly string[]> = {
  remote: ['downloader_url', 'downloader_api_key', 'downloader_downloads'],
  local: ['downloader_command'],
};

export interface LibrarySpec {
  readonly id: 'movies' | 'tv';
  readonly label: string;
  readonly days: 'movies_recheck_days' | 'tv_recheck_days';
  readonly mode: 'movies_recheck_mode' | 'tv_recheck_mode';
  readonly scope: 'movies_recheck_scope' | 'tv_recheck_scope';
  readonly services: 'movies_recheck_services' | 'tv_recheck_services';
}

export const LIBRARIES: readonly LibrarySpec[] = [
  {
    id: 'movies',
    label: 'Movies',
    days: 'movies_recheck_days',
    mode: 'movies_recheck_mode',
    scope: 'movies_recheck_scope',
    services: 'movies_recheck_services',
  },
  {
    id: 'tv',
    label: 'TV Shows',
    days: 'tv_recheck_days',
    mode: 'tv_recheck_mode',
    scope: 'tv_recheck_scope',
    services: 'tv_recheck_services',
  },
];

export const PARTS: ReadonlyArray<readonly [string, string]> = [
  ['connections', 'Connections'],
  ['downloads', 'Downloads'],
  ['profiles', 'Download Profiles'],
  ['automation', 'Automation'],
  ['availability', 'Availability'],
  ['maintenance', 'Maintenance'],
  ['account', 'Account & Security'],
  ['display', 'Display'],
];

export const PART_FIELDS: Record<SettingsPart, readonly string[]> = {
  connections: [
    'sonarr_url',
    'sonarr_api_key',
    'sonarr_downloads',
    'sonarr_name',
    'sonarr_public_url',
    'radarr_url',
    'radarr_api_key',
    'radarr_downloads',
    'downloader_mode',
    'downloader_url',
    'downloader_api_key',
    'downloader_downloads',
    'downloader_command',
    'cookies_dir',
    'cache_dir',
    'downloader_config_dir',
  ],
  downloads: [
    'downloads',
    'min_free_gb',
    'tmdb_api_key',
    'country',
    'timezone',
    'movie_audio',
    'movie_subtitles',
    'service_priority',
  ],
  automation: [
    'sync_every_hours',
    'auto_days',
    'burst_every_seconds',
    'burst_minutes',
    'late_warning_hours',
    'downloads_at_once',
    'release_learn',
    'download_from',
    'download_to',
    'download_window_bursts',
    'download_only',
    'leftovers_days',
    'after_download_url',
  ],
  availability: [
    'movies_recheck_days',
    'movies_recheck_mode',
    'movies_recheck_scope',
    'movies_recheck_services',
    'tv_recheck_days',
    'tv_recheck_mode',
    'tv_recheck_scope',
    'tv_recheck_services',
  ],
  maintenance: ['history_days', 'history_keep', 'debug'],
  account: ['proxy_auth_header', 'proxy_auth_from'],
  display: [],
};

export function toStr(value: unknown): string {
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  return '';
}

export function prioOf(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value.map((item) => toStr(item)).filter(Boolean);
  }
  return toStr(value)
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean);
}

export function normField(name: string, value: unknown): string | boolean | number {
  if (LIST_FIELDS.has(name)) {
    return prioOf(value).join(',');
  }
  if (BOOL_FIELDS.has(name)) {
    return Boolean(value);
  }
  if (NUM_FIELDS.has(name)) {
    return Number(value ?? 0);
  }
  return toStr(value);
}

export function computeWorkerRoutes(
  chosen: Record<string, string>,
  cfg: SettingsConfig,
): Record<string, ServiceDefaultEntry> {
  const out: Record<string, ServiceDefaultEntry> = {};
  const curMap = cfg.service_defaults ?? {};
  for (const [tag, val] of Object.entries(chosen)) {
    const existing = curMap[tag];
    if (val === (existing?.worker ?? '')) {
      continue;
    }
    const rest: ServiceDefaultEntry = { ...(existing ?? {}) };
    delete rest.worker;
    out[tag] = val
      ? { ...rest, worker: val }
      : { options: {}, service_options: {}, ...rest };
  }
  return out;
}

export function buildSettingsUnits(
  fields: Record<string, unknown>,
  routes: Record<string, ServiceDefaultEntry>,
): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  if (Object.keys(fields).length > 0) {
    result['settings'] = fields;
  }
  if (Object.keys(routes).length > 0) {
    result['service_defaults'] = routes;
  }
  return result;
}
