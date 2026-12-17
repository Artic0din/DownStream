import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import { queryKeys, type MoviesPayload } from '../../query/index';
import {
  EmptyState,
  FailedScreen,
  Icon,
  SafeImage,
  Skeleton,
  posterHue,
} from '../../ui/index';
import { MovieDetailScreen } from './MovieDetailScreen';
import {
  STATUS_LABELS,
  asMoviesPayload,
  bestHit,
  displayTag,
  endedMarker,
  isUpgradeHit,
  movieRunIds,
  statusWord,
  type TypedMoviesPayload,
} from './movieHelpers';

export interface MoviesScreenProps {
  tmdb?: string;
}

interface SavedShelfState {
  query: string;
  status: string;
  scroll: number;
  href?: string;
}

let savedShelfCache: SavedShelfState = { query: '', status: '', scroll: 0 };

function NoRadarrView() {
  return (
    <>
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Movies
        </h1>
      </div>
      <EmptyState
        icon="play"
        title="Radarr Isn’t Set Up"
        action={
          <a className="btn primary" href="#/settings/connections">
            Set Up Radarr
          </a>
        }
      />
    </>
  );
}

function MoviesShelfView() {
  const runtime = useAppRuntime();
  const { svc } = useAppState();

  const cachedPayload = asMoviesPayload(runtime.queryClient.getQueryData(queryKeys.movies));
  const [payload, setPayload] = useState<TypedMoviesPayload | null>(
    cachedPayload?.radarr ? cachedPayload : null,
  );
  const [loadError, setLoadError] = useState<Error | null>(null);
  const [queryText, setQueryText] = useState(savedShelfCache.query);
  const [statusFilter, setStatusFilter] = useState(savedShelfCache.status);
  const [restoreGen, setRestoreGen] = useState(0);

  const rootRef = useRef<HTMLDivElement | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const searchRef = useRef<HTMLInputElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const mountedRef = useRef(true);
  const askedRef = useRef(0);
  const seenEndedRef = useRef<number | null>(null);
  const lastEndedRef = useRef(0);
  const initialRestorePendingRef = useRef(true);
  const focusedHrefRef = useRef<string | null>(null);
  const lastScrollTopRef = useRef<number>(savedShelfCache.scroll);
  const queryRef = useRef(queryText);
  const statusRef = useRef(statusFilter);
  const pendingHrefRef = useRef<string | undefined>(savedShelfCache.href);

  useEffect(() => {
    queryRef.current = queryText;
    statusRef.current = statusFilter;
  }, [queryText, statusFilter]);

  useEffect(() => {
    return runtime.registerResetHook(() => {
      savedShelfCache = { query: '', status: '', scroll: 0 };
    });
  }, [runtime]);

  const fetchMovies = useCallback(
    (initialSnapshot: TypedMoviesPayload | null = null) => {
      const run = (snapshot: TypedMoviesPayload | null) => {
        const now = ++askedRef.current;
        const source = snapshot
          ? Promise.resolve(snapshot)
          : runtime.http.request<MoviesPayload>('/api/movies').then((res) => {
              runtime.queryClient.setQueryData(queryKeys.movies, res);
              return asMoviesPayload(res) ?? { radarr: false, movies: [] };
            });

        void source.then(
          (data) => {
            if (!mountedRef.current || now !== askedRef.current) {
              return;
            }
            const isFirst = seenEndedRef.current === null;
            if (!snapshot) {
              seenEndedRef.current = data.ended ?? 0;
            }
            setLoadError(null);
            setPayload((prev) => {
              if (
                prev &&
                prev.radarr === data.radarr &&
                JSON.stringify(prev.movies) === JSON.stringify(data.movies)
              ) {
                return prev;
              }
              return data;
            });
            setRestoreGen((n) => n + 1);

            if (snapshot) {
              run(null);
              return;
            }
            if (isFirst && lastEndedRef.current > (seenEndedRef.current ?? 0)) {
              seenEndedRef.current = lastEndedRef.current;
              run(null);
            }
          },
          (caught: unknown) => {
            if (!mountedRef.current || now !== askedRef.current) {
              return;
            }
            const err = caught instanceof Error ? caught : new Error(String(caught));
            setLoadError(err);
          },
        );
      };
      run(initialSnapshot);
    },
    [runtime],
  );

  useEffect(() => {
    mountedRef.current = true;
    const initialSnap = asMoviesPayload(runtime.queryClient.getQueryData(queryKeys.movies));
    fetchMovies(initialSnap?.radarr ? initialSnap : null);

    let lastIds: string | null = null;
    const stopLive = runtime.live.subscribe((cards, queue) => {
      const nowIds = movieRunIds(cards);
      const nextEnded = endedMarker(queue);
      lastEndedRef.current = nextEnded;
      const more = nextEnded !== (seenEndedRef.current ?? nextEnded);
      if (more || (lastIds !== null && nowIds !== lastIds)) {
        if (more) {
          seenEndedRef.current = nextEnded;
        }
        fetchMovies(null);
      }
      lastIds = nowIds;
    });

    return () => {
      mountedRef.current = false;
      stopLive();
    };
  }, [runtime, fetchMovies]);

  // Track live scrollTop while on #/movies and snapshot shelf state before unmount.
  useLayoutEffect(() => {
    const sc =
      rootRef.current?.closest<HTMLElement>('.scroll') ??
      document.querySelector<HTMLElement>('.scroll');
    const bodyNode = bodyRef.current;
    const isMoviesHash = () => window.location.hash === '#/movies';
    const onScroll = () => {
      if (!initialRestorePendingRef.current && sc && isMoviesHash()) {
        lastScrollTopRef.current = sc.scrollTop;
      }
    };
    const onBeforeLeave = () => {
      if (!initialRestorePendingRef.current && sc && sc.scrollTop > 0) {
        lastScrollTopRef.current = sc.scrollTop;
      }
    };
    sc?.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('popstate', onBeforeLeave, true);
    window.addEventListener('hashchange', onBeforeLeave, true);
    document.addEventListener('click', onScroll, true);
    document.addEventListener('keydown', onScroll, true);
    return () => {
      sc?.removeEventListener('scroll', onScroll);
      window.removeEventListener('popstate', onBeforeLeave, true);
      window.removeEventListener('hashchange', onBeforeLeave, true);
      document.removeEventListener('click', onScroll, true);
      document.removeEventListener('keydown', onScroll, true);
      const currentHash = typeof window !== 'undefined' ? window.location.hash : '';
      const opened =
        currentHash && bodyNode
          ? Array.from(bodyNode.querySelectorAll<HTMLAnchorElement>('a')).find(
              (a) => a.hash === currentHash,
            ) ?? null
          : null;
      savedShelfCache = {
        query: queryRef.current,
        status: statusRef.current,
        scroll: lastScrollTopRef.current,
        ...(opened?.hash ? { href: opened.hash } : {}),
      };
    };
  }, []);

  const movies = payload?.radarr ? payload.movies : null;
  const hasMovies = movies !== null;

  const shownMovies = useMemo(() => {
    if (!movies) {
      return [];
    }
    const q = queryText.trim().toLocaleLowerCase();
    return movies.filter(
      (m) =>
        m.title.toLocaleLowerCase().includes(q) &&
        (!statusFilter || m.status === statusFilter),
    );
  }, [movies, queryText, statusFilter]);

  const focusFallback = useCallback(
    (sc: HTMLElement, body: HTMLElement, searchEl: HTMLInputElement) => {
      const style = getComputedStyle(sc);
      const padStart = parseFloat(style.scrollPaddingTop) || 0;
      const padEnd = window.innerHeight - (parseFloat(style.scrollPaddingBottom) || 0);
      let visible: HTMLElement | null = null;
      let partial: HTMLElement | null = null;
      const candidates: HTMLElement[] = [
        searchEl,
        ...body.querySelectorAll<HTMLAnchorElement>('a'),
      ];
      const target = candidates.find((el) => {
        const { top, bottom } = el.getBoundingClientRect();
        if (top < window.innerHeight && bottom > 0 && !partial) {
          partial = el;
        }
        if (top >= 0 && bottom <= window.innerHeight && !visible) {
          visible = el;
        }
        return visible === searchEl || (top >= padStart && bottom <= padEnd);
      });
      const chosen = target ?? visible ?? partial ?? searchEl;
      chosen.focus({ preventScroll: true });
      focusedHrefRef.current = chosen instanceof HTMLAnchorElement ? chosen.hash : null;
    },
    [],
  );

  // Initial scroll and keyboard focus restore on mount (isolated from restoreGen so background refreshes never cancel it).
  useEffect(() => {
    if (!hasMovies || !initialRestorePendingRef.current) {
      return;
    }
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled || !mountedRef.current || !rootRef.current || !bodyRef.current) {
        return;
      }
      initialRestorePendingRef.current = false;
      const sc =
        rootRef.current.closest<HTMLElement>('.scroll') ??
        document.querySelector<HTMLElement>('.scroll');
      const headingEl = headingRef.current;
      const searchEl = searchRef.current;
      if (sc && savedShelfCache.scroll > 0) {
        sc.scrollTop = savedShelfCache.scroll;
        lastScrollTopRef.current = sc.scrollTop;
      } else {
        lastScrollTopRef.current = sc?.scrollTop ?? 0;
      }
      const href = pendingHrefRef.current;
      if (href) {
        const link =
          Array.from(bodyRef.current.querySelectorAll<HTMLAnchorElement>('a')).find(
            (a) => a.hash === href,
          ) ?? null;
        if (link) {
          link.focus({ preventScroll: false });
          focusedHrefRef.current = link.hash;
          return;
        }
        if (sc && searchEl) {
          focusFallback(sc, bodyRef.current, searchEl);
        }
        return;
      }
      const headingScrolledAway =
        headingEl !== null && headingEl.getBoundingClientRect().bottom <= 0;
      if (headingScrolledAway && sc && searchEl) {
        focusFallback(sc, bodyRef.current, searchEl);
        return;
      }
      if (headingEl && !rootRef.current.contains(document.activeElement)) {
        headingEl.focus({ preventScroll: true });
      }
    });
    return () => {
      cancelled = true;
    };
  }, [hasMovies, focusFallback]);

  // Subsequent refresh while already on the shelf: if a focused movie link disappeared, keep focus on the shelf without moving scroll.
  useEffect(() => {
    if (!movies || initialRestorePendingRef.current || !rootRef.current || !bodyRef.current) {
      return;
    }
    const prevHref = focusedHrefRef.current;
    if (!prevHref) {
      return;
    }
    const activeEl = document.activeElement;
    if (activeEl instanceof HTMLAnchorElement && bodyRef.current.contains(activeEl)) {
      return;
    }
    const stillThere =
      Array.from(bodyRef.current.querySelectorAll<HTMLAnchorElement>('a')).find(
        (a) => a.hash === prevHref,
      ) ?? null;
    if (stillThere) {
      stillThere.focus({ preventScroll: true });
      focusedHrefRef.current = stillThere.hash;
      return;
    }
    const sc =
      rootRef.current.closest<HTMLElement>('.scroll') ??
      document.querySelector<HTMLElement>('.scroll');
    const searchEl = searchRef.current;
    if (sc && searchEl) {
      focusFallback(sc, bodyRef.current, searchEl);
    }
  }, [movies, restoreGen, shownMovies, focusFallback]);

  if (payload && !payload.radarr) {
    return <NoRadarrView />;
  }

  if (!payload && loadError) {
    const status = loadError instanceof HttpError ? loadError.status : 0;
    return (
      <FailedScreen
        label="Movies"
        title={status === 502 ? 'Can’t Reach Radarr' : 'Can’t Load Movies'}
        message={loadError.message}
        onRetry={() => {
          fetchMovies(null);
        }}
      />
    );
  }

  const trimmedQuery = queryText.trim();

  return (
    <div
      ref={rootRef}
      onFocusCapture={(event) => {
        const target = event.target;
        if (target instanceof HTMLAnchorElement && bodyRef.current?.contains(target)) {
          focusedHrefRef.current = target.hash;
        } else {
          focusedHrefRef.current = null;
        }
      }}
    >
      <div className="titlebar">
        <h1 ref={headingRef} className="large" id="view-h" tabIndex={-1}>
          Movies
        </h1>
      </div>
      <div className="fbar">
        <form
          className="search"
          role="search"
          onSubmit={(event) => {
            event.preventDefault();
          }}
        >
          <Icon name="search" />
          <input
            ref={searchRef}
            type="search"
            aria-label="Search Movies"
            placeholder="Search"
            autoComplete="off"
            spellCheck={false}
            value={queryText}
            onChange={(event) => {
              setQueryText(event.target.value);
            }}
          />
        </form>
        <select
          className="btn sm"
          data-f=""
          aria-label="Show"
          value={statusFilter}
          onChange={(event) => {
            setStatusFilter(event.target.value);
          }}
        >
          <option value="">All</option>
          {Object.entries(STATUS_LABELS).map(([k, label]) => (
            <option key={k} value={k}>
              {label}
            </option>
          ))}
        </select>
      </div>

      <div ref={bodyRef} data-body="">
        {!movies ? (
          <Skeleton rows={3} />
        ) : movies.length === 0 ? (
          <EmptyState
            icon="play"
            title="No Movies in Radarr"
            text="Add a movie in Radarr and it appears here."
          />
        ) : shownMovies.length === 0 ? (
          <EmptyState
            icon="search"
            title={trimmedQuery ? `No Results for “${trimmedQuery}”` : 'No Matching Movies'}
            action={
              <button
                className="btn"
                type="button"
                data-clear=""
                onClick={() => {
                  setQueryText('');
                  setStatusFilter('');
                  searchRef.current?.focus();
                }}
              >
                Clear
              </button>
            }
          />
        ) : (
          <div className="grid">
            {shownMovies.map((m) => {
              const hit = bestHit(m);
              const w = statusWord(m);
              const sub = [
                isUpgradeHit(hit) ? 'Upgrade available' : w,
                hit ? svc(displayTag(hit)) : '',
                hit?.height ? `${String(hit.height)}p` : '',
              ]
                .filter(Boolean)
                .join(' · ');
              const srName = [m.title, m.year ? String(m.year) : '', sub]
                .filter(Boolean)
                .join(', ');

              return (
                <a className="tile" href={`#/movies/${String(m.tmdbId)}`} key={m.tmdbId}>
                  {m.poster ? (
                    <div className="poster" aria-hidden="true">
                      <SafeImage src={m.poster} alt="" />
                      {w === 'Failed' ? (
                        <span className="flag bad">
                          <Icon name="bang" />
                          Failed
                        </span>
                      ) : null}
                    </div>
                  ) : (
                    <div className="poster type" data-hue={posterHue(m.tmdbId)} aria-hidden="true">
                      <span className="k">{m.year ?? ''}</span>
                      <span className="pt">{m.title}</span>
                      {w === 'Failed' ? (
                        <span className="flag bad">
                          <Icon name="bang" />
                          Failed
                        </span>
                      ) : null}
                    </div>
                  )}
                  {m.poster ? (
                    <div className="name ell" aria-hidden="true">
                      {m.title}
                    </div>
                  ) : null}
                  <span className="sr">{srName}</span>
                  <div className="sub ell" aria-hidden="true">
                    {sub}
                  </div>
                </a>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

export function MoviesScreen({ tmdb }: MoviesScreenProps) {
  if (!tmdb) {
    return <MoviesShelfView />;
  }
  return <MovieDetailScreen key={tmdb} tmdb={tmdb} />;
}
