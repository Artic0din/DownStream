import { Button } from './journeys/Board';
import { useState, type ReactNode } from 'react';
import { codecName } from './codecs';
import { SafeImage } from './SafeImage';

export type ServiceNameResolver = (tag: string) => string;

const SERVICE_TAG_RE = /^[A-Z0-9_-]{1,32}$/;

export interface QualityEstimate {
  score?: number | null;
}

export interface QualitySample {
  video?: string | null;
  audio?: string | null;
  height?: number | null;
  episode?: string | null;
  estimate?: QualityEstimate | null;
  service?: string | null;
  by_service?: Record<string, QualitySample> | null;
}

export interface EpisodeFileInfo {
  height?: number | null;
  video?: string | null;
  videoBitrate?: number | null;
  averageBitrate?: number | null;
  track?: { range?: string | null } | null;
  audio?: string | null;
  channels?: string | null;
  audioLanguages?: string[] | null;
  subtitles?: string[] | null;
  size?: number | null;
  releaseGroup?: string | null;
}

export interface UpgradeCandidate {
  listing_id?: string;
  episodeId?: number;
  episodeFileId?: number | null;
  service?: string | null;
  display_service?: string | null;
  upgrade_reason?: string | null;
  better?: string | null;
  file?: string | null;
  group?: string | null;
  fileStep?: number | null;
  betterStep?: number | null;
  running?: boolean;
  decision?: {
    listing_id?: string;
    comparison: {
      reason: string;
      gain: number | null;
    };
  } | null;
}

export interface SeriesSourceConfig {
  service_options?: Record<string, unknown>;
  season_map?: Record<string, number | string>;
  season_offset?: number;
  season_offset_from?: number;
  episode_map?: Record<string, string>;
  episode_offset?: number;
  service?: string | null;
  title?: string | number | null;
  sources?: SeriesSourceConfig[] | null;
  season_pages?: Record<string | number, { service?: string | null; url?: string | null } | undefined> | null;
}

export interface AvailabilityEpisode {
  episodeNumber?: number;
  id: number;
  seasonNumber: number;
  title?: string | null;
  hasFile?: boolean;
  episodeFileId?: number | null;
}

export interface ProbeMatch {
  service?: string | null;
  source?: string | null;
  match?: string | null;
  same?: boolean;
}

export interface ProbeListing {
  service?: string | null;
  title?: string | null;
  error?: string | null;
  untrusted?: boolean;
  number_conflicts?: number[] | null;
  pages?: Record<string | number, { count?: number; error?: string | null } | undefined> | null;
  available?: Record<string | number, ProbeMatch | undefined> | null;
  sources?: Record<string, ProbeListing> | null;
  elsewhere?: Record<
    string | number,
    { service?: string | null; episode_titles?: Record<string, string[] | undefined> | null } | undefined
  > | null;
  qualities?: Record<string | number, QualitySample | undefined> | null;
}

export interface CachedAvailabilityService {
  listing_id?: string;
  url?: string | null;
  excluded?: boolean;
  catalog?: string;
  status?: string | null;
  service: string;
  display_service?: string | null;
  seasons?: Record<
    string | number,
    {
      episode_titles?: string[] | null;
      access?: Record<string, string>;
      verified?: Record<string, string>;
      quality?: QualitySample | null;
      sample_episode?: string | null;
    } | undefined
  > | null;
}

export interface CachedAvailability {
  services?: CachedAvailabilityService[] | null;
  configured_winners?: Record<
    string | number,
    { service?: string | null; display_service?: string | null } | undefined
  > | null;
}

export interface SeasonAvailability {
  services: Set<string>;
  samples: Map<string, QualitySample>;
  byEpisodeId: Map<number, Set<string>>;
  winner?: string | undefined;
}

export interface EpisodeOffer {
  service: string;
  change: string | false | undefined;
  resolution: string;
  sample: QualitySample | null | undefined;
}

export interface EpisodeAvailability {
  services: EpisodeOffer[];
  upgrade: UpgradeCandidate | null;
}

export interface SeriesAvailabilityResult {
  services: Set<string>;
  seasons: Map<number, SeasonAvailability>;
  episodes: Map<number, EpisodeAvailability>;
}

const identityServiceName: ServiceNameResolver = (tag) => tag;

