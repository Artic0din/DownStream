export type LibraryKind = 'series' | 'movies';
export type LibraryViewMode = 'grid' | 'list';
export type ReleaseDateBucket = '' | '2020+' | '2010s' | 'pre2010' | 'unknown';
export type LibrarySortKey =
  | 'title-asc'
  | 'title-desc'
  | 'added'
  | 'newest'
  | 'oldest'
  | 'status';

export type SeriesStatusFilter = '' | 'on' | 'off' | 'miss' | 'need';
export type MovieStatusFilter = '' | 'missing' | 'imported' | 'downloading' | 'upgrades';

export const SERIES_STORAGE_KEY = 'ds:series:state';
export const MOVIES_STORAGE_KEY = 'ds:movies:state';
export const DEFAULT_LIBRARY_SORT: LibrarySortKey = 'title-asc';

export interface SelectOption<V extends string = string> {
  readonly value: V;
  readonly label: string;
}

export const SERIES_STATUS_OPTIONS: readonly SelectOption<SeriesStatusFilter>[] = [
  { value: '', label: 'All' },
  { value: 'on', label: 'Managed' },
  { value: 'off', label: 'Available to manage' },
  { value: 'miss', label: 'Missing episodes' },
  { value: 'need', label: 'Needs attention' },
];

export const MOVIE_STATUS_OPTIONS: readonly SelectOption<MovieStatusFilter>[] = [
  { value: '', label: 'All' },
  { value: 'missing', label: 'Missing' },
  { value: 'imported', label: 'On disk' },
  { value: 'downloading', label: 'Downloading' },
  { value: 'upgrades', label: 'Upgrades' },
];

export const RELEASE_DATE_OPTIONS: readonly SelectOption<ReleaseDateBucket>[] = [
  { value: '', label: 'Any date' },
  { value: '2020+', label: '2020 onwards' },
  { value: '2010s', label: '2010–2019' },
  { value: 'pre2010', label: 'Before 2010' },
  { value: 'unknown', label: 'Unknown date' },
];

export const LIBRARY_SORT_OPTIONS: readonly SelectOption<LibrarySortKey>[] = [
  { value: 'title-asc', label: 'Title A–Z' },
  { value: 'title-desc', label: 'Title Z–A' },
  { value: 'added', label: 'Recently added' },
  { value: 'newest', label: 'Newest first' },
  { value: 'oldest', label: 'Oldest first' },
  { value: 'status', label: 'Missing / Status' },
];

export interface LibraryPersistedState {
  readonly q: string;
  readonly service: string;
  readonly status: string;
  readonly dateBucket: ReleaseDateBucket;
  readonly sort: LibrarySortKey;
  readonly view: LibraryViewMode;
  readonly selectedIds: readonly string[];
  readonly scroll: number;
  readonly renderLimit?: number;
}

export interface LibraryFilterCriteria {
  readonly q: string;
  readonly service: string;
  readonly status: string;
  readonly dateBucket: ReleaseDateBucket;
  readonly sort: LibrarySortKey;
}

export interface LibrarySortableItem {
  readonly key: string;
  readonly title: string;
  readonly searchText: string;
  readonly services: readonly string[];
  readonly releaseYear: number | null;
  readonly releaseTimestamp: number | null;
  readonly addedOrder: number;
  readonly statusRank: number;
  readonly matchesStatus: (status: string) => boolean;
}

export interface ActiveFilterChip {
  readonly field: 'service' | 'status' | 'dateBucket' | 'sort';
  readonly label: string;
}

export interface ScrollAnchorSnapshot {
  readonly key: string;
  readonly pct: number;
}

const VALID_DATE_BUCKETS = new Set<string>(RELEASE_DATE_OPTIONS.map((o) => o.value));
const VALID_SORT_KEYS = new Set<string>(LIBRARY_SORT_OPTIONS.map((o) => o.value));

