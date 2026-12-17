import {
  Fragment,
  useCallback,
  useEffect,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState, useNavigation } from '../../app/index';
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
  qualityName,
  say,
  when,
} from '../../ui/index';
import { asAppState } from '../series/seriesHelpers';
import {
  asMoviesPayload,
  bestHit,
  displayTag,
  endedMarker,
  isUpgradeHit,
  movieRunIds,
  spokenLine,
  statusWord,
  suggestionHit,
  type MovieItem,
  type MovieSearchMatch,
} from './movieHelpers';

export interface MovieDetailScreenProps {
  tmdb: string;
}

function NoRadarrDetailView() {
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

export function MovieDetailScreen({ tmdb }: MovieDetailScreenProps) {
  const runtime = useAppRuntime();
  const { state: rawState, svc } = useAppState();
  const { setActiveTitleLabel, goBackTo } = useNavigation();
  const state = asAppState(rawState);

  const numericTmdb = Number(tmdb);
  const cachedPayload = asMoviesPayload(runtime.queryClient.getQueryData(queryKeys.movies));
  const initialMovie = cachedPayload?.radarr
    ? (cachedPayload.movies.find((x) => x.tmdbId === numericTmdb) ?? null)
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
  const [errorSlot, setErrorSlot] = useState<{
    where: 'hero' | 'found' | 'setup';
    message: string;
  } | null>(null);

  const formRef = useRef<HTMLFormElement | null>(null);
  const mountedRef = useRef(true);
  const askedRef = useRef(0);
  const seenEndedRef = useRef<number | null>(null);
  const lastEndedRef = useRef(0);
  const formDirtyRef = useRef(formDirty);
  useEffect(() => {
    formDirtyRef.current = formDirty;
  }, [formDirty]);

  useEffect(() => {
    if (movie?.title) {
      setActiveTitleLabel(movie.title);
    }
  }, [movie?.title, setActiveTitleLabel]);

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
    return <NoRadarrDetailView />;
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
    void runtime.http.request(url, { method, body }).then(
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

  const handleBackClick = (event: SyntheticEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    goBackTo('/movies');
  };

  return (
    <>
      <div className="navrow wide-only">
        <a className="back" href="#/movies" onClick={handleBackClick}>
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
            onClick={handleBackClick}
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