export function offerDisplayService(offer: CachedAvailabilityService) {
  if (offer.service === 'ATVP' && offer.catalog === 'itunes') return 'ITUNES';
  return offer.display_service || offer.service;
}

export function upgradeOffer(
  upgrade: UpgradeCandidate | null,
  offers: readonly CachedAvailabilityService[],
  fallbackService = '',
) {
  if (!upgrade) return;
  const listing = upgrade.listing_id || upgrade.decision?.listing_id;
  const service = upgrade.display_service || upgrade.service || fallbackService;
  const matches = offers.filter((offer) => {
    const display = offerDisplayService(offer);
    if (upgrade.service && upgrade.service !== offer.service && upgrade.service !== display) return false;
    if (listing) return offer.listing_id === listing;
    // Older single-source upgrades can omit the service. Never guess between listings.
    return !service || display === service;
  });
  return matches.length === 1 ? matches[0] : undefined;
}

function pageTag(source: SeriesSourceConfig, n: string | number): string {
  return source.season_pages?.[n]?.service || source.service || '';
}

export function qualityName(text: string | null | undefined = ''): string {
  return codecName(text)
    .replace(/\bDV\b/g, 'Dolby Vision')
    .replace(/\bHDR10P\b/g, 'HDR10+');
}

export function fullFile(f: EpisodeFileInfo | null | undefined): string {
  if (!f) {
    return '';
  }
  const br = f.videoBitrate || f.averageBitrate;
  return [
    f.height ? `${String(f.height)}p` : '',
    qualityName(f.video),
    f.track?.range && f.track.range !== 'SDR' ? qualityName(f.track.range) : '',
    br ? `${(br / 1e6).toFixed(1)} Mbps` : '',
    qualityName([f.audio, f.channels].filter(Boolean).join(' ')),
    f.audioLanguages?.join('/') ?? '',
    f.subtitles?.length ? `Subs: ${f.subtitles.slice(0, 3).join('/')}` : '',
    f.size ? `${(f.size / 1e9).toFixed(1)} GB` : '',
    f.releaseGroup ?? '',
  ]
    .filter(Boolean)
    .join(' · ');
}

function qualityText(q: QualitySample | null | undefined): string {
  if (!q) {
    return '';
  }
  return qualityName(
    [q.video || (q.height ? `${String(q.height)}p` : ''), q.audio]
      .filter(Boolean)
      .join(' · '),
  );
}

export function resolutionOf(text: string | null | undefined): string | undefined {
  return text?.match(/\b\d+p\b/i)?.[0];
}

function upgradeChange(up: UpgradeCandidate): string {
  if (up.decision) {
    const gain = up.decision.comparison.gain;
    return `${up.decision.comparison.reason} · +${String(gain ?? 0)} points`;
  }
  if (up.upgrade_reason === 'service') {
    return 'Preferred service';
  }
  const next = resolutionOf(up.better);
  const before = resolutionOf(up.file);
  if (next && (!before || parseInt(next, 10) > parseInt(before, 10))) {
    return `Upgrade to ${next}`;
  }
  if (next && next !== before) {
    return `Switch to ${next}`;
  }
  const current = qualityName(up.file).split(' from ')[0] ?? '';
  const extras =
    qualityName(up.better).match(/Dolby Vision|HDR10\+?|HLG|Atmos|H\.26[45]|AV1/g) ?? [];
  let extra: string | undefined;
  for (let i = extras.length - 1; i >= 0; i -= 1) {
    const candidate = extras[i];
    if (candidate && !current.includes(candidate)) {
      extra = candidate;
      break;
    }
  }
  if (extra) {
    return `Upgrade to ${extra}`;
  }
  return up.group && up.fileStep === up.betterStep ? 'Preferred release' : 'Preferred quality';
}

export function upgradeDescription(
  up: UpgradeCandidate,
  resolveServiceName: ServiceNameResolver = identityServiceName,
  fallback = '',
): string {
  const tag = up.display_service || up.service || fallback;
  const name = tag ? resolveServiceName(tag) : '';
  if (up.upgrade_reason === 'service' && name) {
    return `Switch to ${name}`;
  }
  return upgradeChange(up) + (name ? ` on ${name}` : '');
}

function sampleHeight(q: QualitySample | null | undefined): number {
  const match = q?.video?.match(/\b(\d+)p\b/i);
  return Number(match?.[1] || q?.height || 0);
}

