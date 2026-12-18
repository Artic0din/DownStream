import {
  day,
  fullFile,
  plural,
  qualityName,
  safeExternalUrl,
  time,
  upgradeDescription,
  type SeriesAvailabilityResult,
  type ServiceNameResolver,
  type UpgradeCandidate,
} from '../../ui/index';
import type {
  AppConfigSnapshot,
  AppStateData,
  ExplicitEmptySpec,
  MergedRunCard,
  ProbeResult,
  ProbeTitleEntry,
  SeasonTrackData,
  SeriesConfigEntry,
  SeriesEpisode,
  SeriesItem,
  SeriesSourceEntry,
} from './types';

export function asAppState(raw: unknown): AppStateData | undefined {
  if (!raw || typeof raw !== 'object') {
    return undefined;
  }
  const data = raw as Partial<AppStateData>;
  if (!data.config || !Array.isArray(data.series)) {
    return undefined;
  }
  return {
    config: data.config,
    series: data.series,
    services: data.services ?? [],
    service_names: data.service_names ?? {},
    authentication: data.authentication ?? {},
    health: data.health ?? {},
    sonarrs_of: data.sonarrs_of ?? {},
    network_services: data.network_services ?? {},
    dl_options: data.dl_options ?? [],
    ...(data.downloader_error === undefined ? {} : { downloader_error: data.downloader_error }),
  };
}

export function code(e: { seasonNumber: number; episodeNumber: number }): string {
  return `S${String(e.seasonNumber).padStart(2, '0')}E${String(e.episodeNumber).padStart(2, '0')}`;
}

export function pct(p: number | null | undefined): string {
  return `${String(Math.floor(p || 0))}%`;
}

export function ladderOf(config: AppConfigSnapshot, u: SeriesConfigEntry = {}): string {
  const sources = u.sources?.length ? u.sources : [u];
  const serviceDefaults = config.service_defaults ?? {};
  const name =
    u.ladder ||
    sources
      .map((x) => x.ladder || (x.service ? serviceDefaults[x.service]?.ladder : undefined))
      .find(Boolean) ||
    config.settings?.quality_ladder ||
    '';
  const ladders = config.quality_ladders ?? [];
  return name !== 'off' && ladders.some((l) => l.name === name) ? name : '';
}

export function pages(u: SeriesConfigEntry | undefined): SeriesConfigEntry[] {
  if (!u) {
    return [];
  }
  const baseList: SeriesConfigEntry[] = [
    ...(u.sources?.length ? u.sources.map((x) => ({ ...u, ...x })) : [u]),
    ...Object.values(u.season_ladders ?? {})
      .filter((ladder) => Boolean(ladder) && ladder !== 'off')
      .map((ladder) => ({ ...u, ladder })),
  ];
  return baseList.flatMap((row) => [
    row,
    ...Object.values(row.season_pages ?? {})
      .filter((p): p is { service?: string; url?: string } => Boolean(p.url))
      .map((p): SeriesConfigEntry => {
        const nextService = p.service || row.service;
        return nextService ? { ...row, service: nextService } : { ...row };
      }),
  ]);
}

export function uses(u: SeriesConfigEntry | undefined): string[] {
  if (!u) {
    return [];
  }
  return pages(u)
    .map((p) => p.service)
    .filter((tag): tag is string => typeof tag === 'string' && tag.length > 0);
}

export function progress(c: MergedRunCard): number {
  return Number(c.live?.progress) || 0;
}

export function aired(e: { airDateUtc?: string | null }): boolean {
  return Boolean(e.airDateUtc && new Date(e.airDateUtc) <= new Date());
}

export function hm(d: Date | string | number): string {
  return time(d);
}

export function thisYear(d: Date): boolean {
  return d.getFullYear() === new Date().getFullYear();
}

export function weekday(d: Date | string | number): string {
  return `${day(d, { weekday: 'short' })} ${day(d, { day: 'numeric', month: 'short' })}`;
}

const clocks = new Map<string, Intl.DateTimeFormat>();

function wall(t: number, tz: string): number {
  let fmt = clocks.get(tz);
  if (!fmt) {
    fmt = new Intl.DateTimeFormat('en-US', {
      timeZone: tz,
      hourCycle: 'h23',
      year: 'numeric',
      month: 'numeric',
      day: 'numeric',
      hour: 'numeric',
      minute: 'numeric',
    });
    clocks.set(tz, fmt);
  }
  const parts: Record<string, number> = {};
  for (const part of fmt.formatToParts(t)) {
    if (part.type !== 'literal') {
      parts[part.type] = Number(part.value);
    }
  }
  return Date.UTC(
    parts['year'] ?? 1970,
    (parts['month'] ?? 1) - 1,
    parts['day'] ?? 1,
    parts['hour'] ?? 0,
    parts['minute'] ?? 0,
  );
}

