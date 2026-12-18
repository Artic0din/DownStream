import { useQuery } from '@tanstack/react-query';
import { useRouter } from '@tanstack/react-router';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAppRuntime, useAppState, useNavigation } from '../../app/index';
import { queryKeys, type MoviesPayload } from '../../query/index';
import {
  Icon,
  SafeImage,
  ServiceLogo,
  day,
  epLine,
  plural,
  posterHue,
  time,
} from '../../ui/index';
import { asMoviesPayload, type MovieItem } from '../movies/movieHelpers';
import {
  asAppState,
  code,
  episodesPath,
  nextEp,
  orderName,
  pct,
  progress,
  release,
  soon,
  unmonitored,
  uses,
} from '../series/seriesHelpers';
import type { SeriesEpisode, SeriesItem } from '../series/types';
import { useLiveMergedRuns } from '../series/useLiveMergedRuns';
import {
  collectHomeServices,
  localDayKeyFromMs,
  localTodayIso,
  pickHomeFeature,
  signInKeyForSeries,
  summarizeCdms,
  type CdmDeviceLike,
} from './homeHelpers';

interface MissingPayload {
  readonly items?: readonly unknown[];
}

interface UpgradesPayload {
  readonly items?: readonly unknown[];
}

interface CdmPayload {
  readonly devices?: readonly CdmDeviceLike[];
}

interface CalendarItem {
  readonly tvdbId: number;
  readonly series: string;
  readonly sxxeyy: string;
  readonly title?: string;
  readonly release?: string;
  readonly airDateUtc?: string;
  readonly hasFile?: boolean;
  readonly managed?: boolean;
}

interface UpcomingPreviewItem {
  readonly key: string;
  readonly sortMs: number;
  readonly isToday: boolean;
  readonly timeLabel: string;
  readonly title: string;
  readonly subtitle: string;
  readonly poster: string | null | undefined;
  readonly hueSeed: number;
  readonly href: string;
  readonly to: string;
}

function getScrollContainer(root: HTMLElement | null): HTMLElement | null {
  return (
    root?.closest<HTMLElement>('.scroll') ??
    (typeof document !== 'undefined' ? document.querySelector<HTMLElement>('.scroll') : null)
  );
}