function uniqueTitles<T>(values: readonly T[], titleOf: (value: T) => string | null | undefined): Map<string, T | null> {
  const names = new Map<string, T | null>();
  for (const value of values) {
    const key = titleOf(value)?.trim().toLowerCase();
    if (key) {
      names.set(key, names.has(key) ? null : value);
    }
  }
  return names;
}

export function seriesAvailability(
  u: SeriesSourceConfig,
  eps: readonly AvailabilityEpisode[] | null | undefined,
  probe: ProbeListing | null | undefined,
  cached: CachedAvailability | null | undefined,
  upgrades: readonly UpgradeCandidate[] = [],
): SeriesAvailabilityResult {
  const services = new Set<string>();
  const seasons = new Map<number, SeasonAvailability>();
  const episodes = new Map<number, EpisodeAvailability>();
  const catalogEps = new Map<string, Set<number>>();
  const found = (cached?.services ?? []).filter((r) => r.status === 'found' && !r.excluded);

  const excluded = new Set(
    (cached?.services ?? []).filter(row => row.excluded)
      .flatMap(row => [row.service, row.display_service || row.service]),
  );
  const hasEpisodeAccess = found.some(row =>
    Object.values(row.seasons ?? {}).some(season => season?.access && Object.keys(season.access).length > 0),
  );

  const catalogs = (tag: string, n: number, epId?: number): string[] => {
    const rows = found.filter((r) => r.service === tag);
    const seasonRows = rows.filter((r) => Boolean(r.seasons?.[n]));
    const picked = seasonRows.length ? seasonRows : rows.length === 1 ? rows : [];
    const tags = picked.map((r) => r.display_service || tag);
    const matched =
      epId !== undefined && seasonRows.length > 1
        ? tags.filter((t) => {
            const set = catalogEps.get(`${String(n)}:${t}`);
            return !set || set.has(epId);
          })
        : [];
    if (matched.length) {
      return matched;
    }
    return tags.length ? tags : [tag];
  };

  const configs: SeriesSourceConfig[] = u.sources?.length ? u.sources : [u];
  const sources = Object.entries(probe?.sources ?? {}).map(([key, listing]) => {
    const tag = listing.service || key.split(':')[0] || '';
    const config =
      configs.find(
        (x) => x.service === tag && (!listing.title || String(x.title ?? '') === listing.title),
      ) ?? { service: tag };
    return { config, listing };
  });

  const getSeason = (n: number): SeasonAvailability => {
    const existing = seasons.get(n);
    if (existing) {
      return existing;
    }
    const created: SeasonAvailability = {
      services: new Set<string>(),
      samples: new Map<string, QualitySample>(),
      byEpisodeId: new Map<number, Set<string>>(),
    };
    seasons.set(n, created);
    return created;
  };

  const localTitles = new Map<number, Map<string, AvailabilityEpisode | null>>();
  const matchEpisodes = (
    n: number,
    titles: readonly string[] | null | undefined,
  ): AvailabilityEpisode[] => {
    if (!titles?.length) {
      return [];
    }
    if (!localTitles.has(n)) {
      localTitles.set(
        n,
        uniqueTitles(
          (eps ?? []).filter((e) => e.seasonNumber === n),
          (e) => e.title,
        ),
      );
    }
    const byKey = localTitles.get(n);
    const matched: AvailabilityEpisode[] = [];
    for (const [key, title] of uniqueTitles(titles, (t) => t)) {
      if (!title) {
        continue;
      }
      const ep = byKey?.get(key);
      if (ep) {
        matched.push(ep);
      }
    }
    return matched;
  };

  const addSeason = (
    n: number,
    tag: string,
    sample?: QualitySample | null,
    titles?: readonly string[] | null,
  ): void => {
    if (!tag) {
      return;
    }
    const entry = getSeason(n);
    services.add(tag);
    entry.services.add(tag);
    if (sample && qualityText(sample)) {
      entry.samples.set(tag, sample);
    }
    for (const ep of matchEpisodes(n, titles)) {
      let epSet = entry.byEpisodeId.get(ep.id);
      if (!epSet) {
        epSet = new Set<string>();
        entry.byEpisodeId.set(ep.id, epSet);
      }
      epSet.add(tag);
    }
  };

  const addSource = (
    n: number,
    tag: string,
    sample?: QualitySample | null,
    titles?: readonly string[] | null,
  ): void => {
    if (!tag) {
      return;
    }
    const list = catalogs(tag, n);
    const one = list.length === 1;
    for (const d of list) {
      addSeason(
        n,
        d,
        sample && (one || !getSeason(n).samples.has(d)) ? sample : null,
        one ? titles : null,
      );
    }
  };

  const failed = (
    listing: ProbeListing | null | undefined,
    config: SeriesSourceConfig,
    n: string | number,
  ): boolean =>
    Boolean(
      listing?.error ||
        listing?.pages?.[n]?.error ||
        (config.season_pages?.[n]?.url &&
          !Object.prototype.hasOwnProperty.call(listing?.pages?.[n] ?? {}, 'count')),
    );

  const attached: Array<{ config: SeriesSourceConfig; listing: ProbeListing | null | undefined }> =
    sources.length ? sources : configs.map((config) => ({ config, listing: probe }));

  const seasonBySonarrId = new Map<string, number>(
    (eps ?? []).map((e) => [String(e.id), e.seasonNumber]),
  );
  const confirmed = (match: ProbeMatch | undefined): boolean =>
    Boolean(match?.service && (match.match !== 'title' || match.same));
  const accepts = (
    listing: ProbeListing | null | undefined,
    config: SeriesSourceConfig,
    n: number,
    id: string | number,
    match: ProbeMatch | undefined,
  ): boolean =>
    !listing?.number_conflicts?.includes(Number(id)) &&
    (!listing?.untrusted || Boolean(config.season_pages?.[n]?.url) || confirmed(match));

  const listed = new Map<ProbeListing | null | undefined, Map<SeriesSourceConfig, Set<number>>>();
  const listsSeason = (
    listing: ProbeListing | null | undefined,
    config: SeriesSourceConfig,
    n: number,
  ): boolean => {
    if (failed(listing, config, n)) {
      return false;
    }
    if ((listing?.pages?.[n]?.count ?? 0) > 0 || (!listing?.untrusted && (!listing?.available || !eps))) {
      return true;
    }
    let byConfig = listed.get(listing);
    if (!byConfig) {
      byConfig = new Map<SeriesSourceConfig, Set<number>>();
      listed.set(listing, byConfig);
    }
    let seasonSet = byConfig.get(config);
    if (!seasonSet) {
      seasonSet = new Set<number>();
      for (const [id, match] of Object.entries(listing.available ?? {})) {
        const sNum = seasonBySonarrId.get(id);
        if (sNum !== undefined && accepts(listing, config, sNum, id, match)) {
          seasonSet.add(sNum);
        }
      }
      byConfig.set(config, seasonSet);
    }
    return seasonSet.has(n);
  };

  for (const { config, listing } of attached) {
    for (const [key, page] of Object.entries(listing?.pages ?? {})) {
      if ((page?.count ?? 0) > 0 && !failed(listing, config, key)) {
        addSource(Number(key), pageTag(config, key));
      }
    }
  }

  for (const row of found) {
    const display = row.display_service || row.service;
    const seasonEntries = Object.entries(row.seasons ?? {});
    if (!seasonEntries.length) {
      services.add(display);
    }
    for (const [key, info] of seasonEntries) {
      if (!info) {
        continue;
      }
      const n = Number(key);
      const tag = row.service;
      const matching = attached.filter(
        (x) => x.config.service === tag || pageTag(x.config, n) === tag,
      );
      if (
        matching.length &&
        !matching.some((x) => listsSeason(x.listing, x.config, n) && pageTag(x.config, n) === tag)
      ) {
        continue;
      }
      if (info.episode_titles?.length) {
        catalogEps.set(
          `${String(n)}:${display}`,
          new Set(matchEpisodes(n, info.episode_titles).map((ep) => ep.id)),
        );
      }
      const titles =
        matching.length || configs.some((x) => x.service === tag) ? null : info.episode_titles;
      addSeason(
        n,
        display,
        info.quality ? { ...info.quality, episode: info.sample_episode ?? null } : null,
        titles,
      );
    }
  }

  for (const [key, other] of Object.entries(probe?.elsewhere ?? {})) {
    if (!other) {
      continue;
    }
    if (other.service) {
      addSource(Number(key), other.service);
    }
    for (const [tag, titles] of Object.entries(other.episode_titles ?? {})) {
      addSource(Number(key), tag, null, titles);
    }
  }

  for (const [key, q] of Object.entries(probe?.qualities ?? {})) {
    if (!q) {
      continue;
    }
    const n = Number(key);
    const winner = q.service || pageTag(u, n);
    const samples: Record<string, QualitySample> = qualityText(q)
      ? { [winner]: q, ...(q.by_service ?? {}) }
      : { ...(q.by_service ?? {}) };
    for (const [tag, sample] of Object.entries(samples)) {
      const matching = sources.filter((x) => x.config.service === tag);
      if (matching.length) {
        for (const { config, listing } of matching) {
          if (listsSeason(listing, config, n)) {
            addSource(n, pageTag(config, n), sample);
          }
        }
      } else if (listsSeason(probe, u, n)) {
        addSource(n, tag, sample);
      }
    }
  }

  const byId = new Map<number, UpgradeCandidate>();
  for (const item of upgrades) {
    if (item.episodeId !== undefined) {
      byId.set(item.episodeId, item);
    }
  }

  for (const e of eps ?? []) {
    const n = e.seasonNumber;
    const entry = getSeason(n);
    const offers = new Map<string, EpisodeOffer>();
    const item = byId.get(e.id);
    const upgrade =
      e.hasFile &&
      item &&
      (!item.episodeFileId || !e.episodeFileId || e.episodeFileId === item.episodeFileId)
        ? item
        : null;

    const addOffer = (
      service: string,
      confirmedSample?: QualitySample | null,
      change?: string | false,
    ): void => {
      if (excluded.has(service)) return;
      addSeason(n, service);
      const sample = entry.samples.get(service);
      const res = Math.max(sampleHeight(confirmedSample), sampleHeight(sample));
      offers.set(service, {
        service,
        change,
        resolution: res ? `${String(res)}p` : '',
        sample:
          confirmedSample && sampleHeight(confirmedSample) >= sampleHeight(sample) ? null : sample,
      });
    };

    const add = (tag: string): void => {
      if (!tag) {
        return;
      }
      for (const service of catalogs(tag, n, e.id)) {
        addOffer(service);
      }
    };

    const addSonarrMatch = (
      listing: ProbeListing | null | undefined,
      config: SeriesSourceConfig,
      match: ProbeMatch | undefined = listing?.available?.[e.id],
    ): void => {
      if (!failed(listing, config, n) && accepts(listing, config, n, e.id, match)) {
        add(pageTag(config, n));
      }
    };

    const matches = sources.filter((x) => Boolean(x.listing.available?.[e.id]));
    for (const { listing, config } of matches) {
      addSonarrMatch(listing, config);
    }

    const merged = probe?.available?.[e.id];
    const mergedTag = merged?.source || u.service || '';
    if (
      merged &&
      (!matches.length ||
        (merged.source && !matches.some((x) => x.config.service === mergedTag)))
    ) {
      const matching = sources.filter((x) => x.config.service === mergedTag);
      if (!matching.length) {
        addSonarrMatch(
          probe,
          configs.find((x) => x.service === mergedTag) ?? { service: mergedTag },
        );
      } else if (matching.length === 1 && matching[0] && accepts(probe, u, n, e.id, merged)) {
        addSonarrMatch(matching[0].listing, matching[0].config, merged);
      }
    }

    for (const tag of entry.byEpisodeId.get(e.id) ?? []) {
      addOffer(tag);
    }

    const target = upgradeOffer(upgrade, found, pageTag(u, n));
    // New listings identify exact episode numbers. A season sample or title match
    // cannot supply an episode that was never listed, including on a sibling catalog.
    if (e.episodeNumber !== undefined && hasEpisodeAccess) {
      offers.clear();
      for (const row of found) {
        const source = configs.find(c => c.service === row.service && String(c.title) === row.url &&
          (c.service_options?.['--catalog'] ?? (row.service === 'ATVP' ? 'subscription' : '')) === (row.catalog ?? ''));
        const pad = (value: number) => String(value).padStart(2, '0');
        const mapped: string | undefined = source?.episode_map?.['S' + pad(n) + 'E' + pad(e.episodeNumber)];
        const season = Number(source?.season_map?.[n] ?? (n + (n >= (source?.season_offset_from ?? 1) ? source?.season_offset ?? 0 : 0)));
        const code = mapped ?? ('S' + pad(season) + 'E' + pad(e.episodeNumber + (source?.episode_offset ?? 0)));
        const info = row.seasons?.[Number(code.slice(1, code.indexOf('E')))];
        if (info?.access?.[code] !== 'eligible') continue;
        const service = offerDisplayService(row);
        const video = info.verified?.[code];
        const change = row === target && upgrade && !upgrade.running ? upgradeChange(upgrade) : undefined;
        offers.set(service, { service, change, resolution: video?.match(/^[0-9]+p/)?.[0] ?? '', sample: null });
      }
    } else if (upgrade) {
      const legacy = upgrade.display_service || upgrade.service || pageTag(u, n);
      const uncached = !upgrade.listing_id && !upgrade.decision?.listing_id &&
        !found.some((row) => row.service === legacy || offerDisplayService(row) === legacy);
      const tag = target ? offerDisplayService(target) : uncached && legacy;
      if (tag) addOffer(tag, { video: upgrade.better ?? null }, !upgrade.running && upgradeChange(upgrade));
    }

    episodes.set(e.id, { services: [...offers.values()], upgrade });
  }

  for (const [n, entry] of seasons) {
    const w = cached?.configured_winners?.[n];
    const preferredTag =
      probe?.qualities?.[n]?.service || w?.display_service || w?.service || pageTag(u, n);
    const [winner] = preferredTag ? catalogs(preferredTag, n) : [];
    if (winner && entry.samples.has(winner)) {
      entry.winner = winner;
    } else {
      const best = [...entry.samples.entries()].sort(
        (a, b) => sampleHeight(b[1]) - sampleHeight(a[1]),
      )[0];
      entry.winner = best?.[0];
    }
  }

  return { services, seasons, episodes };
}

