import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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

// `shown` is on the browser's clock
function expectMoment(rel: ReturnType<typeof moment>, shown: string) {
  expect(rel?.at.toISOString()).toBe(new Date(shown).toISOString());
  expect(rel?.date).toEqual(new Date(`${shown.slice(0, 10)}T00:00`));
  expect(rel?.time).toBe(shown.slice(11, 16));
}

describe('release', () => {
  beforeEach(() => {
    vi.stubEnv('TZ', 'Australia/Melbourne');
  });
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  // out: null is the server's "no release slot", so the page shows the airing itself
  it.each(cases)('shows the server moment: $name', ({ show, airs, out }) => {
    expectMoment(moment(show, airs, 'Australia/Melbourne'), out ?? airs);
  });

  // browserClock: an episode the schedule doesn't date, off the broadcast's time; without the server's zone, only its day moves
  it.each(cases)('shows the moment on the browser clock alone: $name', ({ show, airs, out, browserClock }) => {
    expectMoment(moment(show, airs), browserClock ?? out ?? airs);
  });

  const broadcast = { start: '2026-07-13', time: '21:00' }; // in Melbourne, as the server has it
  const airs = '2026-07-13T21:00+10:00';
  it.each([
    { name: 'no offset', tz: 'UTC', show: { broadcast }, airs, shown: '2026-07-13T11:00+00:00' },
    { name: 'offset 1', tz: 'UTC', show: { release_day: 1, broadcast }, airs, shown: '2026-07-14T11:00+00:00' },
    { name: 'offset -1', tz: 'UTC', show: { release_day: -1, broadcast }, airs, shown: '2026-07-12T11:00+00:00' },
    { name: 'no offset', tz: 'America/New_York', show: { broadcast }, airs, shown: '2026-07-13T07:00-04:00' },
    { name: 'offset 1', tz: 'America/New_York', show: { release_day: 1, broadcast }, airs, shown: '2026-07-14T07:00-04:00' },
    {
      name: 'no offset, the second time its clocks show 01:30',
      tz: 'America/New_York',
      show: { broadcast: { start: '2026-11-01', time: '17:30' } },
      airs: '2026-11-01T17:30+11:00',
      shown: '2026-11-01T01:30-05:00',
    },
  ])('moves only the day of a broadcast without a usable saved zone, browser on $tz: $name', (c) => {
    vi.stubEnv('TZ', c.tz);
    expectMoment(moment(c.show, c.airs), c.shown);
    expectMoment(moment(c.show, c.airs, 'Nowhere/Town'), c.shown);
  });
});
