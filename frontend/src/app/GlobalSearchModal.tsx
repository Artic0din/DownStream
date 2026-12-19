import { useRouter, useRouterState } from '@tanstack/react-router';
import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
} from 'react';
import { queryKeys, type MoviesPayload } from '../query/index';
import { Icon, SafeImage, ServiceLogos, qualityName } from '../ui/index';
import { useAppRuntime, useAppState, type AppRuntime } from './AppRuntimeContext';
import { useNavigation } from './NavigationContext';

interface SearchResultItem {
  readonly id: string;
  readonly kind: 'movie' | 'series' | 'episode';
  readonly title: string;
  readonly searchText: string;
  readonly meta: string;
  readonly quality?: string;
  readonly poster?: string;
  readonly services: readonly string[];
  readonly to: string;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asString(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function asYearText(value: unknown): string {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return String(value);
  }
  return typeof value === 'string' ? value : '';
}

function asUnknownArray(value: unknown): unknown[] {
  return Array.isArray(value) ? (value as unknown[]) : [];
}

function scoreMatch(
  title: string,
  searchText: string,
  query: string,
  tokens: readonly string[],
): number | null {
  const lowerTitle = title.toLowerCase();
  const lowerAll = searchText.toLowerCase();
  for (const token of tokens) {
    if (!lowerAll.includes(token)) {
      return null;
    }
  }
  if (lowerTitle === query) {
    return 0;
  }
  if (lowerTitle.startsWith(query)) {
    return 1;
  }
  const words = lowerAll.split(/[\s\-_:/.,]+/).filter(Boolean);
  const allPrefix = tokens.every((tok) => words.some((word) => word.startsWith(tok)));
  if (allPrefix) {
    return 2;
  }
  return 3;
}

function rankSearchItems(
  items: readonly SearchResultItem[],
  trimmed: string,
  tokens: readonly string[],
): SearchResultItem[] {
  if (tokens.length === 0) {
    return [];
  }
  const scored: Array<{ item: SearchResultItem; score: number }> = [];
  for (const item of items) {
    const score = scoreMatch(item.title, item.searchText, trimmed, tokens);
    if (score !== null) {
      scored.push({ item, score });
    }
  }
  scored.sort((a, b) => a.score - b.score || a.item.title.localeCompare(b.item.title));
  return scored.slice(0, 24).map((s) => s.item);
}

function openDialog(dialog: HTMLDialogElement): void {
  if (dialog.open) {
    return;
  }
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function closeDialog(dialog: HTMLDialogElement): void {
  if (!dialog.open) {
    return;
  }
  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}

function collectSeriesServices(
  tvdbId: string,
  seriesCfg: Record<string, Record<string, unknown> | undefined> | undefined,
): string[] {
  const cfg = seriesCfg?.[tvdbId];
  if (!cfg) {
    return [];
  }
  const tags: string[] = [];
  const primary = asString(cfg['service']);
  if (primary) {
    tags.push(primary);
  }
  for (const src of asUnknownArray(cfg['sources'])) {
    const rec = asRecord(src);
    const tag = asString(rec?.['service']);
    if (tag && !tags.includes(tag)) {
      tags.push(tag);
    }
  }
  return tags;
}

function extractEpisodeItem(raw: unknown): SearchResultItem | null {
  const rec = asRecord(raw);
  if (!rec) {
    return null;
  }
  const seriesObj = asRecord(rec['series']);
  const tvdb =
    asNumber(rec['tvdbId']) ??
    asNumber(rec['seriesTvdbId']) ??
    asNumber(seriesObj?.['tvdbId']);
  const epId = asNumber(rec['episodeId']) ?? asNumber(rec['id']);
  const season = asNumber(rec['seasonNumber']) ?? asNumber(rec['season']);
  const epNum = asNumber(rec['episodeNumber']) ?? asNumber(rec['episode']);
  const epTitle = asString(rec['title']) || asString(rec['episodeTitle']);
  const seriesTitle =
    asString(rec['seriesTitle']) || asString(seriesObj?.['title']) || '';
  if (!tvdb || (!epTitle && season === null && epNum === null)) {
    return null;
  }
  const code =
    season !== null && epNum !== null
      ? `S${String(season).padStart(2, '0')}E${String(epNum).padStart(2, '0')}`
      : '';
  const displayTitle = epTitle || `${seriesTitle} ${code}`.trim();
  const metaParts = [seriesTitle, code].filter(Boolean);
  const service = asString(rec['service']);
  const qualityRaw = asString(rec['quality']);
  const poster = asString(rec['poster']) || asString(seriesObj?.['poster']);
  const to = epId ? `/series/${String(tvdb)}/episodes/${String(epId)}` : `/series/${String(tvdb)}`;
  return {
    id: `ep:${String(tvdb)}:${String(epId ?? code)}:${displayTitle}`,
    kind: 'episode',
    title: displayTitle,
    searchText: [seriesTitle, code, epTitle].filter(Boolean).join(' '),
    meta: metaParts.join(' · '),
    ...(qualityRaw ? { quality: qualityName(qualityRaw) } : {}),
    ...(poster ? { poster } : {}),
    services: service ? [service] : [],
    to,
  };
}

function gatherCachedEpisodes(runtime: AppRuntime): unknown[] {
  const collected: unknown[] = [];
  for (const [, data] of runtime.queryClient.getQueriesData({ queryKey: ['calendar'] })) {
    const rec = asRecord(data);
    if (rec && Array.isArray(rec['episodes'])) {
      collected.push(...asUnknownArray(rec['episodes']));
    } else if (Array.isArray(data)) {
      collected.push(...asUnknownArray(data));
    }
  }
  for (const [, data] of runtime.queryClient.getQueriesData({ queryKey: ['missing'] })) {
    const rec = asRecord(data);
    if (rec && Array.isArray(rec['episodes'])) {
      collected.push(...asUnknownArray(rec['episodes']));
    } else if (Array.isArray(data)) {
      collected.push(...asUnknownArray(data));
    }
  }
  for (const [, data] of runtime.queryClient.getQueriesData({ queryKey: ['series'] })) {
    const rec = asRecord(data);
    const seriesTitle = asString(rec?.['title']);
    const tvdbId = asNumber(rec?.['tvdbId']);
    if (rec && Array.isArray(rec['episodes']) && tvdbId) {
      for (const ep of asUnknownArray(rec['episodes'])) {
        const epRec = asRecord(ep);
        if (epRec) {
          collected.push({ ...epRec, tvdbId, seriesTitle });
        }
      }
    }
  }
  return collected;
}

interface GlobalSearchDialogProps {
  query: string;
  savedScrollTop: number;
}

function GlobalSearchDialog({ query, savedScrollTop }: GlobalSearchDialogProps) {
  const router = useRouter();
  const pathname = useRouterState({
    select: (s) => (s.resolvedLocation ?? s.location).pathname,
  });
  const runtime = useAppRuntime();
  const { state, hasRadarr, svc } = useAppState();
  const {
    closeGlobalSearch,
    updateGlobalSearch,
    saveReturnAnchor,
    pendingSearchItemSelector,
    clearPendingSearchItemSelector,
  } = useNavigation();

  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  // Read once: these change while the dialog is open, and reopening it would move focus back to the search box.
  const [restored] = useState({ scrollTop: savedScrollTop, itemSelector: pendingSearchItemSelector });

  const [moviesRaw, setMoviesRaw] = useState<unknown>(() =>
    runtime.queryClient.getQueryData(queryKeys.movies),
  );
  const [extraEpisodes, setExtraEpisodes] = useState<unknown[]>(() =>
    gatherCachedEpisodes(runtime),
  );

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    openDialog(dialog);
    if (bodyRef.current) {
      bodyRef.current.scrollTop = restored.scrollTop;
    }
    if (restored.itemSelector) {
      const target = dialog.querySelector<HTMLElement>(restored.itemSelector);
      if (target) {
        target.focus({ preventScroll: true });
        clearPendingSearchItemSelector();
      } else {
        inputRef.current?.focus({ preventScroll: true });
      }
    } else {
      inputRef.current?.focus({ preventScroll: true });
    }

    const onCancel = (event: Event) => {
      event.preventDefault();
      closeGlobalSearch();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      closeDialog(dialog);
    };
  }, [restored, clearPendingSearchItemSelector, closeGlobalSearch]);