export function zoned(w: number, tz: string): Date {
  const off = (t: number) => wall(t, tz) - t;
  const before = off(w - 864e5);
  const after = off(w + 864e5);
  return new Date(w - (off(w - Math.max(before, after)) === before ? before : after));
}

export interface ReleaseInfo {
  date: Date;
  time: string;
  at: Date;
}

export function release(
  state: AppStateData | undefined,
  tvdb: number | string,
  iso: string | null | undefined,
): ReleaseInfo | null {
  if (!iso) {
    return null;
  }
  const u = state?.config.series?.[String(tvdb)] ?? {};
  const own = Boolean(u.release_time) || (u.release_day ?? 0) < 0;
  const d = new Date(iso);
  const rz = own
    ? (u.release_time && u.release_zone) || state?.config.settings?.timezone || ''
    : '';
  if (rz) {
    try {
      const a = new Date(wall(d.getTime(), rz));
      const [h = 0, m = 0] = (u.release_time || '00:00').split(':').map(Number);
      const at = zoned(
        Date.UTC(
          a.getUTCFullYear(),
          a.getUTCMonth(),
          a.getUTCDate() + (u.release_day ?? 0),
          h || 0,
          m || 0,
        ),
        rz,
      );
      return {
        date: new Date(at.getFullYear(), at.getMonth(), at.getDate()),
        time: hm(at),
        at,
      };
    } catch {
      // Fall back to local browser wall-clock conversion.
    }
  }
  const date = new Date(d.getFullYear(), d.getMonth(), d.getDate() + (own ? u.release_day ?? 0 : 0));
  const tStr = own ? u.release_time || '00:00' : hm(d);
  const [h = 0, m = 0] = tStr.split(':').map(Number);
  return {
    date,
    time: tStr,
    at: new Date(date.getFullYear(), date.getMonth(), date.getDate(), h || 0, m || 0),
  };
}

export function upcoming(r: ReleaseInfo | null | undefined): boolean {
  return Boolean(r && r.at > new Date());
}

export function soon(r: ReleaseInfo): string {
  const now = new Date();
  const todayLocal = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const n = Math.round((r.date.getTime() - todayLocal.getTime()) / 864e5);
  if (n >= 0 && n <= 6) {
    const dayLabel =
      n === 0 ? 'Today' : n === 1 ? 'Tomorrow' : day(r.date, { weekday: 'short' });
    return `${dayLabel} ${r.time}`;
  }
  return thisYear(r.date) ? weekday(r.date) : day(r.date);
}

export function nextEp(
  state: AppStateData | undefined,
  eps: readonly SeriesEpisode[],
  tvdb: number | string,
): SeriesEpisode | undefined {
  return eps
    .filter((e) => e.seasonNumber > 0 && upcoming(release(state, tvdb, e.airDateUtc)))
    .sort((a, b) => (a.airDateUtc ?? '').localeCompare(b.airDateUtc ?? ''))[0];
}

export interface SeriesHome {
  id: number;
  sonarr: string;
}

export function home(state: AppStateData | undefined, s: SeriesItem): SeriesHome {
  if (s.id != null) {
    return { id: s.id, sonarr: '' };
  }
  const entry = state?.sonarrs_of[String(s.tvdbId)]?.[0];
  return { id: entry?.id ?? 0, sonarr: entry?.name ?? '' };
}

export function episodesPath(state: AppStateData | undefined, s: SeriesItem): string {
  const { id, sonarr } = home(state, s);
  const query = new URLSearchParams();
  if (sonarr) {
    query.set('sonarr', sonarr);
  }
  const epMap = state?.config.series?.[String(s.tvdbId)]?.episode_map;
  if (epMap && Object.keys(epMap).length > 0) {
    query.set('tvdb', String(s.tvdbId));
  }
  const qs = query.toString();
  return `/api/series/${String(id)}/episodes${qs ? `?${qs}` : ''}`;
}

const NUMBERING_KEYS = [
  'season_map',
  'season_offset',
  'season_offset_from',
  'episode_offset',
  'episode_map',
] as const;

function hasNum(o: Record<string, unknown> | undefined): boolean {
  if (!o) {
    return false;
  }
  return NUMBERING_KEYS.some((k) => {
    const val = o[k];
    if (!val) {
      return false;
    }
    return typeof val !== 'object' || Object.keys(val).length > 0;
  });
}

export function isManaged(
  config: { managed?: boolean; service?: string; sources?: readonly unknown[] } | undefined,
): boolean {
  return config?.managed ?? Boolean(config?.service || config?.sources?.length);
}

export function held(
  state: AppStateData | undefined,
  s: SeriesItem,
  u: SeriesConfigEntry | undefined = state?.config.series?.[String(s.tvdbId)],
): boolean {
  if (!isManaged(u) || !u?.sonarr_order || (s.order || 'official') === u.sonarr_order) {
    return false;
  }
  return hasNum(u) || (u.sources ?? []).some((src) => hasNum(src));
}

