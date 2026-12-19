import { MonitorButton } from '../../ui/journeys/MonitorButton';
import { TrackReview, type Tracks } from '../../ui/journeys/TrackReview';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState, useNavigation } from '../../app/index';
import { queryKeys, type MoviesPayload } from '../../query/index';
import {
  ServiceOfferList,
  buildSignInHref,
  formatDiskPills,
  offerActionLabel,
  type ServiceOfferActionKind,
  type ServiceOfferItem,
} from '../../ui/AvailabilityParts';
import {
  Banner,
  DecisionView,
  DetailPoster,
  EmptyState,
  FailedScreen,
  Icon,
  Skeleton,
  day,
  qualityName,
  say,
  seat,
  unseatFrom,
  when,
} from '../../ui/index';
import { asAppState } from '../series/seriesHelpers';
import {
  UNSEARCHED_FILE,
  asMoviesPayload,
  displayTag,
  endedMarker,
  isUpgradeHit,
  movieRunIds,
  searchCoversFile,
  searchedAnotherFile,
  spokenLine,
  statusWord,
  suggestionHit,
  type MovieItem,
  type MovieSearchMatch,
} from './movieHelpers';

export interface MovieDetailScreenProps {
  tmdb: string;
}

interface PendingMovieAction {
  readonly fileId: number | null;
  readonly key: string;
  readonly hit: MovieSearchMatch;
  readonly kind: ServiceOfferActionKind;
}

const AUTH_FAILURE_RE = /sign\s*in|auth|cookie|login|expired|credential/i;

function formatCalendarDate(raw: string): string {
  const dateOnly = /^(\d{4})-(\d{2})-(\d{2})/.exec(raw);
  const parsed = dateOnly
    ? new Date(Number(dateOnly[1]), Number(dateOnly[2]) - 1, Number(dateOnly[3]))
    : new Date(raw);
  if (!Number.isFinite(parsed.getTime())) {
    return raw;
  }
  return day(parsed, { day: 'numeric', month: 'short', year: 'numeric' });
}

