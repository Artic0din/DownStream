import { codecName } from '../../ui/codecs';
import type { IconName } from '../../ui/index';
import { time } from '../../ui/index';

export const PAGE_SIZE = 20;
export const MAX_LOG_LINES = 2000;
export const MAX_TAIL_CHARS = 32768;

export interface RunPrompt {
  id: string;
  service: string;
  text: string;
  run?: string;
}

export interface RunLiveMetrics {
  phase?: string;
  progress?: number | string | null;
  completed_tracks?: number;
  total_tracks?: number;
  speed?: string;
}

export interface RunMuxMetrics {
  done: number;
  total: number;
}

export interface RunTrackItem {
  label: string;
  progress?: number | null;
}

export interface RunVideoOverride {
  quality?: number | string;
  vcodec?: string;
}

export interface RunPauseInfo {
  scope?: string;
  code?: string;
}

export interface DownloadRun {
  id: string;
  series: string;
  tvdbId?: number | null;
  sxxeyy?: string;
  title?: string | null;
  service: string;
  kind?: string;
  outcome?: string;
  step?: string;
  parts?: number | null;
  started?: string;
  ended?: string | null;
  episodeId?: number | null;
  batch?: string | null;
  waiting?: boolean;
  paused?: boolean;
  pause_all?: boolean;
  pause?: RunPauseInfo | null;
  prompt?: RunPrompt | null;
  live?: RunLiveMetrics | null;
  mux?: RunMuxMetrics | null;
  tracks?: RunTrackItem[] | null;
  video_override?: RunVideoOverride | null;
  cause?: string | null;
  detail?: string | null;
  failure_code?: string | null;
  failure_stage?: string | null;
  error_code?: string | null;
  auth_failures?: Record<string, unknown> | null;
  retry_at?: number | null;
}

export interface PaginatedRunsResponse {
  items: DownloadRun[];
  total: number;
  queued?: DownloadRun[];
  counts?: Record<string, number>;
  selected?: DownloadRun | null;
  batch_progress?: Record<string, { done: number; total: number }>;
  batch_failures?: Record<string, number[]>;
  batch_imports?: Record<string, number>;
}

export interface LeftoverItem {
  folder: string;
  series?: string;
  tvdbId?: number;
  sxxeyy?: string;
  cause?: string;
  size: number;
  since: number;
}

export interface SeriesArt {
  tvdbId: number;
  title?: string;
  fanart?: string | null;
  poster?: string | null;
  clearlogo?: string | null;
}

export type OutcomeTone = '' | 'ok' | 'warn' | 'bad';

export interface OutcomeMeta {
  icon: IconName;
  cls: OutcomeTone;
  text: (run: DownloadRun) => string;
  retryable: boolean;
}

export interface RecoveryAction {
  label: string;
  href: string | undefined;
}

export interface HistoryFilterDef {
  key: string;
  label: string;
  match: (run: DownloadRun) => boolean;
}

export function videoTag(v: RunVideoOverride | null | undefined): string {
  if (!v) {
    return '';
  }
  const codec = codecName(v.vcodec);
  return [v.quality ? `${String(v.quality)}p` : '', codec].filter(Boolean).join(' ');
}

export function gb(bytes: number, digits = 1): string {
  return (bytes / 1e9).toFixed(digits);
}

export function runName(c: Pick<DownloadRun, 'series' | 'sxxeyy'>): string {
  return `${c.series} ${c.sxxeyy ?? ''}`.trim();
}

export function episodeKey(c: Pick<DownloadRun, 'tvdbId' | 'sxxeyy'>): string {
  return `${String(c.tvdbId ?? '')}:${c.sxxeyy ?? ''}`;
}

export function retriesAt(atSeconds: number): string {
  return `Retries at ${time(atSeconds * 1000)}`;
}

export function batchKey(h: Pick<DownloadRun, 'batch' | 'service'>): string {
  return JSON.stringify([h.batch ?? null, h.service]);
}

const OUTCOMES: Record<string, OutcomeMeta> = {
  downloaded: { icon: 'check', cls: 'ok', text: () => 'Imported', retryable: false },
  failed: { icon: 'x', cls: 'bad', text: (h) => h.cause ?? '', retryable: true },
  import: { icon: 'bang', cls: 'warn', text: () => 'Not imported', retryable: false },
  kept: { icon: 'bang', cls: 'warn', text: (h) => h.cause ?? '', retryable: false },
  unavailable: { icon: 'clock', cls: '', text: (h) => h.cause ?? '', retryable: false },
  stopped: { icon: 'stop', cls: '', text: () => 'Stopped', retryable: true },
  cancelled: { icon: 'x', cls: '', text: () => 'Cancelled', retryable: false },
  interrupted: { icon: 'bang', cls: '', text: () => 'Interrupted', retryable: true },
};

export function outcomeOf(h: DownloadRun): OutcomeMeta {
  const key = h.outcome ?? '';
  return (
    OUTCOMES[key] ?? {
      icon: 'bang',
      cls: '',
      text: () => key,
      retryable: false,
    }
  );
}

export const FINISHING: Record<string, (c: DownloadRun) => string> = {
  joining: (c) => (c.parts ? `Joining ${String(c.parts)} parts` : 'Joining'),
  renaming: () => 'Renaming',
  importing: () => 'Importing',
};