function proper(n: string): string {
  if (!n) {
    return '';
  }
  return n === n.toUpperCase() ? n : n.charAt(0).toLowerCase() + n.slice(1);
}

export function orderName(s: SeriesItem, t: string | undefined): string {
  const key = t ?? 'official';
  const named = s.orders?.[key];
  if (named) {
    return `${proper(named.trim().replace(/\s+order$/i, ''))} order`;
  }
  return key === 'official' ? 'aired order' : `${key} order`;
}

export function unmonitored(s: SeriesItem): boolean {
  return s.monitored === false;
}

export function mux(c: MergedRunCard): boolean {
  return (c.live?.phase ?? '').startsWith('mux');
}

export function running(c: MergedRunCard): boolean {
  return !c.waiting && !c.prompt && c.step === 'downloading' && !mux(c);
}

export function queued(c: MergedRunCard): boolean {
  return Boolean(c.waiting) || c.step === 'queued';
}

export function due(
  state: AppStateData | undefined,
  tvdb: number | string,
  e: { airDateUtc?: string | null },
): boolean {
  return aired(e) && !upcoming(release(state, tvdb, e.airDateUtc));
}

export function later(r: ReleaseInfo): string {
  return `${weekday(r.date)}${thisYear(r.date) ? '' : ` ${String(r.date.getFullYear())}`} · ${r.time}`;
}

export function listed(titles: readonly ProbeTitleEntry[] | undefined): string {
  const list = titles ?? [];
  const nums = [
    ...new Set(
      list
        .map((t) => {
          if (t.page != null) {
            return t.page;
          }
          const match = t.key?.match(/^S(\d+)/);
          return match ? Number(match[1]) : Number.NaN;
        })
        .filter((x) => Number.isFinite(x)),
    ),
  ].sort((a, b) => a - b);
  const last = nums[nums.length - 1];
  const seasons = !nums.length
    ? ''
    : nums.length === 1
      ? `Season ${String(nums[0])}`
      : nums.every((x, i) => i === 0 || x === (nums[i - 1] ?? 0) + 1)
        ? `Seasons ${String(nums[0])}–${String(last)}`
        : `Seasons ${nums.slice(0, -1).join(', ')} and ${String(last)}`;
  return [seasons, plural(list.length, 'episode', 'episodes')].filter(Boolean).join(' · ');
}

export function effectiveOrder<T extends { service: string }>(
  state: AppStateData | undefined,
  list: readonly T[],
  prio?: readonly string[],
): T[] {
  const order = prio ?? state?.config.settings?.service_priority ?? [];
  const rank = (tag: string) => {
    const idx = order.indexOf(tag);
    return idx >= 0 ? idx : order.length;
  };
  return [...list].sort((a, b) => rank(a.service) - rank(b.service));
}

export function numbering(u: SeriesConfigEntry, svc: ServiceNameResolver): string {
  const name = u.service ? svc(u.service) : '';
  const moved = (what: string, n: number | undefined): string[] => {
    const val = n ?? 0;
    return val ? [`${what} moved by ${val > 0 ? '+' : ''}${String(val)}`] : [];
  };
  const hand = Object.keys(u.episode_map ?? {}).length;
  const parts: string[] = [
    ...Object.entries(u.season_map ?? {}).map(
      ([a, b]) => `Sonarr season ${a} is season ${String(b)} on ${name}`,
    ),
    ...moved('Seasons', u.season_offset).map((m) =>
      (u.season_offset_from ?? 1) > 1 ? `${m} from season ${String(u.season_offset_from)}` : m,
    ),
    ...moved('Episodes', u.episode_offset),
    ...(hand > 0 ? [plural(hand, 'episode placed by hand', 'episodes placed by hand')] : []),
  ];
  return parts.join(' · ');
}

export function sonarrPageUrl(state: AppStateData | undefined, s: SeriesItem): string | null {
  const { sonarr } = home(state, s);
  const o = state?.config.settings;
  const raw =
    (sonarr
      ? o?.sonarrs?.find((x) => x.name === sonarr)?.url
      : o?.sonarr_public_url || o?.sonarr_url
    )?.trim() ?? '';
  const url = safeExternalUrl(raw);
  if (!url || !s.titleSlug) {
    return null;
  }
  return `${url.replace(/\/+$/, '')}/series/${encodeURIComponent(s.titleSlug)}`;
}

export function upgradeBatches(ids: readonly number[], upgrades: ReadonlyMap<number, UpgradeCandidate>) {
  const groups = new Map<string, { ids: number[]; service: string; listingId?: string; upgrade: boolean }>();
  for (const id of ids) {
    const item = upgrades.get(id);
    const upgrade = Boolean(item?.decision);
    const service = upgrade ? '' : item?.service ?? '';
    const listingId = upgrade ? undefined : item?.listing_id;
    const key = upgrade ? 'profile' : 'service:' + (listingId ?? service);
    const group = groups.get(key);
    if (group) group.ids.push(id);
    else groups.set(key, { ids: [id], service, ...(listingId ? { listingId } : {}), upgrade });
  }
  return [...groups.values()];
}

