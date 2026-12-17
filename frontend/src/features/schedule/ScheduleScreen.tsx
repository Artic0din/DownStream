import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import { queryKeys, type MoviesPayload, type StatePayload } from '../../query/index';
import {
  Banner,
  EmptyState,
  Glyph,
  Icon,
  SafeImage,
  Sheet,
  Skeleton,
  day,
  epLine,
  say,
  time,
  type GlyphTone,
  type IconName,
} from '../../ui/index';
import { asAppState, weekday } from '../series/seriesHelpers';
import type { SeriesItem } from '../series/types';
import { useDownloadAsk } from '../series/useDownloadAsk';

const EARLY = 14;
const UTC_OPTS: Intl.DateTimeFormatOptions = { timeZone: 'UTC' };
const FINALE: Record<string, string> = {
  season: 'Season Finale',
  series: 'Series Finale',
  midseason: 'Mid-Season Finale',
};

interface CalendarEpisode {
  tvdbId: number;
  series: string;
  sxxeyy: string;
  title?: string;
  release?: string;
  airDateUtc?: string;
  hasFile?: boolean;
  waitingImport?: boolean;
  managed?: boolean;
  finale?: string;
}

interface LateEpisode {
  tvdbId: number;
  episodeId?: number;
  series: string;
  sxxeyy: string;
  title?: string;
  release?: string;
  airDateUtc?: string;
  run?: string;
  instance?: string;
  sonarr?: string;
}

interface SchedulePayload {
  nextSync: string;
  missing: LateEpisode[];
}

interface NetworkEntry {
  name?: string;
  providers?: Array<{ name?: string }>;
}

interface ScheduleMovie {
  tmdbId: number;
  title: string;
  fanart?: string | null;
  digitalRelease?: string | null;
}

interface WeekData {
  start: string;
  cal: CalendarEpisode[];
  sch: SchedulePayload;
  nets: Record<string, NetworkEntry | undefined>;
  fetchedAt: number;
}

