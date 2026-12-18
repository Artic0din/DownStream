import { BulkReview, BulkTabs } from '../../ui/journeys/BulkReview';
import { Button } from '../../ui/journeys/Board';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAppRuntime, useAppState, useLiveRuns } from '../../app/index';
import { isManaged } from '../series/seriesHelpers';
import type { SeriesConfigEntry } from '../series/types';
import {
  DecisionView,
  EmptyState,
  FailedScreen,
  Glyph,
  Icon,
  ProfileReviewSheet,
  SafeImage,
  Skeleton,
  plural,
  resolutionOf,
  say,
  upgradeDescription,
  when,
  type DownloadPreviewBody,
  type ProfileDecision,
  type ProfileReport,
  type UpgradeCandidate,
} from '../../ui/index';

interface UpgradeItem extends Omit<UpgradeCandidate, 'decision'> {
  tvdbId: number;
  series: string;
  episodeId: number;
  episodeFileId?: number | null;
  sxxeyy: string;
  title?: string | null;
  ladder?: string;
  running?: boolean;
  decision?: ProfileDecision | null;
}

interface UpgradeScanState {
  running: boolean;
  stopping?: boolean;
  done?: number;
  total?: number;
  series?: string;
  errors?: number;
}

interface UpgradesPayload {
  items: UpgradeItem[];
  checked?: string | null;
  stopped?: boolean;
  errors?: number;
  scan: UpgradeScanState;
}

interface SeriesEntry {
  tvdbId: number;
  title: string;
  fanart?: string | null;
  poster?: string | null;
  clearlogo?: string | null;
}

interface ProfileReviewPending {
  body: DownloadPreviewBody;
  reports: ProfileReport[];
  resolve: (groups: DownloadPreviewBody[]) => void;
}

function sameOffer(item: UpgradeItem, current: UpgradeItem): boolean {
  return item.tvdbId === current.tvdbId && item.episodeFileId === current.episodeFileId &&
    item.service === current.service && item.listing_id === current.listing_id &&
    item.better === current.better && item.decision?.stamp === current.decision?.stamp;
}

function asSeriesEntries(raw: unknown): SeriesEntry[] {
  return Array.isArray(raw) ? (raw as SeriesEntry[]) : [];
}

