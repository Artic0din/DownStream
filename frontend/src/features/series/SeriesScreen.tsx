import { useRouterState } from '@tanstack/react-router';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  EmptyState,
  FailedScreen,
  Glyph,
  Icon,
  SafeImage,
  epLine,
  plural,
  posterHue,
  say,
  type GlyphTone,
  type IconName,
} from '../../ui/index';
import {
  aired,
  asAppState,
  code,
  episodesPath,
  held,
  home,
  nextEp,
  orderName,
  pct,
  progress,
  queued,
  release,
  running,
  soon,
  unmonitored,
  upcoming,
  uses,
} from './seriesHelpers';
import type { AppStateData, MergedRunCard, SeriesConfigEntry, SeriesEpisode, SeriesItem } from './types';
import { useDownloadAsk } from './useDownloadAsk';
import { useLiveMergedRuns } from './useLiveMergedRuns';

const STORAGE_KEY = 'ds:series:state';

interface StoredSeriesState {
  q?: string;
  filter?: string;
  service?: string;
  view?: 'grid' | 'list';
  scroll?: number;
}

function readStoredState(): StoredSeriesState {
  try {
    const raw: unknown = JSON.parse(sessionStorage.getItem(STORAGE_KEY) || '{}');
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
      return raw;
    }
  } catch {
    // Ignore storage parse failures.
  }
  return {};
}

function writeStoredState(data: Required<StoredSeriesState>): void {
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(data));
  } catch {
    // Ignore storage write failures.
  }
}

type FilterKey = '' | 'on' | 'off' | 'miss' | 'need';

interface TileState {
  flag?: [string, IconName, string];
  line?: number;
  sub?: string;
}

function signInForSeries(state: AppStateData, s: SeriesItem): string {
  const mine = uses(state.config.series?.[String(s.tvdbId)]);
  const auth = state.authentication ?? {};
  return (
    Object.keys(auth).find((k) => {
      const tag = k.split('@')[0] ?? '';
      return mine.includes(tag) && Boolean(auth[k]?.needs_user_action);
    }) ?? ''
  );
}

function tileState(state: AppStateData, s: SeriesItem, mine: readonly MergedRunCard[]): TileState {
  const run = mine.find(running);
  if (mine.some((c) => Boolean(c.prompt))) {
    return { flag: ['warn', 'ask', 'Question'] };
  }
  if (signInForSeries(state, s)) {
    return { flag: ['signin', 'key', 'Needs Sign-In'] };
  }
  if (state.health[String(s.tvdbId)]) {
    return { flag: ['bad', 'bang', 'Failing'] };
  }
  if (held(state, s)) {
    return { flag: ['warn', 'pause', 'Held'] };
  }
  if (unmonitored(s)) {
    return { flag: ['neutral', 'pause', 'Unmonitored'] };
  }
  if (run) {
    const p = progress(run);
    return { line: p, sub: `Downloading · ${pct(p)}` };
  }
  if (mine.some((c) => !queued(c))) {
    return { line: 100, sub: 'Finishing' };
  }
  if (mine.some((c) => Boolean(c.paused))) {
    return { flag: ['neutral', 'pause', 'Paused'] };
  }
  return mine.length ? { sub: 'Queued' } : {};
}

type FeaturePick =
  | { kind: 'ask' | 'run'; s: SeriesItem; c: MergedRunCard }
  | { kind: 'sign' | 'fail' | 'held' | 'next'; s: SeriesItem; c?: undefined };