export interface ServiceLogoProps {
  tag: string;
  resolveServiceName?: ServiceNameResolver;
  description?: string;
  decorative?: boolean;
}

export function ServiceLogo({
  tag,
  resolveServiceName = identityServiceName,
  description = '',
  decorative = false,
}: ServiceLogoProps) {
  const [imgFailed, setImgFailed] = useState(false);
  const name = resolveServiceName(tag);
  const key = tag.toUpperCase();
  const title = [name, description].filter(Boolean).join(' · ');
  const canLoadIcon = SERVICE_TAG_RE.test(key) && !imgFailed;

  return (
    <span
      className="service-logo"
      data-tag={key.slice(0, 4)}
      aria-hidden={decorative ? 'true' : undefined}
      role={decorative ? undefined : 'img'}
      aria-label={decorative ? undefined : name}
      title={decorative ? undefined : title}
      aria-description={decorative || !description ? undefined : description}
    >
      {canLoadIcon ? (
        <SafeImage
          src={`/services/${key}.png`}
          alt={name}
          aria-hidden="true"
          onError={() => {
            setImgFailed(true);
          }}
        />
      ) : null}
    </span>
  );
}

export interface ServiceLogosProps {
  tags: readonly string[];
  resolveServiceName?: ServiceNameResolver;
}

