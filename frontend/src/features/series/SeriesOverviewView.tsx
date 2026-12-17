import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from '@tanstack/react-router';
import { useAppRuntime, useAppState } from '../../app/index';
import { queryKeys, type StatePayload } from '../../query/index';
import {
  AvailabilityLine,
  Glyph,
  Icon,
  SeasonPills,
  ServiceLogos,
  Skeleton,
  epLine,
  plural,
  say,
  useConfirm,
  when,
} from '../../ui/index';
import { RemoteAskBanner } from './RemoteAskBanner';
import {
  EpisodeMetaText,
  EpisodeStill,
  OnDiskMeta,
  SeriesHero,
  getEpisodeTrailNode,
} from './SeriesHero';
import { SeriesSettingsSheet } from './SeriesSettingsSheet';
import {
  aired,
  code,
  due,
  effectiveOrder,
  episodesPath,
  held,
  home,
  later,
  listed,
  nextEp,
  noLadder,
  numbering,
  orderName,
  pages,
  release,
  replaceNote,
  sameUpgrade,
  sonarrPageUrl,
  unmonitored,
  upgradeLabel,
} from './seriesHelpers';
import type {
  AppConfigSnapshot,
  AppStateData,
  MergedRunCard,
  ProbeResult,
  SeriesConfigEntry,
  SeriesEpisode,
  SeriesHealthEntry,
  SeriesItem,
  UpgradeScanStatus,
  UpgradesAllResponse,
  UpgradesSeriesResponse,
} from './types';
import { useDownloadAsk, type AskDownloadOptions } from './useDownloadAsk';
import { useLiveMergedRuns } from './useLiveMergedRuns';
import { useQualityTracker } from './useQualityTracker';

export interface SeriesOverviewViewProps {
  state: AppStateData;
  series: SeriesItem;
  config: SeriesConfigEntry;
  autoCheck: boolean;
  onConsumeAutoCheck: () => void;
  onConfigUpdated: () => void;
}

