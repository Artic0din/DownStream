import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  AvailabilityLine,
  EmptyState,
  Icon,
  SeasonPills,
  ServiceLogos,
  day,
  plural,
  say,
  useConfirm,
  type EpisodeOffer,
  type UpgradeCandidate,
} from '../../ui/index';
import { OnDiskMeta, getEpisodeTrailNode } from './SeriesHero';
import { TrackPickerSheet } from './TrackPickerSheet';
import {
  aired,
  code,
  episodesPath,
  formatEpisodeSpans,
  home,
  later,
  parseRangeExpr,
  release,
  replaceNote,
  sameUpgrade,
  upgradeLabel,
} from './seriesHelpers';
import type {
  AppStateData,
  MergedRunCard,
  SeriesConfigEntry,
  SeriesEpisode,
  SeriesItem,
  TrackPlan,
  UpgradesAllResponse,
  UpgradesSeriesResponse,
} from './types';
import { useDownloadAsk, type AskDownloadOptions } from './useDownloadAsk';
import { useLiveMergedRuns } from './useLiveMergedRuns';
import { useQualityTracker } from './useQualityTracker';

type EpKind = 'busy' | 'up' | 'disk' | 'unaired' | 'miss';
type SelectableKind = 'miss' | 'disk' | 'up';
type EpStatusFilter = 'all' | 'miss' | 'disk' | 'up' | 'avail';

const VERBS: Record<SelectableKind, readonly [string, string]> = {
  miss: ['Download', 'Downloads'],
  disk: ['Replace', 'Replaces the file on disk of'],
  up: ['Upgrade', 'Upgrades the file on disk of'],
};

const EP_FILTERS: readonly [EpStatusFilter, string][] = [
  ['all', 'All'],
  ['miss', 'Missing'],
  ['disk', 'On Disk'],
  ['up', 'Upgrades'],
  ['avail', 'Available'],
];

interface EpisodeRowInfo {
  trail: ReactNode;
  upgrade: UpgradeCandidate | null;
  kind: EpKind;
  selectable: boolean;
  services: EpisodeOffer[];
  available: boolean;
}

export interface SeriesEpisodesViewProps {
  state: AppStateData;
  series: SeriesItem;
  config: SeriesConfigEntry;
}