export function ServiceLogos({
  tags,
  resolveServiceName = identityServiceName,
}: ServiceLogosProps) {
  const unique = [...new Set(tags)].filter(Boolean);
  if (!unique.length) {
    return null;
  }
  return (
    <span className="service-logos">
      {unique.map((tag) => (
        <ServiceLogo key={tag} tag={tag} resolveServiceName={resolveServiceName} />
      ))}
    </span>
  );
}

export interface SeasonPillsProps {
  season: SeasonAvailability | undefined;
  checking?: boolean;
  resolveServiceName?: ServiceNameResolver;
}

export function SeasonPills({
  season,
  checking = false,
  resolveServiceName = identityServiceName,
}: SeasonPillsProps) {
  const winnerSample = season?.winner ? season.samples.get(season.winner) : undefined;
  const q = qualityText(winnerSample);
  if (!q) {
    return checking ? (
      <span className="qpill muted" aria-hidden="true">
        Checking quality…
      </span>
    ) : null;
  }
  const tokens = (q.match(/Dolby Digital\+?|Dolby Vision|\S+/g) ?? []).filter(
    (x) => !['·', '+', '?', '?p'].includes(x),
  );
  const estimate = winnerSample?.estimate;
  if (estimate) {
    tokens.unshift(
      `Season estimate · ${estimate.score == null ? 'Score unknown' : `${String(estimate.score)} points`}`,
    );
  }
  const winnerTag = season?.winner ?? '';
  const label = `Season sample from ${winnerTag ? resolveServiceName(winnerTag) : ''}`;
  return (
    <span className="season-quality" role="group" aria-label={label} title={label}>
      {tokens.map((token, idx) => (
        <span className="qpill" key={`${token}-${String(idx)}`}>
          {token}
        </span>
      ))}
    </span>
  );
}

