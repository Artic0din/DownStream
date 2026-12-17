import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import { queryKeys, type MoviesPayload } from '../../query/index';
import {
  Banner,
  DecisionView,
  EmptyState,
  FailedScreen,
  Icon,
  SafeImage,
  ServiceLogo,
  ServiceLogos,
  Skeleton,
  day,
  fullFile,
  language,
  posterHue,
  qualityName,
  say,
  when,
  type EpisodeFileInfo,
  type ProfileDecision,
} from '../../ui/index';
import { asAppState } from '../series/seriesHelpers';

export interface MoviesScreenProps {
  tmdb?: string;
}

interface MovieDecision extends ProfileDecision {
  movieFileId?: number | null;
  comparison?: ProfileDecision['comparison'] & {
    upgrade?: boolean;
  };
}

interface MovieSearchMatch {
  service: string;
  display_service?: string;
  title?: string;
  catalog?: string;
  height?: number | null;
  quality?: string | null;
  track_error?: string | null;
  ladder_fit?: boolean;
  ladder_step?: number | string | null;
  step_label?: string | null;
  audio?: string[];
  subtitles?: string[];
  decision?: MovieDecision | null;
}

interface MovieSearchFailure {
  service: string;
  reason: string;
}

interface MovieSearchInfo {
  searched: string[];
  searched_at: number;
  matches: MovieSearchMatch[];
  failures: MovieSearchFailure[];
}

interface MovieSetup {
  ladder?: string;
  [key: string]: unknown;
}

interface MovieItem {
  id?: number;
  tmdbId: number;
  title: string;
  year?: number | string | null;
  overview?: string | null;
  poster?: string | null;
  fanart?: string | null;
  status: string;
  why?: string | null;
  waiting?: boolean;
  inCinemas?: string | null;
  digitalRelease?: string | null;
  physicalRelease?: string | null;
  file?: EpisodeFileInfo | null;
  search?: MovieSearchInfo | null;
  setup?: MovieSetup;
}

interface TypedMoviesPayload {
  radarr: boolean;
  ended?: number;
  movies: MovieItem[];
}

interface SavedShelfState {
  query: string;
  status: string;
  scroll: number;
  href?: string;
}

const STATUS_LABELS: Record<string, string> = {
  missing: 'Missing',
  downloading: 'Downloading',
  imported: 'On Disk',
};

let savedShelfCache: SavedShelfState = { query: '', status: '', scroll: 0 };

function statusWord(m: MovieItem): string {
  if (m.why && m.status === 'missing') {
    return 'Failed';
  }
  return STATUS_LABELS[m.status] ?? m.status;
}

function displayTag(h: MovieSearchMatch): string {
  return h.display_service || h.service;
}

function isUpgradeHit(hit: MovieSearchMatch | null | undefined): boolean {
  return Boolean(hit?.decision?.comparison?.upgrade);
}

function suggestionHit(search: MovieSearchInfo | null | undefined): MovieSearchMatch | undefined {
  return search?.matches.find((h) => Boolean(h.ladder_fit) && isUpgradeHit(h));
}

function bestHit(m: MovieItem): MovieSearchMatch | undefined {
  if (m.status === 'downloading') {
    return undefined;
  }
  return suggestionHit(m.search) ?? m.search?.matches.find((h) => Boolean(h.ladder_fit));
}

function endedMarker(queue: string): number {
  const parts = queue.split('~');
  return Number(parts[1] || 0);
}

function movieRunIds(
  cards: ReadonlyArray<{ id: string; tvdbId?: unknown; episodeId?: unknown; childId?: unknown }>,
  tmdb = '',
): string {
  return cards
    .filter(
      (c) =>
        c.tvdbId == null &&
        c.episodeId == null &&
        (!tmdb ||
          !c.childId ||
          c.childId === `tmdb-${tmdb}` ||
          (typeof c.childId === 'string' && c.childId.endsWith(`:tmdb-${tmdb}`))),
    )
    .map((c) => c.id)
    .sort()
    .join(',');
}

function spokenLine(label: string, codes: readonly string[] | undefined): string {
  if (!codes?.length) {
    return '';
  }
  return `${label}: ${codes.slice(0, 4).map(language).join(', ')}${
    codes.length > 4 ? ` +${String(codes.length - 4)}` : ''
  }`;
}