export function sameUpgrade(
  a: UpgradeCandidate | null | undefined,
  b: UpgradeCandidate | null | undefined,
): boolean {
  return (
    !b?.running &&
    a?.service === b?.service &&
    a?.listing_id === b?.listing_id &&
    a?.better === b?.better &&
    a?.episodeFileId === b?.episodeFileId
  );
}

export function upgradeLabel(
  up: UpgradeCandidate,
  u: SeriesConfigEntry,
  e: { seasonNumber: number },
  svc: ServiceNameResolver,
): string {
  return upgradeDescription(up, svc, u.season_pages?.[String(e.seasonNumber)]?.service || u.service || '');
}

export function noLadder(state: AppStateData | undefined, s: SeriesItem, u: SeriesConfigEntry): boolean {
  if (!state) {
    return true;
  }
  const { sonarr } = home(state, s);
  const extra = sonarr ? state.config.settings?.sonarrs?.find((x) => x.name === sonarr) : undefined;
  if (extra && !extra.quality_ladder) {
    return true;
  }
  const own: Partial<SeriesConfigEntry> =
    extra?.quality_ladder && extra.quality_ladder !== 'series'
      ? { ladder: extra.quality_ladder }
      : {};
  return Boolean(u.skip_upgrades) || !pages(u).some((p) => ladderOf(state.config, { ...p, ...own }));
}

export function missingQualSeasons(
  probe: ProbeResult | null | undefined,
  eps: readonly SeriesEpisode[] | null | undefined,
  trusty: boolean,
): number[] {
  if (!probe) {
    return [];
  }
  const quals = probe.qualities ?? {};
  const avail = probe.available ?? {};
  const nums = trusty
    ? new Set(
        (eps ?? [])
          .filter((e) => e.seasonNumber > 0 && Object.prototype.hasOwnProperty.call(avail, String(e.id)))
          .map((e) => e.seasonNumber),
      )
    : new Set(
        probe.titles
          .map((t) => t.page ?? Number(t.key?.match(/^S(\d+)/)?.[1]))
          .filter((n): n is number => Number.isFinite(n) && n > 0),
      );
  return [...nums]
    .filter((n) => !Object.prototype.hasOwnProperty.call(quals, String(n)))
    .sort((a, b) => a - b);
}

export function replaceNote(
  listing: SeriesAvailabilityResult,
  list: readonly SeriesEpisode[],
  svc: ServiceNameResolver,
): string {
  const first = list[0];
  const disk = list.length === 1 && first ? fullFile(first.file) : '';
  const options = list.map((ep) =>
    (listing.episodes.get(ep.id)?.services ?? [])
      .map(
        ({ service, resolution, sample }) =>
          `${svc(service)}${resolution ? ` ${resolution}${sample ? ' (season sample)' : ''}` : ''}`,
      )
      .join(' · '),
  );
  const unique = new Set(options);
  const summary =
    unique.size === 1
      ? options[0]
        ? `\n${options[0]}`
        : ''
      : options
          .map((labels, idx) => {
            const ep = list[idx];
            return labels && ep ? `\n${code(ep)} · ${labels}` : '';
          })
          .join('');
  return `${disk ? `\nOn disk: ${disk}` : ''}${summary}`;
}

export function seasonRange(nums: readonly (string | number)[]): string {
  const sorted = [...new Set(nums.map(Number).filter((x) => x > 0))].sort((a, b) => a - b);
  const runs: Array<[number, number]> = [];
  for (const x of sorted) {
    const last = runs[runs.length - 1];
    if (last && x === last[1] + 1) {
      last[1] = x;
    } else {
      runs.push([x, x]);
    }
  }
  return runs.length
    ? `${sorted.length > 1 ? 'Seasons' : 'Season'} ${runs
        .map(([a, b]) => (a === b ? String(a) : `${String(a)}–${String(b)}`))
        .join(', ')}`
    : '';
}

export function bestVideo(
  seasons:
    | Record<
        string,
        | {
            quality?: {
              video?: string | null;
              height?: number | null;
              step?: number | null;
            } | null;
          }
        | undefined
      >
    | undefined,
): string {
  const qs = Object.values(seasons ?? {})
    .map((x) => x?.quality)
    .filter((q): q is { video: string; height?: number | null; step?: number | null } =>
      Boolean(q?.video),
    );
  qs.sort((a, b) => (a.step ?? 999) - (b.step ?? 999) || (b.height ?? 0) - (a.height ?? 0));
  return qualityName(qs[0]?.video);
}

const SRC_OWN = [
  'service',
  'title',
  'service_options',
  'season_map',
  'season_offset',
  'season_offset_from',
  'episode_offset',
  'episode_map',
  'season_pages',
  'programmes',
  'programme_map',
  'fallback_profiles',
  'ladder',
] as const;