export function UpgradesScreen() {
  const runtime = useAppRuntime();
  const { state: appState, svc } = useAppState();
  const { runs: liveCards } = useLiveRuns();

  const [data, setData] = useState<UpgradesPayload | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [err, setErr] = useState('');
  const [refused, setRefused] = useState('');
  const [picked, setPicked] = useState<Set<number>>(() => new Set());
  const [sent, setSent] = useState<Set<number>>(() => new Set());
  const [busyAction, setBusyAction] = useState<'check' | 'stop' | 'download' | null>(null);
  const [review, setReview] = useState<UpgradeItem[] | null>(null);
  const [result, setResult] = useState('');
  const [reviewPending, setReviewPending] = useState<ProfileReviewPending | null>(null);

  const mountedRef = useRef(true);
  const isMounted = useCallback(() => mountedRef.current, []);
  const askedRef = useRef(0);
  const timerRef = useRef<number | null>(null);
  const dataRef = useRef<UpgradesPayload | null>(null);
  const sentRef = useRef<Set<number>>(new Set());
  const runningRef = useRef(new Set<number>());
  const prevLiveIdsRef = useRef<string | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);

  useEffect(() => {
    dataRef.current = data;
  }, [data]);

  useEffect(() => {
    sentRef.current = sent;
  }, [sent]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, []);

  const loadRef = useRef<() => Promise<void>>(async () => {});

  const load = useCallback(async () => {
    const mine = ++askedRef.current;
    const wasRunning = Boolean(dataRef.current?.scan.running);
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    try {
      const answer = await runtime.http.request<UpgradesPayload>('/api/upgrades');
      if (!mountedRef.current || mine !== askedRef.current) {
        return;
      }
      dataRef.current = answer;
      setData(answer);
      setLoadError(null);
      setErr('');

      const runningIds = new Set(answer.items.filter((i) => i.running).map((i) => i.episodeId));
      const nextSent = new Set(sentRef.current);
      for (const id of runningIds) {
        nextSent.delete(id);
      }
      sentRef.current = nextSent;
      setSent(nextSent);

      const itemIds = new Set(answer.items.map((i) => i.episodeId));
      setPicked((prev) => {
        const next = new Set<number>();
        for (const id of prev) {
          if (itemIds.has(id) && !runningIds.has(id) && !nextSent.has(id)) {
            next.add(id);
          }
        }
        return next;
      });

      if (answer.scan.running) {
        timerRef.current = window.setTimeout(() => {
          void loadRef.current();
        }, 1500);
      } else if (wasRunning) {
        say(
          answer.stopped
            ? 'Check stopped'
            : answer.items.length > 0
              ? `${plural(answer.items.length, 'upgrade')} found`
              : answer.errors
                ? 'Check incomplete'
                : 'No upgrades found',
        );
      }
    } catch (caught: unknown) {
      if (!mountedRef.current || mine !== askedRef.current) {
        return;
      }
      const message = caught instanceof Error ? caught.message : String(caught);
      if (!dataRef.current) {
        setLoadError(message);
      } else {
        setErr(message);
      }
    }
  }, [runtime.http]);

  useEffect(() => {
    loadRef.current = load;
  }, [load]);

  useEffect(() => {
    let active = true;
    const mine = ++askedRef.current;
    void runtime.http.request<UpgradesPayload>('/api/upgrades').then(
      (answer) => {
        if (!active || !isMounted() || mine !== askedRef.current) {
          return;
        }
        dataRef.current = answer;
        setData(answer);
        setLoadError(null);
        if (answer.scan.running) {
          timerRef.current = window.setTimeout(() => {
            void loadRef.current();
          }, 1500);
        }
      },
      (caught: unknown) => {
        if (!active || !isMounted() || mine !== askedRef.current) {
          return;
        }
        setLoadError(caught instanceof Error ? caught.message : String(caught));
      },
    );
    return () => {
      active = false;
    };
  }, [isMounted, runtime.http]);

  // Reload whenever live download run IDs change.
  useEffect(() => {
    if (liveCards === null) {
      return;
    }
    runningRef.current = new Set(liveCards.flatMap((card) => typeof card.episodeId === 'number' ? [card.episodeId] : []));
    const nextIds = liveCards
      .map((c) => c.id)
      .sort()
      .join(',');
    if (prevLiveIdsRef.current !== null && nextIds !== prevLiveIdsRef.current) {
      void load();
    }
    prevLiveIdsRef.current = nextIds;
  }, [liveCards, load]);

  const seriesList = useMemo(() => asSeriesEntries(appState?.series), [appState?.series]);
  const seriesByTvdb = useMemo(() => {
    const map = new Map<number, SeriesEntry>();
    for (const s of seriesList) {
      map.set(s.tvdbId, s);
    }
    return map;
  }, [seriesList]);

  const skippedSeries = useMemo(() => {
    const seriesMap = appState?.config?.series;
    return seriesList.filter((series) => {
      const config = seriesMap?.[String(series.tvdbId)] as SeriesConfigEntry | undefined;
      return isManaged(config) && config?.skip_upgrades;
    });
  }, [appState?.config, seriesList]);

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

  const handleScanAction = useCallback(
    async (what: 'check' | 'stop') => {
      if (busyAction !== null) {
        return;
      }
      setBusyAction(what);
      const prevChecked = dataRef.current?.checked ?? null;
      let actionError: Error | null = null;
      try {
        await runtime.http.request(`/api/upgrades/${what}`, {
          method: 'POST',
          body: {},
        });
      } catch (caught: unknown) {
        actionError = caught instanceof Error ? caught : new Error(String(caught));
      }
      if (!isMounted()) {
        return;
      }
      await load();
      if (!isMounted()) {
        return;
      }
      if (
        what === 'check' &&
        !actionError &&
        !dataRef.current?.scan.running &&
        (dataRef.current?.checked ?? null) === prevChecked
      ) {
        timerRef.current = window.setTimeout(() => {
          void loadRef.current();
        }, 150);
      }
      setBusyAction(null);
      if (actionError) {
        setErr(actionError.message);
        say(actionError.message);
      }
    },
    [busyAction, isMounted, load, runtime.http],
  );

  const handleDownload = async (items: UpgradeItem[]) => {
    if (busyAction !== null || !items.length) return;
    setReview(null);
    setBusyAction('download');
    setRefused('');
    setResult('');
    let fresh: UpgradesPayload;
    try {
      fresh = await runtime.http.request<UpgradesPayload>('/api/upgrades');
    } catch (error) {
      setRefused(error instanceof Error ? error.message : 'Could not verify upgrades.');
      setBusyAction(null);
      return;
    }
    if (!isMounted()) return;
    const current = new Map(fresh.items.map((item) => [item.episodeId, item]));
    const chosen = items.filter((item) => {
      const latest = current.get(item.episodeId);
      return latest && !latest.running && !runningRef.current.has(item.episodeId) && !sentRef.current.has(item.episodeId) && sameOffer(item, latest);
    });

    const filesFor = (ids: ReadonlyArray<number | string>): Record<string, number> => {
      const idSet = new Set(ids.map((id) => Number(id)));
      const out: Record<string, number> = {};
      for (const i of items) {
        if (i.episodeFileId && idSet.has(i.episodeId)) {
          out[String(i.episodeId)] = i.episodeFileId;
        }
      }
      return out;
    };

    const groupsMap = new Map<string, UpgradeItem[]>();
    for (const item of chosen) {
      const key = `${String(item.tvdbId)}\0${item.decision ? 'profile' : item.listing_id || item.service || ''}`;
      const list = groupsMap.get(key) ?? [];
      list.push(item);
      groupsMap.set(key, list);
    }
    const groups = [...groupsMap.values()];
    const queued: number[] = [];
    let refusalMsg = '';

    for (const list of groups) {
      const first = list[0];
      if (!first) {
        continue;
      }
      const svcTag = first.decision ? '' : first.service || '';
      const ids = list.map((i) => i.episodeId);
      const body: DownloadPreviewBody = {
        episodeIds: ids,
        replace: true,
        episodeFileIds: filesFor(ids),
        ...(first.decision ? { profile_upgrade: true } : {}),
        ...(svcTag ? { service: svcTag } : {}),
        ...(svcTag && first.listing_id ? { listing_id: first.listing_id } : {}),
      };
      try {
        const sendGroups = hasProfileLadder ? await reviewDownload(body) : [body];
        if (sendGroups.length === 0) {
          break;
        }
        for (const group of sendGroups) {
          if (!isMounted()) return;
          if (group.episodeIds.some((id) => {
            const latest = dataRef.current?.items.find((item) => item.episodeId === Number(id));
            const reviewed = list.find((item) => item.episodeId === Number(id));
            return !latest || !reviewed || latest.running || runningRef.current.has(latest.episodeId) || !sameOffer(reviewed, latest);
          })) {
            throw new Error('The selected files changed. Review the upgrades again.');
          }
          group.episodeFileIds = filesFor(group.episodeIds);
          await runtime.http.request('/api/ui/download', {
            method: 'POST',
            body: group,
          });
          for (const id of group.episodeIds) {
            queued.push(Number(id));
          }
        }
      } catch (caught: unknown) {
        refusalMsg = caught instanceof Error ? caught.message : String(caught);
        break;
      }
    }

    if (!isMounted()) {
      return;
    }

    const nextSent = new Set(sentRef.current);
    const nextPicked = new Set(picked);
    for (const item of items) {
      if (!chosen.includes(item)) nextPicked.delete(item.episodeId);
    }
    for (const id of queued) {
      nextSent.add(id);
      nextPicked.delete(id);
    }
    sentRef.current = nextSent;
    setSent(nextSent);
    setPicked(nextPicked);
    const skipped = (review?.length ?? items.length) - chosen.length;
    if (queued.length || skipped) {
      setResult(`${String(queued.length)} queued${skipped ? ` · ${String(skipped)} skipped (file changed or already queued)` : ''}`);
    }
    setRefused(refusalMsg);
    setBusyAction(null);

    const announcement = [
      queued.length ? `${plural(queued.length, 'episode')} queued` : '',
      refusalMsg,
    ]
      .filter(Boolean)
      .join('. ');
    if (announcement) {
      say(announcement);
    }

    if (nextPicked.size === 0) {
      queueMicrotask(() => {
        headingRef.current?.focus();
      });
    }
    void load();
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
          label="Upgrades"
          title="Can’t Load Upgrades"
          message={loadError}
          onRetry={() => {
            void load();
          }}
        />
      </>
    );
  }

  if (!data) {
    return (
      <>
        {backNav}
        <div className="titlebar pg sub">
          <h1 ref={headingRef} className="large" id="view-h" tabIndex={-1}>
            Upgrades
          </h1>
          <div className="tb-acts" data-k="acts" />
        </div>
        <Skeleton rows={4} />
        <span className="sr" role="status">
          Loading upgrades
        </span>
      </>
    );
  }

  const sc = data.scan;
  const never =
    data.items.length === 0 &&
    !data.checked &&
    !data.stopped &&
    !sc.running &&
    !data.errors;
  const scTotal = Math.max(0, Number(sc.total) || 0);
  const scDone = Math.max(0, Number(sc.done) || 0);
  const scMax = scTotal || 1;
  const scVal = scTotal ? Math.min(scDone, scTotal) : 0;

  const liveIds = new Set(liveCards?.map((card) => card.episodeId));
  const isFree = (i: UpgradeItem): boolean =>
    Boolean(i.episodeFileId) && !i.running && !sent.has(i.episodeId) && !liveIds.has(i.episodeId);

  const groupedItems = (() => {
    const map = new Map<number, UpgradeItem[]>();
    for (const item of data.items) {
      const list = map.get(item.tvdbId) ?? [];
      list.push(item);
      map.set(item.tvdbId, list);
    }
    return [...map.values()];
  })();

  const eligible = data.items.filter(isFree);
  const chosen = eligible.filter((item) => picked.has(item.episodeId));
  const pickedCount = chosen.length;

  return (
    <div className="board-screen">
      {backNav}
      <BulkTabs tab="Upgrades" />
      {result && <div role="status" className="board-note">{result}</div>}
      <div className="titlebar pg sub">
        <h1 ref={headingRef} className="large" id="view-h" tabIndex={-1}>
          Upgrades
        </h1>
        <div className="tb-acts" data-k="acts">
          {!never ? (
            sc.running ? (
              <button
                className="btn"
                type="button"
                data-stop=""
                disabled={Boolean(sc.stopping)}
                aria-busy={busyAction === 'stop' ? 'true' : undefined}
                aria-label={busyAction === 'stop' ? 'Stopping' : undefined}
                onClick={() => {
                  void handleScanAction('stop');
                }}
              >
                {busyAction === 'stop' ? (
                  <span className="spin" />
                ) : (
                  <>
                    <Icon name="stop" className="fill" />
                    Stop
                  </>
                )}
              </button>
            ) : (
              <button
                className="btn"
                type="button"
                data-check=""
                aria-busy={busyAction === 'check' ? 'true' : undefined}
                aria-label={busyAction === 'check' ? 'Checking' : undefined}
                onClick={() => {
                  void handleScanAction('check');
                }}
              >
                {busyAction === 'check' ? (
                  <span className="spin" />
                ) : (
                  <>
                    <Icon name="sync" />
                    Check
                  </>
                )}
              </button>
            )
          ) : null}
          {data.items.length > 0 ? (
            <div className="selbar material" role="toolbar" aria-label="Selection">
              <span data-count="" role="status">
                {pickedCount > 0 ? `${String(pickedCount)} Selected` : 'Select Episodes'}
              </span>
              <Button variant="secondary" disabled={!eligible.length || busyAction !== null}
                onClick={() => { setPicked(new Set(pickedCount === eligible.length ? [] : eligible.map((row) => row.episodeId))); }}>
                {pickedCount === eligible.length && pickedCount > 0 ? 'Clear selection' : 'Select eligible'}
              </Button>
              <Button data-get="" disabled={pickedCount === 0 || busyAction !== null}
                aria-busy={busyAction !== null} onClick={() => { setReview(chosen); }}>
                {busyAction !== null ? 'Queueing…' : `Review ${String(pickedCount)}`}
              </Button>
            </div>
          ) : null}
        </div>
      </div>

      <div data-k="scan">
        {sc.running ? (
          <div className="scan" role="status">
            <div className="scan-t">
              <span className="status">
                <span className="spin" aria-hidden="true" />
                {sc.stopping ? 'Stopping' : `Checking ${sc.series ?? ''}`}
              </span>
              <span className="num quiet">
                {scDone} of {scTotal}
              </span>
            </div>
            <progress
              className="bar"
              value={scVal}
              max={scMax}
              aria-label="Upgrades check"
              aria-valuenow={scVal}
              aria-valuemin={0}
              aria-valuemax={scMax}
            />
          </div>
        ) : (
          <>
            {err ? (
              <p className="fnote bad stamp">
                <Icon name="alert" />
                {err}
              </p>
            ) : null}
            {data.errors ? (
              <p className="fnote bad stamp">
                <Icon name="alert" />
                Some episodes couldn’t be checked.
              </p>
            ) : null}
            {data.checked ? (
              <p className="quiet stamp">
                {data.stopped ? 'Stopped' : 'Checked'} {when(data.checked)}
              </p>
            ) : null}
          </>
        )}
      </div>

      <div data-k="refused">
        {refused ? (
          <div className="group callout">
            <div className="banner">
              <Glyph tone="bad" large icon="x" />
              <div>
                <div className="t">Not Queued</div>
                <div className="s">{refused}</div>
              </div>
              <span />
            </div>
          </div>
        ) : null}
      </div>

      <div data-k="list">
        {data.items.length > 0 ? (
          <div className="scards">
            {groupedItems.map((list) => {
              const first = list[0];
              if (!first) {
                return null;
              }
              const s = seriesByTvdb.get(first.tvdbId);
              const art = Boolean(s?.fanart);
              const id = `up-${String(first.tvdbId)}`;
              const freeItems = list.filter(isFree);
              const allChecked =
                freeItems.length > 0 && freeItems.every((i) => picked.has(i.episodeId));
              const ladders = [
                ...new Set(list.map((i) => i.ladder).filter((x): x is string => Boolean(x))),
              ].join(', ');
              const backdrop = s?.fanart || s?.poster || null;
              return (
                <section className="scard" aria-labelledby={id} key={first.tvdbId}>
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
                        <span className="thumb mini none sc-ph" aria-hidden="true">
                          <Icon name="series" />
                        </span>
                      ) : null}
                      <div className="sc-name">
                        <h2 className="sc-t" id={id}>
                          {s?.clearlogo ? (
                            <SafeImage src={s.clearlogo} alt={first.series} />
                          ) : (
                            <span className="tt">{first.series}</span>
                          )}
                        </h2>
                        <div className="sc-n">
                          {plural(list.length, 'Episode')}
                          {ladders ? ` · ${ladders}` : ''}
                        </div>
                      </div>
                      {freeItems.length > 1 ? (
                        <button
                          className="btn sm"
                          type="button"
                          data-all={String(first.tvdbId)}
                          aria-label={`${allChecked ? 'Deselect' : 'Select'} All of ${first.series}`}
                          onClick={() => {
                            const next = new Set(picked);
                            const turnOn = !allChecked;
                            for (const item of freeItems) {
                              if (turnOn) {
                                next.add(item.episodeId);
                              } else {
                                next.delete(item.episodeId);
                              }
                            }
                            setPicked(next);
                            say(`${String(next.size)} selected`);
                          }}
                        >
                          {allChecked ? 'Deselect All' : 'Select All'}
                        </button>
                      ) : null}
                    </div>
                  </div>

                  <div className="sc-rows">
                    {list.map((item) => {
                      const candidate: UpgradeCandidate = {
                        ...item,
                        decision:
                          item.decision?.comparison != null
                            ? {
                                comparison: {
                                  reason: item.decision.comparison.reason,
                                  gain: item.decision.comparison.gain ?? null,
                                },
                              }
                            : null,
                      };
                      const label = upgradeDescription(candidate, svc);
                      const disk = resolutionOf(item.file);
                      const rowBody = (
                        <div>
                          <div className="t">
                            <span className="sr">{item.series} </span>
                            {item.title || item.sxxeyy}
                          </div>
                          <div className="s">
                            {item.sxxeyy}
                            {disk ? ` · ${disk} on disk` : ''}
                          </div>
                          <div className="up">
                            <span>{label}</span>
                          </div>
                          {item.decision ? (
                            <DecisionView
                              decision={item.decision}
                              resolveServiceName={svc}
                            />
                          ) : null}
                        </div>
                      );

                      if (isFree(item)) {
                        return (
                          <label className="cell lead pickrow" key={item.episodeId}>
                            <input
                              className="tick"
                              type="checkbox"
                              value={String(item.episodeId)}
                              checked={picked.has(item.episodeId)}
                              onChange={(e) => {
                                const on = e.target.checked;
                                setPicked((prev) => {
                                  const next = new Set(prev);
                                  if (on) {
                                    next.add(item.episodeId);
                                  } else {
                                    next.delete(item.episodeId);
                                  }
                                  return next;
                                });
                              }}
                            />
                            {rowBody}
                            <span />
                          </label>
                        );
                      }

                      return (
                        <div className="cell lead pickrow" key={item.episodeId}>
                          <span className="tick-ph" />
                          {rowBody}
                          <span className="trail">
                            {item.running ? (
                              <span className="status">
                                <span className="spin" aria-hidden="true" />
                                Downloading
                              </span>
                            ) : (
                              <span className="status">{item.episodeFileId ? 'Queued' : 'Check file again'}</span>
                            )}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                </section>
              );
            })}
          </div>
        ) : sc.running ? null : data.stopped || data.errors ? (
          <EmptyState
            icon="up"
            title={data.stopped ? 'Check Stopped' : 'Check Incomplete'}
          />
        ) : data.checked ? (
          <EmptyState
            icon="check"
            title="No Upgrades"
            text="No confirmed improvements for the files checked."
          />
        ) : (
          <EmptyState
            icon="up"
            title="Not Checked Yet"
            action={
              <button
                className="btn primary"
                type="button"
                data-check=""
                aria-busy={busyAction === 'check' ? 'true' : undefined}
                aria-label={busyAction === 'check' ? 'Checking' : undefined}
                onClick={() => {
                  void handleScanAction('check');
                }}
              >
                {busyAction === 'check' ? <span className="spin" /> : 'Check for Upgrades'}
              </button>
            }
          />
        )}
      </div>

      <div data-k="skipped">
        {skippedSeries.length > 0 ? (
          <section aria-labelledby="up-sk">
            <div className="sec">
              <h2 id="up-sk">
                Not Checked <span className="n num">{skippedSeries.length}</span>
              </h2>
            </div>
            <div className="group">
              {skippedSeries.map((s) => (
                <a className="cell lead go" href="#/settings/quality" key={s.tvdbId}>
                  <span
                    className={`thumb mini${s.poster ? '' : ' none'}`}
                    aria-hidden={s.poster ? undefined : 'true'}
                  >
                    {s.poster ? <SafeImage src={s.poster} alt="" /> : <Icon name="series" />}
                  </span>
                  <div>
                    <div className="t ell">{s.title}</div>
                    <div className="s">Upgrades Off</div>
                  </div>
                  <Icon name="chev" className="chev" />
                </a>
              ))}
            </div>
          </section>
        ) : null}
      </div>

      {review && <BulkReview items={review} onBack={() => { setReview(null); }}
        onQueue={(valid) => { void handleDownload(valid); }}
        poster={(item) => seriesByTvdb.get(item.tvdbId)?.poster}
        replacing detail={(item) => [item.file, item.better, item.service && svc(item.service)].filter(Boolean).join(' → ')}
        skipped={(item) => {
          const latest = data.items.find((row) => row.episodeId === item.episodeId);
          if (!latest || !sameOffer(item, latest)) return 'File changed · Skipped';
          return isFree(latest) && picked.has(item.episodeId) ? null : 'Already queued';
        }}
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
