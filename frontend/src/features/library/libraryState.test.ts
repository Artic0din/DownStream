import { afterEach, describe, expect, it } from 'vitest';
import {
  DEFAULT_LIBRARY_SORT,
  MOVIE_STATUS_OPTIONS,
  SERIES_STATUS_OPTIONS,
  buildActiveFilterChips,
  filterAndSortLibrary,
  matchesReleaseDateBucket,
  parseReleaseTimestamp,
  parseReleaseYear,
  readLibraryState,
  sortServiceTagsAlphabetically,
  writeLibraryState,
  type LibraryFilterCriteria,
  type LibrarySortableItem,
} from './libraryState';

interface SampleItem extends LibrarySortableItem {
  readonly statusValue: string;
}

function makeItem(partial: Partial<SampleItem> & { key: string; title: string }): SampleItem {
  const statusValue = partial.statusValue ?? 'on';
  return {
    key: partial.key,
    title: partial.title,
    searchText: partial.searchText ?? partial.title.toLocaleLowerCase(),
    services: partial.services ?? [],
    releaseYear: partial.releaseYear ?? null,
    releaseTimestamp: partial.releaseTimestamp ?? null,
    addedOrder: partial.addedOrder ?? 0,
    statusRank: partial.statusRank ?? 5,
    statusValue,
    matchesStatus: partial.matchesStatus ?? ((s) => s === statusValue),
  };
}

const DEFAULT_CRITERIA: LibraryFilterCriteria = {
  q: '',
  service: '',
  status: '',
  dateBucket: '',
  sort: DEFAULT_LIBRARY_SORT,
};

