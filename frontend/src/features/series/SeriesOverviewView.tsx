import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import { useNavigate } from '@tanstack/react-router';
import { useAppRuntime, useAppState, useNavigation } from '../../app/index';
import { queryKeys, type StatePayload } from '../../query/index';
import {
  ServiceOfferList,
  buildSignInHref,
  formatDiskPills,
  offerActionLabel,
  qualitySummaryFromSample,
  type ServiceOfferActionKind,
  type ServiceOfferItem,
} from '../../ui/AvailabilityParts';
import {
  Glyph,
  Icon,
  SafeImage,
  Skeleton,
  plural,
  posterHue,
  qualityName,
  say,
  seat,
  unseatFrom,
  upgradeDescription,
  type EpisodeOffer,
  type UpgradeCandidate,
} from '../../ui/index';
import { getEpisodeTrailNode } from './SeriesHero';
import { SeriesMatchPanel } from './SeriesMatchPanel';
import { SeriesSettingsSheet } from './SeriesSettingsSheet';
import {
  aired,
  code,
  effectiveOrder,
  episodesPath,
  held,
  home,
  later,
  listed,
  noLadder,
  numbering,
  orderName,
  release,
  sameUpgrade,
  sonarrPageUrl,
  unmonitored,
  upcoming,
  upgradeLabel,
  uses,
} from './seriesHelpers';
import type {
  AppStateData,
  MergedRunCard,
  ProbeResult,
  SeriesConfigEntry,
  SeriesEpisode,
  SeriesHealthEntry,
  SeriesItem,
  UpgradesAllResponse,
  UpgradesSeriesResponse,
} from './types';
import { useDownloadAsk, type AskDownloadOptions } from './useDownloadAsk';
import { useLiveMergedRuns } from './useLiveMergedRuns';
import { useQualityTracker } from './useQualityTracker';

export interface SeriesOverviewViewProps {
  state: AppStateData;
  series: SeriesItem;
  config: SeriesConfigEntry | undefined;
  autoCheck: boolean;
  initialMatchOpen?: boolean;
  onMatchClose?: (() => void) | undefined;
  onConsumeAutoCheck: () => void;
  onSavedForRecheck: (tvdbId: number) => void;
  onConfigUpdated: () => void;
}

type EpRowKind = 'busy' | 'up' | 'disk' | 'unaired' | 'miss';
type SelectableEpKind = 'miss' | 'up' | 'disk';

interface EpisodeRowStatus {
  readonly kind: EpRowKind;
  readonly selectable: boolean;
  readonly upgrade: UpgradeCandidate | null;
  readonly offers: readonly EpisodeOffer[];
  readonly trail: ReturnType<typeof getEpisodeTrailNode>;
}

interface QuickPickerState {
  readonly episode: SeriesEpisode;
  readonly preview: {
    readonly tag: string;
    readonly serviceName: string;
    readonly kind: ServiceOfferActionKind;
    readonly targetQuality: string;
    readonly upgrade: UpgradeCandidate | null;
  } | null;
}

type BatchModalMode = 'closed' | 'all-seasons' | 'review';

function titleInitials(title: string): string {
  return title
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0]?.toUpperCase() ?? '')
    .join('');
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

const EMPTY_CONFIG: SeriesConfigEntry = {};