  const search = (next: string) => {
    if (bodyRef.current) {
      bodyRef.current.scrollTop = 0;
    }
    updateGlobalSearch({ query: next, scrollTop: 0 });
  };

  // Lazily fetch movies & calendar/missing episodes in the background on open.
  useEffect(() => {
    let cancelled = false;
    if (!runtime.queryClient.getQueryData(queryKeys.movies) && hasRadarr) {
      void runtime.http
        .request<MoviesPayload>('/api/movies')
        .then((res) => {
          if (!cancelled) {
            runtime.queryClient.setQueryData(queryKeys.movies, res);
            setMoviesRaw(res);
          }
        })
        .catch(() => undefined);
    }

    void Promise.allSettled([
      runtime.http.request('/api/calendar'),
      runtime.http.request('/api/missing'),
    ]).then(([calRes, missRes]) => {
      if (cancelled) {
        return;
      }
      const fetched: unknown[] = [...gatherCachedEpisodes(runtime)];
      for (const res of [calRes, missRes]) {
        if (res.status !== 'fulfilled') {
          continue;
        }
        const val = res.value;
        const rec = asRecord(val);
        if (rec && Array.isArray(rec['episodes'])) {
          fetched.push(...asUnknownArray(rec['episodes']));
        } else if (rec && Array.isArray(rec['items'])) {
          fetched.push(...asUnknownArray(rec['items']));
        } else if (Array.isArray(val)) {
          fetched.push(...asUnknownArray(val));
        }
      }
      setExtraEpisodes(fetched);
    });

    return () => {
      cancelled = true;
    };
  }, [hasRadarr, runtime]);

