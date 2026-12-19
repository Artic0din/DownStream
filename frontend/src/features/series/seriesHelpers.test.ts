import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
// The server's release_slot is checked against the same cases, in tests/web/test_melbourne_dst.py.
import cases from '../../../../tests/web/fixtures/release_moments.json';
import { release } from './seriesHelpers';
import type { AppStateData, SeriesConfigEntry } from './types';

const TVDB = 900001;

function moment(show: SeriesConfigEntry, airs: string, timezone?: string) {
  const state: AppStateData = {
    config: {
      versions: {},
      settings: timezone ? { timezone } : {},
      series: { [String(TVDB)]: show },
    },
    series: [],
    services: [],
    service_names: {},
    authentication: {},
    health: {},
    network_services: {},
  };
  return release(state, TVDB, new Date(airs).toISOString());
}

describe('release', () => {
  beforeAll(() => {
    vi.stubEnv('TZ', 'Australia/Melbourne');
  });
  afterAll(() => {
    vi.unstubAllEnvs();
  });

  // out: null is the server's "no release slot", so the page shows the airing itself
  it.each(cases)('shows the server moment: $name', ({ show, airs, out }) => {
    const shown = out ?? airs;
    const rel = moment(show, airs, 'Australia/Melbourne');
    expect(rel?.at.toISOString()).toBe(new Date(shown).toISOString());
    expect(rel?.date).toEqual(new Date(`${shown.slice(0, 10)}T00:00`));
    expect(rel?.time).toBe(shown.slice(11, 16));
  });

  it.each(cases)('shows the server moment on the browser clock alone: $name', ({ show, airs, out }) => {
    expect(moment(show, airs)?.at.toISOString()).toBe(new Date(out ?? airs).toISOString());
  });
});
