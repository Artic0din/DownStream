import { useQuery } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { HttpError, type LiveRunCard } from '../../api/index';
import { useAppRuntime, useAppState, useCounts } from '../../app/index';
import {
  queryKeys,
  runsLiveQueryOptions,
  type InboxPayload,
  type UiConfigPayload,
} from '../../query/index';
import {
  EmptyState,
  FailedScreen,
  Glyph,
  Icon,
  ProfileReviewSheet,
  SafeImage,
  Skeleton,
  language,
  plural,
  say,
  useConfirm,
  when,
  type DownloadPreviewBody,
  type ProfileReport,
} from '../../ui/index';

interface LanguageItem {
  tvdbId: number;
  series: string;
  episodeId: number;
  episodeFileId?: number | null;
  season?: number;
  number?: number;
  sxxeyy: string;
  file: string;
  audio: string[];
  forced: string[];
  lacks: 'accepted' | 'preferred';
  want: string;
  waiting: boolean;
}

interface LanguageScanState {
  running: boolean;
  done?: number;
  total?: number;
  series?: string;
  errors?: number;
}

interface LanguagesPayload {
  scan: LanguageScanState;
  checked?: string | null;
  stopped?: boolean;
  items: LanguageItem[];
}

interface AudioQuestionAction {
  kind: 'confirm-audio';
  done?: boolean;
  episode: number;
  service: string;
  label: string;
  text: string;
}

interface AudioQuestionItem {
  action: AudioQuestionAction;
}

interface AskedState {
  error?: string;
  gone?: string;
  leaving?: boolean;
}

interface SeriesArtEntry {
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

function episodesOf(runs: readonly LiveRunCard[]): unknown[] {
  return runs.map((run) => run['episodeId']);
}

const pause = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms));

function formatLangNames(codes: readonly string[]): string {
  return codes.map(language).join(', ');
}

function formatWants(items: readonly LanguageItem[]): string {
  return formatLangNames([...new Set(items.map((i) => i.want))]);
}

function asSeriesArt(raw: unknown): SeriesArtEntry[] {
  return Array.isArray(raw) ? (raw as SeriesArtEntry[]) : [];
}

function extractQuestions(inbox: InboxPayload): AudioQuestionItem[] {
  const out: AudioQuestionItem[] = [];
  for (const item of inbox.items) {
    const action = item['action'];
    if (
      action &&
      typeof action === 'object' &&
      !Array.isArray(action) &&
      (action as Record<string, unknown>)['kind'] === 'confirm-audio' &&
      !(action as Record<string, unknown>)['done']
    ) {
      out.push({ action: action as AudioQuestionAction });
    }
  }
  return out;
}

function hasAnyAudioSetting(config: UiConfigPayload['config']): boolean {
  const settings = config['settings'] as Record<string, unknown> | undefined;
  if (settings && (settings['audio_accept'] || settings['audio_prefer'])) {
    return true;
  }
  const series = config.series ?? {};
  return Object.values(series).some((entry) =>
    Boolean(entry && (entry['audio_accept'] || entry['audio_prefer'])),
  );
}

