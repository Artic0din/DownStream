import { useNavigate } from '@tanstack/react-router';
import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
  type SyntheticEvent,
} from 'react';
import { createPortal } from 'react-dom';
import type { ApprovalItem, BusyPayload, LiveRunCard } from '../../api/index';
import {
  useAppRuntime,
  useAppState,
  useLiveRuns,
  useSync,
} from '../../app/index';
import type { LeftoversPayload, UiConfigPayload } from '../../query/index';
import {
  Badge,
  EmptyState,
  FailedScreen,
  Glyph,
  GoRow,
  Icon,
  SafeImage,
  Skeleton,
  activation,
  attachSheetDrag,
  day,
  epLine,
  needing,
  safeExternalUrl,
  say,
  seat,
  unseatFrom,
  useConfirm,
  when,
} from '../../ui/index';
import { JobOptionsSheet, type RetryPayload } from './JobOptionsSheet';
import { RunLogView } from './RunLogView';
import {
  FINISHING,
  HISTORY_FILTERS,
  PAGE_SIZE,
  batchKey,
  episodeKey,
  explicitEmptySpecs,
  extractErrorRef,
  gb,
  outcomeOf,
  pausedByReason,
  recoveryAction,
  retriesAt,
  runName,
  videoTag,
  type DlOptionSpec,
  type DownloadRun,
  type LeftoverItem,
  type SeriesArt,
} from './downloadsModel';

export interface DownloadsScreenProps {
  view?: 'waiting';
  run?: string;
}

interface JobOptionsState {
  batch: string;
  service: string;
  retry: RetryPayload | null;
  options: Record<string, unknown>;
  serviceOptions: Record<string, unknown>;
  eeSpecs: DlOptionSpec[];
}

interface RefSheetState {
  ref: string;
  open: boolean;
  text: string;
}

interface InPlaceCarryover {
  focusRowId: string;
  runs: DownloadRun[] | null;
  approvals: ApprovalItem[];
  leftovers: LeftoverItem[];
  questions: number;
  filter: string;
  limit: number;
  answers: Record<string, string>;
  expiresAt: number;
}

let pendingInPlaceCarryover: InPlaceCarryover | null = null;

function setInPlaceCarryover(next: InPlaceCarryover | null): void {
  pendingInPlaceCarryover = next;
}

function consumeInPlaceCarryover(): InPlaceCarryover | null {
  const current = pendingInPlaceCarryover;
  pendingInPlaceCarryover = null;
  if (!current || current.expiresAt <= Date.now()) {
    return null;
  }
  return current;
}

function capturePromptAnswers(): Record<string, string> {
  const out: Record<string, string> = {};
  if (typeof document === 'undefined') {
    return out;
  }
  const forms = document.querySelectorAll<HTMLFormElement>('form[data-answer]');
  for (const form of forms) {
    const id = form.getAttribute('data-answer');
    const input = form.elements.namedItem('answer');
    if (id && input instanceof HTMLInputElement && input.value) {
      out[id] = input.value;
    }
  }
  return out;
}

function isAppNarrow(): boolean {
  if (typeof document === 'undefined') {
    return false;
  }
  const app = document.getElementById('app');
  const width = app?.clientWidth ?? window.innerWidth;
  return width > 0 && width < 800;
}

function asDownloadRuns(raw: unknown): DownloadRun[] {
  return Array.isArray(raw) ? (raw as DownloadRun[]) : [];
}

function asLeftovers(raw: unknown): LeftoverItem[] {
  return Array.isArray(raw) ? (raw as LeftoverItem[]) : [];
}

function asSeriesArtList(raw: unknown): SeriesArt[] {
  return Array.isArray(raw) ? (raw as SeriesArt[]) : [];
}

function liveCardToDownloadRun(card: LiveRunCard): DownloadRun {
  return card as unknown as DownloadRun;
}

function omitKey<T>(record: Record<string, T>, key: string): Record<string, T> {
  if (!(key in record)) {
    return record;
  }
  const next: Record<string, T> = {};
  for (const [k, v] of Object.entries(record)) {
    if (k !== key) {
      next[k] = v;
    }
  }
  return next;
}

interface BusyButtonProps {
  busyLabel?: string | undefined;
  className: string;
  children: React.ReactNode;
  onClick: () => void;
  ariaLabel?: string | undefined;
  dataAttrs?: Record<string, string>;
  type?: 'button' | 'submit';
}

function BusyButton({
  busyLabel,
  className,
  children,
  onClick,
  ariaLabel,
  dataAttrs,
  type = 'button',
}: BusyButtonProps) {
  const isBusy = Boolean(busyLabel);
  return (
    <button
      className={className}
      type={type}
      aria-busy={isBusy ? 'true' : undefined}
      aria-label={isBusy ? busyLabel : ariaLabel}
      onClick={onClick}
      {...dataAttrs}
    >
      {isBusy ? <span className="spin" /> : children}
    </button>
  );
}