export function SeriesOverviewView({
  state,
  series,
  config: u,
  autoCheck,
  onConsumeAutoCheck,
  onConfigUpdated,
}: SeriesOverviewViewProps) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const confirm = useConfirm();
  const navigate = useNavigate();
  const { ask, reviewSheet } = useDownloadAsk();
  const allLiveCards = useLiveMergedRuns();

  const where = useMemo(() => home(state, series), [state, series]);

  const [episodes, setEpisodes] = useState<SeriesEpisode[] | null>(null);
  const [episodesError, setEpisodesError] = useState('');
  const [sentIds, setSentIds] = useState<Set<number>>(() => new Set());
  const [openSeasons, setOpenSeasons] = useState<Set<number>>(() => new Set());
  const [healthOverride, setHealthOverride] = useState<{
    set: boolean;
    value: SeriesHealthEntry | undefined;
  }>({ set: false, value: undefined });
  const health = healthOverride.set
    ? healthOverride.value
    : state.health[String(series.tvdbId)];

  const [probeState, setProbeState] = useState<{
    status: 'loading' | 'loaded' | 'error';
    probe: ProbeResult | null;
    error: string;
  }>({ status: 'loading', probe: null, error: '' });

  const [checkingProbe, setCheckingProbe] = useState(autoCheck);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [inlineErrors, setInlineErrors] = useState<Record<string, string>>({});

  const [upgradesSeries, setUpgradesSeries] = useState<UpgradesSeriesResponse | null>(null);
  const [upgradesAll, setUpgradesAll] = useState<UpgradesAllResponse | null>(null);
  const [scanError, setScanError] = useState('');
  const [oursCheckingUpgrades, setOursCheckingUpgrades] = useState(false);

  const mountedRef = useRef(true);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const didAutoCheckRef = useRef<number | null>(null);
  const episodesSeqRef = useRef(0);
  const probeSeqRef = useRef(0);
  const upgradesSeqRef = useRef(0);
  const upgradesTimerRef = useRef(0);
  const prevScanRef = useRef<UpgradeScanStatus | undefined>(undefined);
  const oursRef = useRef(false);
  const prevCardIdsRef = useRef<MergedRunCard[]>([]);
  const sentIdsRef = useRef(sentIds);

  useEffect(() => {
    sentIdsRef.current = sentIds;
  }, [sentIds]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      window.clearTimeout(upgradesTimerRef.current);
    };
  }, []);

  const qt = useQualityTracker({
    series,
    config: u,
    where,
    episodes,
  });

  const qtRef = useRef(qt);
  useEffect(() => {
    qtRef.current = qt;
  }, [qt]);

  const seriesCards = useMemo(
    () =>
      allLiveCards.filter(
        (card) => (card.instance ?? '') === where.sonarr && card.tvdbId === series.tvdbId,
      ),
    [allLiveCards, where.sonarr, series.tvdbId],
  );

  const cardMap = useMemo(() => {
    const map = new Map<number, MergedRunCard>();
    for (const c of seriesCards) {
      if (c.episodeId != null && !map.has(c.episodeId)) {
        map.set(c.episodeId, c);
      }
    }
    return map;
  }, [seriesCards]);

  // Permanently clear sent episode IDs once their live cards arrive so runs
  // that later finish, fail, or are cancelled do not revert to "Queued".
  let hasObservedSent = false;
  for (const id of sentIds) {
    if (cardMap.has(id)) {
      hasObservedSent = true;
      break;
    }
  }
  if (hasObservedSent) {
    setSentIds((prev) => {
      const next = new Set<number>();
      for (const id of prev) {
        if (!cardMap.has(id)) {
          next.add(id);
        }
      }
      return next;
    });
  }

  const epMap = useMemo(
    () => new Map<number, SeriesEpisode>((episodes ?? []).map((e) => [e.id, e])),
    [episodes],
  );
  const epMapRef = useRef(epMap);
  const cardMapRef = useRef(cardMap);
  useEffect(() => {
    epMapRef.current = epMap;
    cardMapRef.current = cardMap;
  }, [epMap, cardMap]);

  const epUrl = episodesPath(state, series);
  const fetchEpisodes = useCallback(() => {
    const mine = ++episodesSeqRef.current;
    void runtime.http.request<SeriesEpisode[]>(epUrl).then(
      (answer) => {
        if (!mountedRef.current || mine !== episodesSeqRef.current) {
          return;
        }
        setEpisodesError('');
        setEpisodes(answer);
      },
      (caught: unknown) => {
        if (!mountedRef.current || mine !== episodesSeqRef.current) {
          return;
        }
        setEpisodes(null);
        setEpisodesError(caught instanceof Error ? caught.message : String(caught));
      },
    );
  }, [runtime, epUrl]);

  const retryEpisodes = () => {
    setEpisodesError('');
    fetchEpisodes();
  };

  const loadHealth = useCallback(() => {
    void runtime.http
      .request<Record<string, SeriesHealthEntry | undefined>>('/api/ui/health')
      .then(
        (allHealth) => {
          if (!mountedRef.current) {
            return;
          }
          setHealthOverride({ set: true, value: allHealth[String(series.tvdbId)] });
          runtime.queryClient.setQueryData<StatePayload | undefined>(queryKeys.state, (prev) =>
            prev ? { ...prev, health: allHealth } : prev,
          );
        },
        () => {},
      );
  }, [runtime, series.tvdbId]);

  const loadUpgrades = useCallback(() => {
    const run = (): Promise<void> => {
      const mine = ++upgradesSeqRef.current;
      window.clearTimeout(upgradesTimerRef.current);
      const sonarrQuery = where.sonarr ? `sonarr=${encodeURIComponent(where.sonarr)}` : '';
      const allUrl = `/api/upgrades${sonarrQuery ? `?${sonarrQuery}` : ''}`;
      const oneUrl = `/api/upgrades?tvdb=${String(series.tvdbId)}${sonarrQuery ? `&${sonarrQuery}` : ''}`;

      return runtime.http
        .request<UpgradesAllResponse>(allUrl)
        .then((whole) =>
          runtime.http.request<UpgradesSeriesResponse>(oneUrl).then((answer) => {
            if (!mountedRef.current || mine !== upgradesSeqRef.current) {
              return;
            }
            const ended = oursRef.current && !whole.scan.running;
            const wasStopping = prevScanRef.current?.stopping;
            prevScanRef.current = whole.scan;
            setUpgradesSeries(answer);
            setUpgradesAll(whole);
            qtRef.current.setUpgrades(answer.items);
            if (ended) {
              oursRef.current = false;
              setOursCheckingUpgrades(false);
              say(
                wasStopping
                  ? 'Check stopped'
                  : answer.items.length
                    ? `${plural(answer.items.length, 'upgrade', 'upgrades')} found`
                    : whole.errors
                      ? 'Check incomplete'
                      : 'No upgrades found',
                rootRef.current,
              );
            }
            if (whole.scan.running) {
              upgradesTimerRef.current = window.setTimeout(() => {
                void run();
              }, 1500);
            }
          }),
        )
        .catch(() => {
          if (mountedRef.current && mine === upgradesSeqRef.current && prevScanRef.current?.running) {
            upgradesTimerRef.current = window.setTimeout(() => {
              void run();
            }, 1500);
          }
        });
    };
    return run();
  }, [runtime, series.tvdbId, where.sonarr]);

  useEffect(() => {
    fetchEpisodes();
    void loadUpgrades();
  }, [fetchEpisodes, loadUpgrades]);

  // Follow SSE live runs: reload episodes/health/upgrades when a run ends.
  useEffect(() => {
    const prev = prevCardIdsRef.current;
    prevCardIdsRef.current = seriesCards;
    const idsNow = new Set(seriesCards.map((c) => c.id));
    const ended = prev.some((o) => !o.waiting && !idsNow.has(o.id));
    if (ended) {
      fetchEpisodes();
      loadHealth();
      void loadUpgrades();
    }
  }, [seriesCards, fetchEpisodes, loadHealth, loadUpgrades]);

  const executeProbeCheck = useCallback(() => {
    const myProbe = ++probeSeqRef.current;
    const payload = {
      show: u,
      seriesId: where.id,
      title: series.title,
      tvdbId: series.tvdbId,
      ...(where.sonarr ? { sonarr: where.sonarr } : {}),
    };
    void runtime.http
      .request<ProbeResult>('/api/probe', { method: 'POST', body: payload })
      .then(
        (p) => {
          if (!mountedRef.current || myProbe !== probeSeqRef.current) {
            return;
          }
          setCheckingProbe(false);
          setProbeState({ status: 'loaded', probe: p, error: '' });
          qtRef.current.onProbeChecked(p);
          say(listed(p.titles), rootRef.current);
        },
        (caught: unknown) => {
          if (!mountedRef.current || myProbe !== probeSeqRef.current) {
            return;
          }
          setCheckingProbe(false);
          const msg = caught instanceof Error ? caught.message : String(caught);
          setProbeState({ status: 'error', probe: null, error: msg });
          say(`Check Failed: ${msg}`, rootRef.current);
        },
      );
  }, [runtime, series.title, series.tvdbId, u, where.id, where.sonarr]);

  const handleCheckEpisodes = useCallback(() => {
    if (checkingProbe) {
      return;
    }
    setCheckingProbe(true);
    executeProbeCheck();
  }, [checkingProbe, executeProbeCheck]);

  // Initial probe load or auto-check after saving from Setup.
  useEffect(() => {
    if (autoCheck && didAutoCheckRef.current !== series.tvdbId) {
      didAutoCheckRef.current = series.tvdbId;
      onConsumeAutoCheck();
      executeProbeCheck();
      return;
    }
    if (didAutoCheckRef.current === series.tvdbId) {
      return;
    }
    const myProbe = ++probeSeqRef.current;
    void qtRef.current.readMainListing().then(
      (p) => {
        if (!mountedRef.current || myProbe !== probeSeqRef.current) {
          return;
        }
        setProbeState({ status: 'loaded', probe: p, error: '' });
        qtRef.current.onProbeLoaded(p);
      },
      (caught: unknown) => {
        if (!mountedRef.current || myProbe !== probeSeqRef.current) {
          return;
        }
        const msg = caught instanceof Error ? caught.message : String(caught);
        setProbeState({ status: 'error', probe: null, error: msg });
      },
    );
    // Run on initial mount / series change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [series.tvdbId]);

  const missingEpisodes = useMemo(() => {
    if (unmonitored(series) || !episodes) {
      return [];
    }
    return episodes.filter(
      (e) => e.seasonNumber > 0 && e.monitored && !e.hasFile && due(state, series.tvdbId, e),
    );
  }, [series, episodes, state]);

  const idleMissing = useMemo(
    () => missingEpisodes.filter((e) => !getEpisodeTrailNode(e, cardMap, sentIds)),
    [missingEpisodes, cardMap, sentIds],
  );

  const runDownload = async (
    asks: Array<[number[], AskDownloadOptions]>,
    busyKey: string,
    errorKey: string,
  ) => {
    setBusyAction(busyKey);
    setInlineErrors((prev) => {
      if (!(errorKey in prev)) {
        return prev;
      }
      const next: Record<string, string> = {};
      for (const [k, v] of Object.entries(prev)) {
        if (k !== errorKey) {
          next[k] = v;
        }
      }
      return next;
    });
    const queued: number[] = [];
    let refusal = '';
    for (const [ids, opts] of asks) {
      if (!ids.length) {
        continue;
      }
      const a = await ask(ids, opts);
      queued.push(...a.queued);
      refusal = a.refusal;
      if (refusal) {
        break;
      }
    }
    if (!mountedRef.current) {
      return;
    }
    setBusyAction(null);
    if (refusal) {
      setInlineErrors((prev) => ({ ...prev, [errorKey]: refusal }));
      say(refusal, rootRef.current);
    }
    if (queued.length) {
      setSentIds((prev) => {
        const next = new Set(prev);
        for (const id of queued) {
          next.add(id);
        }
        return next;
      });
      say(
        [`${plural(queued.length, 'episode', 'episodes')} queued`, refusal].filter(Boolean).join('. '),
        rootRef.current,
      );
    }
  };

  const retryOpts: AskDownloadOptions = { sonarr: where.sonarr, retry: Boolean(health) };

  const handleRedownloadOrUpgrade = async (ep: SeriesEpisode) => {
    const epAvail = qt.listing.episodes.get(ep.id);
    const up = epAvail?.upgrade ?? null;
    const fid = up?.episodeFileId || ep.episodeFileId;
    const verb = up ? 'Upgrade' : 'Replace';
    const note = up ? `\n${upgradeLabel(up, u, ep, svc)}` : replaceNote(qt.listing, [ep], svc);
    const ok = await confirm({
      title: `${verb} ${code(ep)}?`,
      action: verb,
      text: `Replaces the file on disk of ${code(ep)} ${ep.title}.${note}`,
      danger: true,
    });
    if (!ok || !mountedRef.current) {
      return;
    }
    const latestEp = epMapRef.current.get(ep.id);
    const latestUp = qtRef.current.listing.episodes.get(ep.id)?.upgrade ?? null;
    if (
      !sameUpgrade(up, latestUp) ||
      Boolean(getEpisodeTrailNode(ep, cardMapRef.current, sentIdsRef.current)) ||
      !latestEp?.hasFile ||
      latestEp.episodeFileId !== ep.episodeFileId
    ) {
      say(`${code(ep)} changed. Review it again before replacing it.`);
      return;
    }
    const opts: AskDownloadOptions = {
      sonarr: where.sonarr,
      replace: true,
      service: up?.decision ? '' : up?.service ?? '',
      upgrade: Boolean(up?.decision),
      ...(fid ? { files: () => ({ [String(ep.id)]: fid }) } : {}),
    };
    await runDownload([[[ep.id], opts]], `redl-${String(ep.id)}`, `sep-${String(ep.id)}`);
  };

  const handleUpgradeAction = (kind: 'check' | 'stop') => {
    const busyKey = kind === 'check' ? 'upcheck' : 'upstop';
    if (busyAction === busyKey) {
      return;
    }
    setBusyAction(busyKey);
    setScanError('');
    const body =
      kind === 'stop'
        ? {}
        : {
            series: [series.tvdbId],
            ...(where.sonarr ? { sonarr: where.sonarr } : {}),
          };
    void runtime.http
      .request(`/api/upgrades/${kind}`, { method: 'POST', body })
      .then(
        () => {
          if (!mountedRef.current) {
            return;
          }
          if (kind === 'check') {
            oursRef.current = true;
            setOursCheckingUpgrades(true);
          }
          return loadUpgrades();
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          const msg = caught instanceof Error ? caught.message : String(caught);
          setScanError(msg);
          say(msg);
          return loadUpgrades();
        },
      )
      .finally(() => {
        if (mountedRef.current) {
          setBusyAction(null);
        }
      });
  };

  const handleKeepNumbering = () => {
    if (busyAction) {
      return;
    }
    setBusyAction('keep');
    setInlineErrors((prev) => {
      const next = { ...prev };
      delete next['keep'];
      return next;
    });
    void runtime
      .saveConfig<AppConfigSnapshot>(state.config, `series:${String(series.tvdbId)}`, {
        sonarr_order: series.order || 'official',
      })
      .then(
        () => {
          if (!mountedRef.current) {
            return;
          }
          setBusyAction(null);
          say('Numbering kept');
          onConfigUpdated();
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setBusyAction(null);
          const msg = caught instanceof Error ? caught.message : String(caught);
          setInlineErrors((prev) => ({ ...prev, keep: msg }));
          say(msg);
        },
      );
  };

  const handleStopManaging = async () => {
    if (busyAction) {
      return;
    }
    const multiSrc = (u.sources?.length ?? 0) > 1;
    const ok = await confirm({
      title: `Stop Managing ${series.title}?`,
      action: 'Stop Managing',
      text: `DownStream forgets ${multiSrc ? 'its service links' : `its ${u.service ? svc(u.service) : ''} link`} and stops downloading new episodes. Episodes already in Sonarr stay.`,
      danger: true,
    });
    if (!ok || !mountedRef.current) {
      return;
    }
    setBusyAction('stop');
    setInlineErrors((prev) => {
      const next = { ...prev };
      delete next['stop'];
      return next;
    });
    void runtime
      .saveConfig<AppConfigSnapshot>(state.config, `series:${String(series.tvdbId)}`, null)
      .then(
        () => {
          if (!mountedRef.current) {
            return;
          }
          setBusyAction(null);
          say(`Stopped managing ${series.title}`);
          void navigate({ to: '/series' });
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setBusyAction(null);
          const msg = caught instanceof Error ? caught.message : String(caught);
          setInlineErrors((prev) => ({ ...prev, stop: msg }));
          say(msg);
        },
      );
  };

  const multiSrc = (u.sources?.length ?? 0) > 1;
  const svcSub = multiSrc
    ? effectiveOrder(state, u.sources ?? [], u.service_priority)
        .map((x) => svc(x.service))
        .join(' · ')
    : (u.title ?? '').replace(/^https?:\/\//, '');
  const svcTrail = multiSrc
    ? plural(u.sources?.length ?? 0, 'service', 'services')
    : u.service
      ? svc(u.service)
      : '';

  const nextEpisode = episodes ? nextEp(state, episodes, series.tvdbId) : undefined;
  const nextRelease = nextEpisode ? release(state, series.tvdbId, nextEpisode.airDateUtc) : null;

  const bySeason = useMemo(() => {
    const map = new Map<number, SeriesEpisode[]>();
    for (const e of episodes ?? []) {
      const list = map.get(e.seasonNumber);
      if (list) {
        list.push(e);
      } else {
        map.set(e.seasonNumber, [e]);
      }
    }
    return map;
  }, [episodes]);
  const seasonNums = useMemo(() => [...bySeason.keys()].sort((a, b) => b - a), [bySeason]);

  const scan = upgradesAll?.scan;
  const upgradeControl = (() => {
    if (
      scan?.running &&
      (scan.sonarr ?? '') === where.sonarr &&
      (scan.series === series.title || (oursCheckingUpgrades && !scan.series))
    ) {
      return (
        <span className="sec-acts">
          <span className="status">
            <span className="spin" aria-hidden="true" />
            {scan.stopping ? 'Stopping' : 'Checking for Upgrades'}
          </span>
          <button
            className="btn sm"
            type="button"
            data-upstop=""
            disabled={Boolean(scan.stopping)}
            aria-busy={busyAction === 'upstop' ? 'true' : undefined}
            aria-label={busyAction === 'upstop' ? 'Stopping' : undefined}
            onClick={() => {
              handleUpgradeAction('stop');
            }}
          >
            {busyAction === 'upstop' ? <span className="spin" /> : 'Stop'}
          </button>
        </span>
      );
    }
    const count = (upgradesSeries?.items ?? []).filter(
      (i) =>
        i.episodeId != null &&
        Boolean(qt.listing.episodes.get(i.episodeId)?.upgrade) &&
        !i.running &&
        !sentIds.has(i.episodeId) &&
        !cardMap.has(i.episodeId),
    ).length;
    if (count > 0) {
      return (
        <a className="jump" href={`#/series/${String(series.tvdbId)}/episodes`}>
          {plural(count, 'Upgrade', 'Upgrades')}
          <Icon name="chev" />
        </a>
      );
    }
    const neverChecked =
      Boolean(upgradesSeries) &&
      !upgradesSeries?.scanned &&
      (!upgradesAll?.checked || (u.since ?? '') > upgradesAll.checked);
    if (neverChecked && !noLadder(state, series, u)) {
      return (
        <button
          className="btn sm"
          type="button"
          data-upcheck=""
          aria-busy={busyAction === 'upcheck' ? 'true' : undefined}
          aria-label={busyAction === 'upcheck' ? 'Checking' : undefined}
          onClick={() => {
            handleUpgradeAction('check');
          }}
        >
          {busyAction === 'upcheck' ? <span className="spin" /> : 'Check for Upgrades'}
        </button>
      );
    }
    return null;
  })();

  const isHeld = held(state, series, u);
  const isUnmonitored = unmonitored(series);
  const sonarrUrl = sonarrPageUrl(state, series);
  const idleCount = idleMissing.length;

  const heroActions = (
    <>
      {idleCount > 0 ? (
        <button
          className="btn primary lg"
          type="button"
          data-all=""
          aria-busy={busyAction === 'all' ? 'true' : undefined}
          aria-label={busyAction === 'all' ? 'Downloading' : undefined}
          onClick={() => {
            void runDownload(
              [[idleMissing.map((e) => e.id), retryOpts]],
              'all',
              'acts',
            );
          }}
        >
          {busyAction === 'all' ? (
            <span className="spin" />
          ) : health ? (
            <>
              <Icon name="retry" />
              Retry
            </>
          ) : (
            <>
              <Icon name="down" />
              {`Download ${plural(idleCount, 'Episode', 'Episodes')}`}
            </>
          )}
        </button>
      ) : null}
      <a
        key={idleCount > 0 || (!episodes && !isUnmonitored) ? 'plain' : 'primary'}
        className={idleCount > 0 || (!episodes && !isUnmonitored) ? 'btn lg' : 'btn lg primary'}
        href={`#/series/${String(series.tvdbId)}/episodes`}
      >
        All Episodes
      </a>
      <ServiceLogos tags={[...qt.listing.services]} resolveServiceName={svc} />
    </>
  );

  const probeServices = useMemo(
    () =>
      pages(u)
        .map((p) => p.service)
        .filter((tag): tag is string => Boolean(tag)),
    [u],
  );

  return (
    <div ref={rootRef}>
      <SeriesHero series={series} actions={heroActions} />
      {inlineErrors['acts'] ? (
        <p className="fnote bad">
          <Icon name="alert" />
          {inlineErrors['acts']}
        </p>
      ) : null}

      <div className="cols">
        <div data-col="left">
          <div data-k="health">
            {health ? (
              <div className="group">
                <div className="banner">
                  <Glyph tone="bad" large icon="bang" />
                  <div>
                    <div className="t">{`Last ${String(health.failing)} Downloads Failed`}</div>
                    <div className="s">{health.cause ?? ''}</div>
                  </div>
                  <span />
                </div>
              </div>
            ) : null}
            {isHeld ? (
              <div className="group">
                <div className="banner">
                  <Glyph tone="warn" large icon="pause" />
                  <div>
                    <div className="t">New Episodes Held</div>
                    <div className="s">
                      {`Sonarr now numbers ${series.title} in ${orderName(series, series.order)}. Its numbering was set for ${orderName(series, u.sonarr_order)}.`}
                    </div>
                  </div>
                  <span />
                </div>
                <div className="cell">
                  <div>
                    <div className="t">Numbering</div>
                    <div className="s">{numbering(u, svc)}</div>
                  </div>
                </div>
                <button
                  className="cell go"
                  type="button"
                  data-keep=""
                  aria-busy={busyAction === 'keep' ? 'true' : undefined}
                  aria-label={busyAction === 'keep' ? 'Saving' : undefined}
                  onClick={handleKeepNumbering}
                >
                  {busyAction === 'keep' ? <span className="spin" /> : 'Keep Numbering'}
                </button>
                <a className="cell go" href={`#/series/${String(series.tvdbId)}/setup`}>
                  <span>Set Up Numbering</span>
                  <Icon name="chev" className="chev" />
                </a>
              </div>
            ) : null}
            {inlineErrors['keep'] ? (
              <p className="fnote bad">
                <Icon name="alert" />
                {inlineErrors['keep']}
              </p>
            ) : null}
            {isUnmonitored ? (
              <div className="group">
                <div className="banner">
                  <Glyph tone="neutral" large icon="pause" />
                  <div>
                    <div className="t">Not Monitored in Sonarr</div>
                    <div className="s">
                      No episode of it downloads by itself until Sonarr monitors it.
                    </div>
                  </div>
                  <span />
                </div>
                {sonarrUrl ? (
                  <a className="cell go" href={sonarrUrl} target="_blank" rel="noreferrer">
                    <span>Open in Sonarr</span>
                    <Icon name="chev" className="chev" />
                  </a>
                ) : null}
              </div>
            ) : null}
          </div>

          <div data-k="next">
            {nextEpisode && nextRelease ? (
              <>
                <div className="sec">
                  <h2>Next</h2>
                </div>
                <div className="group">
                  <div className="cell">
                    <div>
                      <div className="t">{epLine(code(nextEpisode), nextEpisode.title)}</div>{' '}
                      <div className="s">{later(nextRelease)}</div>
                    </div>
                  </div>
                </div>
              </>
            ) : null}
          </div>

          <div data-k="seasons">
            {!episodes ? (
              <>
                <div className="sec">
                  <h2>Seasons</h2>
                </div>
                <Skeleton rows={3} />
              </>
            ) : seasonNums.length > 0 ? (
              <>
                <div className="sec">
                  <h2>Seasons</h2>
                </div>
                {seasonNums.map((n) => {
                  const list = bySeason.get(n) ?? [];
                  const onDiskCount = list.filter((e) => e.hasFile).length;
                  const missIds = list
                    .filter(
                      (e) =>
                        e.monitored &&
                        !e.hasFile &&
                        due(state, series.tvdbId, e) &&
                        !getEpisodeTrailNode(e, cardMap, sentIds),
                    )
                    .map((e) => e.id);
                  const isOpen = openSeasons.has(n);
                  const label = n ? `Season ${String(n)}` : 'Specials';
                  const seasonAvail = qt.listing.seasons.get(n);

                  return (
                    <div className="group" key={n}>
                      <button
                        className="cell s-head"
                        type="button"
                        data-season-toggle={n}
                        aria-expanded={isOpen}
                        aria-controls={`sp-${String(n)}`}
                        onClick={() => {
                          setOpenSeasons((prev) => {
                            const next = new Set(prev);
                            if (next.has(n)) {
                              next.delete(n);
                            } else {
                              next.add(n);
                            }
                            return next;
                          });
                        }}
                      >
                        <div>
                          <div className="t">{label}</div>
                          <div className="s">
                            {`${String(onDiskCount)} of ${String(list.length)} on disk`}
                          </div>
                        </div>
                        <span className="trail">
                          <ServiceLogos
                            tags={[...(seasonAvail?.services ?? [])]}
                            resolveServiceName={svc}
                          />
                          <Icon name="chev" className="chev" />
                        </span>
                        <SeasonPills
                          season={seasonAvail}
                          checking={qt.checking.has(n)}
                          resolveServiceName={svc}
                        />
                      </button>
                      <div
                        className="s-panel"
                        id={`sp-${String(n)}`}
                        data-season-panel={n}
                        hidden={!isOpen}
                      >
                        {missIds.length > 0 ? (
                          <div className="s-bar">
                            <span className="quiet">
                              {plural(missIds.length, 'missing episode', 'missing episodes')}
                            </span>
                            <button
                              className="btn sm primary"
                              type="button"
                              data-dl-season={n}
                              aria-busy={busyAction === `season-${String(n)}` ? 'true' : undefined}
                              aria-label={
                                busyAction === `season-${String(n)}` ? 'Downloading' : undefined
                              }
                              onClick={() => {
                                void runDownload(
                                  [[missIds, retryOpts]],
                                  `season-${String(n)}`,
                                  `season-${String(n)}`,
                                );
                              }}
                            >
                              {busyAction === `season-${String(n)}` ? (
                                <span className="spin" />
                              ) : (
                                <>
                                  <Icon name="down" />
                                  Download Missing
                                </>
                              )}
                            </button>
                          </div>
                        ) : null}
                        {inlineErrors[`season-${String(n)}`] ? (
                          <p className="fnote bad">
                            <Icon name="alert" />
                            {inlineErrors[`season-${String(n)}`]}
                          </p>
                        ) : null}
                        <div className="eps">
                          {list.map((ep) => {
                            const epAvail = qt.listing.episodes.get(ep.id);
                            const services = epAvail?.services ?? [];
                            const up = epAvail?.upgrade ?? null;
                            const epTrail = getEpisodeTrailNode(ep, cardMap, sentIds);
                            const isBusy = Boolean(epTrail);
                            const verb = up ? 'Upgrade' : 'Redownload';
                            const epRel = ep.airDateUtc
                              ? release(state, series.tvdbId, ep.airDateUtc)
                              : null;
                            const redlBusy = busyAction === `redl-${String(ep.id)}`;
                            const dlBusy = busyAction === `dl-${String(ep.id)}`;

                            return (
                              <div key={ep.id}>
                                <div
                                  className={`ep ${ep.hasFile ? 'disk' : !aired(ep) ? 'dim' : ''}`}
                                >
                                  <EpisodeStill episode={ep} series={series} />
                                  <div>
                                    <div className="t">{ep.title}</div>
                                    <div className="s">
                                      <EpisodeMetaText episode={ep} />
                                    </div>
                                    <OnDiskMeta episode={ep} />
                                    <span data-offers="">
                                      <AvailabilityLine
                                        list={services}
                                        disk={ep.file?.height ?? null}
                                        busy={isBusy}
                                        resolveServiceName={svc}
                                      />
                                    </span>
                                  </div>
                                  <div className="trail" data-sep={ep.id}>
                                    {epTrail ? (
                                      epTrail
                                    ) : up?.running ? (
                                      <span className="status">Downloading</span>
                                    ) : ep.hasFile ? (
                                      <button
                                        className="btn sm"
                                        type="button"
                                        data-redl={ep.id}
                                        aria-label={
                                          redlBusy
                                            ? 'Downloading'
                                            : `${verb} ${series.title} ${code(ep)}`
                                        }
                                        aria-busy={redlBusy ? 'true' : undefined}
                                        onClick={() => {
                                          void handleRedownloadOrUpgrade(ep);
                                        }}
                                      >
                                        {redlBusy ? <span className="spin" /> : verb}
                                      </button>
                                    ) : aired(ep) ? (
                                      <button
                                        className="btn sm"
                                        type="button"
                                        data-dl={ep.id}
                                        aria-label={
                                          dlBusy
                                            ? 'Downloading'
                                            : `Download ${series.title} ${code(ep)}`
                                        }
                                        aria-busy={dlBusy ? 'true' : undefined}
                                        onClick={() => {
                                          void runDownload(
                                            [[[ep.id], retryOpts]],
                                            `dl-${String(ep.id)}`,
                                            `sep-${String(ep.id)}`,
                                          );
                                        }}
                                      >
                                        {dlBusy ? <span className="spin" /> : 'Download'}
                                      </button>
                                    ) : (
                                      <span className="quiet">
                                        {epRel ? later(epRel) : 'TBA'}
                                      </span>
                                    )}
                                  </div>
                                </div>
                                {inlineErrors[`sep-${String(ep.id)}`] ? (
                                  <p className="fnote bad">
                                    <Icon name="alert" />
                                    {inlineErrors[`sep-${String(ep.id)}`]}
                                  </p>
                                ) : null}
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </>
            ) : null}
          </div>
        </div>

        <div data-col="right">
          <div className="sec">
            <h2>Service</h2>
          </div>
          <RemoteAskBanner
            active={checkingProbe}
            series={series}
            services={probeServices}
            waitingLabel="Listing episodes"
          />
          <div className="group">
            <a className="cell" href={`#/series/${String(series.tvdbId)}/setup`}>
              <div>
                <div className="t">{multiSrc ? 'Services' : 'Service'}</div>
                <div className="s ell">{svcSub}</div>
              </div>
              <span className="trail">
                {svcTrail}
                <Icon name="chev" className="chev" />
              </span>
            </a>
            <div className="cell">
              <div data-listing="">
                {probeState.status === 'loading' ? (
                  <>
                    <i className="sk" />
                    <i className="sk" />
                  </>
                ) : probeState.status === 'error' ? (
                  <div>
                    <div className="status bad">
                      <Glyph tone="bad" icon="x" />
                      Check Failed
                    </div>
                    <div className="s">{probeState.error}</div>
                  </div>
                ) : probeState.probe ? (
                  <div>
                    <div>{listed(probeState.probe.titles)}</div>
                    <div className="s">
                      {probeState.probe.checked ? `Checked ${when(probeState.probe.checked)}` : ''}
                    </div>
                  </div>
                ) : (
                  <div>
                    <div>Listing</div>
                    <div className="s">Not checked yet</div>
                  </div>
                )}
              </div>
              <div className="trail svc-acts">
                <button
                  className="btn sm"
                  type="button"
                  data-check=""
                  aria-busy={checkingProbe ? 'true' : undefined}
                  aria-label={checkingProbe ? 'Checking' : undefined}
                  onClick={handleCheckEpisodes}
                >
                  {checkingProbe ? <span className="spin" /> : 'Check Episodes'}
                </button>
                <button
                  className="btn sm danger"
                  type="button"
                  data-stop=""
                  aria-busy={busyAction === 'stop' ? 'true' : undefined}
                  aria-label={busyAction === 'stop' ? 'Saving' : undefined}
                  onClick={() => {
                    void handleStopManaging();
                  }}
                >
                  {busyAction === 'stop' ? <span className="spin" /> : 'Stop Managing'}
                </button>
              </div>
            </div>
            <button
              className="cell go"
              type="button"
              data-ser-settings=""
              onClick={() => {
                setSettingsOpen(true);
              }}
            >
              <span>Series Settings</span>
              <span className="trail">
                <Icon name="chev" className="chev" />
              </span>
            </button>
          </div>
          {inlineErrors['stop'] ? (
            <p className="fnote bad">
              <Icon name="alert" />
              {inlineErrors['stop']}
            </p>
          ) : null}

          <div data-k="missing">
            {isUnmonitored ? null : episodesError ? (
              <>
                <div className="sec">
                  <h2>Missing</h2>
                </div>
                <div className="group">
                  <div className="inline-err">
                    <Icon name="alert" />
                    <span>{episodesError}</span>
                  </div>
                  <button
                    className="cell go"
                    type="button"
                    data-again=""
                    onClick={retryEpisodes}
                  >
                    Try Again
                  </button>
                </div>
              </>
            ) : !episodes ? (
              <>
                <div className="sec">
                  <h2>Missing</h2>
                </div>
                <div className="eps" aria-hidden="true">
                  {Array.from({ length: 3 }, (_, idx) => (
                    <div className="ep" key={idx}>
                      <div className="thumb sk" />
                      <div>
                        <i className="sk sk-t" />
                        <i className="sk sk-s" />
                      </div>
                      <span />
                    </div>
                  ))}
                </div>
                <span className="sr" role="status">
                  Loading episodes
                </span>
              </>
            ) : missingEpisodes.length > 0 ? (
              <>
                <div className="sec">
                  <h2>
                    {'Missing '}
                    <span className="n num" aria-hidden="true">
                      {missingEpisodes.length}
                    </span>
                  </h2>
                  <span data-k="up">{upgradeControl}</span>
                </div>
                {scanError ? (
                  <p className="fnote bad">
                    <Icon name="alert" />
                    {scanError}
                  </p>
                ) : null}
                <div className="eps">
                  {missingEpisodes.map((ep) => {
                    const av = qt.listing.episodes.get(ep.id)?.services ?? [];
                    const epTrail = getEpisodeTrailNode(ep, cardMap, sentIds);
                    const dlBusy = busyAction === `miss-${String(ep.id)}`;
                    return (
                      <div key={ep.id}>
                        <div className="ep">
                          <EpisodeStill episode={ep} series={series} />
                          <div>
                            <div className="t">{ep.title}</div>
                            <div className="s">
                              <EpisodeMetaText episode={ep} />
                            </div>
                            <AvailabilityLine list={av} resolveServiceName={svc} />
                          </div>
                          <div className="trail" data-ep={ep.id} data-sx={code(ep)}>
                            {epTrail ?? (
                              <button
                                className="btn sm"
                                type="button"
                                data-dl={ep.id}
                                aria-busy={dlBusy ? 'true' : undefined}
                                aria-label={
                                  dlBusy
                                    ? 'Downloading'
                                    : `${health ? 'Retry' : 'Download'} ${series.title} ${code(ep)}`
                                }
                                onClick={() => {
                                  void runDownload(
                                    [[[ep.id], retryOpts]],
                                    `miss-${String(ep.id)}`,
                                    `miss-${String(ep.id)}`,
                                  );
                                }}
                              >
                                {dlBusy ? (
                                  <span className="spin" />
                                ) : health ? (
                                  <>
                                    <Icon name="retry" />
                                    Retry
                                  </>
                                ) : (
                                  'Download'
                                )}
                              </button>
                            )}
                          </div>
                        </div>
                        {inlineErrors[`miss-${String(ep.id)}`] ? (
                          <p className="fnote bad">
                            <Icon name="alert" />
                            {inlineErrors[`miss-${String(ep.id)}`]}
                          </p>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              </>
            ) : (
              <>
                <div className="sec">
                  <h2>Missing</h2>
                  <span data-k="up">{upgradeControl}</span>
                </div>
                {scanError ? (
                  <p className="fnote bad">
                    <Icon name="alert" />
                    {scanError}
                  </p>
                ) : null}
                <p className="quiet">
                  {episodes.length === 0
                    ? 'No Episodes in Sonarr'
                    : episodes.some(aired)
                      ? 'Every aired episode is in Sonarr.'
                      : 'No episodes have aired'}
                </p>
              </>
            )}
          </div>
        </div>
      </div>

      <SeriesSettingsSheet
        open={settingsOpen}
        series={series}
        config={u}
        onClose={() => {
          setSettingsOpen(false);
        }}
        onSaved={onConfigUpdated}
      />
      {reviewSheet}
    </div>
  );
}