describe('libraryState filtering, sorting, and date bucketing', () => {
  afterEach(() => {
    sessionStorage.clear();
  });

  it('parses release years and timestamps from numbers, ISO dates, and formatted strings', () => {
    expect(parseReleaseYear(2024)).toBe(2024);
    expect(parseReleaseYear('2022-02-18')).toBe(2022);
    expect(parseReleaseYear('16 Apr 2024')).toBe(2024);
    expect(parseReleaseYear('')).toBeNull();
    expect(parseReleaseYear(null)).toBeNull();

    const tsIso = parseReleaseTimestamp(['2024-04-16']);
    const tsYear = parseReleaseTimestamp([null, 2021]);
    expect(tsIso).not.toBeNull();
    expect(tsYear).not.toBeNull();
    expect((tsIso ?? 0) > (tsYear ?? 0)).toBe(true);
    expect(parseReleaseTimestamp([null, ''])).toBeNull();
  });

  it('matches release date buckets accurately across boundary years and unknown dates', () => {
    expect(matchesReleaseDateBucket(2025, '')).toBe(true);
    expect(matchesReleaseDateBucket(null, '')).toBe(true);

    expect(matchesReleaseDateBucket(2020, '2020+')).toBe(true);
    expect(matchesReleaseDateBucket(2019, '2020+')).toBe(false);
    expect(matchesReleaseDateBucket(null, '2020+')).toBe(false);

    expect(matchesReleaseDateBucket(2019, '2010s')).toBe(true);
    expect(matchesReleaseDateBucket(2010, '2010s')).toBe(true);
    expect(matchesReleaseDateBucket(2009, '2010s')).toBe(false);
    expect(matchesReleaseDateBucket(2020, '2010s')).toBe(false);

    expect(matchesReleaseDateBucket(2009, 'pre2010')).toBe(true);
    expect(matchesReleaseDateBucket(2010, 'pre2010')).toBe(false);
    expect(matchesReleaseDateBucket(null, 'pre2010')).toBe(false);

    expect(matchesReleaseDateBucket(null, 'unknown')).toBe(true);
    expect(matchesReleaseDateBucket(2022, 'unknown')).toBe(false);
  });

  it('filters by query, service, status, and release date bucket together', () => {
    const items: SampleItem[] = [
      makeItem({
        key: '1',
        title: 'Severance',
        services: ['ATVP'],
        releaseYear: 2022,
        releaseTimestamp: new Date(2022, 1, 18).getTime(),
        statusValue: 'on',
      }),
      makeItem({
        key: '2',
        title: 'The Dark Knight',
        services: ['NF', 'AMZN'],
        releaseYear: 2008,
        releaseTimestamp: new Date(2008, 6, 18).getTime(),
        statusValue: 'missing',
      }),
      makeItem({
        key: '3',
        title: 'Interstellar',
        services: ['AMZN'],
        releaseYear: 2014,
        releaseTimestamp: new Date(2014, 10, 7).getTime(),
        statusValue: 'imported',
      }),
      makeItem({
        key: '4',
        title: 'Unknown Classic',
        services: ['AMZN'],
        releaseYear: null,
        releaseTimestamp: null,
        statusValue: 'missing',
      }),
    ];

    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, q: 'dark' }).map((i) => i.key),
    ).toEqual(['2']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, service: 'AMZN' }).map((i) => i.key),
    ).toEqual(['3', '2', '4']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, service: 'AMZN', status: 'missing' }).map(
        (i) => i.key,
      ),
    ).toEqual(['2', '4']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, dateBucket: '2010s' }).map((i) => i.key),
    ).toEqual(['3']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, dateBucket: 'unknown' }).map((i) => i.key),
    ).toEqual(['4']);
  });

  it('sorts across all 6 sort modes with missing dates placed last for date sorts', () => {
    const items: SampleItem[] = [
      makeItem({
        key: 'a',
        title: 'Beta',
        addedOrder: 0,
        statusRank: 5,
        releaseTimestamp: new Date(2015, 0, 1).getTime(),
      }),
      makeItem({
        key: 'b',
        title: 'Alpha',
        addedOrder: 2,
        statusRank: 1,
        releaseTimestamp: new Date(2024, 0, 1).getTime(),
      }),
      makeItem({
        key: 'c',
        title: 'Gamma',
        addedOrder: 1,
        statusRank: 3,
        releaseTimestamp: null,
      }),
    ];

    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, sort: 'title-asc' }).map((i) => i.key),
    ).toEqual(['b', 'a', 'c']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, sort: 'title-desc' }).map((i) => i.key),
    ).toEqual(['c', 'a', 'b']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, sort: 'added' }).map((i) => i.key),
    ).toEqual(['b', 'c', 'a']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, sort: 'newest' }).map((i) => i.key),
    ).toEqual(['b', 'a', 'c']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, sort: 'oldest' }).map((i) => i.key),
    ).toEqual(['a', 'b', 'c']);
    expect(
      filterAndSortLibrary(items, { ...DEFAULT_CRITERIA, sort: 'status' }).map((i) => i.key),
    ).toEqual(['b', 'c', 'a']);
  });

  it('sorts service tags alphabetically by full display name', () => {
    const names: Record<string, string> = {
      NF: 'Netflix',
      ATVP: 'Apple TV+',
      AMZN: 'Prime Video',
      BINGE: 'Binge',
    };
    const resolve = (tag: string) => names[tag] ?? tag;
    expect(sortServiceTagsAlphabetically(['AMZN', 'NF', 'ATVP', 'BINGE', 'NF'], resolve)).toEqual([
      'ATVP',
      'BINGE',
      'NF',
      'AMZN',
    ]);
  });

  it('builds active filter chips only for non-default criteria', () => {
    const resolve = (tag: string) => (tag === 'ATVP' ? 'Apple TV+' : tag);
    expect(
      buildActiveFilterChips(DEFAULT_CRITERIA, {
        statusOptions: SERIES_STATUS_OPTIONS,
        resolveServiceName: resolve,
      }),
    ).toEqual([]);

    expect(
      buildActiveFilterChips(
        {
          q: 'ignored-in-chips',
          service: 'ATVP',
          status: 'upgrades',
          dateBucket: '2020+',
          sort: 'newest',
        },
        {
          statusOptions: MOVIE_STATUS_OPTIONS,
          resolveServiceName: resolve,
        },
      ),
    ).toEqual([
      { field: 'service', label: 'Apple TV+' },
      { field: 'status', label: 'Upgrades' },
      { field: 'dateBucket', label: '2020 onwards' },
      { field: 'sort', label: 'Newest first' },
    ]);
  });

  it('round-trips persisted library state and migrates legacy filter field safely', () => {
    const key = 'ds:test:state';
    const validStatuses = SERIES_STATUS_OPTIONS.map((o) => o.value);
    writeLibraryState(key, {
      q: 'silo',
      service: 'ATVP',
      status: 'miss',
      dateBucket: '2020+',
      sort: 'newest',
      view: 'list',
      selectedIds: ['101', '202'],
      scroll: 412,
      renderLimit: 96,
    });
    expect(readLibraryState(key, validStatuses)).toEqual({
      q: 'silo',
      service: 'ATVP',
      status: 'miss',
      dateBucket: '2020+',
      sort: 'newest',
      view: 'list',
      selectedIds: ['101', '202'],
      scroll: 412,
      renderLimit: 96,
    });

    sessionStorage.setItem(
      key,
      JSON.stringify({
        q: 'bear',
        filter: 'on',
        dateBucket: 'bogus',
        sort: 'bogus',
        renderLimit: -10,
        view: 'grid',
      }),
    );
    expect(readLibraryState(key, validStatuses)).toEqual({
      q: 'bear',
      service: '',
      status: 'on',
      dateBucket: '',
      sort: DEFAULT_LIBRARY_SORT,
      view: 'grid',
      selectedIds: [],
      scroll: 0,
    });
  });
});