function DownloadsScreenContent({ view, run }: DownloadsScreenProps) {
  const runtime = useAppRuntime();
  const navigate = useNavigate();
  const confirm = useConfirm();
  const { state: appState, svc } = useAppState();
  const { runs: liveCards } = useLiveRuns();
  const { syncing, error: syncErr, checkSync } = useSync();

  const liveRuns = useMemo<DownloadRun[]>(
    () => (liveCards ? liveCards.map(liveCardToDownloadRun) : []),
    [liveCards],
  );

  const [carryover] = useState<InPlaceCarryover | null>(() => consumeInPlaceCarryover());

  const [runs, setRuns] = useState<DownloadRun[] | null>(() => carryover?.runs ?? null);
  const [approvals, setApprovals] = useState<ApprovalItem[]>(() => carryover?.approvals ?? []);
  const [leftovers, setLeftovers] = useState<LeftoverItem[]>(() => carryover?.leftovers ?? []);
  const [questions, setQuestions] = useState<number>(() => carryover?.questions ?? 0);
  const [filter, setFilter] = useState<string>(() => carryover?.filter ?? 'all');
  const [limit, setLimit] = useState<number>(() => carryover?.limit ?? PAGE_SIZE);
  const [pausedAll, setPausedAll] = useState(false);
  const [details, setDetails] = useState('');
  const [openRun, setOpenRun] = useState<string | null>(run ?? null);
  const [lastRunProp, setLastRunProp] = useState<string | undefined>(run);
  const [localSyncRequested, setLocalSyncRequested] = useState(false);
  const [errMap, setErrMap] = useState<Record<string, string>>({});
  const [busyMap, setBusyMap] = useState<Record<string, string>>({});
  const [narrow, setNarrow] = useState<boolean>(() => isAppNarrow());
  const [jobOpts, setJobOpts] = useState<JobOptionsState | null>(null);
  const [refSheet, setRefSheet] = useState<RefSheetState | null>(null);

  if (run !== lastRunProp) {
    setLastRunProp(run);
    setOpenRun(run ?? null);
    setDetails('');
  }

  const mountedRef = useRef(true);
  const visitSeqRef = useRef(0);
  const optsSeqRef = useRef(0);
  const refSeqRef = useRef(0);
  const refOpenRef = useRef(false);
  const refreshInFlightRef = useRef<Promise<void> | null>(null);
  const refreshQueuedRef = useRef(false);
  const liveRunsRef = useRef<DownloadRun[]>(liveRuns);
  const prevLiveIdsRef = useRef<string | null>(null);
  const wasSyncingRef = useRef(syncing);
  const pendingRowFocusRef = useRef<{ id: string; expectRun: string | undefined } | null>(null);

  useEffect(() => {
    liveRunsRef.current = liveRuns;
  }, [liveRuns]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      visitSeqRef.current += 1;
      optsSeqRef.current += 1;
      refSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    const targetId = carryover?.focusRowId;
    if (!targetId) {
      return;
    }
    queueMicrotask(() => {
      if (!mountedRef.current) {
        return;
      }
      const link = document.querySelector<HTMLElement>(
        `[data-key="h:${CSS.escape(targetId)}"] a.t`,
      );
      link?.focus({ preventScroll: true });
    });
  }, [carryover]);

  useEffect(() => {
    const onDocClick = (event: Event) => {
      const target = event.target;
      if (target instanceof Element && target.closest('[data-sync]')) {
        setLocalSyncRequested(true);
      }
    };
    document.addEventListener('click', onDocClick, true);
    return () => {
      document.removeEventListener('click', onDocClick, true);
    };
  }, []);

  useEffect(() => {
    const pending = pendingRowFocusRef.current;
    if (!pending) {
      return undefined;
    }
    const targetId = pending.id;
    const matched = run === pending.expectRun;
    if (matched) {
      pendingRowFocusRef.current = null;
    }
    queueMicrotask(() => {
      if (!mountedRef.current) {
        return;
      }
      const link = document.querySelector<HTMLElement>(
        `[data-key="h:${CSS.escape(targetId)}"] a.t`,
      );
      link?.focus({ preventScroll: true });
    });
    if (matched) {
      return undefined;
    }
    const rafId = window.requestAnimationFrame(() => {
      if (pendingRowFocusRef.current?.id === targetId) {
        pendingRowFocusRef.current = null;
      }
    });
    return () => {
      window.cancelAnimationFrame(rafId);
    };
  }, [openRun, run]);

  // Track container width < 800px matching legacy narrow().
  useEffect(() => {
    const update = () => {
      setNarrow(isAppNarrow());
    };
    update();
    window.addEventListener('resize', update);
    const app = document.getElementById('app');
    let ro: ResizeObserver | null = null;
    if (app && typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(update);
      ro.observe(app);
    }
    return () => {
      window.removeEventListener('resize', update);
      ro?.disconnect();
    };
  }, []);

  const refresh = useCallback((): Promise<void> => {
    if (refreshInFlightRef.current) {
      refreshQueuedRef.current = true;
      return refreshInFlightRef.current;
    }
    const startVisit = visitSeqRef.current;
    const task = (async () => {
      try {
        const [runsData, busyData, leftoversData] = await Promise.all([
          runtime.http.request('/api/runs'),
          runtime.http.request<BusyPayload>('/api/busy'),
          runtime.http.request<LeftoversPayload>('/api/leftovers'),
          runtime.sync.isSyncing() ? Promise.resolve() : checkSync(),
        ]);
        if (!mountedRef.current || visitSeqRef.current !== startVisit) {
          return;
        }
        setRuns(asDownloadRuns(runsData));
        setApprovals(busyData.approvals.filter((a) => Boolean(a.run)));
        setLeftovers(asLeftovers(leftoversData.items));
        setQuestions(Number(busyData.audio_questions) || 0);
        setErrMap((prev) => omitKey(prev, 'load'));
      } catch (caught: unknown) {
        if (!mountedRef.current || visitSeqRef.current !== startVisit) {
          return;
        }
        const message = caught instanceof Error ? caught.message : String(caught);
        setErrMap((prev) => ({ ...prev, load: message }));
      } finally {
        refreshInFlightRef.current = null;
        if (refreshQueuedRef.current && mountedRef.current) {
          refreshQueuedRef.current = false;
          void refresh();
        }
      }
    })();
    refreshInFlightRef.current = task;
    return task;
  }, [checkSync, runtime.http, runtime.sync]);

  // Initial load on mount / view change.
  useEffect(() => {
    void refresh();
  }, [refresh, view]);

  // Refresh when sync finishes.
  useEffect(() => {
    const done = wasSyncingRef.current && !syncing;
    wasSyncingRef.current = syncing;
    if (done) {
      void refresh();
    }
  }, [syncing, refresh]);

  // Refresh when SSE live run IDs change.
  useEffect(() => {
    if (liveCards === null) {
      return;
    }
    const nextIds = liveRuns.map((c) => c.id).join(',');
    if (prevLiveIdsRef.current !== null && nextIds !== prevLiveIdsRef.current) {
      void refresh();
    }
    prevLiveIdsRef.current = nextIds;
  }, [liveCards, liveRuns, refresh]);

  // Periodic 5s refresh while downloads are actively running.
  useEffect(() => {
    const id = window.setInterval(() => {
      if (liveRunsRef.current.length > 0) {
        void refresh();
      }
    }, 5000);
    return () => {
      window.clearInterval(id);
    };
  }, [refresh]);

  // Keep refOpenRef synchronized with refSheet.open so late log fetches never mutate a closed dialog.
  useEffect(() => {
    refOpenRef.current = Boolean(refSheet?.open);
  }, [refSheet?.open]);

  const seriesByTvdb = useMemo(() => {
    const map = new Map<number, SeriesArt>();
    for (const s of asSeriesArtList(appState?.series)) {
      map.set(s.tvdbId, s);
    }
    return map;
  }, [appState?.series]);

  const activeEpKeys = useMemo(() => {
    const set = new Set<string>();
    for (const c of liveRuns) {
      set.add(episodeKey(c));
    }
    for (const c of runs ?? []) {
      if (c.waiting) {
        set.add(episodeKey(c));
      }
    }
    return set;
  }, [liveRuns, runs]);

  const failuresByBatch = useMemo(() => {
    const map = new Map<string, number[]>();
    const byKey = new Map<string, DownloadRun[]>();
    for (const c of runs ?? []) {
      if (!c.batch) {
        continue;
      }
      const key = batchKey(c);
      const list = byKey.get(key) ?? [];
      list.push(c);
      byKey.set(key, list);
    }
    for (const [key, items] of byKey.entries()) {
      const seenEp = new Set<number>();
      const failedIds: number[] = [];
      for (const item of items) {
        if (item.episodeId == null || seenEp.has(item.episodeId)) {
          continue;
        }
        seenEp.add(item.episodeId);
        if (item.outcome === 'failed' && !activeEpKeys.has(episodeKey(item))) {
          failedIds.push(item.episodeId);
        }
      }
      map.set(key, failedIds);
    }
    return map;
  }, [runs, activeEpKeys]);

  const isFree = useCallback(
    (h: DownloadRun): boolean => Boolean(h.episodeId) && !activeEpKeys.has(episodeKey(h)),
    [activeEpKeys],
  );

  const canRetry = useCallback(
    (h: DownloadRun): boolean => outcomeOf(h).retryable && isFree(h),
    [isFree],
  );

  const runAction = useCallback(
    async (
      btnKey: string,
      busyLabel: string,
      errKey: string,
      call: () => Promise<unknown>,
      onDone?: () => void,
    ) => {
      if (busyMap[btnKey]) {
        return;
      }
      const startVisit = visitSeqRef.current;
      setBusyMap((prev) => ({ ...prev, [btnKey]: busyLabel }));
      try {
        await call();
        if (!mountedRef.current || visitSeqRef.current !== startVisit) {
          return;
        }
        setErrMap((prev) => omitKey(prev, errKey));
        onDone?.();
        await refresh();
      } catch (caught: unknown) {
        if (!mountedRef.current || visitSeqRef.current !== startVisit) {
          return;
        }
        const message = caught instanceof Error ? caught.message : String(caught);
        setErrMap((prev) => ({ ...prev, [errKey]: message }));
        say(message);
      } finally {
        if (mountedRef.current) {
          setBusyMap((prev) => omitKey(prev, btnKey));
        }
      }
    },
    [busyMap, refresh],
  );

  const handleToggleRow = useCallback(
    (h: DownloadRun, e: MouseEvent<HTMLAnchorElement>) => {
      if (!isAppNarrow() && !(e.metaKey || e.ctrlKey || e.shiftKey || e.altKey)) {
        e.preventDefault();
        const opening = h.id !== openRun;
        const nextHash = opening ? `#/downloads/log/${h.id}` : '#/downloads';
        pendingRowFocusRef.current = {
          id: h.id,
          expectRun: opening ? h.id : undefined,
        };
        setInPlaceCarryover({
          focusRowId: h.id,
          runs,
          approvals,
          leftovers,
          questions,
          filter,
          limit,
          answers: capturePromptAnswers(),
          expiresAt: Date.now() + 2000,
        });
        window.history.replaceState(window.history.state, '', nextHash);
        setOpenRun(opening ? h.id : null);
        setDetails('');
        e.currentTarget.focus({ preventScroll: true });
      }
    },
    [approvals, filter, leftovers, limit, openRun, questions, runs],
  );

  const openJobOptions = useCallback(
    async (batch: string, service: string, retry: RetryPayload | null = null) => {
      const seq = ++optsSeqRef.current;
      const startVisit = visitSeqRef.current;
      const existingDlOpts = (appState as { dl_options?: unknown } | undefined)?.dl_options;

      const [curResult, cfgResult] = await Promise.all([
        retry
          ? Promise.resolve<{ options?: Record<string, unknown>; service_options?: Record<string, unknown> }>({
              options: {},
              service_options: {},
            })
          : runtime.http
              .request<{ options?: Record<string, unknown>; service_options?: Record<string, unknown> }>(
                `/api/jobs/${encodeURIComponent(batch)}/options`,
              )
              .catch((e: unknown) => (e instanceof Error ? e : new Error(String(e)))),
        Array.isArray(existingDlOpts)
          ? Promise.resolve<UiConfigPayload | null>(null)
          : runtime.http.request<UiConfigPayload>('/api/ui/config').catch(() => null),
      ]);

      if (!mountedRef.current || seq !== optsSeqRef.current || visitSeqRef.current !== startVisit) {
        return;
      }

      if (curResult instanceof Error) {
        setErrMap((prev) => ({ ...prev, [`jp:${batch}`]: curResult.message }));
        say(curResult.message);
        return;
      }

      const rawDlOpts = Array.isArray(existingDlOpts) ? existingDlOpts : cfgResult?.dl_options;
      if (!Array.isArray(rawDlOpts)) {
        const msg = 'Can’t load download option definitions. Try again.';
        setErrMap((prev) => ({ ...prev, [`jp:${batch}`]: msg }));
        say(msg);
        return;
      }

      setErrMap((prev) => omitKey(prev, `jp:${batch}`));

      setJobOpts({
        batch,
        service,
        retry,
        options: curResult.options ?? {},
        serviceOptions: curResult.service_options ?? {},
        eeSpecs: explicitEmptySpecs(rawDlOpts),
      });
    },
    [appState, runtime.http],
  );

  const showReference = useCallback(
    (refCode: string) => {
      const seq = ++refSeqRef.current;
      const startVisit = visitSeqRef.current;
      refOpenRef.current = true;
      setRefSheet({ ref: refCode, open: true, text: 'Loading…' });
      void runtime.http
        .request<{ log?: string }>(`/api/downloader/log?ref=${encodeURIComponent(refCode)}`)
        .then(
          (answer) => {
            if (
              !mountedRef.current ||
              seq !== refSeqRef.current ||
              visitSeqRef.current !== startVisit ||
              !refOpenRef.current
            ) {
              return;
            }
            setRefSheet((prev) =>
              prev && prev.open && prev.ref === refCode
                ? {
                    ...prev,
                    text: answer.log || 'This error is no longer in the recent log.',
                  }
                : prev,
            );
          },
          (caught: unknown) => {
            if (
              !mountedRef.current ||
              seq !== refSeqRef.current ||
              visitSeqRef.current !== startVisit ||
              !refOpenRef.current
            ) {
              return;
            }
            const message = caught instanceof Error ? caught.message : String(caught);
            setRefSheet((prev) =>
              prev && prev.open && prev.ref === refCode ? { ...prev, text: message } : prev,
            );
          },
        );
    },
    [runtime.http],
  );

  const renderNote = (key: string) => {
    const text = errMap[key];
    return text ? (
      <p className="fnote bad">
        <Icon name="alert" />
        {text}
      </p>
    ) : null;
  };

  const getArt = (c: { tvdbId?: number | null }): SeriesArt | undefined =>
    c.tvdbId != null ? seriesByTvdb.get(c.tvdbId) : undefined;

  const renderThumb = (c: { tvdbId?: number | null }) => {
    const a = getArt(c);
    if (a?.fanart) {
      return (
        <div className="thumb">
          <SafeImage src={a.fanart} alt="" decoding="async" loading="lazy" />
        </div>
      );
    }
    return (
      <div className="thumb none">
        <Icon name="series" />
      </div>
    );
  };

  const handleEnterCodeClick = (e: MouseEvent<HTMLAnchorElement>, serviceTag: string) => {
    const card =
      serviceTag && liveRuns.find((r) => Boolean(r.prompt) && r.prompt?.service === serviceTag);
    const main = document.getElementById('main');
    const codeInput =
      (card &&
        main?.querySelector<HTMLInputElement>(`[data-answer="${CSS.escape(card.id)}"] input`)) ||
      main?.querySelector<HTMLInputElement>('[data-answer] input');
    if (codeInput) {
      e.preventDefault();
      codeInput.focus();
    }
  };

  const renderRecovery = (h: DownloadRun) => {
    const r = recoveryAction(h, liveRuns);
    if (r?.href) {
      return (
        <a
          className="btn sm primary"
          href={r.href}
          data-enter-code={r.label === 'Enter Code' ? h.service || '' : undefined}
          onClick={
            r.label === 'Enter Code'
              ? (e) => {
                  handleEnterCodeClick(e, h.service || '');
                }
              : undefined
          }
        >
          {r.label}
        </a>
      );
    }
    if (!r || r.href !== undefined || !isFree(h) || canRetry(h)) {
      return null;
    }
    if (h.retry_at) {
      return (
        <span className="status">
          <Glyph icon="clock" />
          {retriesAt(h.retry_at)}
        </span>
      );
    }
    return (
      <BusyButton
        busyLabel={busyMap[`rl:${h.id}`]}
        className="btn sm primary"
        dataAttrs={{ 'data-retry-later': h.id }}
        onClick={() => {
          void runAction(`rl:${h.id}`, 'Scheduling', `h:${h.id}`, async () => {
            const res = await runtime.http.request<{ retry_at?: number }>('/api/ui/download', {
              method: 'POST',
              body: {
                episodeIds: [h.episodeId],
                retry: true,
                defer: true,
                ...(h.batch ? { batch: h.batch } : {}),
                ...(h.instance ? { sonarr: h.instance } : {}),
              },
            });
            if (typeof res.retry_at === 'number') {
              say(retriesAt(res.retry_at));
            }
          });
        }}
      >
        <Icon name="retry" />
        {r.label}
      </BusyButton>
    );
  };

  const renderRetryButton = (h: DownloadRun) => {
    const labelText = `Retry ${runName(h)}`;
    return (
      <BusyButton
        busyLabel={busyMap[`retry:${h.id}`]}
        className="btn sm"
        ariaLabel={labelText}
        dataAttrs={{ 'data-retry': h.id }}
        onClick={() => {
          const expectedHash = `#/downloads/log/${h.id}`;
          void runAction(
            `retry:${h.id}`,
            'Retrying',
            `h:${h.id}`,
            () =>
              runtime.http.request('/api/ui/download', {
                method: 'POST',
                body: {
                  episodeIds: [h.episodeId],
                  retry: true,
                  ...(h.batch ? { batch: h.batch } : {}),
                  ...(h.instance ? { sonarr: h.instance } : {}),
                },
              }),
            () => {
              if (window.location.hash !== expectedHash || !isAppNarrow()) {
                return;
              }
              void navigate({ to: '/downloads', replace: true });
            },
          );
        }}
      >
        <Icon name="retry" />
        Retry
      </BusyButton>
    );
  };

  const renderRequeueButton = (h: DownloadRun) => (
    <BusyButton
      busyLabel={busyMap[`rq:${h.id}`]}
      className="btn sm"
      ariaLabel={`Queue ${runName(h)} again`}
      dataAttrs={{ 'data-requeue': h.id }}
      onClick={() => {
        void runAction(`rq:${h.id}`, 'Queueing', `rq:${h.id}`, () =>
          runtime.http.request(`/api/queue/${String(h.episodeId)}/add`, {
            method: 'POST',
            body: { batch: h.batch, run: h.id },
          }),
        );
      }}
    >
      <Icon name="retry" />
      Queue Again
    </BusyButton>
  );

  const renderStage = (
    key: string,
    c: DownloadRun,
    icon: 'ask' | 'shield',
    who: string,
    service: string,
    text: string,
    rest: React.ReactNode,
  ) => {
    const a = getArt(c);
    const backdrop = a?.fanart || a?.poster || null;
    const epAndSvc = [epLine(c.sxxeyy, c.title), svc(service)].filter(Boolean).join(' · ');
    return (
      <section className="stage card ask" aria-labelledby={key} data-key={key} key={key}>
        {backdrop ? (
          <div className="amb" aria-hidden="true" data-key="amb">
            <SafeImage src={backdrop} alt="" decoding="async" loading="lazy" />
          </div>
        ) : null}
        {a?.fanart ? (
          <div className="band" data-key="band">
            <SafeImage src={a.fanart} alt="" decoding="async" loading="lazy" />
          </div>
        ) : null}
        <div className="copy" data-key="copy">
          <div className="who">
            <Glyph tone="warn" icon={icon} />
            {who}
          </div>
          <div className="ttl">
            <b>{c.series}</b>
            {epAndSvc ? ` · ${epAndSvc}` : ''}
          </div>
          <h2 className={`q${Array.from(text).length > 90 ? ' long' : ''}`} id={key}>
            {text}
          </h2>
          {rest}
          <div className="acts">
            <BusyButton
              busyLabel={busyMap[`s:${c.id}`]}
              className="btn"
              ariaLabel={`Stop ${runName(c)}`}
              dataAttrs={{ 'data-stop': c.id }}
              onClick={() => {
                void runAction(`s:${c.id}`, 'Stopping', `s:${c.id}`, () =>
                  runtime.http.request(`/api/runs/${encodeURIComponent(c.id)}/stop`, {
                    method: 'POST',
                    body: {},
                  }),
                );
              }}
            >
              <Icon name="stop" className="fill" />
              Stop
            </BusyButton>
          </div>
          {renderNote(`s:${c.id}`)}
        </div>
      </section>
    );
  };

  const renderAskCard = (c: DownloadRun) => {
    const prompt = c.prompt;
    if (!prompt) {
      return null;
    }
    const numeric = /\b\d+-digit\b/i.test(prompt.text);
    const btnKey = `a:${c.id}`;
    const busyLabel = busyMap[btnKey];
    const isBusy = Boolean(busyLabel);
    const handleAnswerSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
      event.preventDefault();
      const input = event.currentTarget.elements.namedItem('answer');
      const response = input instanceof HTMLInputElement ? input.value : '';
      void runAction(btnKey, 'Sending', `a:${c.id}`, () =>
        runtime.http.request(`/api/runs/${encodeURIComponent(c.id)}/input`, {
          method: 'POST',
          body: { response },
        }),
      );
    };

    return renderStage(
      `q-${prompt.id}`,
      c,
      'ask',
      'Needs Your Answer',
      prompt.service,
      prompt.text,
      <>
        <form data-answer={c.id} noValidate onSubmit={handleAnswerSubmit}>
          <input
            className="field"
            name="answer"
            defaultValue={carryover?.answers[c.id] ?? ''}
            aria-labelledby={`q-${prompt.id}`}
            autoComplete="one-time-code"
            inputMode={numeric ? 'numeric' : undefined}
          />
          <button
            className="btn primary"
            type="submit"
            aria-busy={isBusy ? 'true' : undefined}
            aria-label={isBusy ? busyLabel : undefined}
          >
            {isBusy ? <span className="spin" /> : 'Send'}
          </button>
        </form>
        {renderNote(`a:${c.id}`)}
      </>,
    );
  };

  const renderApprovalCard = (a: ApprovalItem, c: DownloadRun) => {
    const m = activation(a.message);
    const safeUrl = safeExternalUrl(m.url);
    const canCopy =
      Boolean(m.code) &&
      typeof navigator !== 'undefined' &&
      'clipboard' in navigator &&
      Boolean(navigator.clipboard) &&
      'writeText' in navigator.clipboard;
    const hasBits = Boolean(safeUrl || m.code);

    return renderStage(
      `ap-${c.id}`,
      c,
      'shield',
      'Needs Your Approval',
      a.service,
      m.text,
      <>
        {hasBits ? (
          <div className="act-code">
            {safeUrl ? (
              <a className="link" href={safeUrl} target="_blank" rel="noreferrer">
                {safeUrl.replace(/^https?:\/\//, '')}
              </a>
            ) : null}
            {m.code ? <div className="code">{m.code}</div> : null}
            {canCopy && m.code ? (
              <div>
                <button
                  className="btn sm"
                  type="button"
                  data-copy={m.code}
                  onClick={() => {
                    const codeText = m.code;
                    if (!codeText) {
                      return;
                    }
                    void navigator.clipboard.writeText(codeText).then(
                      () => {
                        say('Code copied');
                      },
                      (caught: unknown) => {
                        say(caught instanceof Error ? caught.message : String(caught));
                      },
                    );
                  }}
                >
                  <Icon name="copy" />
                  Copy Code
                </button>
              </div>
            ) : null}
          </div>
        ) : null}
        <div className="wait">
          <span className="spin" aria-hidden="true" />
          Waiting for approval
        </div>
      </>,
    );
  };

  const renderJobRow = (c: DownloadRun) => {
    const L = c.live ?? {};
    const muxing = (L.phase ?? '').startsWith('mux');
    const finishing = c.step ? FINISHING[c.step]?.(c) : undefined;
    const raw = muxing ? (c.mux ? (100 * c.mux.done) / c.mux.total : null) : L.progress;
    const num = raw == null || raw === '' ? Number.NaN : Number(raw);
    const p = Number.isFinite(num) ? Math.min(100, Math.max(0, num)) : null;
    const moving = !finishing && p !== null;
    const stat: string[] = finishing
      ? [finishing]
      : muxing
        ? [
            c.mux
              ? `Muxing · ${gb(Math.min(c.mux.done, c.mux.total), 2)} of ${gb(c.mux.total, 2)} GB`
              : 'Muxing',
          ]
        : moving
          ? [
              [
                `${String(Math.floor(p))}%`,
                L.total_tracks
                  ? `${String(L.completed_tracks ?? 0)} of ${String(L.total_tracks)} tracks`
                  : '',
              ]
                .filter(Boolean)
                .join(' · '),
              ...(L.speed ? [L.speed] : []),
            ]
          : [];
    const vo = videoTag(c.video_override);
    const tracks = c.tracks ?? [];
    const batch = c.batch ?? '';

    return (
      <div className="job" data-key={`n:${c.id}`} key={c.id}>
        {renderThumb(c)}
        <div>
          <div className="t">
            {c.series}
            {vo ? (
              <>
                {' '}
                <span className="trk">{vo}</span>
              </>
            ) : null}
          </div>
          <div className="s">{epLine(c.sxxeyy, c.title)}</div>
          {moving ? (
            <progress
              className="bar"
              value={p}
              max={100}
              aria-label={runName(c)}
              aria-valuenow={Math.floor(p)}
              aria-valuemin={0}
              aria-valuemax={100}
            />
          ) : (
            <div className="bar busy" role="progressbar" aria-label={runName(c)}>
              <i />
            </div>
          )}
          <div className="stat">
            {stat.map((x, idx) => (
              <span key={idx}>{x}</span>
            ))}
          </div>
          {tracks.length > 0 ? (
            <div className="tracks">
              {tracks.map((t, idx) => (
                <span className="trk" key={`${t.label}-${String(idx)}`}>
                  {t.label}
                  {t.progress != null && t.progress < 100
                    ? ` · ${String(Math.floor(t.progress))}%`
                    : ''}
                </span>
              ))}
            </div>
          ) : null}
          {batch ? (
            <div className="job-acts">
              <BusyButton
                busyLabel={busyMap[`jp:${batch}`]}
                className="btn sm"
                ariaLabel={`Pause Job, ${c.series}`}
                dataAttrs={{ 'data-job-pause': batch }}
                onClick={() => {
                  void runAction(`jp:${batch}`, 'Pausing', `jp:${batch}`, () =>
                    runtime.http.request(`/api/jobs/${encodeURIComponent(batch)}/pause`, {
                      method: 'POST',
                      body: {},
                    }),
                  );
                }}
              >
                <Icon name="pause" />
                Pause Job
              </BusyButton>
              <button
                className="btn sm"
                type="button"
                data-job-opts={batch}
                data-job-svc={c.service || ''}
                onClick={() => {
                  void openJobOptions(batch, c.service || '');
                }}
              >
                Options
              </button>
              <BusyButton
                busyLabel={busyMap[`js:${batch}`]}
                className="btn sm danger"
                ariaLabel={`Stop Job, ${c.series}`}
                dataAttrs={{ 'data-job-stop': batch }}
                onClick={() => {
                  void runAction(`js:${batch}`, 'Stopping', `js:${batch}`, () =>
                    runtime.http.request(`/api/jobs/${encodeURIComponent(batch)}/stop`, {
                      method: 'POST',
                      body: {},
                    }),
                  );
                }}
              >
                <Icon name="stop" className="fill" />
                Stop Job
              </BusyButton>
            </div>
          ) : null}
          {renderNote(`s:${c.id}`)}
          {batch ? (
            <>
              {renderNote(`jp:${batch}`)}
              {renderNote(`js:${batch}`)}
            </>
          ) : null}
        </div>
        {finishing ? (
          <span />
        ) : (
          <BusyButton
            busyLabel={busyMap[`s:${c.id}`]}
            className="icon-btn"
            ariaLabel={`Stop ${runName(c)}`}
            dataAttrs={{ 'data-stop': c.id }}
            onClick={() => {
              void runAction(`s:${c.id}`, 'Stopping', `s:${c.id}`, () =>
                runtime.http.request(`/api/runs/${encodeURIComponent(c.id)}/stop`, {
                  method: 'POST',
                  body: {},
                }),
              );
            }}
          >
            <Icon name="stop" className="fill" />
          </BusyButton>
        )}
      </div>
    );
  };

  const renderLogActs = (h: DownloadRun, showRetry = true) => {
    const failedIds = failuresByBatch.get(batchKey(h)) ?? [];
    const errorRef = extractErrorRef(h);
    const expanded = details === h.id;
    const batch = h.batch ?? '';
    return (
      <>
        <div className="acts">
          {renderRecovery(h)}
          {showRetry && canRetry(h) ? renderRetryButton(h) : null}
          {h.outcome === 'cancelled' && h.episodeId ? renderRequeueButton(h) : null}
          {canRetry(h) ? (
            <>
              <button
                className="btn sm"
                type="button"
                data-retry-options={h.id}
                onClick={() => {
                  if (h.episodeId == null) {
                    return;
                  }
                  void openJobOptions(batch, h.service, {
                    episodeIds: [h.episodeId],
                    ...(batch ? { batch } : {}),
                    ...(h.instance ? { sonarr: h.instance } : {}),
                  });
                }}
              >
                Retry With Options
              </button>
              {failedIds.length > 1 ? (
                <button
                  className="btn sm"
                  type="button"
                  data-retry-batch={h.id}
                  onClick={() => {
                    void openJobOptions(batch, h.service, {
                      episodeIds: failedIds,
                      ...(batch ? { batch } : {}),
                      ...(h.instance ? { sonarr: h.instance } : {}),
                    });
                  }}
                >
                  Retry {failedIds.length} Failed With Options
                </button>
              ) : null}
            </>
          ) : null}
          {errorRef ? (
            <button
              className="btn sm"
              type="button"
              data-error-ref={errorRef}
              onClick={() => {
                showReference(errorRef);
              }}
            >
              Error ref {errorRef}
            </button>
          ) : null}
          <button
            className="btn sm"
            type="button"
            data-details={h.id}
            aria-expanded={expanded}
            aria-controls={`log-${h.id}`}
            onClick={() => {
              setDetails((prev) => (prev === h.id ? '' : h.id));
            }}
          >
            {expanded ? 'Hide Details' : 'View Details'}
          </button>
          <a
            className="btn sm"
            href={`/api/runs/${encodeURIComponent(h.id)}/diagnostic`}
            download
          >
            Download Diagnostic Report
          </a>
          {batch ? (
            <BusyButton
              busyLabel={busyMap[`jd:${batch}`]}
              className="btn sm danger"
              dataAttrs={{ 'data-job-del': batch }}
              onClick={() => {
                void confirm({ title: 'Delete this job?', action: 'Delete' }).then((yes) => {
                  if (yes) {
                    void runAction(`jd:${batch}`, 'Deleting', `jd:${batch}`, () =>
                      runtime.http.request(`/api/jobs/${encodeURIComponent(batch)}`, {
                        method: 'DELETE',
                      }),
                    );
                  }
                });
              }}
            >
              Delete Job
            </BusyButton>
          ) : null}
        </div>
        {batch ? renderNote(`jd:${batch}`) : null}
        {renderNote(`rq:${h.id}`)}
      </>
    );
  };

  const renderLogBox = (h: DownloadRun) => (
    <RunLogView
      run={h.id}
      visible={details === h.id}
      label={runName(h)}
      serviceName={svc(h.service)}
      fallbackText={outcomeOf(h).text(h)}
    />
  );

  const leftoverLabel = (i: LeftoverItem) =>
    `${i.series || getArt(i)?.title || ''} ${i.sxxeyy ?? ''}`.trim();

  const renderLeftoverRows = () =>
    leftovers.map((i) => {
      const lbl = leftoverLabel(i);
      return (
        <div className="leftrow" data-key={`f:${i.folder}`} key={i.folder}>
          <div className="t">
            {i.series || getArt(i)?.title || ''} <span className="code">{i.sxxeyy ?? ''}</span>
          </div>
          {i.cause ? <div className="s">{i.cause}</div> : null}
          <div className="s">
            {gb(i.size)} GB · {day(i.since * 1000)}
          </div>
          {renderNote(`f:${i.folder}`)}
          <div className="btnrow">
            <BusyButton
              busyLabel={busyMap[`imp:${i.folder}`]}
              className="btn sm"
              ariaLabel={`Import ${lbl}`}
              dataAttrs={{ 'data-import': i.folder }}
              onClick={() => {
                void runAction(`imp:${i.folder}`, 'Importing', `f:${i.folder}`, () =>
                  runtime.http.request('/api/leftovers/import', {
                    method: 'POST',
                    body: { folder: i.folder },
                  }),
                );
              }}
            >
              Import
            </BusyButton>
            <BusyButton
              busyLabel={busyMap[`del:${i.folder}`]}
              className="btn sm danger"
              ariaLabel={`Delete ${lbl}`}
              dataAttrs={{ 'data-delete': i.folder }}
              onClick={() => {
                void confirm({ title: `Delete ${lbl}?`, action: 'Delete' }).then((yes) => {
                  if (yes) {
                    void runAction(`del:${i.folder}`, 'Deleting', `f:${i.folder}`, () =>
                      runtime.http.request('/api/leftovers/delete', {
                        method: 'POST',
                        body: { folder: i.folder },
                      }),
                    );
                  }
                });
              }}
            >
              <Icon name="trash" />
              Delete
            </BusyButton>
          </div>
        </div>
      );
    });

  const renderWaitingRegion = (body: React.ReactNode, top: boolean) => (
    <section
      className={top ? undefined : 'wide-only'}
      aria-labelledby="wti"
      data-key="wait"
    >
      {top ? (
        <div className="titlebar">
          <h1 className="large" id="wti" tabIndex={-1}>
            Ready to Import
          </h1>
        </div>
      ) : (
        <div className="sec">
          <h2 id="wti">Ready to Import</h2>
        </div>
      )}
      {body}
    </section>
  );

  const renderAttention = () =>
    leftovers.length > 0 ? (
      <nav className="group ways narrow-only" aria-label="Needs attention" data-key="attn">
        <GoRow
          to="/downloads/waiting"
          label="Ready to Import"
          trail={<span className="num">{leftovers.length}</span>}
        />
      </nav>
    ) : null;

  const renderTools = () => (
    <nav className="group ways narrow-only" aria-label="More downloads" data-key="more">
      <GoRow to="/downloads/catchup" label="Catch-Up" />
      <GoRow to="/downloads/upgrades" label="Upgrades" />
      <GoRow
        to="/downloads/languages"
        label="Languages"
        trail={<Badge count={questions} />}
        {...(questions > 0 ? { ariaLabel: needing('Languages', questions) } : {})}
      />
      <GoRow to="/downloads/stats" label="Stats" />
    </nav>
  );

  const renderMore = () => (
    <>
      {renderAttention()}
      {renderTools()}
    </>
  );

  const renderHead = () => (
    <>
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Downloads
        </h1>
      </div>
      {localSyncRequested && syncErr ? (
        <p className="fnote bad">
          <Icon name="alert" />
          {syncErr}
        </p>
      ) : null}
      {renderNote('load')}
      {renderNote('clear')}
    </>
  );

  const renderBack = () => (
    <div className="navrow">
      <a className="back" href="#/downloads">
        <Icon name="back" />
        Downloads
      </a>
    </div>
  );

  const renderQueue = (waiting: DownloadRun[]) => {
    const held = waiting.filter((c) => Boolean(c.paused) && Boolean(c.batch));
    const heldSet = new Set(held);
    const plain = waiting.filter((c) => !heldSet.has(c));
    const batches = [...new Set(held.map((c) => c.batch).filter((b): b is string => Boolean(b)))];

    return (
      <>
        {plain.length > 0 ? (
          <div data-key="queued">
            <div className="sec">
              <h2>Queued</h2>
              {plain.length > 1 ? (
                <BusyButton
                  busyLabel={busyMap['pa']}
                  className="btn sm"
                  dataAttrs={{ 'data-pause-all': '' }}
                  onClick={() => {
                    void runAction(
                      'pa',
                      'Pausing',
                      'pa',
                      () =>
                        runtime.http.request('/api/jobs/pause-all', {
                          method: 'POST',
                          body: {},
                        }),
                      () => {
                        setPausedAll(true);
                      },
                    );
                  }}
                >
                  Pause All
                </BusyButton>
              ) : null}
              {renderNote('pa')}
            </div>
            <div className="jobs">
              {plain.map((c) => (
                <div className="job small" data-key={`w:${c.id}`} key={c.id}>
                  {renderThumb(c)}
                  <div>
                    <div className="t">{c.series}</div>
                    <div className="s">{epLine(c.sxxeyy, c.title)}</div>
                    {renderNote(`q:${c.id}`)}
                  </div>
                  <BusyButton
                    busyLabel={busyMap[`q:${c.id}`]}
                    className="icon-btn"
                    ariaLabel={`Remove ${runName(c)} from the queue`}
                    dataAttrs={{ 'data-unqueue': c.id }}
                    onClick={() => {
                      if (c.episodeId == null) {
                        return;
                      }
                      const qs = c.instance
                        ? `?sonarr=${encodeURIComponent(c.instance)}`
                        : '';
                      void runAction(`q:${c.id}`, 'Removing', `q:${c.id}`, () =>
                        runtime.http.request(
                          `/api/queue/${String(c.episodeId)}/remove${qs}`,
                          { method: 'POST', body: {} },
                        ),
                      );
                    }}
                  >
                    <Icon name="x" className="b" />
                  </BusyButton>
                </div>
              ))}
            </div>
          </div>
        ) : null}

        {batches.length > 0 ? (
          <div data-key="paused">
            <div className="sec">
              <h2>Paused</h2>
              {batches.length > 1 || pausedAll || held.some((c) => Boolean(c.pause_all)) ? (
                <BusyButton
                  busyLabel={busyMap['ra']}
                  className="btn sm"
                  dataAttrs={{ 'data-resume-all': '' }}
                  onClick={() => {
                    void runAction(
                      'ra',
                      'Resuming',
                      'ra',
                      () =>
                        runtime.http.request('/api/jobs/resume-all', {
                          method: 'POST',
                          body: {},
                        }),
                      () => {
                        setPausedAll(false);
                      },
                    );
                  }}
                >
                  Resume All
                </BusyButton>
              ) : null}
              {renderNote('ra')}
            </div>
            <div className="jobs">
              {batches.map((batch) => {
                const cs = held.filter((c) => c.batch === batch);
                const first = cs[0];
                if (!first) {
                  return null;
                }
                const allInBatch = (runs ?? []).filter((c) => c.batch === batch);
                const doneCount = allInBatch.filter((c) => c.outcome === 'downloaded').length;
                const why = pausedByReason(first, svc);
                const rec = renderRecovery(first);
                return (
                  <div className="job small" data-key={`p:${batch}`} key={batch}>
                    {renderThumb(first)}
                    <div>
                      <div className="t">{first.series}</div>
                      <div className="s">
                        {epLine(
                          cs
                            .map((c) => c.sxxeyy)
                            .filter(Boolean)
                            .join(', '),
                          `${String(doneCount)} of ${String(allInBatch.length)} done`,
                        )}
                      </div>
                      {why ? (
                        <div className="status warn">
                          <Glyph tone="warn" icon="pause" />
                          {why}
                        </div>
                      ) : null}
                      {rec ? <div className="job-acts">{rec}</div> : null}
                      {renderNote(`r:${batch}`)}
                      {renderNote(`js:${batch}`)}
                    </div>
                    <div className="tb-acts">
                      <BusyButton
                        busyLabel={busyMap[`r:${batch}`]}
                        className="btn sm"
                        ariaLabel={`Resume ${first.series}`}
                        dataAttrs={{ 'data-resume': batch }}
                        onClick={() => {
                          void runAction(`r:${batch}`, 'Resuming', `r:${batch}`, () =>
                            runtime.http.request(`/api/jobs/${encodeURIComponent(batch)}/resume`, {
                              method: 'POST',
                              body: {},
                            }),
                          );
                        }}
                      >
                        <Icon name="play" className="fill" />
                        Resume
                      </BusyButton>
                      <BusyButton
                        busyLabel={busyMap[`js:${batch}`]}
                        className="icon-btn"
                        ariaLabel={`Stop ${first.series} job`}
                        dataAttrs={{ 'data-job-stop': batch }}
                        onClick={() => {
                          void runAction(`js:${batch}`, 'Stopping', `js:${batch}`, () =>
                            runtime.http.request(`/api/jobs/${encodeURIComponent(batch)}/stop`, {
                              method: 'POST',
                              body: {},
                            }),
                          );
                        }}
                      >
                        <Icon name="stop" className="fill" />
                      </BusyButton>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        ) : null}
      </>
    );
  };

  const renderList = (selectedRunId: string | null) => {
    if (!runs) {
      return (
        <>
          {renderHead()}
          <div className="dl" aria-hidden="true">
            <div>
              <div className="sec">
                <h2>Now</h2>
              </div>
              <div className="jobs">
                <div className="job">
                  <div className="thumb" />
                  <div>
                    <i className="sk" />
                    <i className="sk" />
                  </div>
                </div>
                <div className="job">
                  <div className="thumb" />
                  <div>
                    <i className="sk" />
                    <i className="sk" />
                  </div>
                </div>
              </div>
            </div>
            <div>
              <div className="sec">
                <h2>History</h2>
              </div>
              <Skeleton rows={4} />
            </div>
          </div>
          {renderMore()}
        </>
      );
    }

    const asking = liveRuns.filter((c) => Boolean(c.prompt));
    const waiting = runs.filter((c) => Boolean(c.waiting));
    const approvalPairs = approvals
      .map((a) => {
        const match = liveRuns.find((c) => c.id === a.run && !c.prompt);
        return match ? ([a, match] as const) : null;
      })
      .filter((pair): pair is readonly [ApprovalItem, DownloadRun] => pair !== null);
    const approvalRunSet = new Set(approvalPairs.map(([, c]) => c));
    const now = liveRuns.filter((c) => !c.prompt && !approvalRunSet.has(c));
    const history = runs.filter((c) => !c.waiting && c.outcome !== 'running');

    if (
      liveRuns.length === 0 &&
      waiting.length === 0 &&
      history.length === 0 &&
      leftovers.length === 0
    ) {
      return (
        <>
          {renderHead()}
          <EmptyState
            icon="down"
            title="No Downloads"
            text="New episodes download here after they air."
          />
          {renderMore()}
        </>
      );
    }

    const hasCards = approvalPairs.length > 0 || asking.length > 0;
    const idle = !hasCards && now.length === 0 && waiting.length === 0;
    const fdef = HISTORY_FILTERS.find((f) => f.key === filter) ?? HISTORY_FILTERS[0];
    const filtered = fdef ? history.filter(fdef.match) : history;
    const openIdx = selectedRunId ? filtered.findIndex((h) => h.id === selectedRunId) : -1;
    const shownCount = Math.max(limit, openIdx + 1);
    const page = filtered.slice(0, shownCount);
    const rest = filtered.length - page.length;

    return (
      <>
        {renderHead()}
        <div className={idle ? 'dl idle' : 'dl'} data-key="dl">
          <div data-key="leftcol">
            {hasCards ? (
              <div data-key="asks">
                {approvalPairs.map(([a, c]) => renderApprovalCard(a, c))}
                {asking.map((c) => renderAskCard(c))}
              </div>
            ) : null}
            {renderAttention()}
            {now.length > 0 ? (
              <div data-key="now">
                <div className="sec">
                  <h2>Now</h2>
                </div>
                <div className="jobs">{now.map((c) => renderJobRow(c))}</div>
              </div>
            ) : null}
            {renderQueue(waiting)}
            {renderTools()}
          </div>

          <div data-key="rightcol">
            {leftovers.length > 0
              ? renderWaitingRegion(<div className="group">{renderLeftoverRows()}</div>, false)
              : null}
            {history.length > 0 ? (
              <section aria-labelledby="hist" data-key="hist">
                <div className="sec">
                  <h2 id="hist">History</h2>
                  <BusyButton
                    busyLabel={busyMap['clear-hist']}
                    className="btn sm"
                    dataAttrs={{ 'data-clear-hist': '' }}
                    onClick={() => {
                      const what = filter === 'failed' ? 'failed' : 'all';
                      void confirm({
                        title:
                          what === 'failed' ? 'Clear Failed History?' : 'Clear Download History?',
                        action: what === 'failed' ? 'Clear Failed' : 'Clear All',
                      }).then((yes) => {
                        if (yes) {
                          void runAction(
                            'clear-hist',
                            'Clearing',
                            'clear',
                            () =>
                              runtime.http.request('/api/runs/clear', {
                                method: 'POST',
                                body: { what },
                              }),
                            () => {
                              say('History cleared');
                            },
                          );
                        }
                      });
                    }}
                  >
                    Clear History
                  </BusyButton>
                </div>

                <div className="hfilters" role="group" aria-label="Filter history" data-key="hflt">
                  {HISTORY_FILTERS.map((f) => {
                    const count = f.key === 'all' ? history.length : history.filter(f.match).length;
                    if (count === 0 && f.key !== 'all') {
                      return null;
                    }
                    const active = filter === f.key;
                    return (
                      <button
                        key={f.key}
                        className={`btn sm${active ? ' on' : ''}`}
                        type="button"
                        data-hfilter={f.key}
                        aria-pressed={active}
                        onClick={() => {
                          setFilter(f.key);
                          setLimit(PAGE_SIZE);
                          if (openRun) {
                            const openItem = runs.find((r) => r.id === openRun);
                            if (!openItem || !f.match(openItem)) {
                              window.history.replaceState(
                                window.history.state,
                                '',
                                '#/downloads',
                              );
                              setOpenRun(null);
                            }
                          }
                        }}
                      >
                        {f.label}
                        {f.key === 'all' ? null : (
                          <>
                            {' '}
                            <span className="num">{count}</span>
                          </>
                        )}
                      </button>
                    );
                  })}
                </div>

                <div className="group">
                  {page.length > 0 ? (
                    page.map((h) => {
                      const meta = outcomeOf(h);
                      const sel = h.id === selectedRunId;
                      const retry = canRetry(h);
                      const stamp = h.ended || h.started;
                      const trailNode =
                        retry && !sel ? (
                          renderRetryButton(h)
                        ) : h.outcome === 'cancelled' && h.episodeId && !sel ? (
                          renderRequeueButton(h)
                        ) : (
                          <span className="num">{stamp ? when(stamp) : ''}</span>
                        );
                      return (
                        <Fragment key={h.id}>
                          <div
                            className={`cell hrow${sel ? ' sel' : ''}`}
                            data-key={`h:${h.id}`}
                          >
                            <Glyph
                              tone={meta.cls || 'neutral'}
                              large
                              icon={meta.icon}
                            />
                            <a
                              className="t"
                              href={`#/downloads/log/${h.id}`}
                              aria-current={sel ? 'true' : undefined}
                              onClick={(e) => {
                                handleToggleRow(h, e);
                              }}
                            >
                              {h.series}
                              <span
                                className={`s${meta.cls === 'bad' ? ' bad' : ''} clamp2`}
                              >
                                {epLine(h.sxxeyy, meta.text(h))}
                              </span>
                            </a>
                            <div className="trail">
                              {trailNode}
                              <Icon name="chev" className="chev" />
                            </div>
                            {renderNote(`h:${h.id}`)}
                            {renderNote(`rq:${h.id}`)}
                          </div>
                          {sel ? (
                            <div className="logp" data-key={`l:${h.id}`}>
                              {renderLogActs(h)}
                              {renderLogBox(h)}
                            </div>
                          ) : null}
                        </Fragment>
                      );
                    })
                  ) : (
                    <div className="cell">
                      <span className="quiet">No matching downloads</span>
                    </div>
                  )}
                  {rest > 0 ? (
                    <button
                      className="cell go"
                      type="button"
                      data-more=""
                      onClick={() => {
                        setLimit((n) => n + PAGE_SIZE);
                      }}
                    >
                      <span>Show more ({rest})</span>
                      <span className="trail">
                        <Icon name="chev" className="chev" />
                      </span>
                    </button>
                  ) : null}
                </div>
              </section>
            ) : null}
          </div>
        </div>
      </>
    );
  };

  const renderLogScreen = (h: DownloadRun | undefined) => {
    if (!h) {
      return (
        <>
          {renderBack()}
          <div className="titlebar">
            <h1 className="large" id="view-h" tabIndex={-1}>
              Log
            </h1>
          </div>
          {runs ? (
            <EmptyState
              icon="down"
              title="No Log"
              text="This run is no longer in the history."
            />
          ) : (
            <Skeleton rows={1} />
          )}
        </>
      );
    }
    const meta = outcomeOf(h);
    const stamp = h.ended || h.started;
    return (
      <>
        {renderBack()}
        <div className="titlebar">
          <div>
            <h1 className="large" id="view-h" tabIndex={-1}>
              {h.series}
            </h1>
            <div className={meta.cls ? `status ${meta.cls}` : 'status'}>
              <Glyph tone={meta.cls || 'neutral'} icon={meta.icon} />
              {epLine(h.sxxeyy, h.outcome === 'failed' ? 'Failed' : meta.text(h))}
              {stamp ? ` · ${when(stamp)}` : ''}
            </div>
          </div>
          {canRetry(h) ? renderRetryButton(h) : null}
        </div>
        {renderNote(`h:${h.id}`)}
        <div className="group">
          {renderLogActs(h, false)}
          {renderLogBox(h)}
        </div>
      </>
    );
  };

  const renderWaitingScreen = () => (
    <>
      {renderBack()}
      {renderWaitingRegion(
        leftovers.length > 0 ? (
          <div className="group">{renderLeftoverRows()}</div>
        ) : runs ? (
          <EmptyState
            icon="tray"
            title="Nothing Waiting"
            text="Episodes that finish downloading but don’t import show up here."
          />
        ) : (
          <Skeleton rows={2} />
        ),
        true,
      )}
    </>
  );

  const pushedLabel =
    view === 'waiting' ? 'Ready to Import' : openRun && narrow ? 'Log' : '';
  const matchedRun = openRun ? runs?.find((c) => c.id === openRun) : undefined;
  const loadFailed = !runs && Boolean(errMap['load']);

  return (
    <>
      {loadFailed ? (
        pushedLabel ? (
          <>
            {renderBack()}
            <FailedScreen
              label={pushedLabel}
              title="Can’t Load Downloads"
              message={errMap['load'] ?? ''}
              onRetry={() => {
                void refresh();
              }}
            />
          </>
        ) : (
          <>
            <FailedScreen
              label="Downloads"
              title="Can’t Load Downloads"
              message={errMap['load'] ?? ''}
              onRetry={() => {
                void refresh();
              }}
            />
            {renderMore()}
          </>
        )
      ) : view === 'waiting' ? (
        renderWaitingScreen()
      ) : pushedLabel ? (
        renderLogScreen(matchedRun)
      ) : (
        renderList(matchedRun?.id ?? null)
      )}
      {jobOpts ? (
        <JobOptionsSheet
          open
          batch={jobOpts.batch}
          service={jobOpts.service}
          retry={jobOpts.retry}
          initialOptions={jobOpts.options}
          initialServiceOptions={jobOpts.serviceOptions}
          eeSpecs={jobOpts.eeSpecs}
          onClose={() => {
            setJobOpts(null);
          }}
          onSave={async (opts) => {
            if (jobOpts.retry) {
              await runtime.http.request('/api/ui/download', {
                method: 'POST',
                body: { ...opts, ...jobOpts.retry, retry: true },
              });
              say('Retry queued');
              await refresh();
              return;
            }
            await runtime.http.request(
              `/api/jobs/${encodeURIComponent(jobOpts.batch)}/options`,
              {
                method: 'POST',
                body: opts,
              },
            );
            say('Job options saved');
          }}
        />
      ) : null}
      {refSheet ? (
        <ErrorRefDialog
          refSheet={refSheet}
          onClose={() => {
            setRefSheet((prev) => (prev ? { ...prev, open: false } : prev));
          }}
        />
      ) : null}
    </>
  );
}

function ErrorRefDialog({
  refSheet,
  onClose,
}: {
  refSheet: RefSheetState;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const grabRef = useRef<HTMLDivElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return undefined;
    }
    if (refSheet.open) {
      if (!dialog.open) {
        if (typeof dialog.showModal === 'function') {
          dialog.showModal();
        } else {
          dialog.setAttribute('open', '');
        }
      }
      seat();
      const grab = grabRef.current;
      const detachDrag = grab ? attachSheetDrag(dialog, grab) : null;
      headingRef.current?.focus({ preventScroll: true });

      const onCancel = (event: Event) => {
        event.preventDefault();
        onCloseRef.current();
      };
      dialog.addEventListener('cancel', onCancel);
      return () => {
        detachDrag?.();
        dialog.removeEventListener('cancel', onCancel);
        unseatFrom(dialog);
        if (dialog.open && typeof dialog.close === 'function') {
          dialog.close();
        }
        seat();
      };
    }

    unseatFrom(dialog);
    if (dialog.open && typeof dialog.close === 'function') {
      dialog.close();
    }
    seat();
    return undefined;
  }, [refSheet.open, refSheet.ref]);

  const appPortalTarget =
    typeof document !== 'undefined' ? document.getElementById('app') : null;
  const node = (
    <dialog ref={dialogRef} className="sheet" aria-label={`Error ref ${refSheet.ref}`}>
      <div ref={grabRef} className="grab" />
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
        }}
      >
        <div className="bar-h">
          <span>
            <button className="btn sm" type="button" data-close="" onClick={onClose}>
              Close
            </button>
          </span>
          <h2 ref={headingRef} tabIndex={-1}>
            Error ref {refSheet.ref}
          </h2>
          <span />
        </div>
        <pre className="log" role="log">
          {refSheet.text}
        </pre>
      </form>
    </dialog>
  );
  return appPortalTarget ? createPortal(node, appPortalTarget) : node;
}

export function DownloadsScreen({ view, run }: DownloadsScreenProps) {
  const key = isAppNarrow() ? `${view ?? ''}:${run ?? ''}` : (view ?? '');
  return (
    <DownloadsScreenContent
      key={key}
      {...(view !== undefined ? { view } : {})}
      {...(run !== undefined ? { run } : {})}
    />
  );
}