export const AvailabilityBadge = SeasonPills;

export interface AvailabilityLineProps {
  list: readonly EpisodeOffer[];
  disk?: number | null;
  busy?: boolean;
  resolveServiceName?: ServiceNameResolver;
}

export function AvailabilityLine({
  list,
  disk,
  busy = false,
  resolveServiceName = identityServiceName,
}: AvailabilityLineProps) {
  if (!list.length) {
    return null;
  }
  return (
    <span className="qavail">
      {list.map(({ service, resolution, sample, change }) => {
        const note = sample
          ? [
              `Season sample${sample.episode ? ` (${sample.episode})` : ''}`,
              qualityText(sample) || resolution,
            ]
              .filter(Boolean)
              .join(' · ')
          : '';
        const available = parseInt(resolution, 10);
        const comparison =
          !disk || !available
            ? ''
            : available > disk
              ? 'Higher resolution than on disk'
              : available < disk
                ? 'Lower resolution than on disk'
                : 'Same resolution as on disk';
        const label =
          !change || busy
            ? resolution
            : resolution && !change.endsWith(resolution)
              ? `${resolution} · ${change}`
              : change;
        const description = [note, comparison].filter(Boolean).join(' · ');
        return (
          <span className="offer" key={service}>
            <ServiceLogo
              tag={service}
              resolveServiceName={resolveServiceName}
              description={description}
            />
            <span>{label}</span>
          </span>
        );
      })}
    </span>
  );
}