function pickFeature(
  state: AppStateData,
  cards: readonly MergedRunCard[],
  byTvdb: ReadonlyMap<number, SeriesItem>,
): FeaturePick | null {
  const ofCard = (c: MergedRunCard): SeriesItem | undefined =>
    c.tvdbId != null && state.config.series?.[String(c.tvdbId)] ? byTvdb.get(c.tvdbId) : undefined;
  const asking = cards.find((c) => Boolean(c.prompt) && Boolean(ofCard(c)));
  const sign = state.series.find((s) => Boolean(signInForSeries(state, s)));
  const hold = state.series.find((s) => held(state, s));
  const fail = state.series.find(
    (s) => Boolean(state.config.series?.[String(s.tvdbId)]) && Boolean(state.health[String(s.tvdbId)]),
  );
  if (!asking && (sign || fail || hold)) {
    const chosen = sign ?? fail ?? hold;
    if (chosen) {
      return {
        kind: sign ? 'sign' : fail ? 'fail' : 'held',
        s: chosen,
      };
    }
  }
  const active = asking ?? cards.find((c) => running(c) && Boolean(ofCard(c)));
  if (active) {
    const s = ofCard(active);
    if (s) {
      return { kind: active.prompt ? 'ask' : 'run', s, c: active };
    }
  }
  const nextSeries = state.series
    .filter(
      (s) =>
        Boolean(state.config.series?.[String(s.tvdbId)]) &&
        upcoming(release(state, s.tvdbId, s.nextAiring)),
    )
    .sort((a, b) => (a.nextAiring ?? '').localeCompare(b.nextAiring ?? ''))[0];
  return nextSeries ? { kind: 'next', s: nextSeries } : null;
}

function SeriesLogoHeading({
  series,
  as,
  showArt = true,
}: {
  series: SeriesItem;
  as: 'h1' | 'h2';
  showArt?: boolean;
}) {
  const id = as === 'h1' ? 'view-h' : 'ft-h';
  const isLong = Array.from(series.title).length > 24;
  const content =
    showArt && series.clearlogo ? (
      <SafeImage src={series.clearlogo} alt={series.title} />
    ) : (
      <span className={isLong ? 'tt long' : 'tt'}>{series.title}</span>
    );
  if (as === 'h1') {
    return (
      <h1 className="logo" id={id} tabIndex={-1}>
        {content}
      </h1>
    );
  }
  return (
    <h2 className="logo" id={id}>
      {content}
    </h2>
  );
}

function MiniThumb({ series }: { series: SeriesItem }) {
  return (
    <span
      className={series.poster ? 'thumb mini' : 'thumb mini none'}
      aria-hidden={series.poster ? undefined : 'true'}
    >
      {series.poster ? <SafeImage src={series.poster} alt="" /> : <Icon name="series" />}
    </span>
  );
}

const FILTER_OPTIONS: readonly [FilterKey, string][] = [
  ['', 'All'],
  ['on', 'Managed'],
  ['off', 'Available to Manage'],
  ['miss', 'Missing Episodes'],
  ['need', 'Needs Attention'],
];

let nextOfCache: { tvdb: number; at: string; episode?: SeriesEpisode | undefined } | null = null;

function matchesFilter(
  filter: FilterKey,
  state: AppStateData,
  u: SeriesConfigEntry | undefined,
  s: SeriesItem,
  prompted: ReadonlySet<number>,
): boolean {
  if (filter === '') {
    return true;
  }
  if (filter === 'on') {
    return Boolean(u);
  }
  if (filter === 'off') {
    return !u;
  }
  if (filter === 'miss') {
    return Boolean(u) && !unmonitored(s) && Boolean(s.missing);
  }
  return (
    Boolean(u) &&
    (Boolean(signInForSeries(state, s)) ||
      Boolean(state.health[String(s.tvdbId)]) ||
      held(state, s) ||
      prompted.has(s.tvdbId))
  );
}

