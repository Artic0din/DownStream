import { describe, expect, it } from 'vitest';
import {
  buildIssueSummary,
  buildWeekBuckets,
  dayDiff,
  dayHeading,
  firstNonEmptyDayIndex,
  formatNextSyncLabel,
  formatReleaseTime,
  formatTimezoneLabel,
  isDateChanged,
  localDayKey,
  movedFromLabel,
  movieDayKey,
  shiftLocalDayKey,
  spanLabel,
  weekDayKeys,
  type CalendarEpisode,
  type ScheduleMovie,
} from './scheduleHelpers';

describe('schedule date helpers', () => {
  it('computes local day keys and shifts across month/year boundaries without UTC drift', () => {
    const localLateNight = new Date(2026, 11, 31, 23, 45, 0).getTime();
    expect(localDayKey(localLateNight)).toBe('2026-12-31');
    expect(shiftLocalDayKey('2026-12-31', 1)).toBe('2027-01-01');
    expect(shiftLocalDayKey('2026-12-18', -7)).toBe('2026-12-11');
    expect(weekDayKeys('2026-12-18')).toEqual([
      '2026-12-18',
      '2026-12-19',
      '2026-12-20',
      '2026-12-21',
      '2026-12-22',
      '2026-12-23',
      '2026-12-24',
    ]);
    expect(dayDiff('2026-12-18', '2026-12-18')).toBe(0);
    expect(dayDiff('2026-12-19', '2026-12-18')).toBe(1);
    expect(dayDiff('2026-12-17', '2026-12-18')).toBe(-1);
  });

  it('formats week spans and day headings', () => {
    expect(spanLabel('2026-12-18')).toBe('18 Dec – 24 Dec');
    expect(dayHeading('2026-12-18', '2026-12-18')).toBe('Today · 18 Dec');
    expect(dayHeading('2026-12-19', '2026-12-18')).toBe('Tomorrow · 19 Dec');
    expect(dayHeading('2026-12-17', '2026-12-18')).toBe('Yesterday · 17 Dec');
    expect(dayHeading('2026-12-20', '2026-12-18')).toMatch(/Sunday.*20 Dec/);
  });

  it('detects date-changed episodes using a 5-minute threshold', () => {
    const base = new Date(2026, 11, 19, 20, 30, 0);
    const samePlusThreeMin = new Date(base.getTime() + 3 * 60 * 1000);
    const movedEarlier = new Date(2026, 11, 18, 19, 30, 0);

    expect(isDateChanged({ airDateUtc: base.toISOString() })).toBe(false);
    expect(
      isDateChanged({
        airDateUtc: base.toISOString(),
        release: samePlusThreeMin.toISOString(),
      }),
    ).toBe(false);
    expect(
      isDateChanged({
        airDateUtc: base.toISOString(),
        release: movedEarlier.toISOString(),
      }),
    ).toBe(true);

    const label = movedFromLabel({
      airDateUtc: base.toISOString(),
      release: movedEarlier.toISOString(),
    });
    expect(label).toBe(`Moved from 19 Dec · ${formatReleaseTime(base.getTime())}`);
  });

  it('extracts movie day keys from plain dates and ISO timestamps', () => {
    expect(movieDayKey('2026-12-20')).toBe('2026-12-20');
    expect(movieDayKey('2026-12-20T00:00:00Z')).toBe('2026-12-20');
    expect(movieDayKey('')).toBeNull();
    expect(movieDayKey(undefined)).toBeNull();
  });
});

describe('week buckets, filters, and status labels', () => {
  const day0 = new Date(2026, 11, 18, 19, 30, 0).toISOString();
  const day1 = new Date(2026, 11, 19, 20, 0, 0).toISOString();
  const day2 = new Date(2026, 11, 20, 21, 0, 0).toISOString();

  const cal: CalendarEpisode[] = [
    {
      tvdbId: 101,
      series: 'Severance',
      sxxeyy: 'S02E02',
      title: 'Goodbye, Mrs. Selvig',
      release: day0,
      airDateUtc: day0,
      managed: true,
    },
    {
      tvdbId: 102,
      series: 'Silo',
      sxxeyy: 'S02E05',
      title: 'Descent',
      release: day1,
      airDateUtc: day2,
      managed: true,
    },
    {
      tvdbId: 103,
      series: 'Hidden Show',
      sxxeyy: 'S01E01',
      release: day0,
      airDateUtc: day0,
    },
  ];

  const movies: ScheduleMovie[] = [
    { tmdbId: 501, title: 'Dune: Part Two', digitalRelease: '2026-12-20T00:00:00Z' },
  ];

  it('filters by release type and hidden series and finds first non-empty day', () => {
    const hiddenSet = new Set([103]);

    const all = buildWeekBuckets({
      start: '2026-12-18',
      cal,
      movies,
      hiddenSet,
      filter: 'all',
    });
    expect(all[0]?.eps.map((e) => e.tvdbId)).toEqual([101]);
    expect(all[1]?.eps.map((e) => e.tvdbId)).toEqual([102]);
    expect(all[2]?.films.map((m) => m.tmdbId)).toEqual([501]);
    expect(firstNonEmptyDayIndex(all)).toBe(0);

    const onlyMovies = buildWeekBuckets({
      start: '2026-12-18',
      cal,
      movies,
      hiddenSet,
      filter: 'movies',
    });
    expect(firstNonEmptyDayIndex(onlyMovies)).toBe(2);
    expect(onlyMovies[0]?.eps).toHaveLength(0);

    const onlyChanges = buildWeekBuckets({
      start: '2026-12-18',
      cal,
      movies,
      hiddenSet,
      filter: 'changes',
    });
    expect(firstNonEmptyDayIndex(onlyChanges)).toBe(1);
    expect(onlyChanges[1]?.eps.map((e) => e.tvdbId)).toEqual([102]);
    expect(onlyChanges[2]?.films).toHaveLength(0);
  });

  it('formats issue summaries, next sync countdowns, and timezone labels', () => {
    expect(buildIssueSummary(false, 0)).toBe('All clear');
    expect(buildIssueSummary(true, 0)).toBe('Movies unavailable');
    expect(buildIssueSummary(true, 1)).toBe('Movies unavailable · 1 late episode');
    expect(buildIssueSummary(false, 2)).toBe('2 late episodes');

    const now = Date.parse('2026-12-18T02:00:00Z');
    expect(formatNextSyncLabel('2026-12-18T02:12:00Z', now)).toBe('Next sync in 12 min');
    expect(formatNextSyncLabel('2026-12-18T02:00:10Z', now)).toBe('Next sync in 1 min');
    expect(formatNextSyncLabel('', now)).toBeNull();

    expect(formatTimezoneLabel('Australia/Melbourne')).toBe('Melbourne time');
    expect(formatTimezoneLabel('America/New_York')).toBe('New York time');
    expect(formatTimezoneLabel('UTC')).toBe('UTC');
  });
});
