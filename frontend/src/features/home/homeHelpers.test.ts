import { describe, expect, it } from 'vitest';
import type { AppStateData, SeriesItem } from '../series/types';
import {
  collectHomeServices,
  pickHomeFeature,
  signInKeyForSeries,
  summarizeCdms,
} from './homeHelpers';

function makeSeries(tvdbId: number, title: string, extra: Partial<SeriesItem> = {}): SeriesItem {
  return {
    id: tvdbId,
    tvdbId,
    title,
    ...extra,
  };
}

function makeState(partial: Partial<AppStateData> = {}): AppStateData {
  return {
    config: partial.config ?? { versions: {}, series: {} },
    series: partial.series ?? [],
    services: partial.services ?? [],
    service_names: partial.service_names ?? {
      ATVP: 'Apple TV+',
      AMZN: 'Prime Video',
      NF: 'Netflix',
      STAN: 'Stan',
    },
    authentication: partial.authentication ?? {},
    health: partial.health ?? {},
    sonarrs_of: partial.sonarrs_of ?? {},
    network_services: partial.network_services ?? {},
  };
}

describe('homeHelpers', () => {
  it('sorts home service badges alphabetically by full display name and marks sign-in alerts', () => {
    const state = makeState({
      services: ['STAN', 'AMZN', 'NF', 'ATVP'],
      authentication: {
        'NF@home': { needs_user_action: true },
        ATVP: { needs_user_action: false },
      },
    });
    const svc = (tag: string) => state.service_names[tag] ?? tag;

    expect(collectHomeServices(state, svc)).toEqual([
      { tag: 'ATVP', name: 'Apple TV+', needsAction: false, signinKey: 'ATVP' },
      { tag: 'NF', name: 'Netflix', needsAction: true, signinKey: 'NF@home' },
      { tag: 'AMZN', name: 'Prime Video', needsAction: false, signinKey: 'AMZN' },
      { tag: 'STAN', name: 'Stan', needsAction: false, signinKey: 'STAN' },
    ]);
  });

  it('ignores a stopped series even when its saved service needs sign-in', () => {
    const series = makeSeries(2, 'Silo');
    const state = makeState({
      config: { versions: {}, series: { '2': { managed: false, service: 'NF' } } },
      authentication: { NF: { needs_user_action: true } },
      series: [series],
    });
    expect(signInKeyForSeries(state, series)).toBe('');
    expect(pickHomeFeature(state, [], new Map([[2, series]]))).toBeNull();
  });

  it('prioritizes hero feature in order: prompt -> sign-in -> failing -> active -> next -> fallback', () => {
    const futureIso = new Date(Date.now() + 86_400_000).toISOString();
    const s1 = makeSeries(1, 'Severance', { nextAiring: futureIso });
    const s2 = makeSeries(2, 'Silo');
    const byTvdb = new Map([
      [1, s1],
      [2, s2],
    ]);

    const baseState = makeState({
      config: {
        versions: {},
        series: {
          '1': { service: 'ATVP' },
          '2': { service: 'NF' },
        },
      },
      series: [s1, s2],
    });

    expect(pickHomeFeature(baseState, [], byTvdb)?.kind).toBe('next');

    expect(
      pickHomeFeature(baseState, [{ id: 'r1', tvdbId: 2, step: 'downloading' }], byTvdb)?.kind,
    ).toBe('run');

    const failingState = makeState({
      ...baseState,
      health: { '2': { failing: 1, cause: 'DRM error' } },
    });
    expect(
      pickHomeFeature(failingState, [{ id: 'r1', tvdbId: 2, step: 'downloading' }], byTvdb)?.kind,
    ).toBe('fail');

    const signInState = makeState({
      ...failingState,
      authentication: { NF: { needs_user_action: true } },
    });
    expect(pickHomeFeature(signInState, [], byTvdb)?.kind).toBe('sign');

    expect(
      pickHomeFeature(
        signInState,
        [{ id: 'r2', tvdbId: 1, prompt: { id: 'p1', service: 'ATVP', text: 'Pick track' } }],
        byTvdb,
      )?.kind,
    ).toBe('ask');
  });

  it('computes active, revoked, and unchecked CDM summary counts', () => {
    expect(
      summarizeCdms([
        { test: { ok: true, revoked: false } },
        { test: { ok: true } },
        { test: { ok: false, revoked: true } },
        { test: { ok: true, revoked: true } },
        { test: null },
        {},
      ]),
    ).toEqual({
      active: 2,
      revoked: 2,
      unchecked: 2,
      total: 6,
    });
  });
});