function preferredReleaseDate(movie: MovieItem): string | null {
  return movie.digitalRelease || movie.physicalRelease || movie.inCinemas || null;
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
  const [pendingAction, setPendingAction] = useState<PendingMovieAction | null>(null);

  const formRef = useRef<HTMLFormElement | null>(null);
  const previewDialogRef = useRef<HTMLDialogElement | null>(null);
  const mountedRef = useRef(true);
  const askedRef = useRef(0);
  const shownRef = useRef(0); // the newest refresh that succeeded: only then is an older answer stale
  const seenEndedRef = useRef<number | null>(null);
  const lastEndedRef = useRef<number | null>(null);
  const formDirtyRef = useRef(formDirty);
  useEffect(() => {
    formDirtyRef.current = formDirty;
  }, [formDirty]);

  useEffect(() => {
    if (movie?.title) {
      setActiveTitleLabel(movie.title);
    }
  }, [movie?.title, setActiveTitleLabel]);

  const closePreview = () => {
    setPendingAction(null);
  };

  useLayoutEffect(() => {
    const dialog = previewDialogRef.current;
    if (!dialog) {
      return undefined;
    }
    if (!pendingAction) {
      unseatFrom(dialog);
      closeDialog(dialog);
      seat();
      return undefined;
    }
    const returnFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    openDialog(dialog);
    seat();
    const onCancel = (event: Event) => {
      event.preventDefault();
      setPendingAction(null);
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      unseatFrom(dialog);
      closeDialog(dialog);
      seat();
      if (returnFocus?.isConnected) {
        queueMicrotask(() => {
          if (returnFocus.isConnected) {
            returnFocus.focus({ preventScroll: true });
          }
        });
      }
    };
  }, [pendingAction]);

  const loadMovie = useCallback(
    (initialKeepDraft: boolean, refresh = false) => {
      const run = (keepDraft: boolean) => {
        const now = ++askedRef.current;
        const shown = shownRef.current;
        void runtime.http.request<MoviesPayload>(refresh ? '/api/movies?refresh=1' : '/api/movies').then(
          (raw) => {
            if (!mountedRef.current || now <= shownRef.current) {
              return;
            }
            shownRef.current = now;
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
            // any difference, not only a higher count: a restarted server can count from lower down
            if (isFirst && lastEndedRef.current !== null && lastEndedRef.current !== endedVal) {
              seenEndedRef.current = lastEndedRef.current;
              run(true);
            }
          },
          (caught: unknown) => {
            // an answer shown since this was asked stands, though it only says the movie is gone
            if (!mountedRef.current || now !== askedRef.current || shown !== shownRef.current) {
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
    lastEndedRef.current = null;
    loadMovie(Boolean(initialMovie));

    let lastIds: string | null = null;
    const stopLive = runtime.live.subscribe((cards, queue) => {
      const nowIds = movieRunIds(cards, tmdb);
      const nextEnded = endedMarker(queue);
      // no answer yet, and none may come if the server restarted: the stream's own last count is compared
      const more = nextEnded !== (seenEndedRef.current ?? lastEndedRef.current ?? nextEnded);
      lastEndedRef.current = nextEnded;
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

  const imported = movie?.status === 'imported';
  const diskPills = useMemo(() => formatDiskPills(movie?.file), [movie?.file]);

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

  const retry = movie.status !== 'downloading' && Boolean(movie.waiting);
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
    refresh?: (answer: unknown) => boolean,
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
        loadMovie(keepDraft, refresh?.(answer));
      },
      (caught: unknown) => {
        if (!mountedRef.current) {
          return;
        }
        setBusyAction(null);
        const message = caught instanceof Error ? caught.message : String(caught);
        setErrorSlot({ where, message });
        if (caught instanceof HttpError && caught.status === 409) loadMovie(true, true);
      },
    );
  };

  const triggerDownload = (
    key: string,
    where: 'hero' | 'found',
    hit: MovieSearchMatch | undefined,
    tracks?: Tracks,
    fileId?: number | null,
  ) => {
    const body: Record<string, unknown> = {
      ...(hit
        ? {
            service: hit.service,
            title: hit.title,
            ...(hit.catalog ? { catalog: hit.catalog } : {}),
            ...(hit.decision?.stamp !== undefined ? { profile_stamp: hit.decision.stamp } : {}),
            ...(fileId ? { movieFileId: hit.decision?.movieFileId ?? movie.search?.movie_file_id } : {}),
            ...(tracks?.audio || tracks?.subtitles ? { tracks: {
              ...(tracks.audio ? { audio: tracks.audio } : {}),
              ...(tracks.subtitles ? { subtitles: tracks.subtitles } : {}),
            } } : {}),
            ...(isUpgradeHit(hit) ? { profile_upgrade: true } : {}),
          }
        : imported
          ? { retry: true, movieFileId: movie.movieFileId }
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
      'found',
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
      (answer) => searchedAnotherFile(answer, movie),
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

  const handleBackClick = (event: SyntheticEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    goBackTo('/movies');
  };

  const search = movie.search;
  const covered = searchCoversFile(movie);
  const recommended = search
    ? imported
      ? suggestionHit(search)
      : search.matches.find((h) => Boolean(h.ladder_fit))
    : undefined;

  const returnHash = `#/movies/${String(movie.tmdbId)}`;

  const authFailures = (search?.failures ?? []).filter(
    (f) =>
      Boolean(state?.authentication?.[f.service]?.needs_user_action) ||
      AUTH_FAILURE_RE.test(f.reason),
  );
  const nonAuthFailures = (search?.failures ?? []).filter(
    (f) =>
      !state?.authentication?.[f.service]?.needs_user_action && !AUTH_FAILURE_RE.test(f.reason),
  );

  const seenOfferServices = new Set<string>();
  const offerItems: ServiceOfferItem[] = [];

  for (const [i, h] of (search?.matches ?? []).entries()) {
    const tag = displayTag(h);
    seenOfferServices.add(h.service);
    const kind: ServiceOfferActionKind = !imported
      ? 'download'
      : isUpgradeHit(h)
        ? 'upgrade'
        : 'replace';
    const needsSignIn = Boolean(state?.authentication?.[h.service]?.needs_user_action);
    const qualityFact = h.quality
      ? qualityName(h.quality)
      : h.height
        ? `${String(h.height)}p`
        : '';
    const secondaryLine = [
      spokenLine('Audio', h.audio),
      spokenLine('Subtitles', h.subtitles),
    ]
      .filter(Boolean)
      .join(' · ');
    const actionKey = `get-${String(i)}`;
    const rowBusy = busyAction === actionKey;
    const disabled =
      busyAction !== null || movie.status === 'downloading' || Boolean(movie.waiting) || !h.ladder_fit || (imported && !movie.movieFileId) || !covered;

    const retryCheck = !h.ladder_fit && !!h.track_error && !h.track_error.startsWith('Outside quality ladder ');
    const extraContent = h.track_error ? null : h.decision ? (
      <DecisionView
        decision={h.decision}
        recommended={h === recommended}
        resolveServiceName={svc}
      />
    ) : h.step_label ? (
      <span className="detail-pill">
        {`Step ${String(h.ladder_step ?? '')}: ${qualityName(h.step_label)}`}
      </span>
    ) : !h.ladder_fit && search?.ladder_name ? (
      <span className="detail-pill">
        {`Outside quality ladder ${search.ladder_name}`}
      </span>
    ) : null;

    offerItems.push({
      key: `${tag}-${String(i)}`,
      tag: h.service,
      displayTag: tag,
      facts: qualityFact ? [qualityFact] : [],
      secondaryLine: secondaryLine || null,
      errorText: h.track_error ?? null,
      extraContent,
      needsSignIn,
      signInHref: buildSignInHref(h.service, returnHash),
      actionKind: kind,
      actionDisabled: retryCheck ? busyAction !== null : disabled,
      actionLabel: retryCheck ? 'Retry' : offerActionLabel(kind),
      actionBusy: rowBusy,
      actionAriaLabel: retryCheck ? `Retry ${svc(tag)}` : `${offerActionLabel(kind)} from ${svc(tag)}`,
      onAction: retryCheck ? undefined : () => {
        setPendingAction({ key: actionKey, hit: h, kind, fileId: movie.movieFileId ?? null });
      },
    });
  }

  for (const [idx, failure] of authFailures.entries()) {
    if (seenOfferServices.has(failure.service)) {
      continue;
    }
    seenOfferServices.add(failure.service);
    offerItems.push({
      key: `auth-${failure.service}-${String(idx)}`,
      tag: failure.service,
      facts: [failure.reason || 'Sign in to check availability'],
      needsSignIn: true,
      signInHref: buildSignInHref(failure.service, returnHash),
    });
  }

  for (const failure of nonAuthFailures) {
    if (seenOfferServices.has(failure.service)) continue;
    seenOfferServices.add(failure.service);
    offerItems.push({
      key: failure.service, tag: failure.service, errorText: failure.reason || 'Check failed',
      actionLabel: 'Retry', actionDisabled: busyAction !== null,
    });
  }

  const bestDate = preferredReleaseDate(movie);
  const subtitle = bestDate
    ? `Release Date · ${formatCalendarDate(bestDate)}`
    : movie.year
      ? String(movie.year)
      : '';

  const previewTargetQuality = pendingAction
    ? qualityName(
        pendingAction.hit.quality ??
          (pendingAction.hit.height ? `${String(pendingAction.hit.height)}p` : ''),
      )
    : '';
  const previewServiceName = pendingAction ? svc(displayTag(pendingAction.hit)) : '';
  const previewDiffLine = pendingAction
    ? imported
      ? `Replace ${diskPills.summary || 'file on disk'} with ${previewTargetQuality || previewServiceName}`
      : `Download ${previewTargetQuality || previewServiceName}`
    : '';

  return (
    <div className="detail-page">
      <div className="detail-nav">
        <a className="back" href="#/movies" onClick={handleBackClick}>
          <Icon name="back" />
          Back to Movies
        </a>
        <MonitorButton key={movie.tmdbId} url={`/api/movies/${String(movie.tmdbId)}/monitored`} id={movie.id}
          monitored={movie.monitored} refresh={() => { loadMovie(true); }} />
      </div>

      <section className="detail-head" aria-labelledby="view-h">
        <DetailPoster src={movie.poster} title={movie.title} titleId={movie.tmdbId} />
        <div className="detail-head-body">
          <h1 id="view-h" tabIndex={-1}>
            {movie.title}
          </h1>
          {subtitle ? <p className="detail-meta">{subtitle}</p> : null}
          <div className="detail-pills">
            {imported ? (
              <>
                <span className="detail-pill good">On disk</span>
                {diskPills.video ? <span className="detail-pill">{diskPills.video}</span> : null}
                {diskPills.audio ? <span className="detail-pill">{diskPills.audio}</span> : null}
                {diskPills.size ? <span className="detail-pill">{diskPills.size}</span> : null}
              </>
            ) : movie.status === 'downloading' ? (
              <span className="detail-pill">Downloading</span>
            ) : (
              <span className={movie.why ? 'detail-pill bad' : 'detail-pill warn'}>
                {statusWord(movie)}
              </span>
            )}
          </div>
          {movie.status === 'downloading' || retry ? (
            <div className="detail-head-actions">
              {movie.status === 'downloading' ? (
                <a className="btn sm" href="#/downloads">
                  Open Downloads
                </a>
              ) : null}
              {retry ? (
                <button
                  className="btn sm primary"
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
              ) : null}
            </div>
          ) : null}
          {movie.overview ? <p className="detail-overview clamp3">{movie.overview}</p> : null}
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

      <section data-found="" aria-labelledby="mv-found">
        <div className="sec">
          <h2 id="mv-found">Available On</h2>
          <button
            className="icon-btn"
            type="button"
            data-search=""
            aria-busy={busyAction === 'search' ? 'true' : undefined}
            aria-label={busyAction === 'search' ? 'Checking' : search ? 'Check Again' : 'Search Services'}
            onClick={handleSearch}
          >
            {busyAction === 'search' ? <span className="spin" /> : <Icon name="search" />}
          </button>
        </div>

        {search ? (
          offerItems.length > 0 ? (
            <ServiceOfferList items={offerItems} variant="cards" resolveServiceName={svc} onRetry={handleSearch} />
          ) : search.searched.length > 0 ? (
            <EmptyState icon="tray" title="Not Found on Configured Services" />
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
          )
        ) : (
          <EmptyState
            icon="clock"
            title="Not Checked Yet"
            text="Check your connected services to see available versions."
          />
        )}

        {errorSlot?.where === 'found' ? (
          <div className="fnote bad" data-err="">
            <Icon name="alert" />
            <span role="alert">{errorSlot.message}</span>
            <button type="button" className="btn sm" onClick={handleSearch} disabled={busyAction !== null}>Review again</button>
          </div>
        ) : covered ? null : (
          <p className="fnote">{UNSEARCHED_FILE}</p>
        )}

        {search && search.searched.length > 0 ? (
          <p className="fnote">
            {`Searched ${String(search.searched.length)} service${
              search.searched.length === 1 ? '' : 's'
            } · ${when(search.searched_at * 1000)}`}
          </p>
        ) : null}

      </section>

      <section aria-labelledby="mv-dates">
        <div className="sec">
          <h2 id="mv-dates">Release Dates</h2>
        </div>
        <div className="group">
          {(
            [
              ['Digital', movie.digitalRelease],
              ['Physical', movie.physicalRelease],
              ['Theatrical', movie.inCinemas],
            ] as const
          ).map(([label, dateStr]) => (
            <div className="cell" key={label}>
              <span>{label}</span>{' '}
              <span className="trail num">
                {dateStr ? formatCalendarDate(dateStr) : 'Unknown'}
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

      <dialog
        ref={previewDialogRef}
        className="detail-dialog"
        aria-labelledby="mv-preview-title"
        onClick={(event) => {
          if (event.target === previewDialogRef.current) {
            closePreview();
          }
        }}
      >
        {pendingAction ? (
          <TrackReview title={movie.title} titleId="mv-preview-title" choices={pendingAction.hit}
            service={[previewServiceName, previewTargetQuality].filter(Boolean).join(' · ')}
            action={offerActionLabel(pendingAction.kind)} confirmAttr="data-confirm-download"
            review={<><p>{previewDiffLine}</p><small>{pendingAction.hit.decision?.comparison?.reason}</small></>}
            onBack={closePreview} onClose={closePreview} onQueue={(tracks) => {
              closePreview();
              if (pendingAction.fileId !== (movie.movieFileId ?? null) || movie.status === 'downloading' || movie.waiting) {
                setErrorSlot({ where: 'found', message: 'This movie changed. Review it again.' });
                return;
              }
              triggerDownload(pendingAction.key, 'found', pendingAction.hit, tracks, pendingAction.fileId);
            }} />
        ) : null}
      </dialog>
    </div>
  );
}