export type ServiceOfferActionKind = 'download' | 'upgrade' | 'replace';
export type ServiceOfferVariant = 'cards' | 'list';

export interface DiskPillsInfo {
  readonly video: string;
  readonly audio: string;
  readonly size: string;
  readonly summary: string;
}

export function formatDiskPills(file: EpisodeFileInfo | null | undefined): DiskPillsInfo {
  if (!file) {
    return { video: '', audio: '', size: '', summary: '' };
  }
  const range =
    file.track?.range && file.track.range !== 'SDR' ? qualityName(file.track.range) : '';
  const baseVideo = file.height ? `${String(file.height)}p` : qualityName(file.video);
  const video = [baseVideo, range].filter(Boolean).join(' ');
  const audio = qualityName([file.audio, file.channels].filter(Boolean).join(' '));
  const size =
    typeof file.size === 'number' && Number.isFinite(file.size) && file.size > 0
      ? file.size >= 1e9
        ? `${(file.size / 1e9).toFixed(1)} GB`
        : `${String(Math.max(1, Math.round(file.size / 1e6)))} MB`
      : '';
  const summary = [video, audio].filter(Boolean).join(' · ');
  return { video, audio, size, summary };
}

export function qualitySummaryFromSample(
  sample: QualitySample | null | undefined,
  fallbackResolution = '',
): string {
  const text = qualityText(sample);
  return text || fallbackResolution;
}

export function offerActionLabel(kind: ServiceOfferActionKind): string {
  switch (kind) {
    case 'upgrade':
      return 'Upgrade';
    case 'replace':
      return 'Replace';
    case 'download':
      return 'Download';
  }
}

export function buildSignInHref(tag: string, returnHash?: string): string {
  const currentHash =
    returnHash ??
    (typeof window !== 'undefined' && window.location.hash ? window.location.hash : '#/series');
  const params = new URLSearchParams({
    signin: tag,
    return: currentHash,
  });
  return `#/services?${params.toString()}`;
}