export function pickSrc(o: Record<string, unknown> | undefined): SeriesSourceEntry {
  const out: Record<string, unknown> = {};
  if (!o) {
    return { service: '', title: '' };
  }
  for (const key of SRC_OWN) {
    const val = o[key];
    if (
      val != null &&
      val !== '' &&
      val !== false &&
      (typeof val !== 'object' || Object.keys(val).length > 0)
    ) {
      out[key] = structuredClone(val);
    }
  }
  const titleRaw = out['title'];
  return {
    ...out,
    service: typeof out['service'] === 'string' ? out['service'] : '',
    title:
      typeof titleRaw === 'string'
        ? titleRaw
        : typeof titleRaw === 'number'
          ? String(titleRaw)
          : '',
  };
}

export function parseKV(text: string): Record<string, string> {
  const result: Record<string, string> = {};
  for (const rawLine of text.split(/\n/)) {
    const line = rawLine.trim();
    if (!line) {
      continue;
    }
    const idx = line.search(/[:=]/);
    if (idx > 0) {
      result[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
    }
  }
  return result;
}

export function fmtKV(obj: Record<string, unknown> | null | undefined): string {
  return Object.entries(obj ?? {})
    .map(([k, v]) => `${k}: ${typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v)}`)
    .join('\n');
}

/* ---------- Explicit empty option helpers (ported from options.js) ---------- */

export const CLEAR_META: Record<string, [string, string]> = {
  '--range-priority': ['Range Priority', 'DV,HDR10,SDR'],
  '--vcodec-priority': ['Video Codec Priority', 'HEVC,AVC,OTHER'],
  '--acodec-priority': ['Audio Codec Priority', 'ATMOS,EC3,AC3,AAC'],
  '--audio-quality-priority': ['Channel Priority', '7.1,5.1,2.0'],
  '--sub-track-name-template': ['Subtitle Track Template', '{name} [{variant}]'],
  '--sub-file-name-template': ['Subtitle File Template', '{base}.{tag}{flag}'],
};

export function eeLabel(flag: string): string {
  return (
    CLEAR_META[flag]?.[0] ??
    flag
      .slice(2)
      .replace(/-/g, ' ')
      .replace(/\b\w/g, (c) => c.toUpperCase())
  );
}

export function isExplicitEmpty(v: unknown): boolean {
  if (!v || typeof v !== 'object' || Array.isArray(v)) {
    return false;
  }
  const record = v as Record<string, unknown>;
  return record['clear'] === true && Object.keys(record).length === 1;
}

export function explicitEmptySpecs(
  list: readonly ExplicitEmptySpec[] | undefined,
): ExplicitEmptySpec[] {
  return list ? list.filter((s) => Boolean(s.explicit_empty)) : [];
}

export function fmtOpts(
  obj: Record<string, unknown> | null | undefined,
  skip: ReadonlySet<string> | null = null,
): string {
  return Object.entries(obj ?? {})
    .filter(
      ([k, v]) =>
        (!skip || !skip.has(k)) &&
        v !== null &&
        v !== undefined &&
        v !== '' &&
        !isExplicitEmpty(v),
    )
    .map(([k, v]) => (v === true ? k : `${k} ${String(v)}`))
    .join('\n');
}

export function parseOpts(text: string): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const rawLine of text.split(/\n/)) {
    const line = rawLine.trim();
    if (!line) {
      continue;
    }
    const [k = '', ...rest] = line.split(/\s+/);
    const v = rest.join(' ').trim();
    if (k.startsWith('-')) {
      out[k] = v === '' ? true : v;
    }
  }
  return out;
}

export interface ExplicitEmptyState {
  mode: 'inherit' | 'clear' | 'custom';
  val: string;
}

export function eeStateFromOptions(
  obj: Record<string, unknown> | null | undefined,
  specs: readonly ExplicitEmptySpec[],
): Record<string, ExplicitEmptyState> {
  const out: Record<string, ExplicitEmptyState> = {};
  for (const s of specs) {
    const raw = obj?.[s.flag];
    const isList = s.kind === 'list' || s.kind === 'int_list';
    if (
      isExplicitEmpty(raw) ||
      (isList &&
        ((Array.isArray(raw) && raw.length === 0) ||
          (typeof raw === 'string' &&
            raw.trim() !== '' &&
            !raw.split(',').some((x) => x.trim()))))
    ) {
      out[s.flag] = { mode: 'clear', val: '' };
    } else if (
      Array.isArray(raw)
        ? raw.length > 0
        : typeof raw === 'string'
          ? raw.trim() !== ''
          : raw !== undefined && raw !== null && raw !== false
    ) {
      out[s.flag] = {
        mode: 'custom',
        val: Array.isArray(raw) ? raw.join(',') : String(raw),
      };
    } else {
      out[s.flag] = { mode: 'inherit', val: '' };
    }
  }
  return out;
}

