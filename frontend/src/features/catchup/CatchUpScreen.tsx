import { BulkReview, BulkTabs } from '../../ui/journeys/BulkReview';
import { Button } from '../../ui/journeys/Board';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { LiveRunCard } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  EmptyState,
  FailedScreen,
  Glyph,
  Icon,
  ProfileReviewSheet,
  SafeImage,
  Skeleton,
  day,
  plural,
  say,
  type DownloadPreviewBody,
  type ProfileReport,
} from '../../ui/index';

interface MissingEpisode {
  tvdbId: number;
  series: string;
  episodeId: number;
  sxxeyy: string;
  title?: string | null;
  aired: string;
}

interface MissingResponse {
  items: MissingEpisode[];
}

interface RunCardLike {
  id: string;
  episodeId?: number | null;
  waiting?: boolean;
  batch?: string | null;
  outcome?: string | null;
}

interface SeriesArtItem {
  tvdbId: number;
  title?: string;
  fanart?: string | null;
  poster?: string | null;
  clearlogo?: string | null;
}

interface ProfileReviewPending {
  body: DownloadPreviewBody;
  reports: ProfileReport[];
  resolve: (groups: DownloadPreviewBody[]) => void;
}

const DAYS: readonly (readonly [string, string])[] = [
  ['', 'All Time'],
  ['7', 'Last 7 Days'],
  ['30', 'Last 30 Days'],
  ['90', 'Last 90 Days'],
];

function asSeriesList(raw: unknown): SeriesArtItem[] {
  return Array.isArray(raw) ? (raw as SeriesArtItem[]) : [];
}

function asRunList(raw: unknown): RunCardLike[] {
  return Array.isArray(raw) ? (raw as RunCardLike[]) : [];
}