export function parseReleaseYear(value: string | number | null | undefined): number | null {
  if (typeof value === 'number') {
    return Number.isFinite(value) && value >= 1800 && value <= 2200 ? Math.trunc(value) : null;
  }
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const yearPrefix = /^(\d{4})/.exec(trimmed);
  if (yearPrefix?.[1]) {
    const parsed = Number(yearPrefix[1]);
    if (parsed >= 1800 && parsed <= 2200) {
      return parsed;
    }
  }
  const ts = Date.parse(trimmed);
  if (Number.isFinite(ts)) {
    const year = new Date(ts).getFullYear();
    if (year >= 1800 && year <= 2200) {
      return year;
    }
  }
  return null;
}

export function parseReleaseTimestamp(
  values: readonly (string | number | null | undefined)[],
): number | null {
  for (const val of values) {
    if (typeof val === 'number') {
      if (Number.isFinite(val) && val >= 1800 && val <= 2200) {
        return new Date(Math.trunc(val), 0, 1).getTime();
      }
      continue;
    }
    if (typeof val !== 'string') {
      continue;
    }
    const trimmed = val.trim();
    if (!trimmed) {
      continue;
    }
    if (/^\d{4}$/.test(trimmed)) {
      return new Date(Number(trimmed), 0, 1).getTime();
    }
    const dateOnly = /^(\d{4})-(\d{2})-(\d{2})$/.exec(trimmed);
    if (dateOnly?.[1] && dateOnly[2] && dateOnly[3]) {
      return new Date(
        Number(dateOnly[1]),
        Number(dateOnly[2]) - 1,
        Number(dateOnly[3]),
      ).getTime();
    }
    const parsed = Date.parse(trimmed);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return null;
}

export function matchesReleaseDateBucket(
  year: number | null,
  bucket: ReleaseDateBucket,
): boolean {
  switch (bucket) {
    case '':
      return true;
    case '2020+':
      return year !== null && year >= 2020;
    case '2010s':
      return year !== null && year >= 2010 && year <= 2019;
    case 'pre2010':
      return year !== null && year < 2010;
    case 'unknown':
      return year === null;
  }
}

const alphabetical = new Intl.Collator('en-AU', { sensitivity: 'base' });

export function sortServiceTagsAlphabetically(
  tags: readonly string[],
  resolveName: (tag: string) => string,
): string[] {
  const unique = [...new Set(tags.filter((tag) => tag.trim().length > 0))];
  return unique.sort((a, b) => {
    const cmp = alphabetical.compare(resolveName(a), resolveName(b));
    return cmp !== 0 ? cmp : a.localeCompare(b, 'en-AU');
  });
}

export function filterAndSortLibrary<T extends LibrarySortableItem>(
  items: readonly T[],
  criteria: LibraryFilterCriteria,
): T[] {
  const query = criteria.q.trim().toLocaleLowerCase();
  const filtered = items.filter((item) => {
    if (query && !item.searchText.includes(query)) {
      return false;
    }
    if (criteria.service && !item.services.includes(criteria.service)) {
      return false;
    }
    if (criteria.status && !item.matchesStatus(criteria.status)) {
      return false;
    }
    if (!matchesReleaseDateBucket(item.releaseYear, criteria.dateBucket)) {
      return false;
    }
    return true;
  });

  const sorted = [...filtered];
  sorted.sort((a, b) => {
    const az = alphabetical.compare(a.title, b.title);
    switch (criteria.sort) {
      case 'title-asc':
        return az || a.addedOrder - b.addedOrder;
      case 'title-desc':
        return -az || a.addedOrder - b.addedOrder;
      case 'added':
        return b.addedOrder - a.addedOrder || az;
      case 'newest': {
        const aMissing = a.releaseTimestamp === null ? 1 : 0;
        const bMissing = b.releaseTimestamp === null ? 1 : 0;
        if (aMissing !== bMissing) {
          return aMissing - bMissing;
        }
        if (a.releaseTimestamp !== null && b.releaseTimestamp !== null) {
          const diff = b.releaseTimestamp - a.releaseTimestamp;
          if (diff !== 0) {
            return diff;
          }
        }
        return az;
      }
      case 'oldest': {
        const aMissing = a.releaseTimestamp === null ? 1 : 0;
        const bMissing = b.releaseTimestamp === null ? 1 : 0;
        if (aMissing !== bMissing) {
          return aMissing - bMissing;
        }
        if (a.releaseTimestamp !== null && b.releaseTimestamp !== null) {
          const diff = a.releaseTimestamp - b.releaseTimestamp;
          if (diff !== 0) {
            return diff;
          }
        }
        return az;
      }
      case 'status':
        return a.statusRank - b.statusRank || az;
    }
  });
  return sorted;
}

export function buildActiveFilterChips(
  criteria: LibraryFilterCriteria,
  options: {
    readonly statusOptions: readonly SelectOption[];
    readonly resolveServiceName: (tag: string) => string;
  },
): ActiveFilterChip[] {
  const chips: ActiveFilterChip[] = [];
  if (criteria.service) {
    chips.push({
      field: 'service',
      label: options.resolveServiceName(criteria.service),
    });
  }
  if (criteria.status) {
    const match = options.statusOptions.find((o) => o.value === criteria.status);
    chips.push({
      field: 'status',
      label: match?.label ?? criteria.status,
    });
  }
  if (criteria.dateBucket) {
    const match = RELEASE_DATE_OPTIONS.find((o) => o.value === criteria.dateBucket);
    chips.push({
      field: 'dateBucket',
      label: match?.label ?? criteria.dateBucket,
    });
  }
  if (criteria.sort !== DEFAULT_LIBRARY_SORT) {
    const match = LIBRARY_SORT_OPTIONS.find((o) => o.value === criteria.sort);
    chips.push({
      field: 'sort',
      label: match?.label ?? criteria.sort,
    });
  }
  return chips;
}

export function readLibraryState(
  storageKey: string,
  validStatuses: readonly string[],
  defaultView: LibraryViewMode = 'grid',
): LibraryPersistedState {
  const fallback: LibraryPersistedState = {
    q: '',
    service: '',
    status: '',
    dateBucket: '',
    sort: DEFAULT_LIBRARY_SORT,
    view: defaultView,
    selectedIds: [],
    scroll: 0,
  };
  try {
    if (typeof sessionStorage === 'undefined') {
      return fallback;
    }
    const raw: unknown = JSON.parse(sessionStorage.getItem(storageKey) || '{}');
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      return fallback;
    }
    const rec = raw as Record<string, unknown>;
    const q = typeof rec['q'] === 'string' ? rec['q'] : '';
    const service = typeof rec['service'] === 'string' ? rec['service'] : '';
    const rawStatus =
      typeof rec['status'] === 'string'
        ? rec['status']
        : typeof rec['filter'] === 'string'
          ? rec['filter']
          : '';
    const status = validStatuses.includes(rawStatus) ? rawStatus : '';
    const rawDate = typeof rec['dateBucket'] === 'string' ? rec['dateBucket'] : '';
    const dateBucket: ReleaseDateBucket = VALID_DATE_BUCKETS.has(rawDate)
      ? (rawDate as ReleaseDateBucket)
      : '';
    const rawSort = typeof rec['sort'] === 'string' ? rec['sort'] : '';
    const sort: LibrarySortKey = VALID_SORT_KEYS.has(rawSort)
      ? (rawSort as LibrarySortKey)
      : DEFAULT_LIBRARY_SORT;
    const view: LibraryViewMode =
      rec['view'] === 'list' ? 'list' : rec['view'] === 'grid' ? 'grid' : defaultView;
    const selectedIds = Array.isArray(rec['selectedIds'])
      ? rec['selectedIds'].filter((id): id is string => typeof id === 'string' && id.length > 0)
      : [];
    const renderLimit = rec['renderLimit'];
    const rawScroll = typeof rec['scroll'] === 'number' && Number.isFinite(rec['scroll'])
      ? Math.max(0, rec['scroll'])
      : 0;
    return {
      q,
      service,
      status,
      dateBucket,
      sort,
      view,
      selectedIds,
      scroll: rawScroll,
      ...(typeof renderLimit === 'number' && Number.isSafeInteger(renderLimit) && renderLimit > 0
        ? { renderLimit }
        : {}),
    };
  } catch {
    return fallback;
  }
}