export function SeriesScreen() {
  const runtime = useAppRuntime();
  const isLeaving = useRouterState({
    select: (s) =>
      s.status === 'pending' && (s.resolvedLocation?.pathname ?? '') !== s.location.pathname,
  });
  const { state: rawState, svc, isError: rawIsError, error, refetch } = useAppState();
  const isError = rawIsError && !isLeaving;
  const state = asAppState(rawState);
  const cards = useLiveMergedRuns();
  const { ask, reviewSheet } = useDownloadAsk();

  const initialStored = useMemo(() => readStoredState(), []);
  const [queryInput, setQueryInput] = useState(initialStored.q ?? '');
  const [filter, setFilter] = useState<FilterKey>(() => {
    const f = initialStored.filter ?? '';
    return FILTER_OPTIONS.some(([k]) => k === f) ? (f as FilterKey) : '';
  });
  const [service, setService] = useState(initialStored.service ?? '');
  const [view, setView] = useState<'grid' | 'list'>(
    initialStored.view === 'list' ? 'list' : 'grid',
  );
  const [mobileSearchOpen, setMobileSearchOpen] = useState(Boolean(initialStored.q?.trim()));
  const [dlBusyTvdb, setDlBusyTvdb] = useState<number | null>(null);
  const [nextEpisodeCache, setNextEpisodeCache] = useState<{
    tvdb: number;
    at: string;
    episode: SeriesEpisode | undefined;
  } | null>(() =>
    nextOfCache
      ? { tvdb: nextOfCache.tvdb, at: nextOfCache.at, episode: nextOfCache.episode }
      : null,
  );

  useEffect(() => {
    return runtime.registerResetHook(() => {
      nextOfCache = null;
    });
  }, [runtime]);

  const rootRef = useRef<HTMLDivElement | null>(null);
  const desktopSearchRef = useRef<HTMLInputElement | null>(null);
  const mobileSearchRef = useRef<HTMLInputElement | null>(null);
  const filterSelectRef = useRef<HTMLSelectElement | null>(null);
  const notManagedRef = useRef<HTMLHeadingElement | null>(null);
  const scrollRestoredRef = useRef(false);
  const lastScrollTopRef = useRef<number>(initialStored.scroll ?? 0);

  const q = queryInput.trim();

  const availableTags = useMemo(() => {
    if (!state) {
      return [];
    }
    return [
      ...new Set(
        Object.values(state.config.series ?? {})
          .flatMap((entry) => uses(entry))
          .filter(Boolean),
      ),
    ];
  }, [state]);

  const effectiveService = service && availableTags.includes(service) ? service : '';
  const effectiveFilter = FILTER_OPTIONS.some(([k]) => k === filter) ? filter : '';

  const persistRef = useRef<() => void>(() => {});
  useEffect(() => {
    persistRef.current = () => {
      const scroll = scrollRestoredRef.current
        ? lastScrollTopRef.current
        : initialStored.scroll ?? 0;
      writeStoredState({
        q,
        filter: effectiveFilter,
        service: effectiveService,
        view,
        scroll,
      });
    };
    persistRef.current();
  }, [q, effectiveFilter, effectiveService, view, initialStored.scroll]);

  // Track live scrollTop while on #/series and capture before navigation/AppShell resets scrollTop to 0.
  useLayoutEffect(() => {
    const sc =
      rootRef.current?.closest<HTMLElement>('.scroll') ??
      document.querySelector<HTMLElement>('.scroll');
    const isSeriesHash = () => {
      const h = window.location.hash;
      return h === '' || h === '#/' || h === '#/series';
    };
    const onScroll = () => {
      if (scrollRestoredRef.current && sc && isSeriesHash()) {
        lastScrollTopRef.current = sc.scrollTop;
      }
    };
    const onBeforeLeave = () => {
      if (scrollRestoredRef.current && sc && sc.scrollTop > 0) {
        lastScrollTopRef.current = sc.scrollTop;
      }
    };
    const onPageHide = () => {
      onScroll();
      persistRef.current();
    };
    sc?.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('popstate', onBeforeLeave, true);
    window.addEventListener('hashchange', onBeforeLeave, true);
    document.addEventListener('click', onScroll, true);
    window.addEventListener('pagehide', onPageHide);
    return () => {
      sc?.removeEventListener('scroll', onScroll);
      window.removeEventListener('popstate', onBeforeLeave, true);
      window.removeEventListener('hashchange', onBeforeLeave, true);
      document.removeEventListener('click', onScroll, true);
      window.removeEventListener('pagehide', onPageHide);
      persistRef.current();
    };
  }, []);

  // Restore saved scroll position once state is available (after AppShell's passive route effect).
  const hasState = Boolean(state);
  useEffect(() => {
    if (!hasState || scrollRestoredRef.current) {
      return;
    }
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled || scrollRestoredRef.current) {
        return;
      }
      scrollRestoredRef.current = true;
      const sc =
        rootRef.current?.closest<HTMLElement>('.scroll') ??
        document.querySelector<HTMLElement>('.scroll');
      if (sc && initialStored.scroll) {
        sc.scrollTop = initialStored.scroll;
        lastScrollTopRef.current = sc.scrollTop;
      }
    });
    return () => {
      cancelled = true;
    };
  }, [hasState, initialStored.scroll]);

  const byTvdb = useMemo(
    () => new Map<number, SeriesItem>((state?.series ?? []).map((s) => [s.tvdbId, s])),
    [state],
  );

  const cardsByTvdb = useMemo(() => {
    const map = new Map<number, MergedRunCard[]>();
    for (const card of cards) {
      if (card.tvdbId == null) {
        continue;
      }
      const list = map.get(card.tvdbId);
      if (list) {
        list.push(card);
      } else {
        map.set(card.tvdbId, [card]);
      }
    }
    return map;
  }, [cards]);

  const feature = useMemo(() => {
    if (!state || q || effectiveFilter || effectiveService) {
      return null;
    }
    return pickFeature(state, cards, byTvdb);
  }, [state, q, effectiveFilter, effectiveService, cards, byTvdb]);

  // Fetch next episode details for 'next' feature card (at most once per tvdb + nextAiring).
  const featureNextTvdb = feature?.kind === 'next' ? feature.s.tvdbId : null;
  const featureNextAt = feature?.kind === 'next' ? feature.s.nextAiring ?? '' : '';
  const featureNextSeries = feature?.kind === 'next' ? feature.s : null;
  useEffect(() => {
    if (!state || !featureNextSeries || featureNextTvdb === null) {
      return;
    }
    if (
      nextOfCache &&
      nextOfCache.tvdb === featureNextTvdb &&
      nextOfCache.at === featureNextAt
    ) {
      return;
    }
    const targetTvdb = featureNextTvdb;
    const targetAt = featureNextAt;
    nextOfCache = { tvdb: targetTvdb, at: targetAt };
    void runtime.http.request<SeriesEpisode[]>(episodesPath(state, featureNextSeries)).then(
      (eps) => {
        if (nextOfCache?.tvdb !== targetTvdb || nextOfCache.at !== targetAt) {
          return;
        }
        const ep = nextEp(state, eps, targetTvdb);
        nextOfCache = { tvdb: targetTvdb, at: targetAt, episode: ep };
        setNextEpisodeCache({
          tvdb: targetTvdb,
          at: targetAt,
          episode: ep,
        });
      },
      () => {
        if (nextOfCache?.tvdb === targetTvdb && nextOfCache.at === targetAt && !nextOfCache.episode) {
          nextOfCache = null;
        }
      },
    );
  }, [state, featureNextSeries, featureNextTvdb, featureNextAt, runtime]);

  const { managedList, unmanagedList, filteredCount } = useMemo(() => {
    if (!state) {
      return { managedList: [], unmanagedList: [], filteredCount: 0 };
    }
    const lowered = q.toLocaleLowerCase();
    const prompted = new Set<number>(
      cards
        .filter((c) => Boolean(c.prompt) && c.tvdbId != null)
        .map((c) => c.tvdbId as number),
    );
    const list = state.series.filter((s) => {
      const titles = [s.title, ...(s.altTitles ?? [])];
      if (lowered && !titles.some((t) => t.toLocaleLowerCase().includes(lowered))) {
        return false;
      }
      const u = state.config.series?.[String(s.tvdbId)];
      if (effectiveService && !uses(u).includes(effectiveService)) {
        return false;
      }
      return matchesFilter(effectiveFilter, state, u, s, prompted);
    });
    const on = list.filter((s) => Boolean(state.config.series?.[String(s.tvdbId)]));
    const off = list.filter((s) => !state.config.series?.[String(s.tvdbId)]);
    return { managedList: on, unmanagedList: off, filteredCount: list.length };
  }, [state, q, cards, effectiveService, effectiveFilter]);

  const noneTitle = q ? `No Results for “${q}”` : 'No Matching Series';

  useEffect(() => {
    if (state && state.series.length > 0 && filteredCount === 0) {
      say(noneTitle);
    }
  }, [state, filteredCount, noneTitle]);

  const handleSearchChange = (value: string) => {
    setQueryInput(value);
    if (value.trim() && !mobileSearchOpen) {
      setMobileSearchOpen(true);
    }
  };

  const handleToggleMobileSearch = () => {
    if (mobileSearchOpen) {
      setMobileSearchOpen(false);
      setQueryInput('');
    } else {
      setMobileSearchOpen(true);
      window.setTimeout(() => {
        mobileSearchRef.current?.focus();
      }, 0);
    }
  };

  const handleClearFilters = () => {
    setFilter('');
    setService('');
    setQueryInput('');
    window.setTimeout(() => {
      const inputs = [desktopSearchRef.current, mobileSearchRef.current];
      const visibleInput = inputs.find(
        (el) => el && typeof el.checkVisibility === 'function' && el.checkVisibility(),
      );
      (visibleInput ?? filterSelectRef.current)?.focus();
    }, 0);
  };

  const handleDownloadSeriesMissing = (s: SeriesItem) => {
    if (!state || dlBusyTvdb !== null) {
      return;
    }
    setDlBusyTvdb(s.tvdbId);
    void runtime.http
      .request<SeriesEpisode[]>(episodesPath(state, s))
      .then(async (eps) => {
        const sn = home(state, s).sonarr;
        const active = new Set(
          cards
            .filter((c) => (c.instance ?? '') === sn && c.episodeId != null)
            .map((c) => c.episodeId as number),
        );
        const ids = eps
          .filter(
            (x) =>
              x.seasonNumber > 0 &&
              x.monitored &&
              !x.hasFile &&
              aired(x) &&
              !active.has(x.id),
          )
          .map((x) => x.id);
        if (!ids.length) {
          say('Nothing missing');
          return;
        }
        const answer = await ask(ids, { sonarr: sn });
        if (answer.words) {
          say(answer.words);
        }
      })
      .catch((caught: unknown) => {
        say(caught instanceof Error ? caught.message : String(caught));
      })
      .finally(() => {
        setDlBusyTvdb(null);
      });
  };

  if (!state && isError) {
    const status = error instanceof HttpError ? error.status : 0;
    const message = error instanceof Error ? error.message : String(error);
    return (
      <FailedScreen
        label="Series"
        title={status === 502 ? 'Can’t Reach Sonarr' : 'Can’t Load Series'}
        message={message}
        onRetry={() => {
          void refetch();
        }}
      />
    );
  }

  const renderTile = (s: SeriesItem) => {
    if (!state) {
      return null;
    }
    const u = state.config.series?.[String(s.tvdbId)];
    const mine = cardsByTvdb.get(s.tvdbId) ?? [];
    const st: TileState = u ? tileState(state, s, mine) : {};
    const rel = release(state, s.tvdbId, s.nextAiring);
    const missingCount = u && !unmonitored(s) ? s.missing ?? 0 : 0;
    const sub =
      st.sub ||
      (rel && upcoming(rel) ? soon(rel) : u?.service ? svc(u.service) : s.network || '');
    const srName = [
      s.title,
      missingCount ? plural(missingCount, 'missing episode', 'missing episodes') : '',
      st.flag?.[2],
      sub,
    ]
      .filter(Boolean)
      .join(', ');

    if (view === 'list') {
      return (
        <div key={s.tvdbId} data-tvdb={s.tvdbId}>
          <a className="tile row" href={`#/series/${String(s.tvdbId)}`}>
            <MiniThumb series={s} />
            <span className="t">
              <b className="ell">{s.title}</b>
              <span className="sub ell">{st.flag?.[2] || sub}</span>
            </span>
            {missingCount > 0 ? (
              <span className="count">{`${String(missingCount)} missing`}</span>
            ) : null}
          </a>
        </div>
      );
    }

    const clampedLine =
      st.line == null ? null : Math.max(0, Math.min(100, st.line || 0));

    return (
      <div key={s.tvdbId} data-tvdb={s.tvdbId}>
        <a className="tile" href={`#/series/${String(s.tvdbId)}`}>
          {s.poster ? (
            <div className="poster" aria-hidden="true">
              <SafeImage src={s.poster} alt="" />
              {missingCount > 0 ? (
                <span className="count">{`${String(missingCount)} missing`}</span>
              ) : null}
              {st.flag ? (
                <span className={`flag ${st.flag[0]}`}>
                  <Icon name={st.flag[1]} />
                  {st.flag[2]}
                </span>
              ) : null}
              {clampedLine !== null ? (
                <progress className="line" value={clampedLine} max={100} aria-hidden="true" />
              ) : null}
            </div>
          ) : (
            <div className="poster type" data-hue={posterHue(s.tvdbId)} aria-hidden="true">
              <span className="k">{s.year ?? ''}</span>
              <span className="pt">{s.title}</span>
              {missingCount > 0 ? (
                <span className="count">{`${String(missingCount)} missing`}</span>
              ) : null}
              {st.flag ? (
                <span className={`flag ${st.flag[0]}`}>
                  <Icon name={st.flag[1]} />
                  {st.flag[2]}
                </span>
              ) : null}
              {clampedLine !== null ? (
                <progress className="line" value={clampedLine} max={100} aria-hidden="true" />
              ) : null}
            </div>
          )}
          {s.poster ? (
            <div className="name ell" aria-hidden="true">
              {s.title}
            </div>
          ) : null}
          <span className="sr">{srName}</span>
          <div className="sub ell" aria-hidden="true">
            {sub}
          </div>
        </a>
      </div>
    );
  };

  const renderFeature = () => {
    if (!state || !feature) {
      return null;
    }
    const { kind, s, c } = feature;
    const signTag = kind === 'sign' ? signInForSeries(state, s) : '';
    const rel = kind === 'next' ? release(state, s.tvdbId, s.nextAiring) : null;
    const nextMatch =
      nextEpisodeCache && nextEpisodeCache.tvdb === s.tvdbId
        ? nextEpisodeCache.episode
        : undefined;
    const seriesCfg = state.config.series?.[String(s.tvdbId)];

    let statusTone: GlyphTone;
    let statusClass: string;
    let statusIcon: IconName;
    let statusBody: React.ReactNode;

    if (kind === 'ask') {
      statusTone = 'warn';
      statusClass = 'status warn';
      statusIcon = 'ask';
      statusBody = 'Needs Your Answer';
    } else if (kind === 'sign') {
      statusTone = 'bad';
      statusClass = 'status bad';
      statusIcon = 'key';
      statusBody = 'Needs Sign-In';
    } else if (kind === 'fail') {
      statusTone = 'bad';
      statusClass = 'status bad';
      statusIcon = 'bang';
      statusBody = 'Failing';
    } else if (kind === 'held') {
      statusTone = 'warn';
      statusClass = 'status warn';
      statusIcon = 'pause';
      statusBody = 'New Episodes Held';
    } else if (kind === 'run') {
      statusTone = 'neutral';
      statusClass = 'status';
      statusIcon = 'down';
      statusBody = (
        <>
          {'Downloading · '}
          <span className="num">{pct(progress(c))}</span>
        </>
      );
    } else {
      statusTone = 'neutral';
      statusClass = 'status';
      statusIcon = 'clock';
      statusBody = `New Episode ${rel ? soon(rel) : ''}`;
    }

    let meta = '';
    if (kind === 'sign') {
      meta = svc(signTag.split('@')[0] ?? '');
    } else if (kind === 'fail') {
      meta = state.health[String(s.tvdbId)]?.cause ?? '';
    } else if (kind === 'held') {
      meta = `Sonarr now numbers it in ${orderName(s, s.order)}`;
    } else if (c) {
      meta = `${epLine(c.sxxeyy, c.title)} · ${svc(c.service ?? '')}`;
    } else if (nextMatch && seriesCfg?.service) {
      meta = `${epLine(code(nextMatch), nextMatch.title)} · ${svc(seriesCfg.service)}`;
    }

    const ambientSrc = s.fanart || s.poster;
    const isAskOrSign = kind === 'ask' || kind === 'sign';
    const currentHash = typeof window !== 'undefined' ? window.location.hash || '#/series' : '#/series';

    return (
      <section className="stage card feature" aria-labelledby="ft-h">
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
            <span className={statusClass}>
              <Glyph tone={statusTone} icon={statusIcon} />
              {statusBody}
            </span>
            <SeriesLogoHeading series={s} as="h2" showArt={Boolean(s.fanart)} />
            {meta ? <div className="meta">{meta}</div> : null}
            {kind === 'run' ? (
              <progress
                className="bar"
                value={Math.max(0, Math.min(100, progress(c)))}
                max={100}
                aria-hidden="true"
              />
            ) : null}
            <div className="acts">
              {kind === 'ask' ? (
                <a className="btn primary" href="#/downloads">
                  Answer
                </a>
              ) : null}
              {kind === 'sign' ? (
                <a
                  className="btn primary"
                  href={`#/services?signin=${encodeURIComponent(signTag)}&return=${encodeURIComponent(currentHash)}`}
                >
                  Sign In
                </a>
              ) : null}
              {kind === 'next' && s.missing && !unmonitored(s) ? (
                <button
                  className="btn"
                  type="button"
                  data-dl-series={s.tvdbId}
                  aria-disabled={dlBusyTvdb === s.tvdbId ? 'true' : undefined}
                  onClick={() => {
                    handleDownloadSeriesMissing(s);
                  }}
                >
                  <Icon name="down" />
                  Download Missing
                </button>
              ) : null}
              <a
                className={isAskOrSign ? 'btn' : 'btn primary'}
                href={`#/series/${String(s.tvdbId)}`}
              >
                {kind === 'held' ? 'Check Numbering' : 'Open Series'}
              </a>
            </div>
          </div>
        </div>
      </section>
    );
  };

  return (
    <div ref={rootRef}>
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Series
        </h1>
        <div className="tb-acts">
          <a
            className="jump"
            href="#not-managed"
            data-jump=""
            hidden={!unmanagedList.length || !managedList.length}
            onClick={(event) => {
              event.preventDefault();
              notManagedRef.current?.scrollIntoView({ block: 'start' });
              notManagedRef.current?.focus({ preventScroll: true });
            }}
          >
            {'Available to Manage '}
            <span className="num">{unmanagedList.length}</span>
            <Icon name="chev" />
          </a>
          <form
            className="search wide-only"
            role="search"
            onSubmit={(event) => {
              event.preventDefault();
            }}
          >
            <Icon name="search" />
            <input
              ref={desktopSearchRef}
              type="search"
              aria-label="Search Series"
              placeholder="Search"
              autoComplete="off"
              spellCheck={false}
              value={queryInput}
              onChange={(event) => {
                handleSearchChange(event.target.value);
              }}
            />
          </form>
          <button
            className="icon-btn narrow-only"
            type="button"
            data-open=""
            aria-label="Search"
            aria-expanded={mobileSearchOpen}
            aria-controls="series-box"
            onClick={handleToggleMobileSearch}
          >
            <Icon name="search" />
          </button>
        </div>
      </div>

      <div id="series-box" className="narrow-only" hidden={!mobileSearchOpen}>
        <form
          className="search"
          role="search"
          onSubmit={(event) => {
            event.preventDefault();
          }}
        >
          <Icon name="search" />
          <input
            ref={mobileSearchRef}
            type="search"
            aria-label="Search Series"
            placeholder="Search"
            autoComplete="off"
            spellCheck={false}
            value={queryInput}
            onChange={(event) => {
              handleSearchChange(event.target.value);
            }}
          />
        </form>
      </div>

      <div className="fbar" data-bar="">
        {state ? (
          <>
            <select
              ref={filterSelectRef}
              className="btn sm"
              data-f=""
              aria-label="Show"
              value={effectiveFilter}
              onChange={(event) => {
                setFilter(event.target.value as FilterKey);
              }}
            >
              {FILTER_OPTIONS.map(([key, label]) => (
                <option key={key} value={key}>
                  {label}
                </option>
              ))}
            </select>
            <select
              className="btn sm"
              data-s=""
              aria-label="Service"
              value={effectiveService}
              onChange={(event) => {
                setService(event.target.value);
              }}
            >
              <option value="">All Services</option>
              {availableTags.map((tag) => (
                <option key={tag} value={tag}>
                  {svc(tag)}
                </option>
              ))}
            </select>
            <button
              className="btn sm"
              type="button"
              data-view=""
              aria-pressed={view === 'list'}
              onClick={() => {
                setView((prev) => (prev === 'list' ? 'grid' : 'list'));
              }}
            >
              List
            </button>
          </>
        ) : null}
      </div>

      <div data-body="">
        {!state ? (
          <>
            <div className="sk feature-sk" aria-hidden="true" />
            <div className="sec" aria-hidden="true">
              <i className="sk" />
            </div>
            <div className="grid" aria-hidden="true">
              {Array.from({ length: 9 }, (_, i) => (
                <div key={i}>
                  <div className="poster sk" />
                  <i className="sk" />
                </div>
              ))}
            </div>
            <span className="sr" role="status">
              Loading series
            </span>
          </>
        ) : state.series.length === 0 ? (
          <EmptyState
            icon="series"
            title="No Series in Sonarr"
            text="Add a series in Sonarr and it appears here."
          />
        ) : filteredCount === 0 ? (
          <EmptyState
            icon="search"
            title={noneTitle}
            action={
              <button className="btn" type="button" data-clear="" onClick={handleClearFilters}>
                {`Clear ${q ? 'Search' : 'Filters'}`}
              </button>
            }
          />
        ) : (
          <>
            <div data-k="ft">{renderFeature()}</div>
            {managedList.length > 0 ? (
              <section aria-labelledby="managed">
                <div className="sec">
                  <h2 id="managed" tabIndex={-1}>
                    {'Managed '}
                    <span className="n num" aria-hidden="true">
                      {managedList.length}
                    </span>
                  </h2>
                </div>
                <div className={`grid ${view}`}>{managedList.map(renderTile)}</div>
              </section>
            ) : null}
            {unmanagedList.length > 0 ? (
              <section aria-labelledby="not-managed">
                <div className="sec">
                  <h2 ref={notManagedRef} id="not-managed" tabIndex={-1}>
                    {'Available to Manage '}
                    <span className="n num" aria-hidden="true">
                      {unmanagedList.length}
                    </span>
                  </h2>
                </div>
                <div className={`grid ${view}`}>{unmanagedList.map(renderTile)}</div>
              </section>
            ) : null}
          </>
        )}
      </div>
      {reviewSheet}
    </div>
  );
}