export function SeriesEpisodesView({ state, series, config: u }: SeriesEpisodesViewProps) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const confirm = useConfirm();
  const { ask, reviewSheet } = useDownloadAsk();
  const allLiveCards = useLiveMergedRuns();

  const where = useMemo(() => home(state, series), [state, series]);

  const [episodes, setEpisodes] = useState<SeriesEpisode[] | null>(null);
  const [loadError, setLoadError] = useState('');
  const [sentIds, setSentIds] = useState<Set<number>>(() => new Set());
  const [selected, setSelected] = useState<Set<number>>(() => new Set());
  const [collapsed, setCollapsed] = useState<Set<number>>(() => new Set());
  const [statusFilter, setStatusFilter] = useState<EpStatusFilter>('all');
  const [query, setQuery] = useState('');
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState('');
  const [tracksOpen, setTracksOpen] = useState(false);
  const [tracksEps, setTracksEps] = useState<SeriesEpisode[]>([]);

  const mountedRef = useRef(true);
  const episodesSeqRef = useRef(0);
  const upgradesSeqRef = useRef(0);
  const upgradesTimerRef = useRef(0);
  const upgradesRunningRef = useRef(false);
  const prevCardsRef = useRef<MergedRunCard[]>([]);
  const lastClickedIdRef = useRef<number | null>(null);
  const shiftHeldRef = useRef(false);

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
    probeIfMissing: true,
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

  const epUrl = episodesPath(state, series);
  const fetchEpisodes = useCallback(() => {
    const mine = ++episodesSeqRef.current;
    void runtime.http.request<SeriesEpisode[]>(epUrl).then(
      (answer) => {
        if (!mountedRef.current || mine !== episodesSeqRef.current) {
          return;
        }
        setLoadError('');
        setEpisodes(answer);
      },
      (caught: unknown) => {
        if (!mountedRef.current || mine !== episodesSeqRef.current) {
          return;
        }
        setLoadError(caught instanceof Error ? caught.message : String(caught));
      },
    );
  }, [runtime, epUrl]);

  const retryEpisodes = () => {
    setLoadError('');
    fetchEpisodes();
  };

  const loadUpgrades = useCallback(() => {
    const run = () => {
      const mine = ++upgradesSeqRef.current;
      window.clearTimeout(upgradesTimerRef.current);
      const q = where.sonarr ? `sonarr=${encodeURIComponent(where.sonarr)}` : '';
      const allUrl = `/api/upgrades${q ? `?${q}` : ''}`;
      const oneUrl = `/api/upgrades?tvdb=${String(series.tvdbId)}${q ? `&${q}` : ''}`;

      void runtime.http
        .request<UpgradesAllResponse>(allUrl)
        .then((whole) =>
          runtime.http.request<UpgradesSeriesResponse>(oneUrl).then((answer) => {
            if (!mountedRef.current || mine !== upgradesSeqRef.current) {
              return;
            }
            qtRef.current.setUpgrades(answer.items);
            upgradesRunningRef.current = Boolean(whole.scan.running);
            if (whole.scan.running) {
              upgradesTimerRef.current = window.setTimeout(run, 1500);
            }
          }),
        )
        .catch(() => {
          if (mountedRef.current && mine === upgradesSeqRef.current && upgradesRunningRef.current) {
            upgradesTimerRef.current = window.setTimeout(run, 1500);
          }
        });
    };
    run();
  }, [runtime, series.tvdbId, where.sonarr]);

  useEffect(() => {
    void qtRef.current
      .readMainListing()
      .catch(() => null)
      .then((p) => {
        if (mountedRef.current) {
          qtRef.current.onProbeLoaded(p);
        }
      });
    fetchEpisodes();
    loadUpgrades();
  }, [fetchEpisodes, loadUpgrades]);

  useEffect(() => {
    const prev = prevCardsRef.current;
    prevCardsRef.current = seriesCards;
    const idsNow = new Set(seriesCards.map((c) => c.id));
    const ended = prev.some((o) => !o.waiting && !idsNow.has(o.id));
    if (ended) {
      fetchEpisodes();
      loadUpgrades();
    }
  }, [seriesCards, fetchEpisodes, loadUpgrades]);

  const epMap = useMemo(
    () => new Map<number, SeriesEpisode>((episodes ?? []).map((e) => [e.id, e])),
    [episodes],
  );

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

  const infos = useMemo(() => {
    const map = new Map<number, EpisodeRowInfo>();
    for (const e of episodes ?? []) {
      const av = qt.listing.episodes.get(e.id);
      const services = av?.services ?? [];
      const upgrade = av?.upgrade ?? null;
      const baseTrail = getEpisodeTrailNode(e, cardMap, sentIds);
      const trailNode =
        baseTrail ?? (upgrade?.running ? <span className="status">Downloading</span> : null);
      const kind: EpKind = trailNode
        ? 'busy'
        : upgrade
          ? 'up'
          : e.hasFile
            ? 'disk'
            : !aired(e)
              ? 'unaired'
              : 'miss';
      const selectable = kind === 'miss' || kind === 'disk' || kind === 'up';
      map.set(e.id, {
        trail: trailNode,
        upgrade,
        kind,
        selectable,
        services,
        available: services.length > 0,
      });
    }
    return map;
  }, [episodes, qt.listing, cardMap, sentIds]);

  const infosRef = useRef(infos);
  const epMapRef = useRef(epMap);
  useEffect(() => {
    infosRef.current = infos;
    epMapRef.current = epMap;
  }, [infos, epMap]);

  // Effective selection prunes episodes that became non-selectable (e.g. queued/busy).
  const activeSelected = useMemo(() => {
    const next = new Set<number>();
    for (const id of selected) {
      if (infos.get(id)?.selectable) {
        next.add(id);
      }
    }
    return next;
  }, [selected, infos]);

  const matchesStatus = useCallback(
    (e: SeriesEpisode, info: EpisodeRowInfo | undefined): boolean => {
      if (!info) {
        return false;
      }
      if (statusFilter === 'all') {
        return true;
      }
      if (statusFilter === 'miss') {
        return info.kind === 'miss';
      }
      if (statusFilter === 'disk') {
        return e.hasFile;
      }
      if (statusFilter === 'up') {
        return info.kind === 'up';
      }
      return info.available;
    },
    [statusFilter],
  );

  const currentRange = useMemo(() => {
    const selectableInStatus = (episodes ?? []).filter((e) => {
      const info = infos.get(e.id);
      return Boolean(info?.selectable && matchesStatus(e, info));
    });
    return parseRangeExpr(query, selectableInStatus);
  }, [episodes, infos, matchesStatus, query]);

  const hasRange = currentRange !== null;

  const matchesText = useCallback(
    (e: SeriesEpisode): boolean => {
      const q = query.trim().toLocaleLowerCase();
      if (!q || hasRange) {
        return true;
      }
      return [
        e.title,
        code(e),
        e.combined ?? '',
        e.seasonNumber ? `Season ${String(e.seasonNumber)}` : 'Specials',
      ].some((v) => v.toLocaleLowerCase().includes(q));
    },
    [query, hasRange],
  );

  const filterCounts = useMemo(() => {
    const counts = { all: episodes?.length ?? 0, miss: 0, disk: 0, up: 0, avail: 0 };
    for (const e of episodes ?? []) {
      const info = infos.get(e.id);
      if (!info) {
        continue;
      }
      if (info.kind === 'miss') {
        counts.miss += 1;
      }
      if (e.hasFile) {
        counts.disk += 1;
      }
      if (info.kind === 'up') {
        counts.up += 1;
      }
      if (info.available) {
        counts.avail += 1;
      }
    }
    return counts;
  }, [episodes, infos]);

  const seasonViewData = useMemo(() => {
    return seasonNums.map((sn) => {
      const list = bySeason.get(sn) ?? [];
      const visibleIds = new Set<number>();
      const selectableIds: number[] = [];
      const missIds: number[] = [];
      const upIds: number[] = [];
      for (const e of list) {
        const info = infos.get(e.id);
        if (matchesStatus(e, info) && matchesText(e)) {
          visibleIds.add(e.id);
          if (info?.selectable) {
            selectableIds.push(e.id);
            if (info.kind === 'miss') {
              missIds.push(e.id);
            } else if (info.kind === 'up') {
              upIds.push(e.id);
            }
          }
        }
      }
      return {
        season: sn,
        label: sn ? `Season ${String(sn)}` : 'Specials',
        list,
        visibleIds,
        selectableIds,
        missIds,
        upIds,
      };
    });
  }, [seasonNums, bySeason, infos, matchesStatus, matchesText]);

  const totalShown = seasonViewData.reduce((acc, s) => acc + s.visibleIds.size, 0);

  const visibleSelectableIds = useMemo(() => {
    const ids: number[] = [];
    for (const sec of seasonViewData) {
      if (sec.visibleIds.size === 0 || collapsed.has(sec.season)) {
        continue;
      }
      ids.push(...sec.selectableIds);
    }
    return ids;
  }, [seasonViewData, collapsed]);

  const pickedEpisodes = useMemo(
    () => (episodes ?? []).filter((e) => activeSelected.has(e.id)),
    [episodes, activeSelected],
  );
  const pickedCount = pickedEpisodes.length;
  const spanText = useMemo(() => formatEpisodeSpans(pickedEpisodes), [pickedEpisodes]);

  const idsOfKind = useCallback(
    (k: SelectableKind): number[] =>
      (episodes ?? [])
        .filter((e) => activeSelected.has(e.id) && infos.get(e.id)?.kind === k)
        .map((e) => e.id),
    [episodes, activeSelected, infos],
  );

  const selectionVerb = useMemo(() => {
    const kinds = (Object.keys(VERBS) as SelectableKind[]).filter(
      (k) => idsOfKind(k).length > 0,
    );
    if (kinds.length > 1) {
      return 'Review';
    }
    const single = kinds[0];
    return single ? VERBS[single][0] : 'Download';
  }, [idsOfKind]);

  const shownSeasonNums = seasonViewData
    .filter((s) => s.visibleIds.size > 0)
    .map((s) => s.season);
  const allShownFolded =
    shownSeasonNums.length > 0 && shownSeasonNums.every((n) => collapsed.has(n));
  const allVisibleSelected =
    visibleSelectableIds.length > 0 && visibleSelectableIds.every((id) => activeSelected.has(id));

  const applyRange = () => {
    if (!currentRange || !currentRange.size) {
      return;
    }
    setSelected(new Set(currentRange));
    setQuery('');
    say(`${String(currentRange.size)} selected`);
  };

  const confirmSelection = async (
    sel: Record<SelectableKind, number[]>,
    manual = false,
  ): Promise<{
    up: Record<string, number>;
    disk: Record<string, number>;
    groups: Map<string | null, number[]>;
  } | null> => {
    const picked = (Object.entries(sel) as Array<[SelectableKind, number[]]>).filter(
      ([, ids]) => ids.length > 0,
    );
    const total = picked.reduce((acc, [, ids]) => acc + ids.length, 0);
    const kList = picked.map(([k]) => k);
    const v =
      kList.length > 1 ? 'Review' : kList[0] ? VERBS[kList[0]][0] : 'Download';

    const snapshot = epMapRef.current;
    const diskEps = sel.disk
      .map((id) => snapshot.get(id))
      .filter((e): e is SeriesEpisode => Boolean(e));
    const upgrades = new Map<number, UpgradeCandidate>();
    for (const id of sel.up) {
      const up = qtRef.current.listing.episodes.get(id)?.upgrade;
      if (!up) {
        return null;
      }
      upgrades.set(id, up);
    }
    if (picked.some(([, ids]) => ids.some((id) => !snapshot.has(id)))) {
      return null;
    }

    const note = manual
      ? ''
      : replaceNote(qtRef.current.listing, diskEps, svc) +
        sel.up
          .map((id) => {
            const ep = snapshot.get(id);
            const up = upgrades.get(id);
            return ep && up ? `\n${code(ep)} · ${upgradeLabel(up, u, ep, svc)}` : '';
          })
          .join('');
    const text =
      picked
        .map(
          ([k, ids]) =>
            `${VERBS[k][1]} ${ids
              .map((id) => snapshot.get(id))
              .filter((e): e is SeriesEpisode => Boolean(e))
              .map((e) => `${code(e)} ${e.title}`)
              .join(', ')}.`,
        )
        .join('\n') + note;

    const upFiles: Record<string, number> = {};
    for (const id of sel.up) {
      const fid = upgrades.get(id)?.episodeFileId || snapshot.get(id)?.episodeFileId;
      if (fid) {
        upFiles[String(id)] = fid;
      }
    }
    const diskSet = new Set(sel.disk);
    const diskFiles: Record<string, number> = {};
    for (const e of episodes ?? []) {
      if (e.episodeFileId && diskSet.has(e.id)) {
        diskFiles[String(e.id)] = e.episodeFileId;
      }
    }

    const w = v === 'Review' ? 'Download' : v;
    if (v !== 'Download') {
      const accepted = await confirm({
        title: `${w} ${plural(total, 'Episode', 'Episodes')}?`,
        action: w,
        text,
        danger: true,
      });
      if (!accepted || !mountedRef.current) {
        return null;
      }
    }

    for (const [id, offer] of upgrades) {
      const ep = epMapRef.current.get(id);
      const info = ep ? infosRef.current.get(ep.id) : undefined;
      if (
        info?.kind !== 'up' ||
        !sameUpgrade(offer, info.upgrade) ||
        snapshot.get(id)?.episodeFileId !== ep?.episodeFileId
      ) {
        say('Episodes changed. Review your selection before replacing files.');
        return null;
      }
    }

    const groups = new Map<string | null, number[]>();
    for (const id of sel.up) {
      const up = upgrades.get(id);
      const key = up?.decision ? null : up?.service ?? '';
      const list = groups.get(key);
      if (list) {
        list.push(id);
      } else {
        groups.set(key, [id]);
      }
    }
    return { up: upFiles, disk: diskFiles, groups };
  };

  const executeDownloadBatches = async (asks: Array<[number[], AskDownloadOptions]>) => {
    setDownloading(true);
    setDownloadError('');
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
    setDownloading(false);
    if (refusal) {
      setDownloadError(refusal);
      say(refusal);
    }
    if (queued.length) {
      setSentIds((prev) => {
        const next = new Set(prev);
        for (const id of queued) {
          next.add(id);
        }
        return next;
      });
      setSelected((prev) => {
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
      );
    }
  };

  const handleDownloadSelected = async () => {
    const sel: Record<SelectableKind, number[]> = {
      miss: idsOfKind('miss'),
      disk: idsOfKind('disk'),
      up: idsOfKind('up'),
    };
    const files = await confirmSelection(sel);
    if (!files || !mountedRef.current) {
      return;
    }
    const upAsks: Array<[number[], AskDownloadOptions]> = [...files.groups.entries()].map(
      ([service, ids]) => [
        ids,
        {
          sonarr: where.sonarr,
          replace: true,
          service: service ?? '',
          upgrade: service === null,
          files: (selectedIds) => {
            const out: Record<string, number> = {};
            for (const id of selectedIds) {
              const fid = files.up[String(id)];
              if (fid) {
                out[String(id)] = fid;
              }
            }
            return out;
          },
        },
      ],
    );
    await executeDownloadBatches([
      [sel.miss, { sonarr: where.sonarr }],
      [sel.disk, { sonarr: where.sonarr, replace: true, files: () => files.disk }],
      ...upAsks,
    ]);
  };

  const handleConfirmTracks = async (plans: TrackPlan[]) => {
    const allIds = plans.flatMap((p) => p.episodeIds);
    const sel: Record<SelectableKind, number[]> = { miss: [], disk: [], up: [] };
    for (const id of allIds) {
      const ep = epMapRef.current.get(id);
      if (!ep) {
        continue;
      }
      const k = infosRef.current.get(ep.id)?.kind;
      if (k === 'miss' || k === 'disk' || k === 'up') {
        sel[k].push(id);
      }
    }
    const files = await confirmSelection(sel, true);
    if (!files || !mountedRef.current) {
      return;
    }
    const fileMap: Record<string, number> = { ...files.disk, ...files.up };
    const missSet = new Set(sel.miss);
    const repSet = new Set([...sel.disk, ...sel.up]);
    const merged = new Map<
      string,
      { service: string; options: Record<string, unknown>; episodeIds: number[] }
    >();
    for (const plan of plans) {
      const opts = plan.options;
      const key = `${plan.service}\0${JSON.stringify(
        Object.entries(opts).sort(([a], [b]) => a.localeCompare(b)),
      )}`;
      const cur = merged.get(key);
      if (cur) {
        cur.episodeIds.push(...plan.episodeIds);
      } else {
        merged.set(key, {
          service: plan.service,
          options: opts,
          episodeIds: [...plan.episodeIds],
        });
      }
    }
    const asks: Array<[number[], AskDownloadOptions]> = [];
    for (const plan of merged.values()) {
      const hasOpts = Object.keys(plan.options).length > 0;
      const base: AskDownloadOptions = {
        sonarr: where.sonarr,
        ...(plan.service ? { service: plan.service } : {}),
        ...(hasOpts ? { options: plan.options, bypassLadder: true } : {}),
      };
      const pMiss = plan.episodeIds.filter((id) => missSet.has(id));
      const pRep = plan.episodeIds.filter((id) => repSet.has(id));
      if (pMiss.length) {
        asks.push([pMiss, base]);
      }
      if (pRep.length) {
        asks.push([
          pRep,
          {
            ...base,
            replace: true,
            files: (ids) => {
              const out: Record<string, number> = {};
              for (const id of ids) {
                const fid = fileMap[String(id)];
                if (fid) {
                  out[String(id)] = fid;
                }
              }
              return out;
            },
          },
        ]);
      }
    }
    await executeDownloadBatches(asks);
  };

  const handleToggleCheckbox = (id: number, want: boolean) => {
    const useShift = shiftHeldRef.current;
    const anchorId = lastClickedIdRef.current;
    lastClickedIdRef.current = id;
    shiftHeldRef.current = false;

    setSelected((prev) => {
      const next = new Set(prev);
      if (useShift && anchorId !== null) {
        const i1 = visibleSelectableIds.indexOf(anchorId);
        const i2 = visibleSelectableIds.indexOf(id);
        if (i1 >= 0 && i2 >= 0) {
          for (let i = Math.min(i1, i2); i <= Math.max(i1, i2); i += 1) {
            const targetId = visibleSelectableIds[i];
            if (targetId !== undefined) {
              if (want) {
                next.add(targetId);
              } else {
                next.delete(targetId);
              }
            }
          }
        } else if (want) {
          next.add(id);
        } else {
          next.delete(id);
        }
      } else if (want) {
        next.add(id);
      } else {
        next.delete(id);
      }
      return next;
    });
  };

  const toggleIds = (ids: readonly number[]) => {
    if (!ids.length) {
      return;
    }
    setSelected((prev) => {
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

  return (
    <>
      <div className="eptop">
        <div className="navrow">
          <a className="back" href={`#/series/${String(series.tvdbId)}`}>
            <Icon name="back" />
            {series.title}
          </a>
        </div>
        <div className="titlebar">
          <h1 className="large" id="view-h" tabIndex={-1}>
            Episodes
          </h1>
        </div>
        {downloadError ? (
          <p className="fnote bad">
            <Icon name="alert" />
            {downloadError}
          </p>
        ) : null}
      </div>

      {loadError && !episodes ? (
        <EmptyState
          icon="alert"
          title="Can’t Load Episodes"
          text={loadError}
          bad
          action={
            <button
              className="btn primary"
              type="button"
              data-reload=""
              onClick={retryEpisodes}
            >
              Try Again
            </button>
          }
        />
      ) : !episodes ? (
        <div className="eplist">
          <div className="sec" aria-hidden="true">
            <i className="sk" />
          </div>
          <div className="eps" aria-hidden="true">
            {Array.from({ length: 6 }, (_, idx) => (
              <div className="ep" key={idx}>
                <span />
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
        </div>
      ) : episodes.length === 0 ? (
        <EmptyState
          icon="series"
          title="No Episodes in Sonarr"
          text="Sonarr hasn’t listed any episodes for this series yet."
        />
      ) : (
        <>
          <div className="ep-bar">
            <div className="ep-bar-top">
              <div className="ep-search">
                <Icon name="search" />
                <input
                  type="search"
                  data-ep-q=""
                  aria-label="Filter episodes or enter range"
                  placeholder="Filter or range (S01-S02, S01E01-E05, all)"
                  autoComplete="off"
                  spellCheck={false}
                  value={query}
                  onChange={(event) => {
                    setQuery(event.target.value);
                  }}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' && currentRange?.size) {
                      event.preventDefault();
                      applyRange();
                    }
                  }}
                />
                <button
                  className="btn sm primary"
                  type="button"
                  data-apply-range=""
                  hidden={!currentRange}
                  disabled={!currentRange?.size}
                  onClick={applyRange}
                >
                  {currentRange
                    ? currentRange.size
                      ? `Select ${String(currentRange.size)} matching`
                      : 'No matches'
                    : ''}
                </button>
              </div>
              <div className="ep-bulk-acts" role="group" aria-label="Bulk selection">
                <button
                  className="btn sm"
                  type="button"
                  data-bulk-all=""
                  disabled={!visibleSelectableIds.length}
                  onClick={() => {
                    toggleIds(visibleSelectableIds);
                  }}
                >
                  {allVisibleSelected ? 'Deselect All' : 'Select All'}
                </button>
                <button
                  className="btn sm"
                  type="button"
                  data-bulk-invert=""
                  disabled={!visibleSelectableIds.length}
                  onClick={() => {
                    setSelected((prev) => {
                      const next = new Set(prev);
                      for (const id of visibleSelectableIds) {
                        if (next.has(id)) {
                          next.delete(id);
                        } else {
                          next.add(id);
                        }
                      }
                      return next;
                    });
                  }}
                >
                  Invert
                </button>
                <button
                  className="btn sm"
                  type="button"
                  data-bulk-clear=""
                  disabled={!pickedCount}
                  onClick={() => {
                    setSelected(new Set());
                  }}
                >
                  Clear
                </button>
                <button
                  className="btn sm"
                  type="button"
                  data-bulk-fold=""
                  hidden={seasonNums.length < 2}
                  onClick={() => {
                    setCollapsed((prev) => {
                      const next = new Set(prev);
                      for (const sn of shownSeasonNums) {
                        if (allShownFolded) {
                          next.delete(sn);
                        } else {
                          next.add(sn);
                        }
                      }
                      return next;
                    });
                  }}
                >
                  {allShownFolded ? 'Expand All' : 'Collapse All'}
                </button>
              </div>
            </div>
            <div className="ep-filters" role="group" aria-label="Filter by status">
              {EP_FILTERS.map(([k, lbl]) => (
                <button
                  key={k}
                  className="btn sm ep-pill-btn"
                  type="button"
                  data-ep-filter={k}
                  aria-pressed={k === statusFilter}
                  onClick={() => {
                    setStatusFilter(k);
                  }}
                >
                  {`${lbl} `}
                  <span className="ep-fc num">{filterCounts[k]}</span>
                </button>
              ))}
            </div>
          </div>

          <div
            className="eplist"
            onPointerDown={(event) => {
              shiftHeldRef.current = event.shiftKey;
            }}
            onMouseDown={(event) => {
              const target = event.target instanceof Element ? event.target : null;
              if (event.shiftKey && target?.closest('label.ep-row')) {
                event.preventDefault();
              }
            }}
          >
            {seasonViewData.map((sec) => {
              const sn = sec.season;
              const isCol = collapsed.has(sn);
              const seasonAvail = qt.listing.seasons.get(sn);
              const allSeasonOn =
                sec.selectableIds.length > 0 &&
                sec.selectableIds.every((id) => activeSelected.has(id));
              const missSeasonOn =
                sec.missIds.length > 0 && sec.missIds.every((id) => activeSelected.has(id));
              const upSeasonOn =
                sec.upIds.length > 0 && sec.upIds.every((id) => activeSelected.has(id));
              const missLabel = `${missSeasonOn ? 'Deselect' : 'Select'} Missing`;
              const upLabel = `${upSeasonOn ? 'Deselect' : 'Select'} Upgrades`;

              return (
                <section
                  key={sn}
                  className="ep-sec"
                  data-season-sec={sn}
                  aria-labelledby={`sn-${String(sn)}`}
                  hidden={sec.visibleIds.size === 0}
                >
                  <div className="sec ep-sec-head">
                    <div className="sec-h">
                      <h2 id={`sn-${String(sn)}`}>{sec.label}</h2>
                      <span className="ep-scount num" data-sc={sn}>
                        {sec.visibleIds.size === sec.list.length
                          ? String(sec.list.length)
                          : `${String(sec.visibleIds.size)}/${String(sec.list.length)}`}
                      </span>
                      <span data-sq={sn}>
                        <SeasonPills
                          season={seasonAvail}
                          checking={qt.checking.has(sn)}
                          resolveServiceName={svc}
                        />
                      </span>
                    </div>
                    <div className="ep-services">
                      <span data-logos="">
                        <ServiceLogos
                          tags={[...(seasonAvail?.services ?? [])]}
                          resolveServiceName={svc}
                        />
                      </span>
                      <button
                        className="ep-col-btn"
                        type="button"
                        data-ep-season-toggle={sn}
                        aria-expanded={!isCol}
                        aria-controls={`ep-s-${String(sn)}`}
                        aria-label={`${isCol ? 'Expand' : 'Collapse'} ${sec.label}`}
                        onClick={() => {
                          setCollapsed((prev) => {
                            const next = new Set(prev);
                            if (next.has(sn)) {
                              next.delete(sn);
                            } else {
                              next.add(sn);
                            }
                            return next;
                          });
                        }}
                      >
                        <Icon name="chev" className="chev" />
                      </button>
                    </div>
                    <span className="sec-acts">
                      <button
                        className="btn sm"
                        type="button"
                        data-season-all={sn}
                        hidden={!sec.selectableIds.length}
                        aria-label={`${allSeasonOn ? 'Deselect All' : 'Select All'}, ${sec.label}`}
                        onClick={() => {
                          toggleIds(sec.selectableIds);
                        }}
                      >
                        {allSeasonOn ? 'Deselect All' : 'Select All'}
                      </button>
                      <button
                        className="btn sm"
                        type="button"
                        data-season={sec.label}
                        data-kind="miss"
                        hidden={!sec.missIds.length}
                        aria-label={`${missLabel}, ${sec.label}`}
                        onClick={() => {
                          toggleIds(sec.missIds);
                        }}
                      >
                        {missLabel}
                      </button>
                      <button
                        className="btn sm"
                        type="button"
                        data-season={sec.label}
                        data-kind="up"
                        hidden={!sec.upIds.length}
                        aria-label={`${upLabel}, ${sec.label}`}
                        onClick={() => {
                          toggleIds(sec.upIds);
                        }}
                      >
                        {upLabel}
                      </button>
                    </span>
                  </div>

                  <div className="group ep-list" id={`ep-s-${String(sn)}`} hidden={isCol}>
                    {sec.list.map((ep) => {
                      const info = infos.get(ep.id);
                      const visible = sec.visibleIds.has(ep.id);
                      const isBusy = Boolean(info?.trail);
                      const isChecked = activeSelected.has(ep.id);
                      const dateStr = ep.airDateUtc ? day(ep.airDateUtc) : '';
                      const epRel = ep.airDateUtc
                        ? release(state, series.tvdbId, ep.airDateUtc)
                        : null;
                      const epCodeEl = (
                        <span className="ep-code num">{ep.combined || code(ep)}</span>
                      );
                      const hasMeta =
                        Boolean(dateStr) ||
                        Boolean(ep.hasFile && (info?.kind !== 'disk' || ep.file)) ||
                        Boolean(info?.services.length);

                      const mainEl = (
                        <span className="ep-main">
                          <span className="t">{ep.title}</span>
                          {hasMeta ? (
                            <span className="ep-meta">
                              {dateStr ? (
                                <span className="ep-date">
                                  {dateStr}
                                  {ep.runtime ? (
                                    <span className="wide-only">
                                      {` · ${String(ep.runtime)} min`}
                                    </span>
                                  ) : null}
                                </span>
                              ) : null}
                              <OnDiskMeta episode={ep} hasPill={info?.kind === 'disk'} />
                              <AvailabilityLine
                                list={info?.services ?? []}
                                disk={ep.file?.height ?? null}
                                busy={isBusy}
                                resolveServiceName={svc}
                              />
                            </span>
                          ) : null}
                        </span>
                      );

                      return (
                        <div key={ep.id} data-ep={ep.id} hidden={!visible}>
                          {isBusy ? (
                            <div className="ep-row busy">
                              <span className="ep-pad" aria-hidden="true" />
                              {epCodeEl}
                              {mainEl}
                              <span className="trail">{info?.trail}</span>
                            </div>
                          ) : !info?.selectable ? (
                            <div className="ep-row dim">
                              <span className="ep-pad" aria-hidden="true" />
                              {epCodeEl}
                              {mainEl}
                              <span className="ep-pill dim">
                                {epRel ? later(epRel) : 'Not announced'}
                              </span>
                            </div>
                          ) : (
                            <label
                              className={`ep-row${isChecked ? ' on' : ' pick'} ${info.kind}`}
                            >
                              <input
                                className="tick"
                                type="checkbox"
                                value={ep.id}
                                data-kind={info.kind}
                                checked={isChecked}
                                onKeyDown={(event) => {
                                  shiftHeldRef.current = event.shiftKey;
                                }}
                                onClick={(event) => {
                                  shiftHeldRef.current = shiftHeldRef.current || event.shiftKey;
                                }}
                                onChange={(event) => {
                                  handleToggleCheckbox(ep.id, event.target.checked);
                                }}
                              />
                              {epCodeEl}
                              {mainEl}
                              {info.kind === 'up' ? (
                                <span className="ep-pill up">Upgrade</span>
                              ) : info.kind === 'disk' ? (
                                <span className="ep-pill disk">On disk</span>
                              ) : (
                                <span className="ep-pill miss">Missing</span>
                              )}
                            </label>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </section>
              );
            })}

            <div className="ep-fempty" data-ep-empty="" hidden={totalShown > 0}>
              <p className="quiet">No episodes match this filter.</p>
              <button
                className="btn sm"
                type="button"
                data-ep-reset-filter=""
                onClick={() => {
                  setStatusFilter('all');
                  setQuery('');
                }}
              >
                Clear Filters
              </button>
            </div>
          </div>
        </>
      )}

      <div className="selbar material" role="toolbar" aria-label="Selection">
        <span className="sel-info">
          <span data-count="" role="status">
            {pickedCount ? `${String(pickedCount)} Selected` : 'Select Episodes'}
          </span>
          <span className="sel-spans num" data-spans="" hidden={!spanText}>
            {spanText}
          </span>
        </span>
        <span className="sel-acts">
          <button
            className="btn primary"
            type="button"
            data-get=""
            disabled={!pickedCount}
            aria-busy={downloading ? 'true' : undefined}
            aria-label={downloading ? 'Downloading' : undefined}
            onClick={() => {
              void handleDownloadSelected();
            }}
          >
            {downloading ? (
              <span className="spin" />
            ) : (
              <>
                <Icon name="down" />
                {pickedCount
                  ? `${selectionVerb} ${plural(pickedCount, 'Episode', 'Episodes')}`
                  : 'Download'}
              </>
            )}
          </button>
          <button
            className="btn"
            type="button"
            data-tracks=""
            disabled={!pickedCount}
            onClick={() => {
              if (!pickedEpisodes.length) {
                return;
              }
              setTracksEps(pickedEpisodes);
              setTracksOpen(true);
            }}
          >
            Choose Tracks
          </button>
          <button
            className="btn sm"
            type="button"
            data-clear-sel=""
            aria-label="Clear selection"
            hidden={!pickedCount}
            onClick={() => {
              setSelected(new Set());
            }}
          >
            Clear
          </button>
        </span>
      </div>

      <TrackPickerSheet
        open={tracksOpen}
        series={series}
        config={u}
        sonarr={where.sonarr}
        selectedEps={tracksEps}
        onClose={() => {
          setTracksOpen(false);
        }}
        onConfirm={(plans) => {
          void handleConfirmTracks(plans);
        }}
      />
      {reviewSheet}
    </>
  );
}