export function mergeOpts(
  text: string,
  eeMap: Record<string, ExplicitEmptyState>,
  specs: readonly ExplicitEmptySpec[],
  onInvalid: (message: string, flag?: string) => void,
): Record<string, unknown> {
  const parsed = parseOpts(text);
  for (const s of specs) {
    if (Object.prototype.hasOwnProperty.call(parsed, s.flag)) {
      onInvalid(`Use the ${eeLabel(s.flag)} control instead of typing ${s.flag} here`);
    }
    const st = eeMap[s.flag];
    if (!st || st.mode === 'inherit') {
      continue;
    }
    if (st.mode === 'clear') {
      parsed[s.flag] = { clear: true };
    } else {
      const v = st.val.trim();
      const emptyList =
        (s.kind === 'list' || s.kind === 'int_list') && !v.split(',').some((x) => x.trim());
      if (!v || emptyList) {
        onInvalid(`${eeLabel(s.flag)} needs a value, or choose Clear (empty)`, s.flag);
      } else {
        parsed[s.flag] = v;
      }
    }
  }
  return parsed;
}

/* ---------- Range parser, compact span formatter, track-to-flag translator (ported from tracks.js) ---------- */

export function cmpPos(aS: number, aE: number, bS: number, bE: number): number {
  return aS - bS || aE - bE;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function matchRangeToken(
  body: string,
): ((e: { seasonNumber: number; episodeNumber: number }) => boolean) | null {
  if (/^(?:all|\*)$/i.test(body)) {
    return () => true;
  }
  let m = /^S(\d+)E(\d+)\s*[-–]\s*S(\d+)E(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const e1 = Number(m[2]);
    const s2 = Number(m[3]);
    const e2 = Number(m[4]);
    const rev = cmpPos(s1, e1, s2, e2) > 0;
    const [aS, aE, bS, bE] = rev ? [s2, e2, s1, e1] : [s1, e1, s2, e2];
    return (e) =>
      cmpPos(e.seasonNumber, e.episodeNumber, aS, aE) >= 0 &&
      cmpPos(e.seasonNumber, e.episodeNumber, bS, bE) <= 0;
  }
  m = /^S(\d+)E(\d+)\s*[-–]\s*E?(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const e1 = Number(m[2]);
    const e2 = Number(m[3]);
    const lo = Math.min(e1, e2);
    const hi = Math.max(e1, e2);
    return (e) => e.seasonNumber === s1 && e.episodeNumber >= lo && e.episodeNumber <= hi;
  }
  m = /^S(\d+)E(\d+)\s*[-–]$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const e1 = Number(m[2]);
    return (e) => cmpPos(e.seasonNumber, e.episodeNumber, s1, e1) >= 0;
  }
  m = /^S(\d+)E(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const e1 = Number(m[2]);
    return (e) => e.seasonNumber === s1 && e.episodeNumber === e1;
  }
  m = /^S(\d+)\s*[-–]\s*S?(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const s2 = Number(m[2]);
    const lo = Math.min(s1, s2);
    const hi = Math.max(s1, s2);
    return (e) => e.seasonNumber >= lo && e.seasonNumber <= hi;
  }
  m = /^S(\d+)\s*[-–]$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    return (e) => e.seasonNumber >= s1;
  }
  m = /^S(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    return (e) => e.seasonNumber === s1;
  }
  m = /^E(\d+)\s*[-–]\s*E?(\d+)$/i.exec(body);
  if (m) {
    const e1 = Number(m[1]);
    const e2 = Number(m[2]);
    const lo = Math.min(e1, e2);
    const hi = Math.max(e1, e2);
    return (e) => e.episodeNumber >= lo && e.episodeNumber <= hi;
  }
  m = /^E(\d+)\s*[-–]$/i.exec(body);
  if (m) {
    const e1 = Number(m[1]);
    return (e) => e.episodeNumber >= e1;
  }
  m = /^E(\d+)$/i.exec(body);
  if (m) {
    const e1 = Number(m[1]);
    return (e) => e.episodeNumber === e1;
  }
  return null;
}

export function parseRangeExpr(
  text: string,
  selectableEps: readonly SeriesEpisode[],
): Set<number> | null {
  const raw = text.trim();
  if (!raw) {
    return null;
  }
  const parts = raw.split(',').map((p) => p.trim());
  if (parts.some((p) => !p)) {
    return null;
  }
  const tokens: Array<{
    exclude: boolean;
    match: (e: { seasonNumber: number; episodeNumber: number }) => boolean;
  }> = [];
  for (const part of parts) {
    const exclude = /^[-!]/.test(part);
    const body = (exclude ? part.slice(1) : part).trim();
    const match = body ? matchRangeToken(body) : null;
    if (!match) {
      return null;
    }
    tokens.push({ exclude, match });
  }
  const inc = tokens.filter((t) => !t.exclude);
  const exc = tokens.filter((t) => t.exclude);
  const res = inc.length ? new Set<number>() : new Set(selectableEps.map((e) => e.id));
  for (const { match } of inc) {
    for (const e of selectableEps) {
      if (match(e)) {
        res.add(e.id);
      }
    }
  }
  for (const { match } of exc) {
    for (const e of selectableEps) {
      if (match(e)) {
        res.delete(e.id);
      }
    }
  }
  return res;
}