  const { seriesItems, movieItems, episodeItems, suggestions } = useMemo(() => {
    const seriesCfg = state?.config?.series;
    const shows: SearchResultItem[] = [];
    for (const raw of state?.series ?? []) {
      const rec = asRecord(raw);
      const tvdb = asNumber(rec?.['tvdbId']);
      const title = asString(rec?.['title']);
      if (!tvdb || !title) {
        continue;
      }
      const yearText = asYearText(rec?.['year']);
      const missing = asNumber(rec?.['missing']) ?? 0;
      const meta = [
        yearText,
        missing > 0 ? `${String(missing)} missing` : 'Up to date',
      ]
        .filter(Boolean)
        .join(' · ');
      const poster = asString(rec?.['poster']);
      const ladder = asString(seriesCfg?.[String(tvdb)]?.['ladder']);
      shows.push({
        id: `series:${String(tvdb)}`,
        kind: 'series',
        title,
        searchText: `${title} ${yearText}`.trim(),
        meta,
        ...(ladder && ladder !== 'off' ? { quality: ladder } : {}),
        ...(poster ? { poster } : {}),
        services: collectSeriesServices(String(tvdb), seriesCfg),
        to: `/series/${String(tvdb)}`,
      });
    }

    const movies: SearchResultItem[] = [];
    const moviesObj = asRecord(moviesRaw);
    if (moviesObj && moviesObj['radarr'] !== false && Array.isArray(moviesObj['movies'])) {
      for (const raw of asUnknownArray(moviesObj['movies'])) {
        const rec = asRecord(raw);
        const tmdb = asNumber(rec?.['tmdbId']);
        const title = asString(rec?.['title']);
        if (!tmdb || !title) {
          continue;
        }
        const yearText = asYearText(rec?.['year']);
        const status = asString(rec?.['status']);
        const statusLabel =
          status === 'imported'
            ? 'On Disk'
            : status === 'downloading'
              ? 'Downloading'
              : status === 'missing'
                ? 'Missing'
                : status;
        const poster = asString(rec?.['poster']);
        const searchObj = asRecord(rec?.['search']);
        const matches = asUnknownArray(searchObj?.['matches']);
        const tags: string[] = [];
        let bestQuality = '';
        for (const m of matches) {
          const mRec = asRecord(m);
          const tag = asString(mRec?.['display_service']) || asString(mRec?.['service']);
          if (tag && !tags.includes(tag)) {
            tags.push(tag);
          }
          if (!bestQuality) {
            bestQuality = asString(mRec?.['quality']);
          }
        }
        movies.push({
          id: `movie:${String(tmdb)}`,
          kind: 'movie',
          title,
          searchText: `${title} ${yearText}`.trim(),
          meta: [yearText, statusLabel].filter(Boolean).join(' · '),
          ...(bestQuality ? { quality: qualityName(bestQuality) } : {}),
          ...(poster ? { poster } : {}),
          services: tags,
          to: `/movies/${String(tmdb)}`,
        });
      }
    }

    const epMap = new Map<string, SearchResultItem>();
    for (const raw of extraEpisodes) {
      const item = extractEpisodeItem(raw);
      if (item && !epMap.has(item.id)) {
        epMap.set(item.id, item);
      }
    }

    const chips: string[] = [];
    for (const item of [...shows.slice(0, 4), ...movies.slice(0, 4)]) {
      if (chips.length < 6 && !chips.includes(item.title)) {
        chips.push(item.title);
      }
    }

    return {
      seriesItems: shows,
      movieItems: movies,
      episodeItems: [...epMap.values()],
      suggestions: chips,
    };
  }, [state, moviesRaw, extraEpisodes]);

  const trimmed = query.trim().toLowerCase();
  const tokens = useMemo(() => trimmed.split(/\s+/).filter(Boolean), [trimmed]);