export function writeLibraryState(storageKey: string, state: LibraryPersistedState): void {
  try {
    if (typeof sessionStorage === 'undefined') {
      return;
    }
    sessionStorage.setItem(storageKey, JSON.stringify(state));
  } catch {
    // Ignore storage quota / privacy mode write errors.
  }
}

export function getViewportBounds(
  scrollEl: HTMLElement,
  listContainer: HTMLElement,
): readonly [number, number] {
  const rect = scrollEl.getBoundingClientRect();
  const stickyHead = listContainer.querySelector<HTMLElement>('.lib-row.head');
  const headOffset = stickyHead ? stickyHead.offsetHeight : 0;
  return [rect.top + headOffset + scrollEl.clientTop, rect.top + scrollEl.clientHeight];
}

export function captureScrollAnchor(
  scrollEl: HTMLElement,
  listContainer: HTMLElement,
  preferredKey: string | null,
): ScrollAnchorSnapshot | null {
  const [top, bottom] = getViewportBounds(scrollEl, listContainer);
  const items = Array.from(listContainer.querySelectorAll<HTMLElement>('[data-item-key]'));
  if (!items.length) {
    return null;
  }
  const isFullyVisible = (el: HTMLElement) => {
    const r = el.getBoundingClientRect();
    return r.top >= top - 1 && r.bottom <= bottom + 1;
  };
  const activeEl =
    typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
      ? document.activeElement.closest<HTMLElement>('[data-item-key]')
      : null;
  const focusedItem =
    activeEl && listContainer.contains(activeEl) && isFullyVisible(activeEl) ? activeEl : null;
  const preferredItem = preferredKey
    ? items.find((el) => el.dataset['itemKey'] === preferredKey && isFullyVisible(el)) ?? null
    : null;
  const anchor =
    focusedItem ??
    preferredItem ??
    items.find(isFullyVisible) ??
    items.find((el) => el.getBoundingClientRect().bottom > top) ??
    items[0];
  if (!anchor) {
    return null;
  }
  const key = anchor.dataset['itemKey'];
  if (!key) {
    return null;
  }
  const r = anchor.getBoundingClientRect();
  const pct = Math.max(0, Math.min(1, (r.top - top) / Math.max(1, bottom - top - r.height)));
  return { key, pct };
}