export function formatEpisodeSpans(selectedEps: readonly SeriesEpisode[]): string {
  if (!selectedEps.length) {
    return '';
  }
  const sorted = [...selectedEps].sort((a, b) =>
    cmpPos(a.seasonNumber, a.episodeNumber, b.seasonNumber, b.episodeNumber),
  );
  const runs: Array<{ s: number; start: number; end: number }> = [];
  for (const e of sorted) {
    const cur = runs[runs.length - 1];
    if (cur && cur.s === e.seasonNumber && e.episodeNumber === cur.end) {
      continue;
    }
    if (cur && cur.s === e.seasonNumber && e.episodeNumber === cur.end + 1) {
      cur.end = e.episodeNumber;
    } else {
      runs.push({ s: e.seasonNumber, start: e.episodeNumber, end: e.episodeNumber });
    }
  }
  const spans = runs.map((r) =>
    r.start === r.end
      ? `S${pad2(r.s)}E${pad2(r.start)}`
      : `S${pad2(r.s)}E${pad2(r.start)}–E${pad2(r.end)}`,
  );
  return spans.length <= 4
    ? spans.join(', ')
    : `${spans.slice(0, 4).join(', ')} … +${String(spans.length - 4)} more`;
}

export interface TrackSelection {
  video: string | null;
  audio: Set<string>;
  subtitles: Set<string>;
  chapters: boolean;
}