function asMoviesPayload(raw: unknown): TypedMoviesPayload | undefined {
  if (!raw || typeof raw !== 'object') {
    return undefined;
  }
  const obj = raw as Partial<TypedMoviesPayload>;
  if (typeof obj.radarr !== 'boolean' || !Array.isArray(obj.movies)) {
    return undefined;
  }
  return obj as TypedMoviesPayload;
}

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

function MovieDetailView({ tmdb }: { tmdb: string }) {
  const runtime = useAppRuntime();
  const { state: rawState, svc } = useAppState();
  const state = asAppState(rawState);

  const numericTmdb = Number(tmdb);
  const cachedPayload = asMoviesPayload(runtime.queryClient.getQueryData(queryKeys.movies));
  const initialMovie =
    cachedPayload?.radarr
      ? cachedPayload.movies.find((x) => x.tmdbId === numericTmdb) ?? null
      : null;

  const [radarrConfigured, setRadarrConfigured] = useState<boolean>(
    cachedPayload ? cachedPayload.radarr : true,
  );
  const [movie, setMovie] = useState<MovieItem | null>(initialMovie);
  const [notFound, setNotFound] = useState(false);
  const [loadError, setLoadError] = useState<Error | null>(null);

  const [ladderValue, setLadderValue] = useState<string>(initialMovie?.setup?.ladder ?? '');
  const [formDirty, setFormDirty] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [errorSlot, setErrorSlot] = useState<{ where: 'hero' | 'found' | 'setup'; message: string } | null>(null);

  const formRef = useRef<HTMLFormElement | null>(null);
  const mountedRef = useRef(true);
  const askedRef = useRef(0);
  const seenEndedRef = useRef<number | null>(null);
  const lastEndedRef = useRef(0);
  const formDirtyRef = useRef(formDirty);
  useEffect(() => {
    formDirtyRef.current = formDirty;
  }, [formDirty]);

  const loadMovie = useCallback(
    (initialKeepDraft: boolean) => {
      const run = (keepDraft: boolean) => {
        const now = ++askedRef.current;
        void runtime.http.request<MoviesPayload>('/api/movies').then(
          (raw) => {
            if (!mountedRef.current || now !== askedRef.current) {
              return;
            }
            runtime.queryClient.setQueryData(queryKeys.movies, raw);
            const data = asMoviesPayload(raw);
            if (!data) {
              return;
            }
            const isFirst = seenEndedRef.current === null;
            const endedVal = data.ended ?? 0;
            seenEndedRef.current = endedVal;
            setLoadError(null);
            setRadarrConfigured(data.radarr);
            if (!data.radarr) {
              setMovie(null);
              return;
            }
            const found = data.movies.find((x) => x.tmdbId === numericTmdb) ?? null;
            if (!found) {
              setMovie(null);
              setNotFound(true);
              return;
            }
            setNotFound(false);
            setMovie(found);
            const hold =
              keepDraft &&
              (formDirtyRef.current || Boolean(formRef.current?.matches(':focus-within')));
            if (!hold) {
              setLadderValue(found.setup?.ladder ?? '');
              setFormDirty(false);
            }
            if (isFirst && lastEndedRef.current > endedVal) {
              seenEndedRef.current = lastEndedRef.current;
              run(true);
            }
          },
          (caught: unknown) => {
            if (!mountedRef.current || now !== askedRef.current) {
              return;
            }
            setLoadError(caught instanceof Error ? caught : new Error(String(caught)));
          },
        );
      };
      run(initialKeepDraft);
    },
    [runtime, numericTmdb],
  );

  useEffect(() => {
    mountedRef.current = true;
    seenEndedRef.current = null;
    lastEndedRef.current = 0;
    loadMovie(Boolean(initialMovie));

    let lastIds: string | null = null;
    const stopLive = runtime.live.subscribe((cards, queue) => {
      const nowIds = movieRunIds(cards, tmdb);
      const nextEnded = endedMarker(queue);
      lastEndedRef.current = nextEnded;
      const more = nextEnded !== (seenEndedRef.current ?? nextEnded);
      if (more || (lastIds !== null && nowIds !== lastIds)) {
        if (more) {
          seenEndedRef.current = nextEnded;
        }
        loadMovie(true);
      }
      lastIds = nowIds;
    });

    return () => {
      mountedRef.current = false;
      stopLive();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tmdb, runtime, loadMovie]);

  if (!radarrConfigured) {
    return <NoRadarrView />;
  }

  if (!movie && loadError) {
    const status = loadError instanceof HttpError ? loadError.status : 0;
    return (
      <FailedScreen
        label="Movies"
        title={status === 502 ? 'Can’t Reach Radarr' : 'Can’t Load Movies'}
        message={loadError.message}
        onRetry={() => {
          loadMovie(false);
        }}
      />
    );
  }

  if (notFound) {
    return (
      <FailedScreen
        label="Movies"
        title="Can’t Find This Movie"
        message="Radarr doesn’t list it any more."
        onRetry={() => {
          loadMovie(false);
        }}
      />
    );
  }

  if (!movie) {
    return (
      <>
        <h1 className="sr" id="view-h" tabIndex={-1}>
          Movies
        </h1>
        <div className="sk feature-sk" aria-hidden="true" />
        <Skeleton rows={3} />
      </>
    );
  }

  const imported = movie.status === 'imported';
  const top = bestHit(movie);
  const retry = movie.status !== 'downloading' && Boolean(movie.waiting);
  const disk = fullFile(movie.file);
  const ladders: Array<[string, string]> = [
    ['', 'Default'],
    ['off', 'Off'],
    ...(state?.config.quality_ladders ?? []).map((l): [string, string] => [l.name, l.name]),
  ];

  const runAction = (
    key: string,
    where: 'hero' | 'found' | 'setup',
    url: string,
    body: unknown,
    method: 'POST' | 'PUT',
    doneMessage: (answer: unknown) => string,
    keepDraft = true,
  ) => {
    if (busyAction !== null) {
      return;
    }
    setBusyAction(key);
    setErrorSlot(null);
    void runtime.http
      .request(url, { method, body })
      .then(
        (answer) => {
          if (!mountedRef.current) {
            return;
          }
          setBusyAction(null);
          say(doneMessage(answer));
          loadMovie(keepDraft);
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setBusyAction(null);
          const message = caught instanceof Error ? caught.message : String(caught);
          setErrorSlot({ where, message });
        },
      );
  };

  const triggerDownload = (
    key: string,
    where: 'hero' | 'found',
    hit: MovieSearchMatch | undefined,
  ) => {
    const body: Record<string, unknown> = {
      ...(hit
        ? {
            service: hit.service,
            title: hit.title,
            ...(hit.catalog ? { catalog: hit.catalog } : {}),
            ...(hit.decision?.stamp !== undefined ? { profile_stamp: hit.decision.stamp } : {}),
            ...(hit.decision?.movieFileId !== undefined
              ? { movieFileId: hit.decision.movieFileId }
              : {}),
            ...(isUpgradeHit(hit) ? { profile_upgrade: true } : {}),
          }
        : imported
          ? { retry: true }
          : {}),
      ...(imported ? { replace: true } : {}),
    };
    runAction(
      key,
      where,
      `/api/movies/${String(movie.tmdbId)}/download`,
      body,
      'POST',
      () => `${movie.title} ${retry ? 'handed to Radarr' : 'queued'}`,
      true,
    );
  };

  const handleSearch = () => {
    runAction(
      'search',
      'hero',
      `/api/movies/${String(movie.tmdbId)}/search`,
      {},
      'POST',
      (answer) => {
        const matches = (answer as { matches?: unknown[] } | null)?.matches ?? [];
        return matches.length
          ? `Found on ${String(matches.length)} service${matches.length === 1 ? '' : 's'}`
          : 'Not found';
      },
      true,
    );
  };

  const handleSavePrefs = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    runAction(
      'save',
      'setup',
      `/api/movies/${String(movie.tmdbId)}`,
      { ladder: ladderValue },
      'PUT',
      () => 'Saved',
      false,
    );
  };

  const metaParts = [
    movie.year ? String(movie.year) : '',
    !(imported && disk) ? statusWord(movie) : '',
  ].filter(Boolean);

  const search = movie.search;
  const verb = imported ? 'Redownload' : 'Download';
  const recommended = search
    ? imported
      ? suggestionHit(search)
      : search.matches.find((h) => Boolean(h.ladder_fit))
    : undefined;

  const searchButton = search ? (
    <button
      className="icon-btn"
      type="button"
      data-search=""
      aria-label={busyAction === 'search' ? 'Searching' : 'Search Again'}
      title="Search Again"
      aria-busy={busyAction === 'search' ? 'true' : undefined}
      onClick={handleSearch}
    >
      {busyAction === 'search' ? <span className="spin" /> : <Icon name="search" />}
    </button>
  ) : (
    <button
      className="btn primary"
      type="button"
      data-search=""
      aria-busy={busyAction === 'search' ? 'true' : undefined}
      aria-label={busyAction === 'search' ? 'Searching' : undefined}
      onClick={handleSearch}
    >
      {busyAction === 'search' ? (
        <span className="spin" />
      ) : (
        <>
          <Icon name="search" />
          Search Services
        </>
      )}
    </button>
  );

  const isLong = Array.from(movie.title).length > 24;

  return (
    <>
      <div className="navrow wide-only">
        <a className="back" href="#/movies">
          <Icon name="back" />
          Movies
        </a>
      </div>

      <section className="stage hero" aria-labelledby="view-h">
        <div className="in">
          {movie.fanart ? (
            <div className="art">
              <SafeImage src={movie.fanart} alt="" />
            </div>
          ) : null}
          <a
            className="icon-btn glass backbtn narrow-only"
            href="#/movies"
            aria-label="Back to Movies"
          >
            <Icon name="back" />
          </a>
          <div className="copy">
            <h1 className="logo" id="view-h" tabIndex={-1}>
              <span className={isLong ? 'tt long' : 'tt'}>{movie.title}</span>
            </h1>
            <div className="meta">
              {metaParts.map((part, idx) => (
                <Fragment key={idx}>
                  {idx > 0 ? <span aria-hidden="true">·</span> : null}
                  {part}
                </Fragment>
              ))}
            </div>
            {movie.overview ? <p className="over clamp3">{movie.overview}</p> : null}
            <div className="acts">
              {movie.status === 'downloading' ? (
                <a className="btn" href="#/downloads">
                  Open Downloads
                </a>
              ) : retry ? (
                <button
                  className="btn primary"
                  type="button"
                  data-dl=""
                  aria-busy={busyAction === 'dl-hero' ? 'true' : undefined}
                  aria-label={busyAction === 'dl-hero' ? 'Importing' : undefined}
                  onClick={() => {
                    triggerDownload('dl-hero', 'hero', undefined);
                  }}
                >
                  {busyAction === 'dl-hero' ? (
                    <span className="spin" />
                  ) : (
                    <>
                      <Icon name="retry" />
                      Retry Import
                    </>
                  )}
                </button>
              ) : top ? (
                <>
                  <button
                    className="btn primary"
                    type="button"
                    data-dl=""
                    aria-busy={busyAction === 'dl-hero' ? 'true' : undefined}
                    aria-label={busyAction === 'dl-hero' ? 'Downloading' : undefined}
                    onClick={() => {
                      triggerDownload('dl-hero', 'hero', top);
                    }}
                  >
                    {busyAction === 'dl-hero' ? (
                      <span className="spin" />
                    ) : (
                      <>
                        <Icon name="down" />
                        {isUpgradeHit(top)
                          ? 'Upgrade'
                          : imported
                            ? 'Redownload Best'
                            : 'Download Best'}
                      </>
                    )}
                  </button>
                  {searchButton}
                </>
              ) : (
                searchButton
              )}
              <ServiceLogos
                tags={(search?.matches ?? []).map(displayTag)}
                resolveServiceName={svc}
              />
            </div>
          </div>
        </div>
      </section>

      {errorSlot?.where === 'hero' ? (
        <p className="fnote bad" data-err="" role="alert">
          <Icon name="alert" />
          {errorSlot.message}
        </p>
      ) : null}

      {movie.why ? (
        <Banner
          tone="bad"
          icon="bang"
          title={movie.waiting ? 'Last Import Failed' : 'Last Download Failed'}
          text={movie.why}
        />
      ) : null}

      {disk ? (
        <p className="sec qmeta">
          <strong>On disk</strong>
          {` · ${disk}`}
        </p>
      ) : null}

      {search ? (
        <section data-found="" aria-labelledby="mv-found">
          <div className="sec">
            <h2 id="mv-found">Available On</h2>
          </div>
          {search.matches.length > 0 ? (
            <div className="group" role="list">
              {search.matches.map((h, i) => {
                const tag = displayTag(h);
                const label = isUpgradeHit(h) ? 'Upgrade' : verb;
                const audioLine = spokenLine('Audio', h.audio);
                const subsLine = spokenLine('Subtitles', h.subtitles);
                const rowBusy = busyAction === `get-${String(i)}`;
                const disabled =
                  movie.status === 'downloading' || Boolean(movie.waiting) || !h.ladder_fit;

                return (
                  <div className="cell lead" role="listitem" key={`${tag}-${String(i)}`}>
                    <ServiceLogo tag={tag} resolveServiceName={svc} />
                    <div>
                      <div className="t">{svc(tag)}</div>
                      {h.quality ? <div className="s">{qualityName(h.quality)}</div> : null}
                      {h.track_error ? (
                        <div className="s bad">{h.track_error}</div>
                      ) : h.decision ? (
                        <DecisionView
                          decision={h.decision}
                          recommended={h === recommended}
                          resolveServiceName={svc}
                        />
                      ) : h.step_label ? (
                        <div className="s">
                          <span className="qpill">
                            {`Step ${String(h.ladder_step ?? '')}: ${qualityName(h.step_label)}`}
                          </span>
                        </div>
                      ) : null}
                      {audioLine ? <div className="s">{audioLine}</div> : null}
                      {subsLine ? <div className="s">{subsLine}</div> : null}
                    </div>
                    <button
                      className="btn sm"
                      type="button"
                      data-get={i}
                      aria-label={rowBusy ? 'Downloading' : `${label} from ${svc(tag)}`}
                      aria-busy={rowBusy ? 'true' : undefined}
                      disabled={disabled}
                      onClick={() => {
                        triggerDownload(`get-${String(i)}`, 'found', h);
                      }}
                    >
                      {rowBusy ? <span className="spin" /> : label}
                    </button>
                  </div>
                );
              })}
            </div>
          ) : search.searched.length > 0 ? (
            <EmptyState icon="search" title="Not Found on Configured Services" />
          ) : (
            <EmptyState
              icon="key"
              title="No Services to Search"
              action={
                <a className="btn primary" href="#/services">
                  Connect a Service
                </a>
              }
            />
          )}
          {errorSlot?.where === 'found' ? (
            <p className="fnote bad" data-err="" role="alert">
              <Icon name="alert" />
              {errorSlot.message}
            </p>
          ) : null}
          {search.searched.length > 0 ? (
            <p className="fnote">
              {`Searched ${String(search.searched.length)} service${
                search.searched.length === 1 ? '' : 's'
              } · ${when(search.searched_at * 1000)}`}
            </p>
          ) : null}
          {search.failures.map((f, idx) => (
            <p className="fnote bad" key={`${f.service}-${String(idx)}`}>
              <Icon name="alert" />
              <span>{`${svc(f.service)}: ${f.reason}`}</span>
            </p>
          ))}
        </section>
      ) : null}

      <section aria-labelledby="mv-dates">
        <div className="sec">
          <h2 id="mv-dates">Release Dates</h2>
        </div>
        <div className="group">
          {(
            [
              ['Theatrical', movie.inCinemas],
              ['Digital', movie.digitalRelease],
              ['Physical', movie.physicalRelease],
            ] as const
          ).map(([label, dateStr]) => (
            <div className="cell" key={label}>
              <span>{label}</span>{' '}
              <span className="trail num">
                {dateStr ? day(dateStr, { timeZone: 'UTC', dateStyle: 'medium' }) : 'Unknown'}
              </span>
            </div>
          ))}
        </div>
      </section>

      <form ref={formRef} data-setup="" noValidate onSubmit={handleSavePrefs}>
        <div className="sec">
          <h2 id="mv-setup">Preferences</h2>
        </div>
        <div className="group" role="group" aria-labelledby="mv-setup">
          <div className="fcell">
            <label htmlFor="mv-ladder">Quality</label>
            <select
              className="field"
              id="mv-ladder"
              name="ladder"
              value={ladderValue}
              onChange={(event) => {
                setLadderValue(event.target.value);
                setFormDirty(true);
              }}
            >
              {ladders.map(([v, l]) => (
                <option key={v} value={v}>
                  {l}
                </option>
              ))}
            </select>
          </div>
        </div>
        <div className="stack">
          <button
            className="btn primary block lg"
            type="submit"
            aria-busy={busyAction === 'save' ? 'true' : undefined}
            aria-label={busyAction === 'save' ? 'Saving' : undefined}
          >
            {busyAction === 'save' ? <span className="spin" /> : 'Save'}
          </button>
        </div>
        {errorSlot?.where === 'setup' ? (
          <p className="fnote bad" data-err="" role="alert">
            <Icon name="alert" />
            {errorSlot.message}
          </p>
        ) : null}
      </form>
    </>
  );
}

export function MoviesScreen({ tmdb }: MoviesScreenProps) {
  if (!tmdb) {
    return <MoviesShelfView />;
  }
  return <MovieDetailView key={tmdb} tmdb={tmdb} />;
}