export function restoreScrollAnchor(
  scrollEl: HTMLElement,
  listContainer: HTMLElement,
  snapshot: ScrollAnchorSnapshot,
): void {
  const item = Array.from(listContainer.querySelectorAll<HTMLElement>('[data-item-key]')).find(
    (el) => el.dataset['itemKey'] === snapshot.key,
  );
  if (!item) {
    return;
  }
  const [top, bottom] = getViewportBounds(scrollEl, listContainer);
  const r = item.getBoundingClientRect();
  scrollEl.scrollTop += r.top - top - snapshot.pct * Math.max(0, bottom - top - r.height);
}

export function computeTopVisibleIndex(
  scrollEl: HTMLElement,
  listContainer: HTMLElement,
): number {
  const items = listContainer.querySelectorAll<HTMLElement>('[data-item-key]');
  if (!items.length) {
    return 0;
  }
  const [top] = getViewportBounds(scrollEl, listContainer);
  let lo = 0;
  let hi = items.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    const el = items[mid];
    if (el && el.getBoundingClientRect().bottom <= top + 1) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  return lo;
}

export function openNativeDialog(dialog: HTMLDialogElement): void {
  if (dialog.open) {
    return;
  }
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

export function closeNativeDialog(dialog: HTMLDialogElement): void {
  if (!dialog.open) {
    return;
  }
  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}
