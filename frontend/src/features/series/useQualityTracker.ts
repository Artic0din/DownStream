import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAppRuntime } from '../../app/index';
import {
  seriesAvailability,
  type SeriesAvailabilityResult,
  type UpgradeCandidate,
} from '../../ui/index';
import { aired, missingQualSeasons } from './seriesHelpers';
import type { AvailabilityResponse, ProbeResult, SeriesConfigEntry, SeriesEpisode, SeriesItem } from './types';

export interface QualityTrackerOptions {
  series: SeriesItem;
  config: SeriesConfigEntry;
  where: { id: number; sonarr: string };
  episodes: readonly SeriesEpisode[] | null;
  probeIfMissing?: boolean;
  discover?: boolean;
}

export interface QualityTrackerHandle {
  listing: SeriesAvailabilityResult;
  availability: AvailabilityResponse | null;
  refresh: (query?: string) => void;
  refreshing: boolean;
  error: string;
  checking: ReadonlySet<number>;
  readMainListing: () => Promise<ProbeResult | null>;
  setUpgrades: (items: UpgradeCandidate[]) => void;
  onProbeLoaded: (probe: ProbeResult | null) => void;
  onProbeChecked: (probe: ProbeResult) => void;
}

export function useQualityTracker({
  series,
  config,
  where,
  episodes,
  probeIfMissing = false,
  discover = false,
}: QualityTrackerOptions): QualityTrackerHandle {
  const runtime = useAppRuntime();
  const [probe, setProbe] = useState<ProbeResult | null>(null);
  const [cached, setCached] = useState<AvailabilityResponse | null>(null);
  const [refreshing, setRefreshing] = useState(true);
  const [error, setError] = useState('');
  const [upgrades, setUpgrades] = useState<UpgradeCandidate[]>([]);
  const [checking, setChecking] = useState<Set<number>>(() => new Set());
  const [probeLoaded, setProbeLoaded] = useState(false);

  const mountedRef = useRef(true);
  const seqRef = useRef(0);
  const lookupRef = useRef(0);
  const autoDoneRef = useRef(false);
  const probeRef = useRef<ProbeResult | null>(null);
  const episodesRef = useRef<readonly SeriesEpisode[] | null>(episodes);

  useEffect(() => {
    probeRef.current = probe;
  }, [probe]);

  useEffect(() => {
    episodesRef.current = episodes;
  }, [episodes]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const loadServices = useCallback(
    (query = '') => {
      const mine = ++lookupRef.current;
      void runtime.http
        .request<AvailabilityResponse>(
          `/api/series/${String(series.tvdbId)}/availability${query}`,
        )
        .then(
          (a) => {
            if (!mountedRef.current || mine !== lookupRef.current) {
              return;
            }
            setCached(a);
          },
          (cause: unknown) => {
            if (mountedRef.current && mine === lookupRef.current) {
              setError(cause instanceof Error ? cause.message : 'Check incomplete');
            }
          },
        ).finally(() => {
          if (mountedRef.current && mine === lookupRef.current) setRefreshing(false);
        });
    },
    [runtime, series.tvdbId],
  );

  useEffect(() => {
    loadServices(discover ? '' : '?cached=1');
  }, [discover, loadServices]);

  const fetchQualities = useCallback(
    (seasons: number[] = [], refresh = false) => {
      const p = probeRef.current;
      const eps = episodesRef.current;
      if ((!config.service && !config.sources?.length) || (!p && !probeIfMissing)) {
        return;
      }
      const avail = p?.available;
      const targets = seasons.length
        ? seasons
        : eps
          ? [
              ...new Set(
                eps
                  .filter(
                    (e) =>
                      e.seasonNumber > 0 &&
                      (!avail || Object.prototype.hasOwnProperty.call(avail, String(e.id))),
                  )
                  .map((e) => e.seasonNumber),
              ),
            ]
          : [
              ...new Set(
                (p?.titles ?? [])
                  .map((t) => t.page ?? Number(t.key?.match(/^S(\d+)/)?.[1]))
                  .filter((n): n is number => Number.isFinite(n) && n > 0),
              ),
            ];
      const mySeq = ++seqRef.current;
      setChecking(new Set(targets));

      void runtime.http
        .request<Partial<ProbeResult>>('/api/probe/qualities', {
          method: 'POST',
          body: {
            tvdbId: series.tvdbId,
            show: config,
            seriesId: where.id,
            title: series.title,
            ...(where.sonarr ? { sonarr: where.sonarr, available: avail } : {}),
            ...(seasons.length ? { seasons } : {}),
            ...(refresh ? { refresh: true } : {}),
          },
        })
        .then(
          (res) => {
            if (mySeq !== seqRef.current || !mountedRef.current) {
              return;
            }
            setProbe((prev) => {
              const next: ProbeResult = prev?.available
                ? { ...prev, qualities: res.qualities ?? {} }
                : { ...(prev ?? { titles: [] }), ...res, titles: prev?.titles ?? res.titles ?? [] };
              probeRef.current = next;
              return next;
            });
          },
          () => {},
        )
        .finally(() => {
          if (mySeq !== seqRef.current || !mountedRef.current) {
            return;
          }
          setChecking(new Set());
        });
    },
    [config, probeIfMissing, runtime, series.title, series.tvdbId, where.id, where.sonarr],
  );

  // Trigger auto quality lookup once episodes and probe are both loaded.
  useEffect(() => {
    if (autoDoneRef.current || !episodes || !probeLoaded) {
      return;
    }
    const p = probeRef.current;
    if (!p) {
      if (!probeIfMissing || !episodes.some((e) => e.seasonNumber > 0 && aired(e))) {
        return;
      }
      autoDoneRef.current = true;
      fetchQualities([], false);
      return;
    }
    const miss = missingQualSeasons(p, episodes, Boolean(p.available));
    if (!miss.length) {
      return;
    }
    autoDoneRef.current = true;
    fetchQualities(miss, false);
  }, [episodes, probeLoaded, probeIfMissing, fetchQualities]);

  const readMainListing = useCallback((): Promise<ProbeResult | null> => {
    if (where.sonarr) {
      return Promise.resolve(null);
    }
    return runtime.http.request<ProbeResult | null>(`/api/probe/${String(series.tvdbId)}`);
  }, [runtime, series.tvdbId, where.sonarr]);

  const onProbeLoaded = useCallback((loadedProbe: ProbeResult | null) => {
    probeRef.current = loadedProbe;
    setProbe(loadedProbe);
    setProbeLoaded(true);
  }, []);

  const onProbeChecked = useCallback(
    (checkedProbe: ProbeResult) => {
      autoDoneRef.current = true;
      const merged: ProbeResult = {
        ...checkedProbe,
        qualities: checkedProbe.qualities ?? probeRef.current?.qualities ?? null,
      };
      probeRef.current = merged;
      setProbe(merged);
      setProbeLoaded(true);
      fetchQualities([], true);
      loadServices();
    },
    [fetchQualities, loadServices],
  );

  const listing = useMemo(
    () => seriesAvailability(config, episodes, probe, cached, upgrades),
    [config, episodes, probe, cached, upgrades],
  );

  return {
    listing,
    availability: cached,
    refresh(query) {
      setRefreshing(true);
      setError('');
      loadServices(query);
    },
    refreshing,
    error,
    checking,
    readMainListing,
    setUpgrades,
    onProbeLoaded,
    onProbeChecked,
  };
}