// Local-date YYYY-MM-DD key using local components (zero UTC date drift).
function localDayKey(atMs: number): string {
  const d = new Date(atMs);
  const y = String(d.getFullYear());
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const dt = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${dt}`;
}

function keyUtcMs(k: string, offsetDays = 0): number {
  return Date.parse(k) + offsetDays * 864e5;
}

function shiftKey(k: string, offsetDays = 0): string {
  return new Date(keyUtcMs(k, offsetDays)).toISOString().slice(0, 10);
}

function epAtMs(e: { release?: string; airDateUtc?: string }): number {
  return Date.parse(e.release || e.airDateUtc || '');
}

function namedDay(k: string, todayKey: string): string | undefined {
  const diff = (keyUtcMs(k) - keyUtcMs(todayKey)) / 864e5;
  return ['Yesterday', 'Today', 'Tomorrow'][diff + 1];
}

function longDay(k: string): string {
  return day(keyUtcMs(k), { ...UTC_OPTS, weekday: 'long', day: 'numeric', month: 'long' });
}

function spanLabel(k: string): string {
  const a = keyUtcMs(k);
  const b = keyUtcMs(k, 6);
  const monthA = day(a, { ...UTC_OPTS, month: 'short' });
  const monthB = day(b, { ...UTC_OPTS, month: 'short' });
  return `${day(a, { ...UTC_OPTS, day: 'numeric' })}${
    monthA === monthB ? '' : ` ${monthA}`
  }–${day(b, { ...UTC_OPTS, day: 'numeric', month: 'short' })}`;
}

function markFor(e: CalendarEpisode): [GlyphTone, IconName | '', string] | null {
  if (e.hasFile) {
    return ['ok', 'check', 'Downloaded'];
  }
  if (e.waitingImport) {
    return ['warn', 'tray', 'Ready to Import'];
  }
  if (!e.managed) {
    return ['neutral', '', 'Available to Manage'];
  }
  const fin = e.finale ? FINALE[e.finale] : undefined;
  if (fin) {
    return ['neutral', '', fin];
  }
  return null;
}

let cachedWeek: WeekData | null = null;

export function ScheduleScreen() {
  const runtime = useAppRuntime();
  const { state: rawState } = useAppState();
  const state = asAppState(rawState);
  const { ask, reviewSheet } = useDownloadAsk();

  const [today] = useState(() => localDayKey(Date.now()));
  const [start, setStart] = useState(today);
  const [data, setData] = useState<WeekData | null>(() =>
    cachedWeek?.start === today && state ? cachedWeek : null,
  );
  const [error, setError] = useState('');
  const [movies, setMovies] = useState<ScheduleMovie[]>([]);
  const [moviesError, setMoviesError] = useState('');
  const [sentKeys, setSentKeys] = useState<Set<string>>(() => new Set());
  const [dlBusyKey, setDlBusyKey] = useState<string | null>(null);

  const [hiddenSheetOpen, setHiddenSheetOpen] = useState(false);
  const [sheetError, setSheetError] = useState('');
  // Optimistic checked state per tvdbId while saves are queued/in-flight.
  const [pendingSwitchChecked, setPendingSwitchChecked] = useState<Record<number, boolean>>({});

  const mountedRef = useRef(true);
  const askedRef = useRef(0);
  const savingChainRef = useRef<Promise<void>>(Promise.resolve());
  const lastSeqRef = useRef<Map<number, number>>(new Map());
  const sheetOpenRef = useRef(false);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const hiddenBtnRef = useRef<HTMLButtonElement | null>(null);
  const laterBtnRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    sheetOpenRef.current = hiddenSheetOpen;
  }, [hiddenSheetOpen]);

  useEffect(() => {
    return runtime.registerResetHook(() => {
      cachedWeek = null;
    });
  }, [runtime]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const stateRef = useRef(state);
  useEffect(() => {
    stateRef.current = state;
  }, [state]);

  const findSeries = (tvdbId: number, fallbackTitle: string): Partial<SeriesItem> & { title: string } => {
    const found = state?.series.find((s) => s.tvdbId === tvdbId);
    return found ?? { title: fallbackTitle };
  };

  const loadWeek = useCallback(
    (targetStart: string) => {
      const mine = ++askedRef.current;
      const snap = cachedWeek?.start === targetStart && stateRef.current ? cachedWeek : null;
      setData(snap);
      setError('');

      void Promise.all([
        runtime.http.request<CalendarEpisode[]>(
          `/api/calendar?start=${shiftKey(targetStart, -2)}&days=${String(10 + EARLY)}`,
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
            nets: snap?.nets ?? {},
            fetchedAt: Date.now(),
          };
          cachedWeek = nextWeek;
          setData(nextWeek);

          const tmdbIds = [
            ...new Set(
              cal
                .map((e) => stateRef.current?.series.find((s) => s.tvdbId === e.tvdbId)?.tmdbId)
                .filter((id): id is number => typeof id === 'number' && id > 0),
            ),
          ].slice(0, 50);

          if (tmdbIds.length > 0) {
            void runtime.http
              .request<Record<string, NetworkEntry | undefined>>(
                `/api/networks?tmdb=${tmdbIds.join(',')}`,
              )
              .then((nets) => {
                if (!mountedRef.current || mine !== askedRef.current) {
                  return;
                }
                setData((prev) => {
                  if (!prev || prev.start !== targetStart) {
                    return prev;
                  }
                  const updated = { ...prev, nets };
                  cachedWeek = updated;
                  return updated;
                });
              })
              .catch(() => {});
          }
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

  // Load digital movie releases once per mount.
  useEffect(() => {
    let alive = true;
    void runtime.http.request<MoviesPayload>('/api/movies').then(
      (res) => {
        if (!alive) {
          return;
        }
        const list = (res.movies as unknown as ScheduleMovie[]).filter((m) =>
          Boolean(m.digitalRelease),
        );
        setMovies(list);
      },
      (caught: unknown) => {
        if (!alive) {
          return;
        }
        setMoviesError(caught instanceof Error ? caught.message : String(caught));
      },
    );
    return () => {
      alive = false;
    };
  }, [runtime]);

  const hiddenSeries = useMemo(
    () => state?.config.hidden_series ?? [],
    [state?.config.hidden_series],
  );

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

  const isThisWeek = start === today;
  const end = shiftKey(start, 7);
  const activeData = data?.start === start ? data : null;

  const { upNextEp, groupedDays, dayKeys } = useMemo(() => {
    if (!activeData) {
      return {
        upNextEp: null as CalendarEpisode | null,
        groupedDays: new Map<string, { films: ScheduleMovie[]; eps: CalendarEpisode[] }>(),
        dayKeys: [] as string[],
      };
    }
    const hiddenSet = new Set(hiddenSeries);
    const shown = activeData.cal
      .filter((e) => {
        const ms = epAtMs(e);
        if (!ms) {
          return false;
        }
        const k = localDayKey(ms);
        return k >= start && k < end && !hiddenSet.has(e.tvdbId);
      })
      .sort((a, b) => epAtMs(a) - epAtMs(b));

    const next = isThisWeek
      ? shown.find(
          (e) =>
            Boolean(e.managed) &&
            !e.hasFile &&
            !e.waitingImport &&
            epAtMs(e) > activeData.fetchedAt,
        ) ?? null
      : null;

    const map = new Map<string, { films: ScheduleMovie[]; eps: CalendarEpisode[] }>();
    const ensure = (k: string) => {
      let bucket = map.get(k);
      if (!bucket) {
        bucket = { films: [], eps: [] };
        map.set(k, bucket);
      }
      return bucket;
    };

    for (const m of movies) {
      if (m.digitalRelease && m.digitalRelease >= start && m.digitalRelease < end) {
        ensure(m.digitalRelease).films.push(m);
      }
    }
    for (const e of shown) {
      if (e !== next) {
        ensure(localDayKey(epAtMs(e))).eps.push(e);
      }
    }
    return {
      upNextEp: next,
      groupedDays: map,
      dayKeys: [...map.keys()].sort(),
    };
  }, [activeData, hiddenSeries, start, end, isThisWeek, movies]);

  const renderThumb = (fanart: string | null | undefined, icon: IconName = 'series') =>
    fanart ? (
      <div className="thumb">
        <SafeImage src={fanart} alt="" decoding="async" loading="lazy" />
      </div>
    ) : (
      <div className="thumb none">
        <Icon name={icon} />
      </div>
    );

  const sortedSeriesForSheet = useMemo(
    () => [...(state?.series ?? [])].sort((a, b) => a.title.localeCompare(b.title)),
    [state?.series],
  );

  return (
    <>
      <div className="titlebar">
        <h1 ref={headingRef} className="large" id="view-h" tabIndex={-1}>
          Schedule
        </h1>
        <button
          ref={hiddenBtnRef}
          className="btn"
          type="button"
          data-sheet=""
          disabled={!state}
          onClick={() => {
            setSheetError('');
            setHiddenSheetOpen(true);
          }}
        >
          {'Hidden Series '}
          <span className="num" data-n="">
            {state ? hiddenSeries.length : ''}
          </span>
        </button>
      </div>

      <div className="weekbar">
        <div className="pager" role="group" aria-label="Week">
          <button
            className="icon-btn"
            type="button"
            data-week="-1"
            aria-label="Earlier Week"
            disabled={Boolean(error)}
            onClick={() => {
              setStart((prev) => shiftKey(prev, -7));
            }}
          >
            <Icon name="back" className="b" />
          </button>
          <span className="pg num" aria-live="polite" data-span="">
            {spanLabel(start)}
          </span>
          <button
            ref={laterBtnRef}
            className="icon-btn"
            type="button"
            data-week="1"
            aria-label="Later Week"
            disabled={Boolean(error)}
            onClick={() => {
              setStart((prev) => shiftKey(prev, 7));
            }}
          >
            <Icon name="back" className="b fwd" />
          </button>
        </div>
        <button
          className="btn sm"
          type="button"
          data-week="0"
          hidden={isThisWeek}
          onClick={() => {
            setStart(today);
            laterBtnRef.current?.focus();
          }}
        >
          This Week
        </button>
      </div>

      {moviesError ? (
        <Banner
          tone="bad"
          icon="bang"
          title="Can’t Load Movie Releases"
          text={moviesError}
        />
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
            {isThisWeek ? <div className="sk feature-sk" aria-hidden="true" /> : null}
            <div className="sched" aria-hidden="true">
              <div className="days">
                <div className="sec">
                  <i className="sk" />
                </div>
                <div className="airs">
                  {Array.from({ length: 4 }, (_, i) => (
                    <div className="air" key={i}>
                      <div className="thumb sk" />
                      <div>
                        <i className="sk" />
                        <i className="sk" />
                      </div>
                    </div>
                  ))}
                </div>
              </div>
              <section className="sync" aria-labelledby="ns-h">
                <div className="sec">
                  <h2 id="ns-h">Next Sync</h2>
                </div>
                <Skeleton rows={2} />
              </section>
            </div>
            <span className="sr" role="status">
              Loading the schedule
            </span>
          </>
        ) : (
          <>
            {upNextEp ? (() => {
              const s = findSeries(upNextEp.tvdbId, upNextEp.series);
              const ms = epAtMs(upNextEp);
              const k = localDayKey(ms);
              const t = time(ms);
              const nDay = namedDay(k, today);
              const tonight = nDay === 'Today' && Number(t.slice(0, 2)) >= 17;
              const ambientSrc = s.fanart || s.poster;
              const isLong = Array.from(s.title).length > 24;

              return (
                <section className="stage card feature upnext" aria-labelledby="ft-h">
                  <div className="in">
                    {ambientSrc ? (
                      <div className="amb" aria-hidden="true">
                        <SafeImage src={ambientSrc} alt="" />
                      </div>
                    ) : null}
                    {s.fanart ? (
                      <div className="band">
                        <SafeImage src={s.fanart} alt="" />
                      </div>
                    ) : null}
                    <div className="copy">
                      <span className="status">
                        <Glyph tone="neutral" icon="clock" />
                        {`Up Next · ${tonight ? 'Tonight' : nDay || longDay(k)} ${t}`}
                      </span>
                      <h2 className="logo" id="ft-h">
                        {s.fanart && s.clearlogo ? (
                          <SafeImage src={s.clearlogo} alt={s.title} />
                        ) : (
                          <span className={isLong ? 'tt long' : 'tt'}>{s.title}</span>
                        )}
                      </h2>
                      <div className="meta">{epLine(upNextEp.sxxeyy, upNextEp.title)}</div>
                      <div className="acts">
                        <a className="btn primary" href={`#/series/${String(upNextEp.tvdbId)}`}>
                          Open Series
                        </a>
                      </div>
                    </div>
                  </div>
                </section>
              );
            })() : null}

            <div className="sched">
              <div className="days">
                {dayKeys.length > 0 ? (
                  dayKeys.map((k) => {
                    const bucket = groupedDays.get(k);
                    const nDay = namedDay(k, today);
                    return (
                      <section className="day" aria-labelledby={`d-${k}`} key={k}>
                        <div className="sec">
                          <h2 id={`d-${k}`}>
                            {nDay ? (
                              <>
                                {`${nDay} `}
                                <span className="n">
                                  {day(keyUtcMs(k), { ...UTC_OPTS, day: 'numeric', month: 'short' })}
                                </span>
                              </>
                            ) : (
                              longDay(k)
                            )}
                          </h2>
                        </div>
                        <div className="airs">
                          {bucket?.films.map((m) => (
                            <a
                              className="air"
                              href={`#/movies/${String(m.tmdbId)}`}
                              key={`film-${String(m.tmdbId)}`}
                            >
                              {renderThumb(m.fanart, 'play')}
                              <div className="atext">
                                <div className="t ell">{m.title}</div>
                                <div className="s">Digital Release</div>
                              </div>
                            </a>
                          ))}
                          {bucket?.eps.map((e, idx) => {
                            const s = findSeries(e.tvdbId, e.series);
                            const m = markFor(e);
                            const entry = s.tmdbId ? activeData.nets[String(s.tmdbId)] : undefined;
                            const provs =
                              (entry?.providers ?? [])
                                .slice(0, 2)
                                .map((p) => p.name)
                                .filter((name): name is string => Boolean(name))
                                .join(' · ') ||
                              entry?.name ||
                              '';
                            const dim = !e.managed || Boolean(e.hasFile);

                            return (
                              <a
                                className={dim ? 'air dim' : 'air'}
                                href={`#/series/${String(e.tvdbId)}`}
                                key={`ep-${String(e.tvdbId)}-${e.sxxeyy}-${String(idx)}`}
                              >
                                <div className="shot">
                                  {renderThumb(s.fanart, 'series')}
                                  <span className="time num">{time(epAtMs(e))}</span>
                                </div>
                                <div className="atext">
                                  <div className="t ell">{s.title}</div>
                                  <div className="s clamp2">
                                    {`${epLine(e.sxxeyy, e.title)}${provs ? ` · ${provs}` : ''}`}
                                  </div>
                                  {m ? (
                                    <div className="ast">
                                      <span
                                        className={
                                          m[0] === 'neutral' ? 'status' : `status ${m[0]}`
                                        }
                                      >
                                        {m[1] ? <Glyph tone={m[0]} icon={m[1]} /> : null}
                                        {m[2]}
                                      </span>
                                    </div>
                                  ) : null}
                                </div>
                              </a>
                            );
                          })}
                        </div>
                      </section>
                    );
                  })
                ) : upNextEp ? (
                  <section className="day" aria-labelledby="d-rest">
                    <div className="sec">
                      <h2 id="d-rest">Also This Week</h2>
                    </div>
                    <div className="group">
                      <div className="cell">
                        <span className="quiet">
                          {hiddenSeries.length ? 'Nothing else shown' : 'Nothing else airs'}
                        </span>
                      </div>
                    </div>
                  </section>
                ) : (
                  <EmptyState
                    icon="cal"
                    title={`Nothing Airs ${isThisWeek ? 'This' : 'That'} Week`}
                    action={
                      <button
                        className="btn"
                        type="button"
                        data-week="1"
                        onClick={() => {
                          setStart((prev) => shiftKey(prev, 7));
                          laterBtnRef.current?.focus();
                        }}
                      >
                        Later Week
                      </button>
                    }
                  />
                )}
              </div>

              <section className="sync" aria-labelledby="ns-h">
                <div className="sec">
                  <h2 id="ns-h">Next Sync</h2>
                  {activeData.sch.missing.length > 0 ? (
                    <span className="status warn">
                      <Glyph tone="warn" icon="bang" />
                      <span className="num">{`${String(activeData.sch.missing.length)} Late`}</span>
                    </span>
                  ) : null}
                  <span className="status">
                    <Glyph tone="neutral" icon="sync" />
                    <span className="num">{time(activeData.sch.nextSync)}</span>
                  </span>
                </div>

                <div className="group">
                  {activeData.sch.missing.length > 0 ? (
                    activeData.sch.missing.map((e, idx) => {
                      const s = findSeries(e.tvdbId, e.series);
                      const sn =
                        e.instance ||
                        e.sonarr ||
                        (s.id == null ? state?.sonarrs_of[String(e.tvdbId)]?.[0]?.name ?? '' : '');
                      const key = `${sn}:${String(e.episodeId ?? '')}`;
                      const isSent = sentKeys.has(key);
                      const isBusy = dlBusyKey === key;

                      return (
                        <div className="cell lead late" key={`${key}-${String(idx)}`}>
                          <a
                            className="late-go"
                            href={
                              e.run
                                ? `#/downloads/log/${encodeURIComponent(e.run)}`
                                : `#/series/${String(e.tvdbId)}`
                            }
                          >
                            {renderThumb(s.fanart, 'series')}
                            <div>
                              <div className="t clamp2">{e.series}</div>
                              <div className="s clamp2">{epLine(e.sxxeyy, e.title)}</div>
                              <div className="s warn">
                                {'Late since '}
                                <span className="when">{weekday(epAtMs(e))}</span>
                              </div>
                            </div>
                          </a>
                          {e.episodeId ? (
                            isSent ? (
                              <span className="status">Queued</span>
                            ) : (
                              <button
                                className="btn sm"
                                type="button"
                                data-dl={e.episodeId}
                                data-sonarr={sn}
                                aria-busy={isBusy ? 'true' : undefined}
                                aria-label={
                                  isBusy
                                    ? 'Downloading'
                                    : `Download ${e.series} ${e.sxxeyy}`
                                }
                                onClick={() => {
                                  handleDownloadLate(e);
                                }}
                              >
                                {isBusy ? <span className="spin" /> : 'Download'}
                              </button>
                            )
                          ) : (
                            <Icon name="chev" className="chev" />
                          )}
                        </div>
                      );
                    })
                  ) : (
                    <div className="cell">
                      <span className="quiet">Nothing is late</span>
                    </div>
                  )}
                </div>
              </section>
            </div>
          </>
        )}
      </div>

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
    </>
  );
}