export interface ServiceOfferItem {
  readonly key: string;
  readonly tag: string;
  readonly displayTag?: string;
  readonly serviceName?: string;
  readonly facts?: readonly string[];
  readonly secondaryLine?: string | null;
  readonly extraContent?: ReactNode;
  readonly errorText?: string | null;
  readonly needsSignIn?: boolean;
  readonly signInHref?: string;
  readonly onSignIn?: () => void;
  readonly actionKind?: ServiceOfferActionKind;
  readonly actionLabel?: string;
  readonly actionDisabled?: boolean;
  readonly actionBusy?: boolean;
  readonly actionAriaLabel?: string;
  readonly onAction?: (() => void) | undefined;
}

export interface ServiceOfferRowProps {
  readonly onRetry?: (() => void) | undefined;
  readonly item: ServiceOfferItem;
  readonly variant: ServiceOfferVariant;
  readonly resolveServiceName?: ServiceNameResolver;
}

export function ServiceOfferRow({
  onRetry,
  item,
  variant,
  resolveServiceName = identityServiceName,
}: ServiceOfferRowProps) {
  const logoTag = item.displayTag || item.tag;
  const displayName = item.serviceName || resolveServiceName(logoTag);
  const factsLine = (item.facts ?? []).filter(Boolean).join(' · ');
  const kind = item.actionKind ?? 'download';
  const label = item.actionLabel ?? offerActionLabel(kind);

  const handleSignIn = () => {
    if (item.onSignIn) {
      item.onSignIn();
      return;
    }
    const targetHref = item.signInHref ?? buildSignInHref(item.tag);
    if (typeof window !== 'undefined') {
      window.location.hash = targetHref.startsWith('#') ? targetHref.slice(1) : targetHref;
    }
  };

  return (
    <div
      className={variant === 'cards' ? 'opt24 opt24-card' : 'opt24 opt24-row'}
      role="listitem"
      data-service={item.tag}
    >
      <ServiceLogo tag={logoTag} resolveServiceName={resolveServiceName} />
      <div className="opt24-body">
        <strong className="opt24-name">{displayName}</strong>
        {item.needsSignIn ? (
          <small className="opt24-facts">
            {factsLine || 'Sign in to check availability'}
          </small>
        ) : (
          <>
            {factsLine ? <small className="opt24-facts">{factsLine}</small> : null}
            {item.secondaryLine ? (
              <small className="opt24-secondary">{item.secondaryLine}</small>
            ) : null}
          </>
        )}
        {item.errorText ? <small className="opt24-error">{item.errorText}</small> : null}
        {item.extraContent ? <div className="opt24-extra">{item.extraContent}</div> : null}
      </div>
      {item.needsSignIn ? (
        <Button
          variant="secondary"
          type="button"
          data-signin={item.tag}
          aria-label={`Sign in to ${displayName}`}
          onClick={handleSignIn}
        >
          Sign in
        </Button>
      ) : (
        <Button
          className="opt24-cta"
          type="button"
          data-offer-action={item.tag}
          aria-label={
            item.actionBusy
              ? `${label}ing`
              : (item.actionAriaLabel ?? `${label} from ${displayName}`)
          }
          aria-busy={item.actionBusy ? 'true' : undefined}
          disabled={Boolean(item.actionDisabled) || Boolean(item.actionBusy)}
          onClick={() => {
            (item.onAction ?? onRetry)?.();
          }}
        >
          {item.actionBusy ? <span className="spin" /> : label}
        </Button>
      )}
    </div>
  );
}

export interface ServiceOfferListProps {
  readonly onRetry?: (() => void) | undefined;
  readonly items: readonly ServiceOfferItem[];
  readonly variant?: ServiceOfferVariant;
  readonly resolveServiceName?: ServiceNameResolver;
  readonly emptyMessage?: string;
}

export function ServiceOfferList({
  onRetry,
  items,
  variant = 'cards',
  resolveServiceName = identityServiceName,
  emptyMessage,
}: ServiceOfferListProps) {
  if (!items.length) {
    return emptyMessage ? <p className="opt24-empty">{emptyMessage}</p> : null;
  }
  return (
    <div
      className={`board-card panel24 ${variant === 'cards' ? 'panel24-cards' : 'panel24-list'}`}
      role="list"
    >
      {items.map((item) => (
        <ServiceOfferRow
          onRetry={onRetry}
          key={item.key}
          item={item}
          variant={variant}
          resolveServiceName={resolveServiceName}
        />
      ))}
    </div>
  );
}