export function CatchUpScreen() {
  const runtime = useAppRuntime();
  const { state: appState, svc } = useAppState();

  const [items, setItems] = useState<MissingEpisode[] | null>(null);
  const [days, setDays] = useState('');
  const [refusal, setRefusal] = useState('');
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<number>>(() => new Set());
  const [expanded, setExpanded] = useState<Set<number>>(() => new Set());
  const [going, setGoing] = useState<Set<number>>(() => new Set());
  const [sentIds, setSentIds] = useState<Set<number>>(() => new Set());
  const [downloading, setDownloading] = useState(false);
  const [filterDisabled, setFilterDisabled] = useState(true);
  const [review, setReview] = useState<MissingEpisode[] | null>(null);
  const [result, setResult] = useState('');
  const [reviewPending, setReviewPending] = useState<ProfileReviewPending | null>(null);

  const mountedRef = useRef(true);
  const isMounted = () => mountedRef.current;
  const askedRef = useRef(0);
  const staleRef = useRef(false);
  const itemsRef = useRef<MissingEpisode[] | null>(null);
  const daysRef = useRef('');
  const goingRef = useRef<Set<number>>(new Set());
  const sentRef = useRef<Map<number, string | undefined>>(new Map());
  const seenDuringDownloadRef = useRef<Set<number> | null>(null);
  const checkTimerRef = useRef<number | null>(null);
  const filterRef = useRef<HTMLSelectElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const restoreFilterFocusRef = useRef(false);

  useEffect(() => {
    itemsRef.current = items;
  }, [items]);

  useEffect(() => {
    daysRef.current = days;
  }, [days]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (checkTimerRef.current !== null) {
        window.clearTimeout(checkTimerRef.current);
        checkTimerRef.current = null;
      }
    };
  }, []);

  // Restore focus to Aired select right after it becomes enabled again.
  useEffect(() => {
    if (!filterDisabled && restoreFilterFocusRef.current) {
      restoreFilterFocusRef.current = false;
      filterRef.current?.focus();
    }
  }, [filterDisabled, items]);

  const computeOffered = useCallback(
    (
      source: MissingEpisode[] | null,
      goingSet: ReadonlySet<number>,
      sentSet: ReadonlySet<number>,
    ): MissingEpisode[] | null => {
      if (source === null) {
        return null;
      }
      return source.filter((e) => !sentSet.has(e.episodeId) && !goingSet.has(e.episodeId));
    },
    [],
  );

  const loadRef = useRef<
    (nextDays: string, told?: boolean, quiet?: boolean, focused?: boolean) => void
  >(() => {});

  const fetchMissing = useCallback(
    (nextDays: string, told = false, focused = false) => {
      const mine = ++askedRef.current;
      staleRef.current = false;
      const url = `/api/missing${nextDays ? `?days=${encodeURIComponent(nextDays)}` : ''}`;
      void runtime.http.request<MissingResponse>(url).then(
        (answer) => {
          if (!mountedRef.current || mine !== askedRef.current) {
            return;
          }
          if (staleRef.current) {
            loadRef.current(nextDays, told, true, focused);
            return;
          }
          const nextItems = Array.isArray(answer.items) ? answer.items : [];
          itemsRef.current = nextItems;
          setItems(nextItems);
          setLoadError(null);
          if (focused) {
            restoreFilterFocusRef.current = true;
          }
          setFilterDisabled(false);
          if (told) {
            const shownCount =
              computeOffered(nextItems, goingRef.current, new Set(sentRef.current.keys()))
                ?.length ?? 0;
            say(plural(shownCount, 'missing episode'));
          }
        },
        (caught: unknown) => {
          if (!mountedRef.current || mine !== askedRef.current) {
            return;
          }
          const message = caught instanceof Error ? caught.message : String(caught);
          setLoadError(message);
        },
      );
    },
    [computeOffered, runtime.http],
  );

  const load = useCallback(
    (nextDays: string, told = false, quiet = false, focused?: boolean) => {
      const shouldFocus =
        focused ?? (!quiet && document.activeElement === filterRef.current);
      if (!quiet) {
        setItems(null);
        itemsRef.current = null;
        setRefusal('');
        setLoadError(null);
        setFilterDisabled(true);
      }
      fetchMissing(nextDays, told, shouldFocus);
    },
    [fetchMissing],
  );

  useEffect(() => {
    loadRef.current = load;
  }, [load]);

  // Initial load on mount (initial state is already loading, so no sync setState in effect).
  useEffect(() => {
    fetchMissing('', false, false);
  }, [fetchMissing]);

  // Schedule 2s /api/runs check for sent episodes not yet observed on SSE.
  const scheduleSentCheckRef = useRef<() => void>(() => {});
  const scheduleSentCheck = useCallback(() => {
    if (checkTimerRef.current !== null || sentRef.current.size === 0 || !mountedRef.current) {
      return;
    }
    checkTimerRef.current = window.setTimeout(() => {
      if (!mountedRef.current) {
        checkTimerRef.current = null;
        return;
      }
      const batches = [...new Set(sentRef.current.values())].filter((b): b is string => Boolean(b));
      const runsUrl =
        batches.length > 0
          ? `/api/runs?batch=${batches.map(encodeURIComponent).join(',')}`
          : '/api/runs';
      void runtime.http
        .request(runsUrl)
        .then(
          (raw) => {
            if (!mountedRef.current) {
              return;
            }
            const cards = asRunList(raw);
            const over: number[] = [];
            for (const [id, job] of sentRef.current.entries()) {
              const matching = cards.filter((c) => c.batch === job && c.episodeId === id);
              if (matching.length > 0 && !matching.some((c) => c.outcome === 'running')) {
                over.push(id);
              }
            }
            if (over.length > 0) {
              for (const id of over) {
                sentRef.current.delete(id);
              }
              setSentIds(new Set(sentRef.current.keys()));
              if (itemsRef.current) {
                loadRef.current(daysRef.current, false, true, false);
              } else {
                staleRef.current = true;
              }
            }
          },
          () => {
            // Keep retrying while sent items remain.
          },
        )
        .finally(() => {
          checkTimerRef.current = null;
          if (mountedRef.current && sentRef.current.size > 0) {
            scheduleSentCheckRef.current();
          }
        });
    }, 2000);
  }, [runtime.http]);

  useEffect(() => {
    scheduleSentCheckRef.current = scheduleSentCheck;
  }, [scheduleSentCheck]);

  // Replicate legacy series.js liveRuns(): SSE live stream + /api/runs?live=1 queue polling with 1-poll holdover.
  useEffect(() => {
    let streamed: RunCardLike[] = [];
    let waiting: RunCardLike[] = [];
    let left: RunCardLike[] = [];
    let ids: string | null = null;
    let polls = 0;
    let againTimer: number | null = null;
    let alive = true;

    const emitCombined = () => {
      const idsNow = new Set(streamed.map((c) => c.id));
      const episodeIds = new Set(streamed.map((c) => c.episodeId));
      const combined = [
        ...streamed,
        ...waiting.filter((w) => !idsNow.has(w.id)),
        ...left.filter((w) => !episodeIds.has(w.episodeId)),
      ];

      const now = new Set<number>();
      for (const c of combined) {
        if (typeof c.episodeId === 'number') {
          now.add(c.episodeId);
        }
      }
      const prevGoing = goingRef.current;
      const ended = [...prevGoing].some((id) => !now.has(id));
      let sentChanged = false;
      for (const id of now) {
        if (sentRef.current.delete(id)) {
          sentChanged = true;
        }
        seenDuringDownloadRef.current?.add(id);
      }
      if (sentChanged) {
        setSentIds(new Set(sentRef.current.keys()));
      }

      const prevSig = [...prevGoing].join(',');
      const nextSig = [...now].join(',');
      if (prevSig === nextSig) {
        return;
      }
      goingRef.current = now;
      setGoing(now);
      setSelected((prev) => {
        let changed = false;
        const next = new Set<number>();
        for (const id of prev) {
          if (!now.has(id)) {
            next.add(id);
          } else {
            changed = true;
          }
        }
        return changed ? next : prev;
      });
      if (ended && !itemsRef.current) {
        staleRef.current = true;
      } else if (itemsRef.current && ended) {
        loadRef.current(daysRef.current, false, true, false);
      }
    };

    const pollQueue = () => {
      const mine = ++polls;
      if (againTimer !== null) {
        window.clearTimeout(againTimer);
        againTimer = null;
      }
      const scheduleMore = (errored: boolean) => {
        if (alive && mine === polls && (errored || waiting.length > 0 || left.length > 0)) {
          againTimer = window.setTimeout(pollQueue, 3000);
        }
      };
      void runtime.http.request('/api/runs?live=1').then(
        (raw) => {
          if (!alive || mine !== polls) {
            return;
          }
          const cards = asRunList(raw);
          const nowWaiting = cards.filter((c) => Boolean(c.waiting));
          const nowIds = new Set(nowWaiting.map((c) => c.id));
          left = waiting.filter((w) => !nowIds.has(w.id));
          waiting = nowWaiting;
          emitCombined();
          scheduleMore(false);
        },
        () => {
          scheduleMore(true);
        },
      );
    };

    const handleLive = (cards: LiveRunCard[], queue: string) => {
      const nextSig = [queue, ...cards.map((c) => c.id).sort()].join();
      streamed = cards;
      if (nextSig !== ids) {
        ids = nextSig;
        pollQueue();
      }
      emitCombined();
    };

    const unsubscribe = runtime.live.subscribe(handleLive);
    pollQueue();

    return () => {
      alive = false;
      unsubscribe();
      if (againTimer !== null) {
        window.clearTimeout(againTimer);
      }
      polls += 1;
    };
  }, [runtime.http, runtime.live]);

  const seriesByTvdb = useMemo(() => {
    const map = new Map<number, SeriesArtItem>();
    for (const s of asSeriesList(appState?.series)) {
      map.set(s.tvdbId, s);
    }
    return map;
  }, [appState?.series]);

  const offered = useMemo(
    () => computeOffered(items, going, sentIds),
    [computeOffered, going, items, sentIds],
  );

  const effectiveSelected = useMemo(() => {
    if (!offered) {
      return selected;
    }
    const offeredIds = new Set(offered.map((e) => e.episodeId));
    let changed = false;
    const pruned = new Set<number>();
    for (const id of selected) {
      if (offeredIds.has(id)) {
        pruned.add(id);
      } else {
        changed = true;
      }
    }
    return changed ? pruned : selected;
  }, [offered, selected]);

  const groupedSeries = useMemo(() => {
    const map = new Map<number, MissingEpisode[]>();
    for (const ep of offered ?? []) {
      const list = map.get(ep.tvdbId) ?? [];
      list.push(ep);
      map.set(ep.tvdbId, list);
    }
    return [...map.values()];
  }, [offered]);

  const hasProfileLadder = useMemo(() => {
    const ladders = appState?.config?.quality_ladders;
    return (
      Array.isArray(ladders) &&
      ladders.some((l) => Boolean(l && typeof l === 'object' && (l as Record<string, unknown>)['profile']))
    );
  }, [appState?.config?.quality_ladders]);

  const reviewDownload = useCallback(
    async (body: DownloadPreviewBody): Promise<DownloadPreviewBody[]> => {
      const reports = await runtime.http.request<ProfileReport[]>('/api/profiles/preview', {
        method: 'POST',
        body,
      });
      if (!Array.isArray(reports) || reports.length === 0) {
        return [body];
      }
      return new Promise<DownloadPreviewBody[]>((resolve) => {
        setReviewPending({ body, reports, resolve });
      });
    },
    [runtime.http],
  );

  const handleDownload = async (approved: MissingEpisode[]) => {
    if (downloading || !approved.length) {
      return;
    }
    setReview(null);
    setResult('');
    setDownloading(true);
    const ran = new Set(goingRef.current);
    seenDuringDownloadRef.current = ran;
    const episodeIds = approved.map((item) => item.episodeId);
    const queued: number[] = [];
    const jobById = new Map<number, string | undefined>();
    let no = '';
    let invalidCount = 0;

    try {
      const current = await runtime.http.request<MissingResponse>(
        `/api/missing${days ? `?days=${encodeURIComponent(days)}` : ''}`,
      );
      if (!isMounted()) return;
      const missing = new Set(current.items.map((item) => item.episodeId));
      const valid = episodeIds.filter((id) => missing.has(id) && !ran.has(id) && !sentRef.current.has(id));
      invalidCount = episodeIds.length - valid.length;
      if (invalidCount && days === daysRef.current) setItems(current.items);
      const body: DownloadPreviewBody = { episodeIds: valid };
      const groups = !valid.length ? [] : hasProfileLadder ? await reviewDownload(body) : [body];
      for (const group of groups) {
        if (!mountedRef.current) return;
        if (group.episodeIds.some((id) => ran.has(Number(id)) || sentRef.current.has(Number(id)))) {
          throw new Error('The selection changed. Review the missing episodes again.');
        }
        const res = await runtime.http.request<{ job_id?: string } | null>('/api/ui/download', {
          method: 'POST',
          body: group,
        });
        for (const id of group.episodeIds) {
          jobById.set(Number(id), res?.job_id);
          queued.push(Number(id));
        }
      }
    } catch (caught: unknown) {
      no = caught instanceof Error ? caught.message : String(caught);
    }

    seenDuringDownloadRef.current = null;
    if (!mountedRef.current) {
      return;
    }

    let sentMutated = false;
    for (const id of queued) {
      if (!ran.has(id)) {
        sentRef.current.set(id, jobById.get(id));
        sentMutated = true;
      }
    }
    if (sentMutated) {
      setSentIds(new Set(sentRef.current.keys()));
    }
    setSelected((prev) => {
      const next = new Set<number>();
      for (const id of prev) {
        if (!sentRef.current.has(id) && !goingRef.current.has(id)) {
          next.add(id);
        }
      }
      return next;
    });
    scheduleSentCheck();
    const skipped = (review?.length ?? approved.length) - approved.length + invalidCount;
    if (queued.length || skipped) setResult(`${String(queued.length)} queued · ${String(skipped)} skipped`);
    setRefusal(no);
    setDownloading(false);

    // Compute remaining selection after hiding queued items.
    const nextSent = sentRef.current;
    const nextGoing = goingRef.current;
    const remaining = new Set<number>();
    for (const id of selected) {
      if (!nextSent.has(id) && !nextGoing.has(id)) {
        remaining.add(id);
      }
    }
    if (remaining.size === 0) {
      queueMicrotask(() => {
        headingRef.current?.focus();
      });
    }
    const words = [queued.length ? `${plural(queued.length, 'episode')} queued` : '', no]
      .filter(Boolean)
      .join('. ');
    if (words) {
      say(words);
    }
  };

  const backNav = (
    <div className="navrow narrow-only">
      <a className="back" href="#/downloads">
        <Icon name="back" />
        Downloads
      </a>
    </div>
  );

  if (loadError) {
    return (
      <>
        {backNav}
        <FailedScreen
          label="Catch-Up"
          title="Can’t Load Missing Episodes"
          message={loadError}
          onRetry={() => {
            load(days, false, false, false);
          }}
        />
      </>
    );
  }

  const showToolbar = offered === null || offered.length > 0 || downloading;
  const eligible = offered ?? [];
  const chosen = eligible.filter((item) => effectiveSelected.has(item.episodeId));
  const selCount = chosen.length;
  const daysLabel = DAYS.find(([v]) => v === days)?.[1] ?? 'All Time';

  return (
    <div className="board-screen">
      {backNav}
      <BulkTabs tab="Catch-up" />
      {result && <div role="status" className="board-note">{result}</div>}
      <div className="titlebar">
        <h1 ref={headingRef} className="large" id="view-h" tabIndex={-1}>
          Catch-Up
        </h1>
        <div data-k="bar">
          {showToolbar ? (
            <div className="selbar material" role="toolbar" aria-label="Selection">
              <span data-count="" role="status">
                {selCount > 0 ? `${String(selCount)} Selected` : 'Select Episodes'}
              </span>
              <Button variant="secondary" disabled={!eligible.length || downloading}
                onClick={() => { setSelected(new Set(selCount === eligible.length ? [] : eligible.map((row) => row.episodeId))); }}>
                {selCount === eligible.length && selCount > 0 ? 'Clear selection' : 'Select eligible'}
              </Button>
              <Button data-get="" disabled={selCount === 0 || downloading}
                aria-busy={downloading} onClick={() => { setReview(chosen); }}>
                {downloading ? 'Queueing…' : `Review ${String(selCount)}`}
              </Button>
            </div>
          ) : null}
        </div>
      </div>

      <div className="filter fcell">
        <label htmlFor="cu-days">Aired</label>
        <select
          ref={filterRef}
          className="field"
          id="cu-days"
          disabled={filterDisabled}
          value={days}
          onChange={(e) => {
            const nextDays = e.target.value;
            setDays(nextDays);
            setSelected(new Set());
            load(nextDays, true, false, document.activeElement === e.currentTarget);
          }}
        >
          {DAYS.map(([v, lbl]) => (
            <option value={v} key={v}>
              {lbl}
            </option>
          ))}
        </select>
      </div>

      <div data-k="note">
        {refusal ? (
          <div className="group callout">
            <div className="banner">
              <Glyph tone="bad" large icon="x" />
              <div>
                <div className="t">Not Queued</div>
                <div className="s">{refusal}</div>
              </div>
              <span />
            </div>
          </div>
        ) : null}
      </div>

      <div data-k="list">
        {offered === null ? (
          <>
            <div className="scards" aria-hidden="true">
              {[3, 2].map((n, idx) => (
                <div className="scard" key={idx}>
                  <div className="sc-h sk" />
                  <div className="sc-rows">
                    <Skeleton rows={n} />
                  </div>
                </div>
              ))}
            </div>
            <span className="sr" role="status">
              Loading missing episodes
            </span>
          </>
        ) : offered.length > 0 ? (
          <div className="scards">
            {groupedSeries.map((eps) => {
              const first = eps[0];
              if (!first) {
                return null;
              }
              const { tvdbId, series: title } = first;
              const s = seriesByTvdb.get(tvdbId);
              const art = Boolean(s?.fanart);
              const allChecked = eps.every((e) => effectiveSelected.has(e.episodeId));
              const isOpen = expanded.has(tvdbId);
              const backdrop = s?.fanart || s?.poster || null;
              return (
                <section
                  className="scard"
                  aria-labelledby={`sc-${String(tvdbId)}`}
                  data-tvdb={String(tvdbId)}
                  key={tvdbId}
                >
                  <div className={`${art ? 'stage' : 'noart'} sc-h`}>
                    {art ? (
                      <>
                        {backdrop ? (
                          <div className="amb" aria-hidden="true">
                            <SafeImage src={backdrop} alt="" />
                          </div>
                        ) : null}
                        <div className="sc-art">
                          <SafeImage src={s?.fanart} alt="" />
                        </div>
                      </>
                    ) : null}
                    <div className="sc-in">
                      {!art ? (
                        <span className="sc-ph" aria-hidden="true">
                          <Icon name="series" />
                        </span>
                      ) : null}
                      <div className="sc-name">
                        <h2 className="sc-t" id={`sc-${String(tvdbId)}`}>
                          {art && s?.clearlogo ? (
                            <SafeImage src={s.clearlogo} alt={title} />
                          ) : (
                            <span className="tt">{title}</span>
                          )}
                        </h2>
                        <div className="sc-n">{plural(eps.length, 'Episode')}</div>
                      </div>
                      <div className="sc-acts">
                        <button
                          className="btn sm"
                          type="button"
                          data-expand={String(tvdbId)}
                          aria-expanded={isOpen}
                          aria-controls={`cu-${String(tvdbId)}`}
                          onClick={() => {
                            setExpanded((prev) => {
                              const next = new Set(prev);
                              if (next.has(tvdbId)) {
                                next.delete(tvdbId);
                              } else {
                                next.add(tvdbId);
                              }
                              return next;
                            });
                          }}
                        >
                          <span className="swap lbl">
                            <span className={isOpen ? '' : 'on'}>Episodes</span>
                            <span className={isOpen ? 'on' : ''}>Hide</span>
                          </span>
                          <Icon name="chev" className="chev" />
                        </button>
                        {eps.length > 1 ? (
                          <button
                            className="btn sm"
                            type="button"
                            data-all={title}
                            aria-label={`${allChecked ? 'Deselect' : 'Select'} All of ${title}`}
                            onClick={() => {
                              const next = new Set(effectiveSelected);
                              const turnOn = !allChecked;
                              for (const ep of eps) {
                                if (turnOn) {
                                  next.add(ep.episodeId);
                                } else {
                                  next.delete(ep.episodeId);
                                }
                              }
                              setSelected(next);
                              say(`${String(next.size)} selected`);
                            }}
                          >
                            {allChecked ? 'Deselect All' : 'Select All'}
                          </button>
                        ) : null}
                      </div>
                    </div>
                  </div>
                  <div className="sc-rows" id={`cu-${String(tvdbId)}`} hidden={!isOpen}>
                    {eps.map((ep) => (
                      <label className="cell lead pickrow" key={ep.episodeId}>
                        <input
                          className="tick"
                          type="checkbox"
                          value={String(ep.episodeId)}
                          checked={effectiveSelected.has(ep.episodeId)}
                          onChange={(e) => {
                            const on = e.target.checked;
                            setSelected((prev) => {
                              const next = new Set(prev);
                              if (on) {
                                next.add(ep.episodeId);
                              } else {
                                next.delete(ep.episodeId);
                              }
                              return next;
                            });
                          }}
                        />
                        <div>
                          <div className="t">
                            <span className="sr">{title} </span>
                            {ep.title || 'TBA'}
                          </div>
                          <div className="s">
                            {ep.sxxeyy} · Aired {day(ep.aired)}
                          </div>
                        </div>
                        <span />
                      </label>
                    ))}
                  </div>
                </section>
              );
            })}
          </div>
        ) : days ? (
          <EmptyState
            icon="check"
            title="Nothing Missing"
            text={`Nothing aired in the ${daysLabel.toLowerCase()} is missing.`}
            action={
              <button
                className="btn"
                type="button"
                data-alltime=""
                onClick={() => {
                  setDays('');
                  setSelected(new Set());
                  load('', true, false, true);
                }}
              >
                Show All Time
              </button>
            }
          />
        ) : (
          <EmptyState
            icon="check"
            title="Caught Up"
            text="Every aired episode of the series DownStream manages is in Sonarr."
          />
        )}
      </div>

      {review && <BulkReview items={review} onBack={() => { setReview(null); }}
        onQueue={(valid) => { void handleDownload(valid); }}
        poster={(item) => seriesByTvdb.get(item.tvdbId)?.poster}
        detail={() => 'Available to download'}
        skipped={(item) => effectiveSelected.has(item.episodeId) ? null : 'No longer missing or already queued'}
      />}
      <ProfileReviewSheet
        open={reviewPending !== null}
        body={reviewPending?.body ?? null}
        reports={reviewPending?.reports ?? []}
        resolveServiceName={svc}
        onConfirm={(groups) => {
          const pending = reviewPending;
          setReviewPending(null);
          pending?.resolve(groups);
        }}
        onClose={() => {
          const pending = reviewPending;
          setReviewPending(null);
          pending?.resolve([]);
        }}
      />
    </div>
  );
}