export function SeriesOverviewView({
  state,
  series,
  config: u,
  autoCheck,
  initialMatchOpen = false,
  onMatchClose,
  onConsumeAutoCheck,
  onSavedForRecheck,
  onConfigUpdated,
}: SeriesOverviewViewProps) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const { setActiveTitleLabel, goBackTo, saveReturnAnchor, consumeReturnAnchor } =
    useNavigation();
  const navigate = useNavigate();
  const { ask, reviewSheet } = useDownloadAsk();
  const allLiveCards = useLiveMergedRuns();

  const where = useMemo(() => home(state, series), [state, series]);
  const managed = Boolean(u?.service || u?.sources?.length);
  const trackerConfig = u ?? EMPTY_CONFIG;

  const [episodes, setEpisodes] = useState<SeriesEpisode[] | null>(null);
  const [episodesError, setEpisodesError] = useState('');
  const [sentIds, setSentIds] = useState<Set<number>>(() => new Set());
  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set());
  const [selectedSeason, setSelectedSeason] = useState<number | null>(null);
  const [healthOverride, setHealthOverride] = useState<{
    set: boolean;
    value: SeriesHealthEntry | undefined;
  }>({ set: false, value: undefined });
  const health = healthOverride.set
    ? healthOverride.value
    : state.health[String(series.tvdbId)];

  const [settingsOpen, setSettingsOpen] = useState(false);
  const [matchOpen, setMatchOpen] = useState(initialMatchOpen);
  const [batchModal, setBatchModal] = useState<BatchModalMode>('closed');
  const [quickPicker, setQuickPicker] = useState<QuickPickerState | null>(null);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [inlineError, setInlineError] = useState('');
  const [probeListingText, setProbeListingText] = useState('');
  const [upgradesAll, setUpgradesAll] = useState<UpgradesAllResponse | null>(null);
  const [upgradesSeries, setUpgradesSeries] = useState<UpgradesSeriesResponse | null>(null);
  const [oursCheckingUpgrades, setOursCheckingUpgrades] = useState(false);

  const mountedRef = useRef(true);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const matchTriggerRef = useRef<HTMLButtonElement | null>(null);
  const batchDialogRef = useRef<HTMLDialogElement | null>(null);
  const pickerDialogRef = useRef<HTMLDialogElement | null>(null);
  const pickerTriggerRef = useRef<HTMLElement | null>(null);
  const didAutoCheckRef = useRef<number | null>(null);
  const didRestoreAnchorRef = useRef(false);
  const episodesSeqRef = useRef(0);
  const probeSeqRef = useRef(0);
  const upgradesSeqRef = useRef(0);
  const upgradesTimerRef = useRef(0);
  const prevCardIdsRef = useRef<MergedRunCard[]>([]);
  const oursRef = useRef(false);
  const prevScanRef = useRef<UpgradesAllResponse['scan'] | undefined>(undefined);

  useEffect(() => {
    setActiveTitleLabel(series.title);
  }, [series.title, setActiveTitleLabel]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      window.clearTimeout(upgradesTimerRef.current);
    };
  }, []);

  const qt = useQualityTracker({
    series,
    config: trackerConfig,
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
    if (!managed) {
      return Promise.resolve();
    }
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
  }, [managed, runtime, series.tvdbId, where.sonarr]);

  useEffect(() => {
    fetchEpisodes();
    void loadUpgrades();
  }, [fetchEpisodes, loadUpgrades]);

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

  const executeProbeCheck = useCallback(
    (manual = false) => {
      if (!u) {
        return;
      }
      const myProbe = ++probeSeqRef.current;
      if (manual) {
        setBusyAction('check');
        setInlineError('');
      }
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
            if (manual) {
              setBusyAction((cur) => (cur === 'check' ? null : cur));
            }
            const text = listed(p.titles);
            setProbeListingText(text || 'No episodes found');
            qtRef.current.onProbeChecked(p);
            say(text || 'No episodes found', rootRef.current);
          },
          (caught: unknown) => {
            if (!mountedRef.current || myProbe !== probeSeqRef.current) {
              return;
            }
            if (manual) {
              setBusyAction((cur) => (cur === 'check' ? null : cur));
              const msg = caught instanceof Error ? caught.message : String(caught);
              const text = `Check Failed: ${msg}`;
              setInlineError(text);
              say(text, rootRef.current);
            }
          },
        );
    },
    [runtime, series.title, series.tvdbId, u, where.id, where.sonarr],
  );

  useEffect(() => {
    if (!managed) {
      return;
    }
    if (autoCheck && didAutoCheckRef.current !== series.tvdbId) {
      didAutoCheckRef.current = series.tvdbId;
      onConsumeAutoCheck();
      executeProbeCheck(false);
      return;
    }
    if (didAutoCheckRef.current === series.tvdbId) {
      return;
    }
    const myProbe = ++probeSeqRef.current;
    void qtRef.current
      .readMainListing()
      .then(
        (p) => {
          if (!mountedRef.current || myProbe !== probeSeqRef.current) {
            return;
          }
          if (p) {
            setProbeListingText(listed(p.titles));
          }
          qtRef.current.onProbeLoaded(p);
        },
        () => {},
      );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [series.tvdbId, managed]);

  // Restore scroll and episode focus when returning from Episode Detail.
  useEffect(() => {
    if (!episodes || didRestoreAnchorRef.current) {
      return;
    }
    didRestoreAnchorRef.current = true;
    const anchor = consumeReturnAnchor(`/series/${String(series.tvdbId)}`);
    if (!anchor) {
      return;
    }
    const container = document.querySelector<HTMLElement>('.scroll');
    if (container) {
      container.scrollTop = anchor.scrollTop;
    }
    if (anchor.focusSelector) {
      const target = rootRef.current?.querySelector<HTMLElement>(anchor.focusSelector);
      if (target) {
        queueMicrotask(() => {
          if (target.isConnected) {
            target.focus({ preventScroll: true });
          }
        });
      }
    }
  }, [episodes, consumeReturnAnchor, series.tvdbId]);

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
    for (const list of map.values()) {
      list.sort((a, b) => a.episodeNumber - b.episodeNumber);
    }
    return map;
  }, [episodes]);

  // Ascending season tabs (1, 2, ...), with Specials (0) at the end.
  const seasonNums = useMemo(() => {
    const keys = [...bySeason.keys()];
    return keys.sort((a, b) => {
      if (a === 0) {
        return 1;
      }
      if (b === 0) {
        return -1;
      }
      return a - b;
    });
  }, [bySeason]);

  const defaultSeason = useMemo(() => {
    const positive = seasonNums.filter((n) => n > 0);
    return positive.length > 0 ? (positive[positive.length - 1] ?? null) : (seasonNums[0] ?? null);
  }, [seasonNums]);

  const activeSeason =
    selectedSeason !== null && bySeason.has(selectedSeason) ? selectedSeason : defaultSeason;

  const epStatusMap = useMemo(() => {
    const map = new Map<number, EpisodeRowStatus>();
    for (const e of episodes ?? []) {
      const av = qt.listing.episodes.get(e.id);
      const offers = av?.services ?? [];
      const upgrade = av?.upgrade ?? null;
      const baseTrail = getEpisodeTrailNode(e, cardMap, sentIds);
      const trail =
        baseTrail ?? (upgrade?.running ? <span className="status">Downloading</span> : null);
      const epRel = e.airDateUtc ? release(state, series.tvdbId, e.airDateUtc) : null;
      const isUpcoming = !aired(e) || upcoming(epRel);
      const kind: EpRowKind = trail
        ? 'busy'
        : upgrade
          ? 'up'
          : e.hasFile
            ? 'disk'
            : isUpcoming
              ? 'unaired'
              : 'miss';
      const selectable = managed && (kind === 'miss' || kind === 'up' || kind === 'disk');
      map.set(e.id, { kind, selectable, upgrade, offers, trail });
    }
    return map;
  }, [episodes, qt.listing, cardMap, sentIds, managed, state, series.tvdbId]);

  const epMap = useMemo(
    () => new Map<number, SeriesEpisode>((episodes ?? []).map((e) => [e.id, e])),
    [episodes],
  );

  // Prune any selected IDs that are no longer selectable.
  const activeSelected = useMemo(() => {
    const next = new Set<number>();
    for (const id of selectedIds) {
      if (epStatusMap.get(id)?.selectable) {
        next.add(id);
      }
    }
    return next;
  }, [selectedIds, epStatusMap]);

  const summaryCounts = useMemo(() => {
    let onDisk = 0;
    let missing = 0;
    let upgrades = 0;
    for (const ep of episodes ?? []) {
      if (ep.seasonNumber <= 0) {
        continue;
      }
      const st = epStatusMap.get(ep.id);
      if (ep.hasFile) {
        onDisk += 1;
      } else if (ep.monitored && st?.kind === 'miss') {
        missing += 1;
      }
      if (st?.kind === 'up') {
        upgrades += 1;
      }
    }
    return { onDisk, missing, upgrades };
  }, [episodes, epStatusMap]);

  const activeEpisodes = useMemo(
    () => (activeSeason !== null ? (bySeason.get(activeSeason) ?? []) : []),
    [activeSeason, bySeason],
  );

  const allIdleMissingIds = useMemo(
    () =>
      (episodes ?? [])
        .filter((e) => e.seasonNumber > 0 && e.monitored && epStatusMap.get(e.id)?.kind === 'miss')
        .map((e) => e.id),
    [episodes, epStatusMap],
  );

  const seasonMissingIds = useMemo(
    () =>
      activeEpisodes
        .filter((e) => e.monitored && epStatusMap.get(e.id)?.kind === 'miss')
        .map((e) => e.id),
    [activeEpisodes, epStatusMap],
  );

  const seasonUpgradeIds = useMemo(
    () => activeEpisodes.filter((e) => epStatusMap.get(e.id)?.kind === 'up').map((e) => e.id),
    [activeEpisodes, epStatusMap],
  );

  const allSeasonMissingSelected =
    seasonMissingIds.length > 0 && seasonMissingIds.every((id) => activeSelected.has(id));
  const allSeasonUpgradesSelected =
    seasonUpgradeIds.length > 0 && seasonUpgradeIds.every((id) => activeSelected.has(id));

  const toggleGroupSelection = (ids: readonly number[]) => {
    if (!ids.length) {
      return;
    }
    setSelectedIds((prev) => {
      const allOn = ids.every((id) => prev.has(id));
      const next = new Set(prev);
      for (const id of ids) {
        if (allOn) {
          next.delete(id);
        } else {
          next.add(id);
        }
      }
      return next;
    });
  };

  const toggleEpisodeSelection = (id: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  };

  const closeQuickPicker = useCallback(() => {
    setQuickPicker(null);
    const trigger = pickerTriggerRef.current;
    pickerTriggerRef.current = null;
    if (trigger?.isConnected) {
      queueMicrotask(() => {
        if (trigger.isConnected) {
          trigger.focus({ preventScroll: true });
        }
      });
    }
  }, []);

  useLayoutEffect(() => {
    const dialog = batchDialogRef.current;
    if (!dialog) {
      return undefined;
    }
    if (batchModal === 'closed') {
      unseatFrom(dialog);
      closeDialog(dialog);
      seat();
      return undefined;
    }
    openDialog(dialog);
    seat();
    const onCancel = (event: Event) => {
      event.preventDefault();
      setBatchModal('closed');
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      unseatFrom(dialog);
      closeDialog(dialog);
      seat();
    };
  }, [batchModal]);

  useLayoutEffect(() => {
    const dialog = pickerDialogRef.current;
    if (!dialog) {
      return undefined;
    }
    if (!quickPicker) {
      unseatFrom(dialog);
      closeDialog(dialog);
      seat();
      return undefined;
    }
    openDialog(dialog);
    seat();
    const onCancel = (event: Event) => {
      event.preventDefault();
      closeQuickPicker();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      unseatFrom(dialog);
      closeDialog(dialog);
      seat();
    };
  }, [quickPicker, closeQuickPicker]);

  const executeDownloadBatches = async (
    asks: Array<[number[], AskDownloadOptions]>,
    busyKey: string,
  ) => {
    setBusyAction(busyKey);
    setInlineError('');
    const queued: number[] = [];
    let refusal = '';
    for (const [ids, opts] of asks) {
      if (!ids.length) {
        continue;
      }
      const res = await ask(ids, opts);
      queued.push(...res.queued);
      refusal = res.refusal;
      if (refusal) {
        break;
      }
    }
    if (!mountedRef.current) {
      return;
    }
    setBusyAction(null);
    if (refusal) {
      setInlineError(refusal);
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
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const id of queued) {
          next.delete(id);
        }
        return next;
      });
      say(
        [`${plural(queued.length, 'episode', 'episodes')} queued`, refusal]
          .filter(Boolean)
          .join('. '),
        rootRef.current,
      );
    }
  };

  const reviewGroups = useMemo(() => {
    const missing: SeriesEpisode[] = [];
    const replaceOrUpgrade: Array<{ ep: SeriesEpisode; kind: 'up' | 'disk'; upgrade: UpgradeCandidate | null }> = [];
    for (const ep of episodes ?? []) {
      if (!activeSelected.has(ep.id)) {
        continue;
      }
      const st = epStatusMap.get(ep.id);
      if (!st || !st.selectable) {
        continue;
      }
      if (st.kind === 'miss') {
        missing.push(ep);
      } else if (st.kind === 'up' || st.kind === 'disk') {
        replaceOrUpgrade.push({ ep, kind: st.kind, upgrade: st.upgrade });
      }
    }
    return { missing, replaceOrUpgrade };
  }, [episodes, activeSelected, epStatusMap]);

  const handleConfirmBatch = async () => {
    const sel: Record<SelectableEpKind, number[]> = { miss: [], up: [], disk: [] };
    for (const ep of reviewGroups.missing) {
      sel.miss.push(ep.id);
    }
    const upgrades = new Map<number, UpgradeCandidate>();
    const diskFiles: Record<string, number> = {};
    const upFiles: Record<string, number> = {};
    for (const item of reviewGroups.replaceOrUpgrade) {
      const latest = epMap.get(item.ep.id);
      const latestSt = epStatusMap.get(item.ep.id);
      if (!latest || !latestSt?.selectable) {
        continue;
      }
      if (item.kind === 'up' && item.upgrade && sameUpgrade(item.upgrade, latestSt.upgrade)) {
        sel.up.push(item.ep.id);
        upgrades.set(item.ep.id, item.upgrade);
        const fid = item.upgrade.episodeFileId || latest.episodeFileId;
        if (fid) {
          upFiles[String(item.ep.id)] = fid;
        }
      } else {
        sel.disk.push(item.ep.id);
        if (latest.episodeFileId) {
          diskFiles[String(item.ep.id)] = latest.episodeFileId;
        }
      }
    }

    const upGroups = new Map<string | null, number[]>();
    for (const id of sel.up) {
      const up = upgrades.get(id);
      const key = up?.decision ? null : up?.service ?? '';
      const list = upGroups.get(key);
      if (list) {
        list.push(id);
      } else {
        upGroups.set(key, [id]);
      }
    }

    const asks: Array<[number[], AskDownloadOptions]> = [
      [sel.miss, { sonarr: where.sonarr, retry: Boolean(health) }],
      [sel.disk, { sonarr: where.sonarr, replace: true, files: () => diskFiles }],
      ...[...upGroups.entries()].map(
        ([service, ids]): [number[], AskDownloadOptions] => [
          ids,
          {
            sonarr: where.sonarr,
            replace: true,
            service: service ?? '',
            upgrade: service === null,
            files: (targetIds) => {
              const out: Record<string, number> = {};
              for (const id of targetIds) {
                const fid = upFiles[String(id)];
                if (fid) {
                  out[String(id)] = fid;
                }
              }
              return out;
            },
          },
        ],
      ),
    ];

    setBatchModal('closed');
    await executeDownloadBatches(asks, 'batch');
  };

  const buildEpisodeOffers = (ep: SeriesEpisode): ServiceOfferItem[] => {
    const st = epStatusMap.get(ep.id);
    const seasonAvail = qt.listing.seasons.get(ep.seasonNumber);
    const seen = new Set<string>();
    const items: ServiceOfferItem[] = [];
    const returnHash = `#/series/${String(series.tvdbId)}`;

    const pushOffer = (
      tag: string,
      qualityFact: string,
      changeNote: string,
      upgrade: UpgradeCandidate | null,
    ) => {
      if (!tag || seen.has(tag)) {
        return;
      }
      seen.add(tag);
      const needsSignIn = Boolean(state.authentication?.[tag]?.needs_user_action);
      const isUp =
        Boolean(upgrade) &&
        (!upgrade?.service || upgrade.service === tag || upgrade.display_service === tag);
      const kind: ServiceOfferActionKind = !ep.hasFile
        ? 'download'
        : isUp
          ? 'upgrade'
          : 'replace';
      const facts = [qualityFact, changeNote].filter(Boolean);
      items.push({
        key: `${String(ep.id)}-${tag}`,
        tag,
        facts,
        needsSignIn,
        signInHref: buildSignInHref(tag, returnHash),
        actionKind: kind,
        onAction: () => {
          setQuickPicker((prev) =>
            prev
              ? {
                  ...prev,
                  preview: {
                    tag,
                    serviceName: svc(tag),
                    kind,
                    targetQuality: qualityFact || svc(tag),
                    upgrade: isUp ? upgrade : null,
                  },
                }
              : prev,
          );
        },
      });
    };

    for (const offer of st?.offers ?? []) {
      const qText = qualitySummaryFromSample(offer.sample, offer.resolution);
      pushOffer(offer.service, qText, typeof offer.change === 'string' ? offer.change : '', st?.upgrade ?? null);
    }

    if (!items.length && u) {
      const configuredTags = [...new Set(uses(u))];
      for (const tag of configuredTags) {
        const sample = seasonAvail?.samples.get(tag);
        pushOffer(tag, qualitySummaryFromSample(sample), '', st?.upgrade ?? null);
      }
    }

    return items;
  };

  const handleUpgradeAction = (kind: 'check' | 'stop') => {
    const busyKey = kind === 'check' ? 'upcheck' : 'upstop';
    if (busyAction === busyKey) {
      return;
    }
    setBusyAction(busyKey);
    setInlineError('');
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
          setInlineError(msg);
          say(msg, rootRef.current);
        },
      )
      .finally(() => {
        if (mountedRef.current) {
          setBusyAction((cur) => (cur === busyKey ? null : cur));
        }
      });
  };

  const handleConfirmQuickPicker = async () => {
    if (!quickPicker?.preview) {
      return;
    }
    const { episode, preview } = quickPicker;
    const isReplace = episode.hasFile;
    if (preview.upgrade) {
      const latestEp = epMap.get(episode.id);
      const latestUp = qtRef.current.listing.episodes.get(episode.id)?.upgrade ?? null;
      if (
        !sameUpgrade(preview.upgrade, latestUp) ||
        Boolean(getEpisodeTrailNode(episode, cardMap, sentIds)) ||
        !latestEp?.hasFile ||
        latestEp.episodeFileId !== episode.episodeFileId
      ) {
        closeQuickPicker();
        say(`${code(episode)} changed. Review it again before replacing it.`, rootRef.current);
        return;
      }
    }
    const fid = preview.upgrade?.episodeFileId || episode.episodeFileId;
    const opts: AskDownloadOptions = {
      sonarr: where.sonarr,
      ...(isReplace ? { replace: true } : { retry: Boolean(health) }),
      ...(preview.upgrade?.decision ? { upgrade: true } : { service: preview.tag }),
      ...(isReplace && fid ? { files: () => ({ [String(episode.id)]: fid }) } : {}),
    };
    closeQuickPicker();
    await executeDownloadBatches([[[episode.id], opts]], `ep-${String(episode.id)}`);
  };

  const handleOpenEpisode = (
    event: SyntheticEvent<HTMLAnchorElement>,
    ep: SeriesEpisode,
  ) => {
    event.preventDefault();
    const scrollTop = document.querySelector<HTMLElement>('.scroll')?.scrollTop ?? 0;
    saveReturnAnchor(`/series/${String(series.tvdbId)}`, {
      scrollTop,
      focusSelector: `[data-ep-link="${String(ep.id)}"]`,
    });
    void navigate({
      to: '/series/$tvdb/episodes/$episodeId',
      params: { tvdb: String(series.tvdbId), episodeId: String(ep.id) },
    });
  };

  const handleBackClick = (event: SyntheticEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    goBackTo('/series');
  };

  const isHeld = held(state, series, u);
  const isUnmonitored = unmonitored(series);

  const serviceSummary = (() => {
    if (!managed || !u) {
      return 'Not set up';
    }
    if ((u.sources?.length ?? 0) > 1) {
      return effectiveOrder(state, u.sources ?? [], u.service_priority)
        .map((x) => svc(x.service))
        .join(', ');
    }
    return u.service ? svc(u.service) : 'Not set up';
  })();

  const positiveSeasonsCount =
    seasonNums.filter((n) => n > 0).length || series.seasonCount || 0;
  const totalEpisodesCount = episodes
    ? episodes.filter((e) => e.seasonNumber > 0).length
    : 0;

  const headerSummaryLine = [
    positiveSeasonsCount > 0 ? plural(positiveSeasonsCount, 'season', 'seasons') : '',
    episodes ? plural(totalEpisodesCount, 'episode', 'episodes') : '',
    serviceSummary,
  ]
    .filter(Boolean)
    .join(' · ');

  const configuredNumbering = u ? numbering(u, svc) : '';

  const scan = upgradesAll?.scan;
  const upgradeControl = (() => {
    if (!managed || !u) {
      return null;
    }
    if (
      scan?.running &&
      (scan.sonarr ?? '') === where.sonarr &&
      (scan.series === series.title || (oursCheckingUpgrades && !scan.series))
    ) {
      return (
        <>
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
        </>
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
        <a className="detail-pill good" href={`#/series/${String(series.tvdbId)}/episodes`}>
          {plural(count, 'Upgrade', 'Upgrades')}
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

  const sonarrUrl = sonarrPageUrl(state, series);
  const quickPickerDisk = quickPicker ? formatDiskPills(quickPicker.episode.file) : null;
  const quickPickerOffers = quickPicker ? buildEpisodeOffers(quickPicker.episode) : [];

  return (
    <div ref={rootRef} className="detail-page">
      <div className="detail-nav">
        <a className="back" href="#/series" onClick={handleBackClick}>
          <Icon name="back" />
          TV Shows
        </a>
      </div>

      <section className="detail-head series-head" aria-labelledby="view-h">
        <div className="detail-poster">
          {series.poster ? (
            <SafeImage src={series.poster} alt={`${series.title} poster`} />
          ) : (
            <div
              className="detail-poster-faux"
              data-hue={posterHue(series.tvdbId)}
              aria-hidden="true"
            >
              {titleInitials(series.title)}
            </div>
          )}
        </div>
        <div className="detail-head-body">
          <h1 id="view-h" tabIndex={-1}>
            {series.title}
          </h1>
          {headerSummaryLine ? <p className="detail-meta">{headerSummaryLine}</p> : null}
          <div className="detail-pills">
            {episodes ? (
              <>
                <span className="detail-pill">{`${String(summaryCounts.onDisk)} on disk`}</span>
                {summaryCounts.missing > 0 ? (
                  <span className="detail-pill warn">
                    {`${String(summaryCounts.missing)} missing`}
                  </span>
                ) : null}
              </>
            ) : null}
            {probeListingText ? (
              <span className="detail-pill" data-listing="">
                Service listing · {probeListingText}
              </span>
            ) : null}
            {managed && u ? (
              <button
                className="btn sm"
                type="button"
                data-check=""
                disabled={busyAction === 'check'}
                aria-busy={busyAction === 'check' ? 'true' : undefined}
                aria-label={busyAction === 'check' ? 'Checking' : undefined}
                onClick={() => {
                  executeProbeCheck(true);
                }}
              >
                {busyAction === 'check' ? <span className="spin" /> : 'Check Episodes'}
              </button>
            ) : null}
            {upgradeControl}
            {managed && u ? (
              <button
                className="btn sm"
                type="button"
                data-ser-settings=""
                onClick={() => {
                  setSettingsOpen(true);
                }}
              >
                Series Settings
              </button>
            ) : null}
          </div>
        </div>
      </section>

      {health ? (
        <div className="group d24-mb-14">
          <div className="banner">
            <Glyph tone="bad" large icon="bang" />
            <div>
              <div className="t">{`Last ${String(health.failing)} Downloads Failed`}</div>
              <div className="s">{health.cause ?? ''}</div>
            </div>
            {managed && allIdleMissingIds.length > 0 ? (
              <button
                className="btn sm primary"
                type="button"
                data-retry-all=""
                disabled={busyAction === 'retry'}
                aria-busy={busyAction === 'retry' ? 'true' : undefined}
                aria-label={busyAction === 'retry' ? 'Retrying' : undefined}
                onClick={() => {
                  void executeDownloadBatches(
                    [[allIdleMissingIds, { sonarr: where.sonarr, retry: true }]],
                    'retry',
                  );
                }}
              >
                {busyAction === 'retry' ? <span className="spin" /> : 'Retry'}
              </button>
            ) : (
              <span />
            )}
          </div>
        </div>
      ) : null}

      {isUnmonitored ? (
        <div className="group d24-mb-14">
          <div className="banner">
            <Glyph tone="neutral" large icon="pause" />
            <div>
              <div className="t">Not Monitored in Sonarr</div>
              <div className="s">
                No episode of it downloads by itself until Sonarr monitors it.
              </div>
            </div>
            {sonarrUrl ? (
              <a className="btn sm" href={sonarrUrl} target="_blank" rel="noreferrer">
                Open in Sonarr
              </a>
            ) : (
              <span />
            )}
          </div>
        </div>
      ) : null}

      <div
        id="wrap31"
        className={isHeld ? 'match-banner warn' : 'match-banner'}
        data-match-banner=""
      >
        <div className="match-banner-copy">
          {isHeld ? (
            <>
              <b>New episodes held</b>
              <small>
                {`Sonarr changed from ${orderName(series, u?.sonarr_order)} to ${orderName(series, series.order)}.`}
              </small>
            </>
          ) : !managed ? (
            <>
              <strong>Set up service</strong>
              <small>Match this series to a streaming service to download episodes.</small>
            </>
          ) : (
            <>
              <strong>Numbering confirmed</strong>
              <small>
                {configuredNumbering || `${serviceSummary} · New episodes can download automatically.`}
              </small>
            </>
          )}
        </div>
        <button
          ref={matchTriggerRef}
          className={isHeld || !managed ? 'btn sm primary' : 'btn sm'}
          type="button"
          data-open-match=""
          onClick={() => {
            setMatchOpen(true);
          }}
        >
          {isHeld ? 'Check numbering' : !managed ? 'Set up service' : 'Series setup'}
        </button>
      </div>

      {inlineError ? (
        <p className="fnote bad d24-mb-12" role="alert">
          <Icon name="alert" />
          {inlineError}
        </p>
      ) : null}

      <section id="episodes" aria-label="Episodes">
        {episodesError ? (
          <div className="group">
            <div className="inline-err">
              <Icon name="alert" />
              <span>{episodesError}</span>
            </div>
            <button
              className="cell go"
              type="button"
              onClick={() => {
                setEpisodesError('');
                fetchEpisodes();
              }}
            >
              Try Again
            </button>
          </div>
        ) : !episodes ? (
          <Skeleton rows={4} />
        ) : seasonNums.length === 0 ? (
          <p className="quiet">No Episodes in Sonarr</p>
        ) : (
          <>
            <div className="season-tabs" role="group" aria-label="Seasons">
              {seasonNums.map((sn) => (
                <button
                  key={sn}
                  className="season-tab"
                  type="button"
                  data-season-tab={sn}
                  aria-pressed={activeSeason === sn}
                  onClick={() => {
                    setSelectedSeason(sn);
                  }}
                >
                  {sn > 0 ? `Season ${String(sn)}` : 'Specials'}
                </button>
              ))}
            </div>

            {managed ? (
              <div className="batch-bar" role="toolbar" aria-label="Episode selection">
                <button
                  className="batch-btn"
                  type="button"
                  data-batch-missing=""
                  aria-pressed={allSeasonMissingSelected}
                  disabled={seasonMissingIds.length === 0}
                  onClick={() => {
                    toggleGroupSelection(seasonMissingIds);
                  }}
                >
                  {`Missing (${String(seasonMissingIds.length)})`}
                </button>
                <button
                  className="batch-btn"
                  type="button"
                  data-batch-upgrades=""
                  aria-pressed={allSeasonUpgradesSelected}
                  disabled={seasonUpgradeIds.length === 0}
                  onClick={() => {
                    toggleGroupSelection(seasonUpgradeIds);
                  }}
                >
                  {`Upgrades (${String(seasonUpgradeIds.length)})`}
                </button>
                <button
                  className="batch-btn"
                  type="button"
                  data-batch-all-seasons=""
                  onClick={() => {
                    setBatchModal('all-seasons');
                  }}
                >
                  All seasons
                </button>
                <button
                  className="batch-review"
                  type="button"
                  data-batch-review=""
                  disabled={activeSelected.size === 0 || busyAction === 'batch'}
                  aria-busy={busyAction === 'batch' ? 'true' : undefined}
                  onClick={() => {
                    setBatchModal('review');
                  }}
                >
                  {busyAction === 'batch'
                    ? 'Starting…'
                    : `Review (${String(activeSelected.size)})`}
                </button>
              </div>
            ) : null}

            <div className="ep-card" role="list">
              {activeEpisodes.map((ep) => {
                const st = epStatusMap.get(ep.id);
                const checked = activeSelected.has(ep.id);
                const epDisk = formatDiskPills(ep.file);
                const epRel = ep.airDateUtc ? release(state, series.tvdbId, ep.airDateUtc) : null;
                const canPick = managed && st?.selectable;

                return (
                  <div
                    key={ep.id}
                    className={`ep-row${checked ? ' checked' : ''}${st?.kind === 'unaired' ? ' unaired' : ''}`}
                    role="listitem"
                    data-episode-row={ep.id}
                  >
                    {managed ? (
                      <span className="ep-mark">
                        {st?.selectable ? (
                          <input
                            type="checkbox"
                            aria-label={`Select ${code(ep)} ${ep.title}`}
                            checked={checked}
                            onChange={() => {
                              toggleEpisodeSelection(ep.id);
                            }}
                          />
                        ) : null}
                      </span>
                    ) : null}

                    <a
                      className="ep-name"
                      href={`#/series/${String(series.tvdbId)}/episodes/${String(ep.id)}`}
                      data-ep-link={ep.id}
                      onClick={(event) => {
                        handleOpenEpisode(event, ep);
                      }}
                    >
                      <span className="ep-num">{code(ep)}</span>
                      <span className="ep-name-title">{ep.title}</span>
                    </a>

                    <span className="ep-state">
                      {st?.trail ? (
                        st.trail
                      ) : st?.kind === 'up' && st.upgrade ? (
                        <>
                          <span className="good">Upgrade</span>
                          <small>
                            {st.offers.find(
                              (o) => o.service === (st.upgrade?.service || u?.service),
                            )?.change ||
                              qualityName(st.upgrade.better) ||
                              (u ? upgradeLabel(st.upgrade, u, ep, svc) : '')}
                          </small>
                        </>
                      ) : ep.hasFile ? (
                        <>
                          <span>{epDisk.video || 'On disk'}</span>
                          {epDisk.audio ? <small>{epDisk.audio}</small> : null}
                        </>
                      ) : st?.kind === 'miss' ? (
                        <span className="warn">Missing</span>
                      ) : (
                        <small>{epRel ? later(epRel) : 'TBA'}</small>
                      )}
                    </span>

                    {canPick ? (
                      <button
                        className="ep-pick"
                        type="button"
                        data-ep-pick={ep.id}
                        aria-label={`Download options for ${code(ep)} ${ep.title}`}
                        onClick={(event) => {
                          pickerTriggerRef.current = event.currentTarget;
                          setQuickPicker({ episode: ep, preview: null });
                        }}
                      >
                        <Icon name="down" />
                      </button>
                    ) : null}
                  </div>
                );
              })}
            </div>
          </>
        )}
      </section>

      {/* Batch All-Seasons / Review Dialog */}
      <dialog
        ref={batchDialogRef}
        className="detail-dialog"
        aria-labelledby="batch-dialog-title"
        onClick={(event) => {
          if (event.target === batchDialogRef.current) {
            setBatchModal('closed');
          }
        }}
      >
        {batchModal === 'all-seasons' ? (
          <>
            <header>
              <div>
                <h2 id="batch-dialog-title">Select episodes</h2>
                <span className="detail-dialog-sub">
                  {`${String(activeSelected.size)} selected across all seasons`}
                </span>
              </div>
              <button
                className="btn sm"
                type="button"
                onClick={() => {
                  setBatchModal('closed');
                }}
              >
                Close
              </button>
            </header>
            <div className="detail-dialog-scroll">
              {seasonNums.map((sn) => {
                const eligible = (bySeason.get(sn) ?? []).filter(
                  (e) => epStatusMap.get(e.id)?.selectable,
                );
                if (!eligible.length) {
                  return null;
                }
                return (
                  <div key={sn}>
                    <h3>{sn > 0 ? `Season ${String(sn)}` : 'Specials'}</h3>
                    {eligible.map((ep) => {
                      const st = epStatusMap.get(ep.id);
                      const statusText =
                        st?.kind === 'miss'
                          ? 'Missing'
                          : st?.kind === 'up' && st.upgrade
                            ? `Upgrade · ${qualityName(st.upgrade.better)}`
                            : formatDiskPills(ep.file).summary || 'On disk';
                      return (
                        <label className="checkrow" key={ep.id}>
                          <input
                            type="checkbox"
                            checked={activeSelected.has(ep.id)}
                            onChange={() => {
                              toggleEpisodeSelection(ep.id);
                            }}
                          />
                          <span className="checkrow-copy">
                            <strong>{`${code(ep)} · ${ep.title}`}</strong>
                            <small>{statusText}</small>
                          </span>
                        </label>
                      );
                    })}
                  </div>
                );
              })}
            </div>
            <div className="detail-dialog-footer split">
              <button
                className="btn sm"
                type="button"
                onClick={() => {
                  setBatchModal('closed');
                }}
              >
                Done
              </button>
              <button
                className="btn sm primary"
                type="button"
                disabled={activeSelected.size === 0}
                onClick={() => {
                  setBatchModal('review');
                }}
              >
                {`Review (${String(activeSelected.size)})`}
              </button>
            </div>
          </>
        ) : batchModal === 'review' ? (
          <>
            <header>
              <div>
                <h2 id="batch-dialog-title">Review downloads</h2>
                <span className="detail-dialog-sub">
                  {plural(activeSelected.size, 'episode', 'episodes')} selected
                </span>
              </div>
              <button
                className="btn sm"
                type="button"
                onClick={() => {
                  setBatchModal('closed');
                }}
              >
                Close
              </button>
            </header>
            <div className="detail-dialog-scroll">
              {reviewGroups.missing.length > 0 ? (
                <div>
                  <h3>Download missing</h3>
                  {reviewGroups.missing.map((ep) => (
                    <div className="checkrow" key={ep.id}>
                      <span className="checkrow-copy">
                        <strong>{`${code(ep)} · ${ep.title}`}</strong>
                        <small>{serviceSummary}</small>
                      </span>
                      <button
                        className="checkrow-remove"
                        type="button"
                        onClick={() => {
                          toggleEpisodeSelection(ep.id);
                        }}
                      >
                        Remove
                      </button>
                    </div>
                  ))}
                </div>
              ) : null}

              {reviewGroups.replaceOrUpgrade.length > 0 ? (
                <div>
                  <h3>Replace / Upgrade</h3>
                  {reviewGroups.replaceOrUpgrade.map(({ ep, upgrade }) => {
                    const disk = formatDiskPills(ep.file).summary || 'On disk';
                    const target = upgrade
                      ? qualityName(upgrade.better) || (u ? upgradeLabel(upgrade, u, ep, svc) : '')
                      : serviceSummary;
                    return (
                      <div className="checkrow" key={ep.id}>
                        <span className="checkrow-copy">
                          <strong>{`${code(ep)} · ${ep.title}`}</strong>
                          <small>{`${disk} → ${target}`}</small>
                        </span>
                        <button
                          className="checkrow-remove"
                          type="button"
                          onClick={() => {
                            toggleEpisodeSelection(ep.id);
                          }}
                        >
                          Remove
                        </button>
                      </div>
                    );
                  })}
                </div>
              ) : null}

              {activeSelected.size === 0 ? (
                <p className="quiet d24-mt-12">
                  No episodes selected.
                </p>
              ) : null}
            </div>
            <div className="detail-dialog-footer split">
              <button
                className="btn sm"
                type="button"
                onClick={() => {
                  setBatchModal('all-seasons');
                }}
              >
                Edit selection
              </button>
              <button
                className="btn sm primary"
                type="button"
                data-batch-confirm=""
                disabled={activeSelected.size === 0}
                onClick={() => {
                  void handleConfirmBatch();
                }}
              >
                {`Start ${plural(activeSelected.size, 'download', 'downloads')}`}
              </button>
            </div>
          </>
        ) : null}
      </dialog>

      {/* Episode Quick Picker Dialog (reuses ServiceOfferList variant="list") */}
      <dialog
        ref={pickerDialogRef}
        className="detail-dialog"
        aria-labelledby="quick-picker-title"
        onClick={(event) => {
          if (event.target === pickerDialogRef.current) {
            closeQuickPicker();
          }
        }}
      >
        {quickPicker ? (
          quickPicker.preview ? (
            <>
              <header>
                <div>
                  <h2 id="quick-picker-title">
                    {`${offerActionLabel(quickPicker.preview.kind)} preview`}
                  </h2>
                  <span className="detail-dialog-sub">{quickPicker.preview.serviceName}</span>
                </div>
                <button className="btn sm" type="button" onClick={closeQuickPicker}>
                  Close
                </button>
              </header>
              <div className="detail-dialog-body">
                <strong>{series.title}</strong>
                <span>{`${code(quickPicker.episode)} · ${quickPicker.episode.title}`}</span>
                <p>
                  {quickPicker.preview.upgrade
                    ? upgradeDescription(quickPicker.preview.upgrade, svc, u?.service ?? '')
                    : quickPicker.episode.hasFile
                      ? `Replace ${quickPickerDisk?.summary || 'file on disk'} with ${quickPicker.preview.targetQuality}`
                      : `Download ${quickPicker.preview.targetQuality}`}
                </p>
              </div>
              <div className="detail-dialog-footer">
                <button
                  className="btn sm"
                  type="button"
                  onClick={() => {
                    setQuickPicker((prev) => (prev ? { ...prev, preview: null } : prev));
                  }}
                >
                  Back
                </button>
                <button
                  className="btn sm primary"
                  type="button"
                  data-quick-confirm=""
                  onClick={() => {
                    void handleConfirmQuickPicker();
                  }}
                >
                  {offerActionLabel(quickPicker.preview.kind)}
                </button>
              </div>
            </>
          ) : (
            <>
              <header>
                <div>
                  <h2 id="quick-picker-title">{series.title}</h2>
                  <span className="detail-dialog-sub">
                    {`${code(quickPicker.episode)} · ${quickPicker.episode.title}`}
                  </span>
                  <span className="detail-dialog-sub">
                    {quickPicker.episode.hasFile
                      ? `On disk${quickPickerDisk?.summary ? ` · ${quickPickerDisk.summary}` : ''}`
                      : 'Missing'}
                  </span>
                </div>
                <button className="btn sm" type="button" onClick={closeQuickPicker}>
                  Close
                </button>
              </header>
              <ServiceOfferList
                items={quickPickerOffers}
                variant="list"
                resolveServiceName={svc}
                emptyMessage="No configured service options available."
              />
            </>
          )
        ) : null}
      </dialog>

      <SeriesMatchPanel
        open={matchOpen}
        state={state}
        series={series}
        config={u}
        episodes={episodes}
        triggerRef={matchTriggerRef}
        onClose={() => {
          setMatchOpen(false);
          onMatchClose?.();
        }}
        onSavedForRecheck={onSavedForRecheck}
        onConfigUpdated={onConfigUpdated}
        onStoppedManaging={() => {
          void navigate({ to: '/series' });
        }}
      />

      {u ? (
        <SeriesSettingsSheet
          open={settingsOpen}
          series={series}
          config={u}
          onClose={() => {
            setSettingsOpen(false);
          }}
          onSaved={onConfigUpdated}
        />
      ) : null}
      {reviewSheet}
    </div>
  );
}
