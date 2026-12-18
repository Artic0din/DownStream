import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAppRuntime, useAppState, useNavigation } from '../../app/index';
import { queryKeys, type MoviesPayload, type StatePayload } from '../../query/index';
import {
  EmptyState,
  Icon,
  SafeImage,
  ServiceLogo,
  Sheet,
  Skeleton,
  epLine,
  say,
  type IconName,
} from '../../ui/index';
import { asAppState, isManaged as seriesManaged, uses, weekday } from '../series/seriesHelpers';
import type { SeriesItem } from '../series/types';
import { useDownloadAsk } from '../series/useDownloadAsk';
import {
  buildIssueSummary,
  buildWeekBuckets,
  dayHeading,
  epAtMs,
  firstNonEmptyDayIndex,
  formatNextSyncLabel,
  formatReleaseTime,
  formatTimezoneLabel,
  localDayKey,
  movedFromLabel,
  shiftLocalDayKey,
  spanLabel,
  stripDayNumber,
  stripWeekday,
  type CalendarEpisode,
  type LateEpisode,
  type ReleaseFilter,
  type ScheduleDayBucket,
  type ScheduleMovie,
  type SchedulePayload,
  type ScheduleViewMode,
} from './scheduleHelpers';

const EARLY = 14;
const FINALE: Record<string, string> = {
  season: 'Season finale',
  series: 'Series finale',
  midseason: 'Mid-Season finale',
};

interface WeekData {
  start: string;
  cal: CalendarEpisode[];
  sch: SchedulePayload;
  fetchedAt: number;
}

interface SavedScheduleUiState {
  start: string;
  mode: ScheduleViewMode;
  selectedDayIndex: number;
  releaseFilter: ReleaseFilter;
  issuesExpanded: boolean;
}

let cachedWeek: WeekData | null = null;
let savedUiState: SavedScheduleUiState | null = null;

function readScrollTop(): number {
  if (typeof document === 'undefined') {
    return 0;
  }
  return document.querySelector<HTMLElement>('.scroll')?.scrollTop ?? 0;
}