  const matchedMovies = useMemo(
    () => rankSearchItems(movieItems, trimmed, tokens),
    [movieItems, trimmed, tokens],
  );
  const matchedSeries = useMemo(
    () => rankSearchItems(seriesItems, trimmed, tokens),
    [seriesItems, trimmed, tokens],
  );
  const matchedEpisodes = useMemo(
    () => rankSearchItems(episodeItems, trimmed, tokens),
    [episodeItems, trimmed, tokens],
  );

  const handleOpenItem = (event: MouseEvent<HTMLAnchorElement>, item: SearchResultItem) => {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    ) {
      return;
    }
    event.preventDefault();
    const currentScrollTop = bodyRef.current?.scrollTop ?? 0;
    updateGlobalSearch({ scrollTop: currentScrollTop });
    saveReturnAnchor(item.to, {
      scrollTop: 0,
      fromGlobalSearch: {
        query,
        scrollTop: currentScrollTop,
        itemSelector: `[data-gs-item="${CSS.escape(item.id)}"]`,
        originPath: pathname,
      },
    });
    closeGlobalSearch({ restoreFocus: false });
    void router.navigate({ to: item.to, viewTransition: true });
  };

  const totalCount = matchedMovies.length + matchedSeries.length + matchedEpisodes.length;

  const renderSection = (heading: string, items: readonly SearchResultItem[]) => {
    if (items.length === 0) {
      return null;
    }
    return (
      <section className="gs-sec">
        <div className="gs-sec-h">
          <span>{heading}</span>
          <span className="num">· {items.length}</span>
        </div>
        <div className="gs-list">
          {items.map((item) => (
            <a
              key={item.id}
              className="gs-row"
              href={`#${item.to}`}
              data-gs-item={item.id}
              onClick={(event) => {
                handleOpenItem(event, item);
              }}
            >
              <div className="gs-thumb">
                {item.poster ? (
                  <SafeImage src={item.poster} alt="" />
                ) : (
                  <Icon name={item.kind === 'movie' ? 'play' : 'series'} />
                )}
              </div>
              <div className="gs-copy">
                <div className="t ell">{item.title}</div>
                <div className="s ell">
                  {[item.meta, item.quality].filter(Boolean).join(' · ')}
                </div>
              </div>
              {item.services.length > 0 ? (
                <div className="gs-svcs">
                  <ServiceLogos tags={[...item.services]} resolveServiceName={svc} />
                </div>
              ) : null}
            </a>
          ))}
        </div>
      </section>
    );
  };

  return (
    <dialog
      ref={dialogRef}
      className="global-search"
      aria-label="Search everything"
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          closeGlobalSearch();
        }
      }}
    >
      <div className="gs-head">
        <label className="gs-input-wrap">
          <Icon name="search" />
          <input
            ref={inputRef}
            type="search"
            className="gs-input"
            placeholder="Movies, TV and episodes"
            value={query}
            onChange={(event) => {
              search(event.target.value);
            }}
          />
          {query ? (
            <button
              type="button"
              className="icon-btn gs-clear"
              aria-label="Clear search"
              onClick={() => {
                search('');
                inputRef.current?.focus();
              }}
            >
              <Icon name="x" />
            </button>
          ) : null}
        </label>
        <button
          type="button"
          className="btn sm"
          onClick={() => {
            closeGlobalSearch();
          }}
        >
          Close
        </button>
      </div>

      <div
        ref={bodyRef}
        className="gs-body"
        onScroll={(event) => {
          updateGlobalSearch({ scrollTop: event.currentTarget.scrollTop });
        }}
      >
        {tokens.length === 0 ? (
          <div className="gs-empty">
            <div className="t">Try a search</div>
            {suggestions.length > 0 ? (
              <div className="gs-chips">
                {suggestions.map((chip) => (
                  <button
                    key={chip}
                    type="button"
                    className="btn sm"
                    onClick={() => {
                      search(chip);
                      inputRef.current?.focus();
                    }}
                  >
                    {chip}
                  </button>
                ))}
              </div>
            ) : (
              <p className="quiet">Type a movie, TV show, or episode title.</p>
            )}
          </div>
        ) : totalCount === 0 ? (
          <div className="gs-empty">
            <div className="t">No matches</div>
            <p className="quiet">Try a different title or keyword.</p>
          </div>
        ) : (
          <>
            {renderSection('Movies', matchedMovies)}
            {renderSection('TV Shows', matchedSeries)}
            {renderSection('Episodes', matchedEpisodes)}
          </>
        )}
      </div>
    </dialog>
  );
}

export function GlobalSearchModal() {
  const { overlay } = useNavigation();
  if (overlay.kind !== 'global-search') {
    return null;
  }
  return <GlobalSearchDialog query={overlay.query} savedScrollTop={overlay.scrollTop} />;
}