export function pausedByReason(c: DownloadRun, resolveService: (tag: string) => string): string {
  switch (c.pause?.code) {
    case 'proxy':
      return 'The proxy failed';
    case 'provider_access':
      return `${resolveService(c.service)} refused access`;
    case 'cdm_route':
      return 'The CDM failed';
    case 'storage':
      return 'The downloads folder can’t be written';
    case 'output_path':
      return 'The episode file can’t be written';
    default:
      return '';
  }
}

interface RecoveryRule {
  test: RegExp | ((h: DownloadRun, live: readonly DownloadRun[]) => boolean);
  label: string;
  to: ((h: DownloadRun) => string) | null;
}

const RECOVERY_RULES: readonly RecoveryRule[] = [
  {
    test: /^import |not imported|import failed|waiting in downloads/,
    label: 'Review Import',
    to: () => '#/downloads/waiting',
  },
  {
    test: /storage|output_path|no space|disk full|enospc|read-only|not enough free space|make room|to keep free|room kept free|erofs|permission denied/,
    label: 'Review Storage',
    to: () => '#/settings/downloads',
  },
  {
    test: /wrong_number|numbering|unmatched|invalid_title|another episode, by its title/,
    label: 'Review Numbering',
    to: (h) => (h.tvdbId ? `#/series/${String(h.tvdbId)}/setup` : ''),
  },
  {
    test: (h, live) =>
      (!h.paused || h.pause?.code === 'provider_access') &&
      h.outcome !== 'unavailable' &&
      live.some((c) => Boolean(c.prompt) && c.prompt?.service === h.service),
    label: 'Enter Code',
    to: () => '#/downloads',
  },
  {
    test: /auth_failed|provider_access|unauthori[sz]ed|not logged|authenticat|sign ?in|log ?in|cookie|session expired|expired session|credentials/,
    label: 'Sign In',
    to: () => '#/services',
  },
  {
    test: /unavailable|timed? ?out|try again later/,
    label: 'Retry Later',
    to: null,
  },
];

export function recoveryAction(
  h: DownloadRun,
  live: readonly DownloadRun[],
): RecoveryAction | null {
  if (
    h.paused
      ? !h.pause?.code
      : h.outcome === 'downloaded' ||
        h.outcome === 'stopped' ||
        h.outcome === 'cancelled' ||
        h.outcome === 'running'
  ) {
    return null;
  }
  const auth =
    h.auth_failures && Object.keys(h.auth_failures).length > 0 ? 'auth_failed' : '';
  const text = [
    h.outcome,
    h.failure_code,
    h.failure_stage,
    h.error_code,
    h.pause?.code,
    auth,
    h.cause,
    h.detail,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();

  for (const rule of RECOVERY_RULES) {
    const matched =
      typeof rule.test === 'function' ? rule.test(h, live) : rule.test.test(text);
    if (matched) {
      return { label: rule.label, href: rule.to ? rule.to(h) : undefined };
    }
  }
  return null;
}

export function extractErrorRef(h: Pick<DownloadRun, 'cause' | 'detail'>): string | null {
  const combined = [h.cause ?? '', h.detail ?? ''].join(' ');
  const match = /\(ref ([a-f0-9]{6,32})\)/.exec(combined);
  return match?.[1] ?? null;
}

export const HISTORY_FILTERS: readonly HistoryFilterDef[] = [
  { key: 'all', label: 'All', match: () => true },
  { key: 'attention', label: 'Needs attention', match: (h) => h.outcome !== 'downloaded' },
  { key: 'downloaded', label: 'Imported', match: (h) => h.outcome === 'downloaded' },
  { key: 'failed', label: 'Failed', match: (h) => h.outcome === 'failed' },
  {
    key: 'stopped',
    label: 'Stopped',
    match: (h) =>
      h.outcome === 'stopped' || h.outcome === 'cancelled' || h.outcome === 'interrupted',
  },
  {
    key: 'kept',
    label: 'Downloaded Only',
    match: (h) => h.outcome === 'kept' || h.outcome === 'import',
  },
  { key: 'unavailable', label: 'Unavailable', match: (h) => h.outcome === 'unavailable' },
];

// ---------- Terminal ANSI/CR parsing ----------

// eslint-disable-next-line no-control-regex
const ANSI_RE = /\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])/g;
// eslint-disable-next-line no-control-regex
const ERASE_RE = /^\x1b\[[02]?K/;
// eslint-disable-next-line no-control-regex
const TRAILING_ESC_RE = /\x1b(\[[0-?]*[ -/]*)?$/;

export function plainLines(text: string): string[] {
  return text.split('\n').map((line) =>
    line.split('\r').reduce((shown, part) => {
      const over = part.replace(ANSI_RE, '');
      return ERASE_RE.test(part) ? over : over + shown.slice(over.length);
    }, ''),
  );
}

export function stripTrailingEscape(text: string): string {
  return text.replace(TRAILING_ESC_RE, '');
}

export function lineClass(line: string): string {
  if (/ERROR|✗|^failed/.test(line)) {
    return 'e';
  }
  if (line.startsWith('──')) {
    return 'h';
  }
  return '';
}