export function LanguagesScreen() {
  const runtime = useAppRuntime();
  const confirm = useConfirm();
  const { state: appState, svc } = useAppState();
  const { askCounts } = useCounts();

  const [data, setData] = useState<LanguagesPayload | null>(null);
  const [questions, setQuestions] = useState<AudioQuestionItem[]>([]);
  const [prefer, setPrefer] = useState('');
  const [isSet, setIsSet] = useState(true);
  const [selected, setSelected] = useState<Set<number>>(() => new Set());
  // Episodes queued since the last check: the server lists them until the next, so a redraw brings them back.
  const [sent, setSent] = useState<Set<number>>(() => new Set());
  // Queued or downloading now, from any screen. The live stream keeps it current.
  const { data: going } = useQuery({ ...runsLiveQueryOptions(runtime.http), select: episodesOf });
  const [askedMap, setAskedMap] = useState<Record<number, AskedState>>({});
  const [loadError, setLoadError] = useState<string | null>(null);
  const [pollError, setPollError] = useState('');
  const [checkError, setCheckError] = useState('');
  const [goError, setGoError] = useState<{ title: string; text: string } | null>(null);
  const [busyBtn, setBusyBtn] = useState<string | null>(null);
  const [reviewPending, setReviewPending] = useState<ProfileReviewPending | null>(null);
  const [pendingFocus, setPendingFocus] = useState<{ sel: string; seq: number } | null>(null);

  const busyRef = useRef(false);
  const mountedRef = useRef(true);
  const isMounted = useCallback(() => mountedRef.current, []);
  const pollTimerRef = useRef<number | null>(null);
  const loadsRef = useRef(0);
  const focusSeqRef = useRef(0);
  const dataRef = useRef<LanguagesPayload | null>(null);
  const sentRef = useRef(sent);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const calloutRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    dataRef.current = data;
  }, [data]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, []);

  // One action at a time: the ref refuses a click before the busy redraw, the state one before the redraw after it.
  const begin = useCallback(
    (key: string) => {
      if (busyRef.current || busyBtn !== null) {
        return false;
      }
      busyRef.current = true;
      setBusyBtn(key);
      return true;
    },
    [busyBtn],
  );
  // Only for the action whose begin() said yes.
  const end = useCallback(() => {
    busyRef.current = false;
    setBusyBtn(null);
  }, []);

  const focusSelector = useCallback((selector: string) => {
    focusSeqRef.current += 1;
    setPendingFocus({ sel: selector, seq: focusSeqRef.current });
  }, []);

  useEffect(() => {
    if (!pendingFocus) {
      return;
    }
    const main = document.getElementById('main');
    const target = main?.querySelector<HTMLElement>(pendingFocus.sel);
    if (target && !('disabled' in target && (target as HTMLButtonElement).disabled)) {
      target.focus();
    } else {
      headingRef.current?.focus();
    }
  }, [pendingFocus]);

  const loadRef = useRef<(at?: string, forceWasRunning?: boolean) => Promise<void>>(
    async () => {},
  );

  const load = useCallback(
    async (at = '', forceWasRunning = false) => {
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
      const mine = ++loadsRef.current;
      const before = sentRef.current;
      const wasRunning = forceWasRunning || Boolean(dataRef.current?.scan.running);
      const stopHadFocus =
        document.activeElement instanceof HTMLElement &&
        document.activeElement.matches('[data-stop]');

      try {
        const got = await runtime.http.request<LanguagesPayload>('/api/languages');
        const finished = wasRunning && !got.scan.running;
        let runs: LiveRunCard[] | null = null;
        if (finished) {
          const late = new AbortController();
          const giveUp = window.setTimeout(() => {
            // Ended, not left behind: answered later, it would replace a newer queue.
            late.abort();
            void runtime.queryClient.cancelQueries({ queryKey: queryKeys.runs.live });
          }, 5000);
          try {
            // A read already on its way can be older than a download just queued, so start another.
            await runtime.queryClient.cancelQueries({ queryKey: queryKeys.runs.live });
            const read = await runtime.queryClient.query(runsLiveQueryOptions(runtime.http));
            runs = late.signal.aborted ? null : read; // ended, it gives back what was cached
          } catch {
            // Refused or unanswered, the check still counts. What was queued before it stays hidden until the next one.
          } finally {
            window.clearTimeout(giveUp);
          }
        }
        if (!mountedRef.current || mine !== loadsRef.current) {
          return;
        }
        if (runs) {
          // What a new check still lists is offered, unless it is going on now or was queued while this loaded.
          sentRef.current = new Set([...sentRef.current].filter((id) => !before.has(id)));
          setSent(sentRef.current);
        }
        setPollError('');
        dataRef.current = got;
        setData(got);

        if (at) {
          focusSelector(at);
        } else if (stopHadFocus) {
          focusSelector('[data-stop], [data-check]');
        }

        if (got.scan.running) {
          pollTimerRef.current = window.setTimeout(() => {
            void loadRef.current();
          }, 1000);
        } else if (finished) {
          const busy = new Set([
            ...episodesOf(runs ?? runtime.queryClient.getQueryData(queryKeys.runs.live) ?? []),
            ...sentRef.current,
          ]);
          const free = got.items.filter((item) => !busy.has(item.episodeId)).length;
          say(
            got.stopped
              ? 'Check stopped'
              : got.scan.errors && got.items.length === 0
                ? 'Not every series could be checked'
                : free === 0 && got.items.length > 0
                  ? `${plural(got.items.length, 'episode')} queued`
                  : `${plural(free, 'episode')} without their audio`,
          );
        }
      } catch (caught: unknown) {
        if (!mountedRef.current || mine !== loadsRef.current) {
          return;
        }
        const message = caught instanceof Error ? caught.message : String(caught);
        setPollError(message);
        if (stopHadFocus) {
          focusSelector('[data-stop]');
        }
        if (dataRef.current?.scan.running) {
          pollTimerRef.current = window.setTimeout(() => {
            void loadRef.current();
          }, 1000);
        }
      }
    },
    [focusSelector, runtime.http, runtime.queryClient],
  );

  useEffect(() => {
    loadRef.current = load;
  }, [load]);

  // Initial load of /api/languages, /api/inbox, /api/ui/config.
  const fetchInitial = useCallback(() => {
    void Promise.all([
      runtime.http.request<LanguagesPayload>('/api/languages'),
      runtime.http.request<InboxPayload>('/api/inbox'),
      runtime.http.request<UiConfigPayload>('/api/ui/config'),
    ]).then(
      ([found, inbox, uiCfg]) => {
        if (!isMounted()) {
          return;
        }
        const cfg = uiCfg.config;
        const settings = cfg['settings'] as Record<string, unknown> | undefined;
        const prefVal =
          typeof settings?.['audio_prefer'] === 'string' ? settings['audio_prefer'] : '';
        const isNever =
          found.items.length === 0 && !found.checked && !found.scan.running;
        setQuestions(extractQuestions(inbox));
        setPrefer(prefVal);
        dataRef.current = found;
        setData(found);
        setIsSet(!isNever || hasAnyAudioSetting(cfg));
        if (found.scan.running) {
          pollTimerRef.current = window.setTimeout(() => {
            void loadRef.current();
          }, 1000);
        }
      },
      (caught: unknown) => {
        if (!isMounted()) {
          return;
        }
        setLoadError(caught instanceof Error ? caught.message : String(caught));
      },
    );
  }, [isMounted, runtime.http]);

  const initialLoad = useCallback(() => {
    setLoadError(null);
    setData(null);
    fetchInitial();
  }, [fetchInitial]);

  useEffect(() => {
    fetchInitial();
  }, [fetchInitial]);

  const offered = useMemo(() => {
    const busy = new Set(going);
    return (data?.items ?? []).filter(
      (item) => !sent.has(item.episodeId) && !busy.has(item.episodeId),
    );
  }, [data, going, sent]);

  const seriesList = useMemo(() => asSeriesArt(appState?.series), [appState?.series]);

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

  const handleCheck = useCallback(async () => {
    if (!begin('check')) {
      return;
    }
    try {
      await runtime.http.request('/api/languages/check', { method: 'POST', body: {} });
      if (!mountedRef.current) {
        return;
      }
      setCheckError('');
      setGoError(null);
      say('Checking');
      await load('[data-stop], [data-check]', true);
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const message = caught instanceof Error ? caught.message : String(caught);
      setCheckError(message);
      setGoError(null);
      say(message);
    } finally {
      if (mountedRef.current) {
        end();
      }
    }
  }, [begin, end, load, runtime.http]);

  const handleStop = useCallback(async () => {
    if (!begin('stop')) {
      return;
    }
    try {
      await runtime.http.request('/api/languages/stop', { method: 'POST', body: {} });
      if (!mountedRef.current) {
        return;
      }
      setCheckError('');
      await load();
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const message = caught instanceof Error ? caught.message : String(caught);
      setCheckError(message);
      say(message);
    } finally {
      if (mountedRef.current) {
        end();
      }
    }
  }, [begin, end, load, runtime.http]);

  const handleGo = useCallback(
    async (kind: 'accepted' | 'preferred') => {
      const picked = offered.filter((i) => i.lacks === kind && selected.has(i.episodeId));
      if (picked.length === 0 || !begin(`go:${kind}`)) {
        return;
      }
      const episodeIds = picked.map((i) => i.episodeId);
      const episodeFileIds: Record<string, number> = {};
      for (const i of picked) {
        if (i.episodeFileId) {
          episodeFileIds[String(i.episodeId)] = i.episodeFileId;
        }
      }

      const queued = new Set<number>();
      try {
        if (kind !== 'preferred') {
          const confirmed = await confirm({
            title: `Replace ${plural(picked.length, 'Episode')}?`,
            action: 'Replace',
            text: `Replaces the file on disk of ${picked.map((i) => `${i.series} ${i.sxxeyy}`).join(', ')}.`,
          });
          if (!confirmed || !mountedRef.current) {
            return;
          }
        }

        let groups: DownloadPreviewBody[] = [{ episodeIds, replace: true, episodeFileIds }];
        if (kind !== 'preferred' && hasProfileLadder) {
          groups = await reviewDownload(groups[0] as DownloadPreviewBody);
          if (groups.length === 0) {
            return;
          }
        }

        if (kind === 'preferred') {
          await runtime.http.request('/api/languages/wait', {
            method: 'POST',
            body: { episodeIds },
          });
        } else {
          for (const group of groups) {
            if (!mountedRef.current) {
              return;
            }
            await runtime.http.request('/api/ui/download', {
              method: 'POST',
              body: group,
            });
            for (const id of group.episodeIds) {
              queued.add(Number(id));
            }
          }
        }
        if (!mountedRef.current) {
          return;
        }
        setGoError(null);
        if (kind === 'preferred') {
          const idSet = new Set(episodeIds);
          setSelected((prev) => {
            const next = new Set(prev);
            for (const id of idSet) {
              next.delete(id);
            }
            return next;
          });
          setData((prev) => {
            if (!prev) {
              return prev;
            }
            const nextItems = prev.items.map((item) =>
              idSet.has(item.episodeId) ? { ...item, waiting: true } : item,
            );
            const updated = { ...prev, items: nextItems };
            dataRef.current = updated;
            return updated;
          });
        }
        focusSelector('h1');
        say(
          kind === 'preferred'
            ? `Watching ${plural(picked.length, 'episode')} for ${formatWants(picked)}`
            : `${plural(picked.length, 'episode')} queued`,
        );
      } catch (caught: unknown) {
        if (!mountedRef.current) {
          return;
        }
        const message = caught instanceof Error ? caught.message : String(caught);
        setGoError({
          title: kind === 'preferred' ? 'Not Watched' : 'Not Queued',
          text: message,
        });
        queueMicrotask(() => {
          calloutRef.current?.focus();
        });
        say(queued.size > 0 ? `${plural(queued.size, 'episode')} queued. ${message}` : message);
      } finally {
        if (mountedRef.current) {
          if (queued.size > 0) {
            sentRef.current = new Set([...sentRef.current, ...queued]);
            setSent(sentRef.current);
            setSelected((prev) => new Set([...prev].filter((id) => !queued.has(id))));
          }
          end();
        }
      }
    },
    [begin, confirm, end, focusSelector, hasProfileLadder, offered, reviewDownload, runtime.http, selected],
  );

  const handleAnswer = useCallback(
    async (item: AudioQuestionItem, choice: 'add' | 'whole') => {
      const episode = item.action.episode;
      const key = `aq:${String(episode)}:${choice}`;
      if (!begin(key)) {
        return;
      }
      let caughtErr: unknown = null;
      try {
        await runtime.http.request(`/api/audio-upgrade/${String(episode)}`, {
          method: 'POST',
          body: { choice },
        });
      } catch (e: unknown) {
        caughtErr = e;
      }

      if (!isMounted()) {
        return;
      }
      end();
      void askCounts();

      if (caughtErr) {
        const message = caughtErr instanceof Error ? caughtErr.message : 'Request failed';
        const is404 = caughtErr instanceof HttpError && caughtErr.status === 404;
        setAskedMap((prev) => ({
          ...prev,
          [episode]: is404 ? { gone: message } : { error: message },
        }));
        focusSelector(`#aq-${String(episode)}`);
        say(message);
        if (!is404) {
          return;
        }
        await pause(1800);
        if (!isMounted()) {
          return;
        }
      }

      setAskedMap((prev) => ({
        ...prev,
        [episode]: { ...prev[episode], leaving: true },
      }));
      await pause(200);
      if (!isMounted()) {
        return;
      }
      setQuestions((prev) => prev.filter((q) => q.action.episode !== episode));
      setAskedMap((prev) => {
        const next: Record<number, AskedState> = {};
        for (const [k, v] of Object.entries(prev)) {
          if (Number(k) !== episode) {
            next[Number(k)] = v;
          }
        }
        return next;
      });
      focusSelector('h1');
      if (!caughtErr) {
        say(
          choice === 'add'
            ? `Adding the audio to ${item.action.label}`
            : `${item.action.label} queued to download again`,
        );
      }
    },
    [askCounts, begin, end, focusSelector, isMounted, runtime.http],
  );

  const backNav = (
    <div className="navrow">
      <a className="back" href="#/downloads">
        <Icon name="back" />
        Downloads
      </a>
    </div>
  );

  if (!data && loadError) {
    return (
      <>
        {backNav}
        <FailedScreen
          label="Languages"
          title="Can’t Load Languages"
          message={loadError}
          onRetry={initialLoad}
        />
      </>
    );
  }

  const never = Boolean(
    data && data.items.length === 0 && !data.checked && !data.scan.running,
  );

  const header = (
    <>
      {backNav}
      <div className="titlebar">
        <h1 ref={headingRef} className="large" id="view-h" tabIndex={-1}>
          Languages
        </h1>
        {data && isSet && !never ? (
          data.scan.running ? (
            <button
              className="btn"
              type="button"
              data-stop=""
              aria-busy={busyBtn === 'stop' ? 'true' : undefined}
              aria-label={busyBtn === 'stop' ? 'Stopping' : undefined}
              onClick={() => {
                void handleStop();
              }}
            >
              {busyBtn === 'stop' ? (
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
              aria-busy={busyBtn === 'check' ? 'true' : undefined}
              aria-label={busyBtn === 'check' ? 'Checking' : undefined}
              onClick={() => {
                void handleCheck();
              }}
            >
              {busyBtn === 'check' ? (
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
      </div>
    </>
  );

  if (!data) {
    return (
      <>
        {header}
        <Skeleton rows={4} />
        <span className="sr" role="status">
          Loading languages
        </span>
      </>
    );
  }

  const total = Math.max(0, Number(data.scan.total) || 0);
  const done = Math.max(0, Number(data.scan.done) || 0);
  const max = total || 1;
  const val = total ? Math.min(done, total) : 0;

  const renderNote = (text: string) =>
    text ? (
      <p className="fnote bad" role="alert">
        <Icon name="alert" />
        {text}
      </p>
    ) : null;

  const renderQuestion = (item: AudioQuestionItem) => {
    const a = item.action;
    const sx = /S\d+E\d+$/.exec(a.label)?.[0] ?? '';
    const title = a.label.slice(0, a.label.length - sx.length).trim();
    const s = seriesList.find((x) => x.title === title);
    const at = askedMap[a.episode] ?? {};
    const backdrop = s?.fanart || s?.poster || null;
    const addKey = `aq:${String(a.episode)}:add`;
    const wholeKey = `aq:${String(a.episode)}:whole`;

    return (
      <section
        className={`stage card ask${at.leaving ? ' leaving' : ''}`}
        aria-labelledby={`aq-${String(a.episode)}`}
        data-audio={String(a.episode)}
        key={a.episode}
      >
        {backdrop ? (
          <div className="amb" aria-hidden="true">
            <SafeImage src={backdrop} alt="" />
          </div>
        ) : null}
        {s?.fanart ? (
          <div className="band">
            <SafeImage src={s.fanart} alt="" />
          </div>
        ) : null}
        <div className="copy">
          <div className="who">
            <Glyph tone="warn" icon="ask" />
            Needs Your Answer
          </div>
          <div className="ttl">
            <b>{title}</b> · {sx} · {svc(a.service)}
          </div>
          <h2 className="q long" id={`aq-${String(a.episode)}`} tabIndex={-1}>
            {a.text}
          </h2>
          {renderNote(at.error ?? '')}
          {at.gone ? (
            <div className="wait" role="status">
              <span className="spin" aria-hidden="true" />
              {at.gone}
            </div>
          ) : (
            <form
              className="acts"
              onSubmit={(e) => {
                e.preventDefault();
              }}
            >
              <button
                className="btn primary"
                type="button"
                data-aq="add"
                data-ep={String(a.episode)}
                aria-busy={busyBtn === addKey ? 'true' : undefined}
                aria-label={busyBtn === addKey ? 'Adding' : `Add the Audio, ${a.label}`}
                onClick={() => {
                  void handleAnswer(item, 'add');
                }}
              >
                {busyBtn === addKey ? <span className="spin" /> : 'Add the Audio'}
              </button>
              <button
                className="btn"
                type="button"
                data-aq="whole"
                data-ep={String(a.episode)}
                aria-busy={busyBtn === wholeKey ? 'true' : undefined}
                aria-label={busyBtn === wholeKey ? 'Queuing' : `Download Again, ${a.label}`}
                onClick={() => {
                  void handleAnswer(item, 'whole');
                }}
              >
                {busyBtn === wholeKey ? <span className="spin" /> : 'Download Again'}
              </button>
            </form>
          )}
        </div>
      </section>
    );
  };

  const renderPart = (kind: 'accepted' | 'preferred') => {
    const items = offered.filter((i) => i.lacks === kind);
    if (items.length === 0) {
      return null;
    }
    const chosen = items.filter((i) => selected.has(i.episodeId));
    const pickedCount = chosen.length;
    const title =
      kind === 'preferred'
        ? `Without ${formatWants(items)}`
        : 'Without an Accepted Language';
    const act =
      kind === 'preferred'
        ? `Watch for ${formatWants(pickedCount > 0 ? chosen : items)}`
        : 'Download Again';
    const goKey = `go:${kind}`;
    const isBusy = busyBtn === goKey;

    const grouped = new Map<number, LanguageItem[]>();
    for (const item of items) {
      const list = grouped.get(item.tvdbId) ?? [];
      list.push(item);
      grouped.set(item.tvdbId, list);
    }

    return (
      <section className="lsec" aria-labelledby={`lg-${kind}`} key={kind}>
        <div className="sec">
          <h2 id={`lg-${kind}`}>
            {title} <span className="n num">{items.length}</span>
          </h2>
          <button
            className={`btn sm${pickedCount > 0 ? ' primary' : ''}`}
            type="button"
            data-go={kind}
            disabled={pickedCount === 0}
            aria-busy={isBusy ? 'true' : undefined}
            aria-label={isBusy ? (kind === 'preferred' ? 'Watching' : 'Queuing') : undefined}
            onClick={() => {
              void handleGo(kind);
            }}
          >
            {isBusy ? (
              <span className="spin" />
            ) : (
              <>
                {act}
                {pickedCount > 0 ? (
                  <>
                    {' '}
                    <span className="num">{pickedCount}</span>
                  </>
                ) : null}
              </>
            )}
          </button>
        </div>

        <div className="scards">
          {[...grouped.entries()].map(([tvdb, rows]) => {
            const first = rows[0];
            if (!first) {
              return null;
            }
            const s = seriesList.find((x) => x.tvdbId === tvdb);
            const seriesTitle = first.series;
            const freeRows = rows.filter((r) => !r.waiting);
            const allOn =
              freeRows.length > 0 && freeRows.every((r) => selected.has(r.episodeId));
            return (
              <div
                className="scard"
                role="group"
                aria-labelledby={`sc-${kind}-${String(tvdb)}`}
                key={tvdb}
              >
                <div className={`sc-h ${s?.fanart ? 'stage' : 'noart'}`}>
                  {s?.fanart ? (
                    <div className="sc-art">
                      <SafeImage src={s.fanart} alt="" />
                    </div>
                  ) : null}
                  <div className="sc-in">
                    {!s?.fanart ? (
                      <span className="mini" aria-hidden="true">
                        <Icon name="series" />
                      </span>
                    ) : null}
                    <div className="sc-name">
                      <h3 className="sc-t" id={`sc-${kind}-${String(tvdb)}`}>
                        {s?.fanart && s.clearlogo ? (
                          <SafeImage src={s.clearlogo} alt={seriesTitle} />
                        ) : (
                          <span className="tt">{seriesTitle}</span>
                        )}
                      </h3>
                      <div className="sc-n">{plural(rows.length, 'Episode')}</div>
                    </div>
                    {freeRows.length > 1 ? (
                      <button
                        className="btn sm"
                        type="button"
                        data-all={`${kind}:${String(tvdb)}`}
                        aria-label={`${allOn ? 'Deselect' : 'Select'} All of ${seriesTitle}`}
                        onClick={() => {
                          setSelected((prev) => {
                            const next = new Set(prev);
                            const turnOn = !allOn;
                            for (const r of freeRows) {
                              if (turnOn) {
                                next.add(r.episodeId);
                              } else {
                                next.delete(r.episodeId);
                              }
                            }
                            return next;
                          });
                        }}
                      >
                        {allOn ? 'Deselect All' : 'Select All'}
                      </button>
                    ) : null}
                  </div>
                </div>

                <div className="sc-rows">
                  {rows.map((i) => {
                    const has =
                      formatLangNames(i.audio) +
                      (i.forced.length > 0 ? ` · Forced ${formatLangNames(i.forced)}` : '');
                    const wantList = formatLangNames(i.want.split(/[,\s]+/).filter(Boolean));
                    const langsEl = (
                      <div className="langs">
                        <span className="has">{has}</span>
                        <Icon name="chev" />
                        <span>{wantList}</span>
                      </div>
                    );

                    if (i.waiting) {
                      return (
                        <div className="cell lead pickrow" key={i.episodeId}>
                          <span className="tick-ph" />
                          <div>
                            <div className="t">{i.sxxeyy}</div>
                            <div className="s ell" title={i.file}>
                              {i.file}
                            </div>
                            {langsEl}
                          </div>
                          <span className="trail">
                            <span className="status">
                              <Glyph icon="clock" />
                              Watching
                            </span>
                          </span>
                        </div>
                      );
                    }

                    return (
                      <label className="cell lead pickrow" key={i.episodeId}>
                        <input
                          className="tick"
                          type="checkbox"
                          data-pick={String(i.episodeId)}
                          checked={selected.has(i.episodeId)}
                          onChange={(e) => {
                            const on = e.target.checked;
                            setSelected((prev) => {
                              const next = new Set(prev);
                              if (on) {
                                next.add(i.episodeId);
                              } else {
                                next.delete(i.episodeId);
                              }
                              return next;
                            });
                          }}
                        />
                        <div>
                          <div className="t">
                            <span className="sr">{i.series} </span>
                            {i.sxxeyy}
                          </div>
                          <div className="s">
                            <span className="ell-f">{i.file}</span>
                          </div>
                          {langsEl}
                        </div>
                        <span />
                      </label>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>
      </section>
    );
  };

  if (!isSet) {
    return (
      <>
        {header}
        {questions.map(renderQuestion)}
        <EmptyState
          icon="gear"
          title="No Languages Set"
          text="Languages checks each file’s audio against the languages in Settings › Audio."
          action={
            <a className="btn primary" href="#/settings/audio">
              Open Audio
            </a>
          }
        />
      </>
    );
  }

  return (
    <>
      {header}
      {renderNote(pollError)}
      {data.scan.running ? (
        <div className="scan" role="status">
          <div className="scan-t">
            <span className="status">
              <span className="spin" aria-hidden="true" />
              Checking{data.scan.series ? ` ${data.scan.series}` : ''}
            </span>
            <span className="num quiet">
              {done} of {total}
            </span>
          </div>
          <progress
            className="bar"
            value={val}
            max={max}
            aria-label="Languages check"
            aria-valuenow={val}
            aria-valuemin={0}
            aria-valuemax={max}
          />
        </div>
      ) : (
        <>
          {renderNote(checkError)}
          {renderNote(data.scan.errors ? 'Not every series could be checked' : '')}
          {data.checked ? (
            <p className="quiet">
              {data.stopped ? 'Stopped' : 'Checked'} {when(data.checked)}
            </p>
          ) : null}
        </>
      )}
      {goError ? (
        <div ref={calloutRef} className="group callout" role="alert" tabIndex={-1}>
          <div className="banner">
            <Glyph tone="bad" large icon="x" />
            <div>
              <div className="t">{goError.title}</div>
              <div className="s">{goError.text}</div>
            </div>
            <span />
          </div>
        </div>
      ) : null}

      {questions.map(renderQuestion)}

      {offered.length > 0 ? (
        <>
          {renderPart('accepted')}
          {renderPart('preferred')}
        </>
      ) : data.items.length > 0 ? (
        <EmptyState icon="clock" title={`${plural(data.items.length, 'Episode')} Queued`} />
      ) : data.scan.running ? null : !data.checked ? (
        <EmptyState
          icon="lang"
          title="Not Checked Yet"
          action={
            <button
              className="btn primary"
              type="button"
              data-check=""
              aria-busy={busyBtn === 'check' ? 'true' : undefined}
              aria-label={busyBtn === 'check' ? 'Checking' : undefined}
              onClick={() => {
                void handleCheck();
              }}
            >
              {busyBtn === 'check' ? <span className="spin" /> : 'Check Languages'}
            </button>
          }
        />
      ) : data.stopped || data.scan.errors ? null : (
        <EmptyState
          icon="check"
          title="Every File Has Its Audio"
          text={`Each file has an accepted language${prefer ? ` and ${language(prefer)}` : ''}.`}
        />
      )}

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
    </>
  );
}
