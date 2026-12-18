import { pickSrc } from './seriesHelpers';
import type { AvailabilityServiceRow, SeriesConfigEntry, SeriesSourceEntry } from './types';

export function savedListings(config: SeriesConfigEntry | undefined): SeriesSourceEntry[] {
  if (config?.sources?.length) return config.sources;
  const entries: SeriesSourceEntry[] = [];
  if (config?.service && config.title) {
    const entry = pickSrc(config);
    delete entry.ladder;
    entries.push(entry);
  }
  if (config?.fallback?.service && config.fallback.title) {
    entries.push({
      ...config.fallback,
      service: config.fallback.service,
      title: config.fallback.title,
    });
  }
  return entries;
}

export function sameListing(item: SeriesSourceEntry, row: AvailabilityServiceRow) {
  const catalog =
    item.service_options?.['--catalog'] || (item.service === 'ATVP' ? 'subscription' : '');
  const rowCatalog =
    row.catalog ||
    (row.display_service === 'ITUNES' ? 'itunes' : row.service === 'ATVP' ? 'subscription' : '');
  return item.service === row.service && item.title === row.url && catalog === rowCatalog;
}

export function listingLabel(row: AvailabilityServiceRow) {
  if (row.catalog === 'itunes' || row.display_service === 'ITUNES') return 'iTunes';
  if (row.catalog === 'subscription') return 'Subscription';
  return row.label ?? '';
}

export function listingEdits(
  config: SeriesConfigEntry,
  row: AvailabilityServiceRow,
  replacement: SeriesSourceEntry | null,
  order: string,
) {
  const items = [...savedListings(config)];
  const index = items.findIndex((item) => sameListing(item, row));
  if (index >= 0) items.splice(index, 1);
  if (replacement) {
    const target = { ...row, url: replacement.title };
    if (items.some((item) => sameListing(item, target))) {
      throw new Error('This listing already has a saved match.');
    }
    items.splice(index < 0 ? items.length : index, 0, replacement);
  }
  // Source-specific fields now live on each listing. The server keeps a legacy service/title mirror.
  return {
    managed: true,
    sources: items,
    service: items[0]?.service ?? '',
    title: items[0]?.title ?? '',
    service_options: items[0]?.service_options ?? {},
    fallback: null,
    season_map: {},
    episode_map: {},
    season_pages: {},
    season_offset: 0,
    season_offset_from: 1,
    episode_offset: 0,
    programmes: false,
    programme_map: {},
    fallback_profiles: '',
    sonarr_order: config.sonarr_order || order,
  };
}