export function HomeScreen() {
  const router = useRouter();
  const runtime = useAppRuntime();
  const { state: rawState, svc, hasRadarr } = useAppState();
  const { saveReturnAnchor, peekReturnAnchor, consumeReturnAnchor } = useNavigation();
  const state = asAppState(rawState);
  const cards = useLiveMergedRuns();
  const rootRef = useRef<HTMLDivElement | null>(null);

  const [clock] = useState(() => {
    const now = new Date();
    const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    return {
      nowMs: now.getTime(),
      todayKey: localTodayIso(now),
      todayStartMs: todayStart.getTime(),
      endDateMs: new Date(now.getFullYear(), now.getMonth(), now.getDate() + 3).getTime(),
    };
  });
  const { nowMs, todayKey, todayStartMs, endDateMs } = clock;

  useEffect(() => {
    if (!peekReturnAnchor('/')) {
      return;
    }
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled) {
        return;
      }
      const anchor = consumeReturnAnchor('/');
      if (!anchor || anchor.fromGlobalSearch) {
        return;
      }
      requestAnimationFrame(() => {
        if (cancelled) {
          return;
        }
        const sc = getScrollContainer(rootRef.current);
        if (sc) {
          sc.scrollTop = anchor.scrollTop;
        }
        if (anchor.focusSelector) {
          rootRef.current
            ?.querySelector<HTMLElement>(anchor.focusSelector)
            ?.focus({ preventScroll: true });
        }
      });
    });
    return () => {
      cancelled = true;
    };
  }, [peekReturnAnchor, consumeReturnAnchor]);

  const missingQuery = useQuery<MissingPayload>({
    queryKey: ['home', 'missing'],
    queryFn: () => runtime.http.request<MissingPayload>('/api/missing'),
    staleTime: 30_000,
    retry: false,
  });

  const upgradesQuery = useQuery<UpgradesPayload>({
    queryKey: ['home', 'upgrades'],
    queryFn: () => runtime.http.request<UpgradesPayload>('/api/upgrades'),
    staleTime: 30_000,
    retry: false,
  });

  const cdmQuery = useQuery<CdmPayload>({
    queryKey: ['home', 'cdm'],
    queryFn: () => runtime.http.request<CdmPayload>('/api/cdm'),
    staleTime: 30_000,
    retry: false,
  });

  const calendarQuery = useQuery<CalendarItem[]>({
    queryKey: ['home', 'calendar', todayKey],
    queryFn: () =>
      runtime.http.request<CalendarItem[]>(
        `/api/calendar?start=${encodeURIComponent(todayKey)}&days=3`,
      ),
    staleTime: 30_000,
    retry: false,
  });

  const moviesQuery = useQuery<MoviesPayload>({
    queryKey: queryKeys.movies,
    queryFn: () => runtime.http.request<MoviesPayload>('/api/movies'),
    enabled: hasRadarr,
    staleTime: 30_000,
    retry: false,
  });

  const byTvdb = useMemo(
    () => new Map<number, SeriesItem>((state?.series ?? []).map((s) => [s.tvdbId, s])),
    [state],
  );

  const serviceBadges = useMemo(() => collectHomeServices(state, svc), [state, svc]);

  const feature = useMemo(() => pickHomeFeature(state, cards, byTvdb), [state, cards, byTvdb]);

  const nextFeatureTvdb = feature?.kind === 'next' ? feature.series.tvdbId : null;
  const nextFeatureSeries = feature?.kind === 'next' ? feature.series : null;

  const nextEpisodeQuery = useQuery<SeriesEpisode | null>({
    queryKey: ['home', 'next-ep', nextFeatureTvdb, nextFeatureSeries?.nextAiring ?? ''],
    queryFn: async () => {
      if (!state || !nextFeatureSeries || nextFeatureTvdb === null) {
        return null;
      }
      const eps = await runtime.http.request<SeriesEpisode[]>(
        episodesPath(state, nextFeatureSeries),
      );
      return nextEp(state, eps, nextFeatureTvdb) ?? null;
    },
    enabled: Boolean(state && nextFeatureSeries && nextFeatureTvdb !== null),
    staleTime: 60_000,
    refetchOnMount: false,
    retry: false,
  });

  const fallbackMissingSum = useMemo(() => {
    if (!state) {
      return 0;
    }
    return state.series.reduce((sum, s) => {
      const managed = Boolean(state.config.series?.[String(s.tvdbId)]);
      if (!managed || unmonitored(s)) {
        return sum;
      }
      return sum + (s.missing ?? 0);
    }, 0);
  }, [state]);

  const missingCount =
    missingQuery.data?.items !== undefined ? missingQuery.data.items.length : fallbackMissingSum;
  const upgradesCount = upgradesQuery.data?.items?.length ?? 0;
  const cdmSummary = useMemo(() => summarizeCdms(cdmQuery.data?.devices), [cdmQuery.data]);

  const upcomingItems = useMemo<UpcomingPreviewItem[]>(() => {
    const out: UpcomingPreviewItem[] = [];
    const heroNextTvdb = feature?.kind === 'next' ? feature.series.tvdbId : null;
    const heroNextCode = nextEpisodeQuery.data ? code(nextEpisodeQuery.data) : null;
    let skippedHeroSeries = false;

    for (const ep of calendarQuery.data ?? []) {
      const rawAt = ep.release || ep.airDateUtc || '';
      const atMs = Date.parse(rawAt);
      if (!Number.isFinite(atMs) || atMs < nowMs - 60_000 || atMs >= endDateMs) {
        continue;
      }
      if (heroNextTvdb !== null && ep.tvdbId === heroNextTvdb) {
        if (heroNextCode ? ep.sxxeyy === heroNextCode : !skippedHeroSeries) {
          skippedHeroSeries = true;
          continue;
        }
      }
      const itemDay = localDayKeyFromMs(atMs);
      const isToday = itemDay === todayKey;
      const timeText = time(atMs);
      const label = isToday
        ? timeText
        : `${day(atMs, { weekday: 'short' })} · ${timeText}`;
      const series = byTvdb.get(ep.tvdbId);
      out.push({
        key: `tv-${String(ep.tvdbId)}-${ep.sxxeyy}`,
        sortMs: atMs,
        isToday,
        timeLabel: label,
        title: ep.series,
        subtitle: epLine(ep.sxxeyy, ep.title),
        poster: series?.poster,
        hueSeed: ep.tvdbId,
        href: `#/series/${String(ep.tvdbId)}`,
        to: `/series/${String(ep.tvdbId)}`,
      });
    }

    const moviesPayload = asMoviesPayload(moviesQuery.data);
    if (moviesPayload?.radarr) {
      for (const movie of moviesPayload.movies as readonly MovieItem[]) {
        if (!movie.digitalRelease) {
          continue;
        }
        const dateOnly = /^(\d{4})-(\d{2})-(\d{2})/.exec(movie.digitalRelease);
        const relMs = dateOnly
          ? new Date(
              Number(dateOnly[1]),
              Number(dateOnly[2]) - 1,
              Number(dateOnly[3]),
              12,
              0,
              0,
            ).getTime()
          : Date.parse(movie.digitalRelease);
        if (!Number.isFinite(relMs) || relMs < todayStartMs || relMs >= endDateMs) {
          continue;
        }
        const itemDay = localDayKeyFromMs(relMs);
        const isToday = itemDay === todayKey;
        out.push({
          key: `movie-${String(movie.tmdbId)}`,
          sortMs: relMs,
          isToday,
          timeLabel: isToday ? 'All day' : `${day(relMs, { weekday: 'short' })} · All day`,
          title: movie.title,
          subtitle: 'Digital release',
          poster: movie.poster,
          hueSeed: movie.tmdbId,
          href: `#/movies/${String(movie.tmdbId)}`,
          to: `/movies/${String(movie.tmdbId)}`,
        });
      }
    }

    out.sort((a, b) => a.sortMs - b.sortMs || a.title.localeCompare(b.title, 'en-AU'));
    return out.slice(0, 3);
  }, [
    calendarQuery.data,
    moviesQuery.data,
    byTvdb,
    feature,
    nextEpisodeQuery.data,
    nowMs,
    todayKey,
    todayStartMs,
    endDateMs,
  ]);

  const navigateWithAnchor = useCallback(
    (to: string, focusSelector: string) => {
      const sc = getScrollContainer(rootRef.current);
      saveReturnAnchor('/', {
        scrollTop: sc?.scrollTop ?? 0,
        focusSelector,
      });
      void router.navigate({ to, viewTransition: true });
    },
    [router, saveReturnAnchor],
  );

  const renderHero = () => {
    if (!state || !feature) {
      return (
        <section className="home-hero home-hero-empty" aria-labelledby="home-hero-h">
          <span className="home-hero-kicker">Welcome to DownStream</span>
          <h2 id="home-hero-h" className="home-hero-title">
            Set up your first series
          </h2>
          <span className="home-hero-sub">
            Choose a streaming service for your shows to start tracking and downloading episodes.
          </span>
          <a
            className="home-hero-cta"
            href="#/series"
            onClick={(event) => {
              event.preventDefault();
              void router.navigate({ to: '/series', viewTransition: true });
            }}
          >
            Browse Library
          </a>
        </section>
      );
    }

    const { kind, series, card } = feature;
    const cfg = state.config.series?.[String(series.tvdbId)];
    const backdrop = series.fanart || series.poster;
    const signKey = kind === 'sign' ? signInKeyForSeries(state, series) : '';
    const rel = kind === 'next' ? release(state, series.tvdbId, series.nextAiring) : null;
    const nextEpData = nextEpisodeQuery.data;

    let kicker: string;
    let subline: string;
    let ctaLabel: string;
    let targetHash = `#/series/${String(series.tvdbId)}`;
    let targetPath: string | null = `/series/${String(series.tvdbId)}`;

    if (kind === 'ask') {
      kicker = 'Needs your answer';
      subline = [epLine(card.sxxeyy, card.title), card.service ? svc(card.service) : '']
        .filter(Boolean)
        .join(' · ');
      ctaLabel = 'Answer now';
      targetHash = '#/downloads';
      targetPath = '/downloads';
    } else if (kind === 'sign') {
      kicker = 'Sign-in required';
      subline = `${svc(signKey.split('@')[0] ?? '')} session expired`;
      ctaLabel = 'Sign in';
      targetHash = `#/services?signin=${encodeURIComponent(signKey)}&return=${encodeURIComponent('#/')}`;
      targetPath = null;
    } else if (kind === 'fail') {
      kicker = 'Failing downloads';
      subline = state.health[String(series.tvdbId)]?.cause || 'Needs attention';
      ctaLabel = 'Review series';
    } else if (kind === 'held') {
      kicker = 'New episodes held';
      subline = `Sonarr now numbers it in ${orderName(series, series.order)}`;
      ctaLabel = 'Review numbering';
    } else if (kind === 'run') {
      kicker = `Downloading · ${pct(progress(card))}`;
      subline = [epLine(card.sxxeyy, card.title), card.service ? svc(card.service) : '']
        .filter(Boolean)
        .join(' · ');
      ctaLabel = 'View downloads';
      targetHash = '#/downloads';
      targetPath = '/downloads';
    } else if (kind === 'next') {
      kicker = rel ? `Upcoming · ${soon(rel)}` : 'Upcoming episode';
      subline = nextEpData
        ? [epLine(code(nextEpData), nextEpData.title), cfg?.service ? svc(cfg.service) : '']
            .filter(Boolean)
            .join(' · ')
        : cfg?.service
          ? svc(cfg.service)
          : series.network || '';
      if (nextEpData) {
        targetPath = `/series/${String(series.tvdbId)}/episodes/${String(nextEpData.id)}`;
        targetHash = `#${targetPath}`;
        ctaLabel = 'View episode';
      } else {
        ctaLabel = 'View series';
      }
    } else {
      const missingNum = !unmonitored(series) ? (series.missing ?? 0) : 0;
      const serviceList = uses(cfg)
        .map((t) => svc(t))
        .join(' · ');
      kicker = missingNum > 0 ? plural(missingNum, 'missing episode', 'missing episodes') : 'Managed';
      subline = serviceList || series.network || '';
      ctaLabel = 'Open series';
    }

    return (
      <a
        className="home-hero"
        data-home-hero=""
        href={targetHash}
        onClick={(event) => {
          if (targetPath) {
            event.preventDefault();
            navigateWithAnchor(targetPath, '[data-home-hero]');
          }
        }}
      >
        {backdrop ? (
          <span className="home-hero-bg" aria-hidden="true">
            <SafeImage src={backdrop} alt="" />
          </span>
        ) : null}
        <span className="home-hero-scrim" aria-hidden="true" />
        <span className="home-hero-content">
          {kicker ? <span className="home-hero-kicker">{kicker}</span> : null}
          <h2 id="home-hero-h" className="home-hero-title">
            {series.title}
          </h2>
          {subline ? <span className="home-hero-sub">{subline}</span> : null}
          <span className="home-hero-cta">{ctaLabel}</span>
        </span>
      </a>
    );
  };

  const cdmSubParts: string[] = [];
  if (cdmSummary.revoked > 0) {
    cdmSubParts.push(`${String(cdmSummary.revoked)} revoked`);
  }
  if (cdmSummary.unchecked > 0) {
    cdmSubParts.push(`${String(cdmSummary.unchecked)} unchecked`);
  }
  const cdmDetailText = cdmQuery.isError
    ? 'Unavailable'
    : cdmQuery.isLoading
      ? 'Checking…'
      : cdmSubParts.length > 0
        ? `active · ${cdmSubParts.join(' · ')}`
        : cdmSummary.total > 0
          ? 'active'
          : 'none configured';

  const hasTodayUpcoming = upcomingItems.some((item) => item.isToday);

  return (
    <div className="home-root" ref={rootRef}>
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Home
        </h1>
      </div>

      <div className="home-stack">
        {serviceBadges.length > 0 ? (
          <div className="home-services" role="region" aria-label="Streaming services">
            {serviceBadges.map((item) => {
              const href = item.needsAction
                ? `#/services?signin=${encodeURIComponent(item.signinKey)}&return=${encodeURIComponent('#/')}`
                : '#/services';
              const label = `${item.name} · ${item.needsAction ? 'Sign in required' : 'Connected'}`;
              return (
                <a
                  key={item.tag}
                  href={href}
                  className="home-svc-btn"
                  aria-label={label}
                  title={label}
                >
                  <ServiceLogo tag={item.tag} resolveServiceName={svc} decorative />
                  {item.needsAction ? (
                    <b className="home-svc-alert" aria-hidden="true">
                      !
                    </b>
                  ) : (
                    <i className="home-svc-ok" aria-hidden="true" />
                  )}
                </a>
              );
            })}
          </div>
        ) : null}

        {renderHero()}

        <div className="home-metrics" role="region" aria-label="Status summary">
          <a
            className="home-metric-card"
            href="#/downloads/catchup"
            onClick={(event) => {
              event.preventDefault();
              void router.navigate({ to: '/downloads/catchup', viewTransition: true });
            }}
          >
            <span className="home-metric-head">
              <span>Catch-up</span>
              <Icon name="chev" />
            </span>
            <div className="home-metric-val">
              <b className="num">{String(missingCount)}</b>
              <small>missing</small>
            </div>
          </a>

          <a
            className="home-metric-card"
            href="#/downloads/upgrades"
            onClick={(event) => {
              event.preventDefault();
              void router.navigate({ to: '/downloads/upgrades', viewTransition: true });
            }}
          >
            <span className="home-metric-head">
              <span>Upgrades</span>
              <Icon name="chev" />
            </span>
            <div className="home-metric-val">
              <b className="num">{upgradesQuery.isError ? '—' : String(upgradesCount)}</b>
              <small>{upgradesQuery.isError ? 'unavailable' : 'ready'}</small>
            </div>
          </a>

          <a
            className="home-metric-card"
            href="#/services/devices"
            onClick={(event) => {
              event.preventDefault();
              void router.navigate({ to: '/services/devices', viewTransition: true });
            }}
          >
            <span className="home-metric-head">
              <span>CDMs</span>
              <Icon name="chev" />
            </span>
            <div className="home-metric-val">
              <b className="num">
                {cdmQuery.isError || cdmQuery.isLoading ? '—' : String(cdmSummary.active)}
              </b>
              <small className={cdmSummary.revoked > 0 ? 'warn' : undefined}>{cdmDetailText}</small>
            </div>
          </a>
        </div>

        <section className="home-upcoming" aria-labelledby="home-upcoming-h">
          <div className="home-upcoming-head">
            <h2 id="home-upcoming-h">{hasTodayUpcoming ? 'Later today' : 'Upcoming'}</h2>
            <a
              className="home-upcoming-all"
              href="#/schedule"
              onClick={(event) => {
                event.preventDefault();
                void router.navigate({ to: '/schedule', viewTransition: true });
              }}
            >
              Full schedule
            </a>
          </div>

          {upcomingItems.length > 0 ? (
            <div className="home-upcoming-grid">
              {upcomingItems.map((item) => (
                <a
                  key={item.key}
                  data-upcoming-key={item.key}
                  href={item.href}
                  className="home-upcoming-card"
                  onClick={(event) => {
                    event.preventDefault();
                    navigateWithAnchor(item.to, `[data-upcoming-key="${item.key}"]`);
                  }}
                >
                  <time className="home-upcoming-time num">{item.timeLabel}</time>
                  <span
                    className={item.poster ? 'home-upcoming-poster' : 'home-upcoming-poster none'}
                    data-hue={item.poster ? undefined : posterHue(item.hueSeed)}
                    aria-hidden="true"
                  >
                    {item.poster ? (
                      <SafeImage src={item.poster} alt="" />
                    ) : (
                      <span>{item.title.slice(0, 2).toUpperCase()}</span>
                    )}
                  </span>
                  <span className="home-upcoming-copy">
                    <span className="home-upcoming-title">{item.title}</span>
                    {item.subtitle ? (
                      <small className="home-upcoming-sub">{item.subtitle}</small>
                    ) : null}
                  </span>
                  <Icon name="chev" className="home-upcoming-chev" />
                </a>
              ))}
            </div>
          ) : (
            <div className="home-upcoming-empty">
              {calendarQuery.isLoading
                ? 'Checking upcoming releases…'
                : 'No upcoming releases in the next 3 days.'}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