export function ScheduleScreen() {
  const runtime = useAppRuntime();
  const { state: rawState } = useAppState();
  const state = asAppState(rawState);
  const {
    goBackTo,
    openBell,
    setNextSyncLabel,
    saveReturnAnchor,
    consumeReturnAnchor,
  } = useNavigation();
  const { ask, reviewSheet } = useDownloadAsk();

  const [today] = useState(() => localDayKey(Date.now()));
  const [start, setStart] = useState(() => savedUiState?.start ?? today);
  const [mode, setMode] = useState<ScheduleViewMode>(() => savedUiState?.mode ?? 'day');
  const [selectedDayIndex, setSelectedDayIndex] = useState(
    () => savedUiState?.selectedDayIndex ?? 0,
  );
  const [releaseFilter, setReleaseFilter] = useState<ReleaseFilter>(
    () => savedUiState?.releaseFilter ?? 'all',
  );
  const [issuesExpanded, setIssuesExpanded] = useState(
    () => savedUiState?.issuesExpanded ?? false,
  );

  const [data, setData] = useState<WeekData | null>(() =>
    cachedWeek?.start === (savedUiState?.start ?? today) && state ? cachedWeek : null,
  );
  const [error, setError] = useState('');
  const [movies, setMovies] = useState<ScheduleMovie[]>([]);
  const [moviesError, setMoviesError] = useState('');
  const [moviesRetrying, setMoviesRetrying] = useState(false);
  const [sentKeys, setSentKeys] = useState<Set<string>>(() => new Set());
  const [dlBusyKey, setDlBusyKey] = useState<string | null>(null);
  const [clockTick, setClockTick] = useState(() => Date.now());

  const [hiddenSheetOpen, setHiddenSheetOpen] = useState(false);
  const [sheetError, setSheetError] = useState('');
  const [pendingSwitchChecked, setPendingSwitchChecked] = useState<Record<number, boolean>>({});

  const mountedRef = useRef(true);
  const askedRef = useRef(0);
  const moviesAskRef = useRef(0);
  const savingChainRef = useRef<Promise<void>>(Promise.resolve());
  const lastSeqRef = useRef<Map<number, number>>(new Map());
  const sheetOpenRef = useRef(false);
  const restoredAnchorRef = useRef(false);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const hiddenBtnRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    savedUiState = {
      start,
      mode,
      selectedDayIndex,
      releaseFilter,
      issuesExpanded,
    };
  }, [start, mode, selectedDayIndex, releaseFilter, issuesExpanded]);

  useEffect(() => {
    sheetOpenRef.current = hiddenSheetOpen;
  }, [hiddenSheetOpen]);

  useEffect(() => {
    return runtime.registerResetHook(() => {
      cachedWeek = null;
      savedUiState = null;
    });
  }, [runtime]);

  useEffect(() => {
    mountedRef.current = true;
    const timer = window.setInterval(() => {
      setClockTick(Date.now());
    }, 30_000);
    return () => {
      mountedRef.current = false;
      window.clearInterval(timer);
    };
  }, []);

  const stateRef = useRef(state);
  useEffect(() => {
    stateRef.current = state;
  }, [state]);

  const resolveServiceName = useCallback(
    (tag: string) => state?.service_names[tag] ?? tag,
    [state?.service_names],
  );

  const findSeries = useCallback(
    (tvdbId: number, fallbackTitle: string): Partial<SeriesItem> & { title: string } => {
      const found = state?.series.find((s) => s.tvdbId === tvdbId);
      return found ?? { title: fallbackTitle };
    },
    [state?.series],
  );

  const loadWeek = useCallback(
    (targetStart: string) => {
      const mine = ++askedRef.current;
      const snap = cachedWeek?.start === targetStart && stateRef.current ? cachedWeek : null;
      setData(snap);
      setError('');

      void Promise.all([
        runtime.http.request<CalendarEpisode[]>(
          `/api/calendar?start=${shiftLocalDayKey(targetStart, -2)}&days=${String(10 + EARLY)}`,
        ),
        runtime.http.request<SchedulePayload>('/api/schedule'),
      ]).then(
        ([cal, sch]) => {
          if (!mountedRef.current || mine !== askedRef.current) {
            return;
          }
          const nextWeek: WeekData = {
            start: targetStart,
            cal,
            sch,
            fetchedAt: Date.now(),
          };
          cachedWeek = nextWeek;
          setData(nextWeek);
          setClockTick(Date.now());
        },
        (caught: unknown) => {
          if (!mountedRef.current || mine !== askedRef.current) {
            return;
          }
          const msg = caught instanceof Error ? caught.message : String(caught);
          setError(msg);
          say(msg);
          headingRef.current?.focus({ preventScroll: true });
        },
      );
    },
    [runtime],
  );

  useEffect(() => {
    loadWeek(start);
  }, [start, loadWeek]);

  const fetchMovies = useCallback(() => {
    const mine = ++moviesAskRef.current;
    void runtime.http.request<MoviesPayload>('/api/movies').then(
      (res) => {
        if (!mountedRef.current || mine !== moviesAskRef.current) {
          return;
        }
        const list = (res.movies as unknown as ScheduleMovie[]).filter((m) =>
          Boolean(m.digitalRelease),
        );
        setMovies(list);
        setMoviesError('');
        setMoviesRetrying(false);
      },
      (caught: unknown) => {
        if (!mountedRef.current || mine !== moviesAskRef.current) {
          return;
        }
        setMoviesError(caught instanceof Error ? caught.message : String(caught));
        setMoviesRetrying(false);
      },
    );
  }, [runtime]);

  const handleRetryMovies = useCallback(() => {
    setMoviesRetrying(true);
    fetchMovies();
  }, [fetchMovies]);

  useEffect(() => {
    fetchMovies();
  }, [fetchMovies]);

  const hiddenSeries = useMemo(
    () => state?.config.hidden_series ?? [],
    [state?.config.hidden_series],
  );

  const hiddenSet = useMemo(() => new Set(hiddenSeries), [hiddenSeries]);

  const activeData = data?.start === start ? data : null;
  const radarrOffline = Boolean(moviesError);

  const visibleLate = useMemo(
    () => (activeData?.sch.missing ?? []).filter((e) => !hiddenSet.has(e.tvdbId)),
    [activeData?.sch.missing, hiddenSet],
  );

  const nextSyncText = useMemo(
    () => formatNextSyncLabel(activeData?.sch.nextSync, clockTick),
    [activeData?.sch.nextSync, clockTick],
  );

  useEffect(() => {
    if (nextSyncText) {
      setNextSyncLabel(nextSyncText);
    }
  }, [nextSyncText, setNextSyncLabel]);

  const buckets = useMemo(
    () =>
      activeData
        ? buildWeekBuckets({
            start,
            cal: activeData.cal,
            movies: radarrOffline ? [] : movies,
            hiddenSet,
            filter: releaseFilter,
          })
        : [],
    [activeData, start, radarrOffline, movies, hiddenSet, releaseFilter],
  );

  // Restore scroll & focus when returning from a title detail screen.
  useEffect(() => {
    if (!activeData || restoredAnchorRef.current) {
      return;
    }
    restoredAnchorRef.current = true;
    const anchor = consumeReturnAnchor('/schedule');
    if (!anchor) {
      return;
    }
    const scroller = document.querySelector<HTMLElement>('.scroll');
    if (scroller) {
      scroller.scrollTop = anchor.scrollTop;
      requestAnimationFrame(() => {
        if (scroller.isConnected) {
          scroller.scrollTop = anchor.scrollTop;
        }
      });
    }
    if (anchor.focusSelector) {
      const target = document.querySelector<HTMLElement>(anchor.focusSelector);
      target?.focus({ preventScroll: true });
    }
  }, [activeData, consumeReturnAnchor]);

  const handleShiftWeek = (deltaWeeks: number) => {
    setSelectedDayIndex(0);
    setStart((prev) => (deltaWeeks === 0 ? today : shiftLocalDayKey(prev, deltaWeeks * 7)));
  };

  const handleFilterChange = (nextFilter: ReleaseFilter) => {
    setReleaseFilter(nextFilter);
    if (activeData) {
      const nextBuckets = buildWeekBuckets({
        start,
        cal: activeData.cal,
        movies: radarrOffline ? [] : movies,
        hiddenSet,
        filter: nextFilter,
      });
      setSelectedDayIndex(firstNonEmptyDayIndex(nextBuckets));
    } else {
      setSelectedDayIndex(0);
    }
  };

  const handleToggleHidden = (tvdbId: number, checked: boolean) => {
    const hidden = !checked;
    const mine = (lastSeqRef.current.get(tvdbId) ?? 0) + 1;
    lastSeqRef.current.set(tvdbId, mine);
    setSheetError('');
    setPendingSwitchChecked((prev) => ({ ...prev, [tvdbId]: checked }));

    savingChainRef.current = savingChainRef.current.then(async () => {
      let saveErr: Error | null = null;
      try {
        const list = await runtime.http.request<number[]>('/api/hidden', {
          method: 'POST',
          body: { tvdbId, hidden },
        });
        if (!mountedRef.current) {
          return;
        }
        runtime.queryClient.setQueryData<StatePayload | undefined>(queryKeys.state, (prev) =>
          prev?.config ? { ...prev, config: { ...prev.config, hidden_series: list } } : prev,
        );
      } catch (caught: unknown) {
        saveErr = caught instanceof Error ? caught : new Error(String(caught));
      }

      if (!mountedRef.current) {
        return;
      }
      if (mine !== lastSeqRef.current.get(tvdbId)) {
        return;
      }

      setPendingSwitchChecked((prev) => {
        const next: Record<number, boolean> = {};
        for (const [k, v] of Object.entries(prev)) {
          if (Number(k) !== tvdbId) {
            next[Number(k)] = v;
          }
        }
        return next;
      });

      if (saveErr) {
        if (sheetOpenRef.current) {
          setSheetError(saveErr.message);
        } else {
          say(saveErr.message);
        }
      } else {
        setSheetError('');
      }
    });
  };

  const handleDownloadLate = (e: LateEpisode) => {
    if (!e.episodeId || dlBusyKey !== null) {
      return;
    }
    const foundSeries = findSeries(e.tvdbId, e.series);
    const sn =
      e.instance ||
      e.sonarr ||
      (foundSeries.id == null ? state?.sonarrs_of[String(e.tvdbId)]?.[0]?.name ?? '' : '');
    const key = `${sn}:${String(e.episodeId)}`;
    setDlBusyKey(key);
    void ask([e.episodeId], sn ? { sonarr: sn } : {})
      .then((res) => {
        if (!mountedRef.current) {
          return;
        }
        if (res.queued.length) {
          setSentKeys((prev) => {
            const next = new Set(prev);
            next.add(key);
            return next;
          });
        }
        if (res.words) {
          say(res.words);
        }
      })
      .finally(() => {
        if (mountedRef.current) {
          setDlBusyKey(null);
        }
      });
  };

  const sortedSeriesForSheet = useMemo(
    () => [...(state?.series ?? [])].sort((a, b) => a.title.localeCompare(b.title)),
    [state?.series],
  );

  const issueSummary = buildIssueSummary(radarrOffline, visibleLate.length);
  const hasIssues = radarrOffline || visibleLate.length > 0;
  const timezoneLabel = formatTimezoneLabel(state?.config.settings?.timezone);

  const renderPoster = (src: string | null | undefined, icon: IconName) =>
    src ? (
      <span className="sched-poster">
        <SafeImage src={src} alt="" decoding="async" loading="lazy" />
      </span>
    ) : (
      <span className="sched-poster none" aria-hidden="true">
        <Icon name={icon} />
      </span>
    );

  const renderEmptyRow = () => {
    if (radarrOffline && releaseFilter === 'movies') {
      return (
        <div className="sched-empty-row">
          <span>Movie dates unavailable</span>
          <button
            className="btn sm"
            type="button"
            disabled={moviesRetrying}
            onClick={handleRetryMovies}
          >
            {moviesRetrying ? 'Retrying…' : 'Retry'}
          </button>
        </div>
      );
    }
    return <div className="sched-empty-row">No releases scheduled</div>;
  };

  const renderDayBlock = (bucket: ScheduleDayBucket) => {
    const heading = dayHeading(bucket.key, today);
    const hasRows = bucket.films.length > 0 || bucket.eps.length > 0;

    return (
      <section className="sched-block" aria-labelledby={`d-${bucket.key}`} key={bucket.key}>
        <h2 id={`d-${bucket.key}`}>{heading}</h2>
        <div className="sched-rows">
          {hasRows ? (
            <>
              {bucket.films.map((movie) => {
                const rowKey = `film-${String(movie.tmdbId)}`;
                return (
                  <a
                    className="sched-item"
                    href={`#/movies/${String(movie.tmdbId)}`}
                    data-schedule-key={rowKey}
                    key={rowKey}
                    onClick={() => {
                      saveReturnAnchor('/schedule', {
                        scrollTop: readScrollTop(),
                        focusSelector: `[data-schedule-key="${rowKey}"]`,
                      });
                    }}
                  >
                    <time className="num">All day</time>
                    {renderPoster(movie.poster || movie.fanart, 'play')}
                    <span className="sched-copy">
                      <b>{movie.title}</b>
                      <small>Digital release</small>
                    </span>
                    <Icon name="chev" className="chev" />
                  </a>
                );
              })}

              {bucket.eps.map((ep, idx) => {
                const series = findSeries(ep.tvdbId, ep.series);
                const seriesConfig = state?.config.series?.[String(ep.tvdbId)];
                const isManaged = state?.config.series
                  ? seriesManaged(seriesConfig)
                  : Boolean(ep.managed);
                const primaryService = uses(seriesConfig)[0];
                const movedFrom = movedFromLabel(ep);
                const finaleLabel = ep.finale ? FINALE[ep.finale] : undefined;
                const rowKey = `ep-${String(ep.tvdbId)}-${ep.sxxeyy}-${String(idx)}`;

                const primaryTag: { label: string; tone: 'ok' | 'warn' | 'neutral' } = ep.hasFile
                  ? { label: 'Downloaded', tone: 'ok' }
                  : ep.waitingImport
                    ? { label: 'Ready to Import', tone: 'warn' }
                    : isManaged
                      ? { label: 'Managed', tone: 'ok' }
                      : { label: 'Available to manage', tone: 'neutral' };

                return (
                  <a
                    className="sched-item"
                    href={`#/series/${String(ep.tvdbId)}`}
                    data-schedule-key={rowKey}
                    key={rowKey}
                    onClick={() => {
                      saveReturnAnchor('/schedule', {
                        scrollTop: readScrollTop(),
                        focusSelector: `[data-schedule-key="${rowKey}"]`,
                      });
                    }}
                  >
                    <time className="num">{formatReleaseTime(epAtMs(ep))}</time>
                    {renderPoster(series.poster || series.fanart, 'series')}
                    <span className="sched-copy">
                      <b>{series.title}</b>
                      <small>{epLine(ep.sxxeyy, ep.title)}</small>
                      <span className="sched-tags">
                        <small className={`sched-tag ${primaryTag.tone}`}>
                          {primaryTag.label}
                        </small>
                        {finaleLabel ? (
                          <small className="sched-tag neutral">{finaleLabel}</small>
                        ) : null}
                      </span>
                      {movedFrom ? <small className="change-tag">{movedFrom}</small> : null}
                    </span>
                    {primaryService ? (
                      <ServiceLogo
                        tag={primaryService}
                        resolveServiceName={resolveServiceName}
                        decorative
                      />
                    ) : null}
                    <Icon name="chev" className="chev" />
                  </a>
                );
              })}
            </>
          ) : (
            renderEmptyRow()
          )}
        </div>
      </section>
    );
  };

  const selectedBucket = buckets[selectedDayIndex] ?? buckets[0];
  const nonEmptyBuckets = buckets.filter((b) => b.films.length + b.eps.length > 0);

  return (
    <div className="sched-page">
      <div className="sched-top">
        <button
          className="back"
          type="button"
          onClick={() => {
            goBackTo('/');
          }}
        >
          <Icon name="back" />
          Home
        </button>
        <h1 ref={headingRef} className="large" id="view-h" tabIndex={-1}>
          Schedule
        </h1>
      </div>

      <div className="sched-bar">
        <div className="sched-range" role="group" aria-label="Week">
          <button
            className="sched-range-btn"
            type="button"
            data-week="-1"
            aria-label="Previous week"
            disabled={Boolean(error)}
            onClick={() => {
              handleShiftWeek(-1);
            }}
          >
            <Icon name="back" />
          </button>
          <b className="num" aria-live="polite" data-span="">
            {spanLabel(start)}
          </b>
          <button
            className="sched-range-btn"
            type="button"
            data-week="1"
            aria-label="Next week"
            disabled={Boolean(error)}
            onClick={() => {
              handleShiftWeek(1);
            }}
          >
            <Icon name="back" className="fwd" />
          </button>
          <button
            className="sched-range-today"
            type="button"
            data-week="0"
            disabled={Boolean(error)}
            onClick={() => {
              handleShiftWeek(0);
            }}
          >
            Today
          </button>
        </div>

        <div className="sched-controls">
          <div className="sched-switch" role="group" aria-label="Schedule view">
            <button
              type="button"
              aria-pressed={mode === 'day'}
              onClick={() => {
                setMode('day');
              }}
            >
              Day
            </button>
            <button
              type="button"
              aria-pressed={mode === 'week'}
              onClick={() => {
                setMode('week');
              }}
            >
              Week
            </button>
          </div>

          <select
            className="sched-select"
            aria-label="Filter releases"
            value={releaseFilter}
            onChange={(event) => {
              handleFilterChange(event.target.value as ReleaseFilter);
            }}
          >
            <option value="all">All releases</option>
            <option value="tv">TV Shows</option>
            <option value="movies">Movies</option>
            <option value="changes">Date changes</option>
          </select>

          <button
            ref={hiddenBtnRef}
            className="sched-pill-btn"
            type="button"
            data-sheet=""
            disabled={!state}
            onClick={() => {
              setSheetError('');
              setHiddenSheetOpen(true);
            }}
          >
            {`Hidden series · ${state ? String(hiddenSeries.length) : '0'}`}
          </button>
        </div>
      </div>

      {!error ? (
        <section className="sched-status-wrap" aria-label="Schedule status">
          <div className="sched-summary">
            <button
              type="button"
              className={hasIssues ? 'sched-issues-toggle has-issues' : 'sched-issues-toggle'}
              aria-expanded={issuesExpanded}
              onClick={() => {
                setIssuesExpanded((prev) => !prev);
              }}
            >
              <span>{issueSummary}</span>
              <span aria-hidden="true">{issuesExpanded ? '−' : '+'}</span>
            </button>

            <button
              type="button"
              className="sched-next-btn"
              onClick={() => {
                openBell({ tab: 'activity' });
              }}
            >
              <span className="num">{nextSyncText ?? 'Next sync'}</span>
              <Icon name="chev" />
            </button>
          </div>

          {issuesExpanded ? (
            <div className="sched-issues">
              {radarrOffline ? (
                <div className="sched-issue-row" role="alert">
                  <div className="sched-issue-copy">
                    <b>Movie releases unavailable</b>
                    <small>Can’t reach Radarr. TV is up to date.</small>
                  </div>
                  <div className="sched-issue-acts">
                    <button
                      className="btn sm"
                      type="button"
                      disabled={moviesRetrying}
                      onClick={handleRetryMovies}
                    >
                      {moviesRetrying ? 'Retrying…' : 'Retry'}
                    </button>
                  </div>
                </div>
              ) : null}

              {visibleLate.map((ep, idx) => {
                const series = findSeries(ep.tvdbId, ep.series);
                const sn =
                  ep.instance ||
                  ep.sonarr ||
                  (series.id == null ? state?.sonarrs_of[String(ep.tvdbId)]?.[0]?.name ?? '' : '');
                const key = `${sn}:${String(ep.episodeId ?? '')}`;
                const isSent = sentKeys.has(key);
                const isBusy = dlBusyKey === key;
                const runHref = ep.run
                  ? `#/downloads/log/${encodeURIComponent(ep.run)}`
                  : `#/series/${String(ep.tvdbId)}`;

                return (
                  <div className="sched-issue-row" key={`${key}-${String(idx)}`}>
                    <div className="sched-issue-copy">
                      <b>{`${series.title} · ${ep.sxxeyy}`}</b>
                      <small>{`Late since ${weekday(epAtMs(ep))}`}</small>
                    </div>
                    <div className="sched-issue-acts">
                      <a
                        className="btn sm"
                        href={runHref}
                        onClick={() => {
                          saveReturnAnchor('/schedule', { scrollTop: readScrollTop() });
                        }}
                      >
                        Run log
                      </a>
                      {ep.episodeId ? (
                        isSent ? (
                          <span className="status">Queued</span>
                        ) : (
                          <button
                            className="btn sm primary"
                            type="button"
                            data-dl={ep.episodeId}
                            data-sonarr={sn}
                            aria-busy={isBusy ? 'true' : undefined}
                            aria-label={
                              isBusy ? 'Downloading' : `Download ${series.title} ${ep.sxxeyy}`
                            }
                            onClick={() => {
                              handleDownloadLate(ep);
                            }}
                          >
                            {isBusy ? <span className="spin" /> : 'Download'}
                          </button>
                        )
                      ) : null}
                    </div>
                  </div>
                );
              })}

              {!radarrOffline && visibleLate.length === 0 ? (
                <div className="sched-issue-row clear">
                  <div className="sched-issue-copy">
                    <span className="sched-issue-clear">All clear</span>
                    <small>No outages or late episodes.</small>
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
        </section>
      ) : null}

      <div data-body="">
        {error ? (
          <EmptyState
            icon="alert"
            title="Can’t Load the Schedule"
            text={error}
            bad
            action={
              <button
                className="btn primary"
                type="button"
                data-again=""
                onClick={() => {
                  loadWeek(start);
                }}
              >
                Try Again
              </button>
            }
          />
        ) : !activeData ? (
          <>
            <div className="sched-strip" aria-hidden="true">
              {Array.from({ length: 7 }, (_, i) => (
                <div className="sched-strip-sk" key={i}>
                  <i className="sk" />
                </div>
              ))}
            </div>
            <Skeleton rows={4} />
            <span className="sr" role="status">
              Loading the schedule
            </span>
          </>
        ) : mode === 'day' ? (
          <>
            <div className="sched-strip" role="group" aria-label="Days of the week">
              {buckets.map((bucket, idx) => {
                const count = bucket.films.length + bucket.eps.length;
                return (
                  <button
                    key={bucket.key}
                    type="button"
                    data-day={idx}
                    aria-pressed={idx === selectedDayIndex}
                    onClick={() => {
                      setSelectedDayIndex(idx);
                    }}
                  >
                    <span>{stripWeekday(bucket.key)}</span>
                    <strong className="num">{stripDayNumber(bucket.key)}</strong>
                    <small className="num">{count}</small>
                  </button>
                );
              })}
            </div>
            {selectedBucket ? renderDayBlock(selectedBucket) : null}
          </>
        ) : nonEmptyBuckets.length > 0 ? (
          nonEmptyBuckets.map((bucket) => renderDayBlock(bucket))
        ) : (
          <div className="sched-rows">{renderEmptyRow()}</div>
        )}
      </div>

      <footer className="sched-meta">{timezoneLabel}</footer>

      <Sheet
        open={hiddenSheetOpen}
        title="Shown in Schedule"
        action="Done"
        cancel=""
        error={sheetError || null}
        onSubmit={() => {
          setHiddenSheetOpen(false);
          window.setTimeout(() => {
            hiddenBtnRef.current?.focus({ preventScroll: true });
          }, 0);
        }}
        onClose={() => {
          setHiddenSheetOpen(false);
          window.setTimeout(() => {
            hiddenBtnRef.current?.focus({ preventScroll: true });
          }, 0);
        }}
      >
        <div className="group">
          {sortedSeriesForSheet.map((s) => {
            const isChecked =
              s.tvdbId in pendingSwitchChecked
                ? Boolean(pendingSwitchChecked[s.tvdbId])
                : !hiddenSeries.includes(s.tvdbId);
            return (
              <label className="cell lead" key={s.tvdbId}>
                <span
                  className={s.poster ? 'thumb mini' : 'thumb mini none'}
                  aria-hidden="true"
                >
                  {s.poster ? (
                    <SafeImage src={s.poster} alt="" decoding="async" loading="lazy" />
                  ) : (
                    <Icon name="series" />
                  )}
                </span>
                <span className="ell">{s.title}</span>
                <input
                  className="switch"
                  type="checkbox"
                  role="switch"
                  data-tvdb={s.tvdbId}
                  checked={isChecked}
                  onChange={(event) => {
                    handleToggleHidden(s.tvdbId, event.target.checked);
                  }}
                />
              </label>
            );
          })}
        </div>
      </Sheet>
      {reviewSheet}
    </div>
  );
}
