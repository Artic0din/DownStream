import type { ServiceNameResolver } from '../../ui/index';
import {
  held,
  isManaged,
  release,
  running,
  upcoming,
  uses,
} from '../series/seriesHelpers';
import type { AppStateData, MergedRunCard, SeriesItem } from '../series/types';

export interface HomeServiceBadge {
  readonly tag: string;
  readonly name: string;
  readonly needsAction: boolean;
  readonly signinKey: string;
}

export type HomeFeaturePick =
  | { readonly kind: 'ask' | 'run'; readonly series: SeriesItem; readonly card: MergedRunCard }
  | {
      readonly kind: 'sign' | 'fail' | 'held' | 'next' | 'fallback';
      readonly series: SeriesItem;
      readonly card?: undefined;
    };

export interface CdmSummaryCounts {
  readonly active: number;
  readonly revoked: number;
  readonly unchecked: number;
  readonly total: number;
}

export interface CdmDeviceLike {
  readonly test?: {
    readonly ok?: boolean;
    readonly revoked?: boolean;
  } | null;
}

export function localTodayIso(now: Date = new Date()): string {
  const year = String(now.getFullYear());
  const month = String(now.getMonth() + 1).padStart(2, '0');
  const dayNum = String(now.getDate()).padStart(2, '0');
  return `${year}-${month}-${dayNum}`;
}

export function localDayKeyFromMs(ms: number): string {
  return localTodayIso(new Date(ms));
}

export function signInKeyForSeries(state: AppStateData, series: SeriesItem): string {
  const config = state.config.series?.[String(series.tvdbId)];
  if (!isManaged(config)) return '';
  const mine = uses(config);
  const auth = state.authentication ?? {};
  return (
    Object.keys(auth).find((k) => {
      const tag = k.split('@')[0] ?? '';
      return mine.includes(tag) && Boolean(auth[k]?.needs_user_action);
    }) ?? ''
  );
}

export function collectHomeServices(
  state: AppStateData | undefined,
  svc: ServiceNameResolver,
): HomeServiceBadge[] {
  if (!state) {
    return [];
  }
  const auth = state.authentication ?? {};
  const tagSet = new Set<string>();
  for (const tag of state.services ?? []) {
    if (tag) {
      tagSet.add(tag);
    }
  }
  for (const key of Object.keys(auth)) {
    const base = key.split('@')[0] ?? '';
    if (base) {
      tagSet.add(base);
    }
  }
  for (const cfg of Object.values(state.config.series ?? {})) {
    for (const tag of uses(cfg)) {
      if (tag) {
        tagSet.add(tag);
      }
    }
  }
  if (tagSet.size === 0) {
    for (const tag of Object.keys(state.service_names)) {
      if (tag) {
        tagSet.add(tag);
      }
    }
  }

  const badges: HomeServiceBadge[] = [];
  for (const tag of tagSet) {
    const alertKey =
      Object.keys(auth).find((k) => {
        const base = k.split('@')[0] ?? '';
        return base === tag && Boolean(auth[k]?.needs_user_action);
      }) ?? '';
    badges.push({
      tag,
      name: svc(tag),
      needsAction: Boolean(alertKey),
      signinKey: alertKey || tag,
    });
  }

  return badges.sort((a, b) => {
    const cmp = a.name.localeCompare(b.name, 'en-AU', { sensitivity: 'base' });
    return cmp !== 0 ? cmp : a.tag.localeCompare(b.tag, 'en-AU');
  });
}

export function pickHomeFeature(
  state: AppStateData | undefined,
  cards: readonly MergedRunCard[],
  byTvdb: ReadonlyMap<number, SeriesItem>,
): HomeFeaturePick | null {
  if (!state) {
    return null;
  }
  const ofCard = (card: MergedRunCard): SeriesItem | undefined =>
    card.tvdbId != null && isManaged(state.config.series?.[String(card.tvdbId)])
      ? byTvdb.get(card.tvdbId)
      : undefined;

  const asking = cards.find((c) => Boolean(c.prompt) && Boolean(ofCard(c)));
  if (asking) {
    const series = ofCard(asking);
    if (series) {
      return { kind: 'ask', series, card: asking };
    }
  }

  const sign = state.series.find((s) => Boolean(signInKeyForSeries(state, s)));
  if (sign) {
    return { kind: 'sign', series: sign };
  }

  const fail = state.series.find(
    (s) => isManaged(state.config.series?.[String(s.tvdbId)]) && Boolean(state.health[String(s.tvdbId)]),
  );
  if (fail) {
    return { kind: 'fail', series: fail };
  }

  const hold = state.series.find((s) => held(state, s));
  if (hold) {
    return { kind: 'held', series: hold };
  }

  const active = cards.find((c) => running(c) && Boolean(ofCard(c)));
  if (active) {
    const series = ofCard(active);
    if (series) {
      return { kind: 'run', series, card: active };
    }
  }

  const nextSeries = state.series
    .filter(
      (s) =>
        isManaged(state.config.series?.[String(s.tvdbId)]) &&
        upcoming(release(state, s.tvdbId, s.nextAiring)),
    )
    .sort((a, b) => (a.nextAiring ?? '').localeCompare(b.nextAiring ?? ''))[0];
  if (nextSeries) {
    return { kind: 'next', series: nextSeries };
  }

  const firstManaged = state.series.find((s) => isManaged(state.config.series?.[String(s.tvdbId)]));
  if (firstManaged) {
    return { kind: 'fallback', series: firstManaged };
  }

  return null;
}

export function summarizeCdms(devices: readonly CdmDeviceLike[] | undefined): CdmSummaryCounts {
  const list = devices ?? [];
  let active = 0;
  let revoked = 0;
  let unchecked = 0;
  for (const device of list) {
    if (!device.test) {
      unchecked += 1;
    } else if (device.test.revoked) {
      revoked += 1;
    } else if (device.test.ok) {
      active += 1;
    }
  }
  return {
    active,
    revoked,
    unchecked,
    total: list.length,
  };
}