export function buildTrackOptions(
  sel: TrackSelection,
  data: SeasonTrackData | null,
  { bulk = false }: { bulk?: boolean } = {},
): Record<string, unknown> {
  const opts: Record<string, unknown> = {};
  const videos = data?.video ?? [];
  const audios = data?.audio ?? [];
  const subs = data?.subtitles ?? [];

  if (!sel.video) {
    opts['--no-video'] = true;
  } else {
    const v = videos.find((t) => t.id === sel.video);
    if (v) {
      const normH = (t: typeof v) => (bulk ? t.eq_height || t.height || 0 : t.height || t.eq_height || 0);
      const qH = normH(v);
      if (qH > 0) {
        opts['--quality'] = String(qH);
      }
      if (v.codec) {
        opts['--vcodec'] = v.codec;
      }
      const defaults = data?.defaults;
      const isHybrid = Boolean(defaults && sel.video === defaults.video && defaults.video_range === 'HYBRID');
      if (isHybrid) {
        opts['--range'] = 'HYBRID';
      } else if (v.range) {
        opts['--range'] = v.range === 'HDR10P' ? 'HDR10+' : v.range;
      }
      const peers = videos.filter(
        (t) =>
          normH(t) === qH &&
          (t.codec || '') === (v.codec || '') &&
          (t.range || '') === (v.range || ''),
      );
      const vBitrate = v.bitrate ?? 0;
      if (isHybrid) {
        const hybridMax = Number(defaults?.video_max_kbps) || 0;
        if (hybridMax > 0) {
          opts['--vbitrate-range'] = `0-${String(Math.round(hybridMax))}`;
        } else if (vBitrate > 0 && peers.some((p) => (p.bitrate ?? 0) > vBitrate)) {
          const isDv = (v.range ?? '').toUpperCase() === 'DV';
          const hdrSet = new Set(['HDR10', 'HDR10P', 'HDR10+', 'HLG']);
          const comps = videos.filter(
            (t) =>
              normH(t) === qH &&
              (t.codec || '') === (v.codec || '') &&
              (isDv
                ? hdrSet.has((t.range ?? '').toUpperCase())
                : (t.range ?? '').toUpperCase() === 'DV'),
          );
          const compBrs = comps.map((t) => Number(t.bitrate) || 0).filter((b) => b > 0);
          let cap = Math.ceil(vBitrate * 1.05);
          if (compBrs.length && !compBrs.some((b) => b <= cap)) {
            cap = Math.ceil(Math.min(...compBrs) * 1.05);
          }
          if (peers.some((p) => (p.bitrate ?? 0) > cap)) {
            opts['--vbitrate-range'] = `0-${String(cap)}`;
          }
        }
      } else if (vBitrate > 0 && peers.some((p) => (p.bitrate ?? 0) > vBitrate)) {
        if (bulk) {
          opts['--vbitrate-range'] = `0-${String(Math.ceil(vBitrate * 1.05))}`;
        } else {
          opts['--vbitrate'] = Math.round(vBitrate);
        }
      }
    }
  }

  const pickedAudio = audios.filter((t) => sel.audio.has(t.id));
  if (!pickedAudio.length) {
    opts['--no-audio'] = true;
  } else {
    const langs = [...new Set(pickedAudio.map((t) => t.language).filter((l): l is string => Boolean(l)))];
    if (langs.length) {
      opts['--a-lang'] = langs.join(',');
    }
    const descCount = pickedAudio.filter((t) => t.descriptive).length;
    if (descCount === pickedAudio.length) {
      opts['--audio-description-only'] = true;
    } else if (descCount > 0) {
      opts['--audio-description'] = true;
    }
    const langSet = new Set(langs);
    const langPool = langSet.size ? audios.filter((t) => t.language && langSet.has(t.language)) : audios;
    if (langPool.some((t) => t.atmos) && !pickedAudio.some((t) => t.atmos)) {
      opts['--noatmos'] = true;
    }
    const pickedCodecs = [
      ...new Set(pickedAudio.map((t) => t.codec).filter((c): c is string => Boolean(c))),
    ];
    const poolCodecs = new Set(langPool.map((t) => t.codec).filter(Boolean));
    if (pickedCodecs.length > 1) {
      opts['--acodec'] = pickedCodecs.join(',');
    } else if (pickedCodecs.length === 1 && poolCodecs.size > 1 && pickedCodecs[0]) {
      opts['--acodec'] = pickedCodecs[0];
    }
    const pickedCh = [
      ...new Set(pickedAudio.map((t) => (t.channels ?? '').trim()).filter(Boolean)),
    ];
    const poolCh = new Set(langPool.map((t) => (t.channels ?? '').trim()).filter(Boolean));
    if (
      pickedCh.length === 1 &&
      poolCh.size > 1 &&
      pickedCh[0] &&
      /^\d+(?:\.\d+)?$/.test(pickedCh[0])
    ) {
      const chNum = Number(pickedCh[0]);
      if (Number.isFinite(chNum) && chNum > 0) {
        opts['--channels'] = chNum;
      }
    }
    const pickedBrs = [...new Set(pickedAudio.map((t) => Number(t.bitrate) || 0))];
    const singleBr = pickedBrs[0];
    if (pickedBrs.length === 1 && singleBr !== undefined && singleBr > 0) {
      const hasHigherPeer = pickedAudio.some((t) =>
        audios.some(
          (p) =>
            (p.language || '') === (t.language || '') &&
            (p.codec || '') === (t.codec || '') &&
            (p.channels ?? '').trim() === (t.channels ?? '').trim() &&
            Boolean(p.atmos) === Boolean(t.atmos) &&
            Boolean(p.descriptive) === Boolean(t.descriptive) &&
            (Number(p.bitrate) || 0) > singleBr,
        ),
      );
      if (hasHigherPeer) {
        if (bulk) {
          opts['--abitrate-range'] = `0-${String(Math.ceil(singleBr * 1.05))}`;
        } else {
          opts['--abitrate'] = Math.round(singleBr);
        }
      }
    }
  }

  const pickedSubs = subs.filter((t) => sel.subtitles.has(t.id));
  if (!pickedSubs.length) {
    opts['--no-subs'] = true;
  } else {
    const forced = pickedSubs.filter((t) => t.forced);
    const nonForced = pickedSubs.filter((t) => !t.forced);
    const fLangs = [
      ...new Set(forced.map((t) => t.language).filter((l): l is string => Boolean(l))),
    ];
    const nfLangs = [
      ...new Set(nonForced.map((t) => t.language).filter((l): l is string => Boolean(l))),
    ];
    if (!nonForced.length) {
      opts['--forced-subs-only'] = true;
      if (fLangs.length) {
        opts['--forced-s-lang'] = fLangs.join(',');
      }
    } else {
      if (nfLangs.length) {
        opts['--s-lang'] = nfLangs.join(',');
      }
      if (forced.length) {
        opts['--forced-subs'] = true;
        const same = fLangs.length === nfLangs.length && fLangs.every((l) => nfLangs.includes(l));
        if (fLangs.length && !same) {
          opts['--forced-s-lang'] = fLangs.join(',');
        }
      }
      const nfSet = new Set(nfLangs);
      const nfPool = subs.filter((t) => !t.forced && (!nfSet.size || (t.language && nfSet.has(t.language))));
      if (nfPool.some((t) => t.sdh || t.cc) && nfPool.some((t) => !t.sdh && !t.cc)) {
        const pickedSdh = nonForced.some((t) => t.sdh || t.cc);
        const pickedPlain = nonForced.some((t) => !t.sdh && !t.cc);
        if (pickedSdh && !pickedPlain) {
          opts['--sdh-mode'] = 'instead';
        } else if (!pickedSdh && pickedPlain) {
          opts['--sdh-mode'] = 'off';
        } else if (pickedSdh && pickedPlain) {
          opts['--sdh-mode'] = 'in_addition';
        }
      }
    }
  }

  if ((data?.chapters ?? []).length > 0 && !sel.chapters) {
    opts['--no-chapters'] = true;
  }

  return opts;
}
