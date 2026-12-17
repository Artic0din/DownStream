import {
  createHashHistory,
  createRootRoute,
  createRoute,
  createRouter,
  redirect,
  useParams,
  useSearch,
  type RouterHistory,
} from '@tanstack/react-router';
import { lazy, Suspense, useEffect, type ComponentType, type ReactNode } from 'react';
import { AppShell } from '../app/AppShell';
import { useNavigation } from '../app/NavigationContext';
import type { DownloaderScreenProps } from '../features/downloader/index';
import type { DownloadsScreenProps } from '../features/downloads/index';
import type { MovieDetailScreenProps, MoviesScreenProps } from '../features/movies/index';
import type { ProfilesScreenProps, QualityScreenProps } from '../features/quality/index';
import type {
  EpisodeDetailViewProps,
  SeriesDetailScreenProps,
} from '../features/series/index';
import type { ServicesScreenProps } from '../features/services/index';
import type { SettingsPart, SettingsScreenProps } from '../features/settings/index';
import { ROUTER_PRELOAD_STALE_TIME_MS } from '../query/client';

const DIGITS_RE = /^\d+$/;
const RUN_ID_RE = /^[\w-]+$/;

function lazyScreen<P extends object>(
  loader: () => Promise<ComponentType<P>>,
): {
  load: () => Promise<void>;
  Component: (props: P) => ReactNode;
} {
  let loaded: ComponentType<P> | null = null;
  let inflight: Promise<ComponentType<P>> | null = null;
  let failed = false;

  const ensure = (): Promise<ComponentType<P>> => {
    if (loaded) {
      return Promise.resolve(loaded);
    }
    if (!inflight) {
      failed = false;
      inflight = loader()
        .then((mod) => {
          loaded = mod;
          return mod;
        })
        .catch((err: unknown) => {
          inflight = null;
          failed = true;
          throw err;
        });
    }
    return inflight;
  };

  const LazyComponent = lazy(async () => ({ default: await ensure() }));

  return {
    load: async () => {
      try {
        await ensure();
      } catch {
        // Vite already dispatched vite:preloadError for stale chunks; let the shell banner handle recovery.
      }
    },
    Component: function LazyRouteWrapper(props: P) {
      if (loaded) {
        const Comp = loaded;
        return <Comp {...props} />;
      }
      if (failed) {
        return null;
      }
      return (
        <Suspense
          fallback={
            <h1 className="sr" id="view-h" data-lazy-fallback="" tabIndex={-1}>
              DownStream
            </h1>
          }
        >
          <LazyComponent {...props} />
        </Suspense>
      );
    },
  };
}

function readStringRecord(value: unknown, key: string): string | undefined {
  if (typeof value !== 'object' || value === null) {
    return undefined;
  }
  const entry = (value as Record<string, unknown>)[key];
  return typeof entry === 'string' && entry.length > 0 ? entry : undefined;
}

// Slice A feature barrels
const HomeScreen = lazyScreen(() =>
  import('../features/home/index').then((m) => m.HomeScreen),
);
const SeriesScreen = lazyScreen(() =>
  import('../features/series/index').then((m) => m.SeriesScreen),
);
const SeriesDetailScreen = lazyScreen<SeriesDetailScreenProps>(() =>
  import('../features/series/index').then((m) => m.SeriesDetailScreen),
);
const EpisodeDetailView = lazyScreen<EpisodeDetailViewProps>(() =>
  import('../features/series/index').then((m) => m.EpisodeDetailView),
);
const MoviesScreen = lazyScreen<MoviesScreenProps>(() =>
  import('../features/movies/index').then((m) => m.MoviesScreen),
);
const MovieDetailScreen = lazyScreen<MovieDetailScreenProps>(() =>
  import('../features/movies/index').then((m) => m.MovieDetailScreen),
);
const ScheduleScreen = lazyScreen(() =>
  import('../features/schedule/index').then((m) => m.ScheduleScreen),
);

// Slice B feature barrels
const DownloadsScreen = lazyScreen<DownloadsScreenProps>(() =>
  import('../features/downloads/index').then((m) => m.DownloadsScreen),
);
const CatchUpScreen = lazyScreen(() =>
  import('../features/catchup/index').then((m) => m.CatchUpScreen),
);
const UpgradesScreen = lazyScreen(() =>
  import('../features/upgrades/index').then((m) => m.UpgradesScreen),
);
const LanguagesScreen = lazyScreen(() =>
  import('../features/languages/index').then((m) => m.LanguagesScreen),
);
const StatsScreen = lazyScreen(() =>
  import('../features/stats/index').then((m) => m.StatsScreen),
);
const ServicesScreen = lazyScreen<ServicesScreenProps>(() =>
  import('../features/services/index').then((m) => m.ServicesScreen),
);
const DevicesScreen = lazyScreen(() =>
  import('../features/devices/index').then((m) => m.DevicesScreen),
);

// Slice C feature barrels
const SettingsScreen = lazyScreen<SettingsScreenProps>(() =>
  import('../features/settings/index').then((m) => m.SettingsScreen),
);
const QualityScreen = lazyScreen<QualityScreenProps>(() =>
  import('../features/quality/index').then((m) => m.QualityScreen),
);
const ProfilesScreen = lazyScreen<ProfilesScreenProps>(() =>
  import('../features/quality/index').then((m) => m.ProfilesScreen),
);
const AudioScreen = lazyScreen(() =>
  import('../features/audio/index').then((m) => m.AudioScreen),
);
const OptionsScreen = lazyScreen(() =>
  import('../features/options/index').then((m) => m.OptionsScreen),
);
const DownloaderScreen = lazyScreen<DownloaderScreenProps>(() =>
  import('../features/downloader/index').then((m) => m.DownloaderScreen),
);
const BackupsScreen = lazyScreen(() =>
  import('../features/backups/index').then((m) => m.BackupsScreen),
);
const NotificationsScreen = lazyScreen(() =>
  import('../features/notifications/index').then((m) => m.NotificationsScreen),
);

/**
 * Plain URLSearchParams parser (zero JSON serialization) so deep links like
 * `#/services?signin=ATVP&return=%23%2Fseries%2F900001%2Fsetup` round-trip
 * cleanly without JSON quotes.
 */
export function parsePlainSearch(searchStr: string): Record<string, string> {
  const raw = searchStr.startsWith('?') ? searchStr.slice(1) : searchStr;
  if (!raw) {
    return {};
  }
  const params = new URLSearchParams(raw);
  const result: Record<string, string> = {};
  for (const [key, value] of params.entries()) {
    result[key] = value;
  }
  return result;
}

/**
 * Plain URLSearchParams serializer (zero JSON serialization).
 */
export function stringifyPlainSearch(search: Record<string, unknown>): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(search)) {
    if (value === undefined || value === null) {
      continue;
    }
    if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
      params.set(key, String(value));
    }
  }
  const encoded = params.toString();
  return encoded ? `?${encoded}` : '';
}

export interface ServicesSearch {
  signin?: string;
  return?: string;
}

function redirectToHome(): never {
  redirect({ to: '/', replace: true, throw: true });
  throw new Error('Unreachable redirect');
}

function redirectToSeries(): never {
  redirect({ to: '/series', replace: true, throw: true });
  throw new Error('Unreachable redirect');
}

const rootRoute = createRootRoute({
  component: AppShell,
});

const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  loader: HomeScreen.load,
  component: HomeScreen.Component,
});

// 1. Series & Series Detail
const seriesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/series',
  loader: SeriesScreen.load,
  component: SeriesScreen.Component,
});

const seriesDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/series/$tvdb',
  beforeLoad: ({ params }) => {
    if (!DIGITS_RE.test(params.tvdb)) {
      redirectToSeries();
    }
  },
  loader: SeriesDetailScreen.load,
  component: function SeriesDetailRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tvdb = readStringRecord(params, 'tvdb') ?? '';
    return <SeriesDetailScreen.Component tvdb={tvdb} />;
  },
});

const seriesEpisodesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/series/$tvdb/episodes',
  beforeLoad: ({ params }) => {
    if (!DIGITS_RE.test(params.tvdb)) {
      redirectToSeries();
    }
  },
  loader: SeriesDetailScreen.load,
  component: function SeriesEpisodesRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tvdb = readStringRecord(params, 'tvdb') ?? '';
    return <SeriesDetailScreen.Component tvdb={tvdb} view="episodes" />;
  },
});

const episodeDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/series/$tvdb/episodes/$episodeId',
  beforeLoad: ({ params }) => {
    if (!DIGITS_RE.test(params.tvdb) || !DIGITS_RE.test(params.episodeId)) {
      redirectToSeries();
    }
  },
  loader: EpisodeDetailView.load,
  component: function EpisodeDetailRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tvdb = readStringRecord(params, 'tvdb') ?? '';
    const episodeId = readStringRecord(params, 'episodeId') ?? '';
    return <EpisodeDetailView.Component tvdb={tvdb} episodeId={episodeId} />;
  },
});

const seriesSetupRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/series/$tvdb/setup',
  beforeLoad: ({ params }) => {
    if (!DIGITS_RE.test(params.tvdb)) {
      redirectToSeries();
    }
  },
  loader: SeriesDetailScreen.load,
  component: function SeriesSetupRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tvdb = readStringRecord(params, 'tvdb') ?? '';
    return <SeriesDetailScreen.Component tvdb={tvdb} view="setup" />;
  },
});

// 2. Movies
const moviesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/movies',
  loader: MoviesScreen.load,
  component: function MoviesRouteComponent() {
    return <MoviesScreen.Component />;
  },
});

const movieDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/movies/$tmdb',
  beforeLoad: ({ params }) => {
    if (!DIGITS_RE.test(params.tmdb)) {
      redirectToSeries();
    }
  },
  loader: MovieDetailScreen.load,
  component: function MovieDetailRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tmdb = readStringRecord(params, 'tmdb') ?? '';
    return <MovieDetailScreen.Component tmdb={tmdb} />;
  },
});

// 3. Schedule
const scheduleRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/schedule',
  loader: ScheduleScreen.load,
  component: ScheduleScreen.Component,
});

// 4. Downloads & sub-screens
const downloadsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads',
  loader: DownloadsScreen.load,
  component: function DownloadsRouteComponent() {
    return <DownloadsScreen.Component />;
  },
});

const downloadsWaitingRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/waiting',
  loader: DownloadsScreen.load,
  component: function DownloadsWaitingRouteComponent() {
    return <DownloadsScreen.Component view="waiting" />;
  },
});

const downloadsLogRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/log/$run',
  beforeLoad: ({ params }) => {
    if (!RUN_ID_RE.test(params.run)) {
      redirectToSeries();
    }
  },
  loader: DownloadsScreen.load,
  component: function DownloadsLogRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const run = readStringRecord(params, 'run');
    return <DownloadsScreen.Component {...(run === undefined ? {} : { run })} />;
  },
});

const catchUpRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/catchup',
  loader: CatchUpScreen.load,
  component: CatchUpScreen.Component,
});

const upgradesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/upgrades',
  loader: UpgradesScreen.load,
  component: UpgradesScreen.Component,
});

const statsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/stats',
  loader: StatsScreen.load,
  component: StatsScreen.Component,
});

const languagesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/languages',
  loader: LanguagesScreen.load,
  component: LanguagesScreen.Component,
});

// 5. Services & Devices
const servicesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/services',
  validateSearch: (search: Record<string, unknown>): ServicesSearch => {
    const validated: ServicesSearch = {};
    const signin = readStringRecord(search, 'signin');
    const returnTo = readStringRecord(search, 'return');
    if (signin !== undefined) {
      validated.signin = signin;
    }
    if (returnTo !== undefined) {
      validated.return = returnTo;
    }
    return validated;
  },
  loader: ServicesScreen.load,
  component: function ServicesRouteComponent() {
    const search: unknown = useSearch({ strict: false });
    const signin = readStringRecord(search, 'signin');
    const returnTo = readStringRecord(search, 'return');
    return (
      <ServicesScreen.Component
        {...(signin === undefined ? {} : { signin })}
        {...(returnTo === undefined ? {} : { returnTo })}
      />
    );
  },
});

const devicesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/services/devices',
  loader: DevicesScreen.load,
  component: DevicesScreen.Component,
});

// 6. Settings & sections
function createSettingsSectionRoute(part: SettingsPart) {
  return createRoute({
    getParentRoute: () => rootRoute,
    path: `/settings/${part}`,
    loader: SettingsScreen.load,
    component: function SettingsSectionComponent() {
      return <SettingsScreen.Component part={part} />;
    },
  });
}

const settingsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings',
  loader: SettingsScreen.load,
  component: function SettingsRouteComponent() {
    return <SettingsScreen.Component />;
  },
});

const settingsConnectionsRoute = createSettingsSectionRoute('connections');
const settingsDownloadsRoute = createSettingsSectionRoute('downloads');
const settingsAutomationRoute = createSettingsSectionRoute('automation');
const settingsAvailabilityRoute = createSettingsSectionRoute('availability');
const settingsMaintenanceRoute = createSettingsSectionRoute('maintenance');
const settingsAccountRoute = createSettingsSectionRoute('account');
const settingsDisplayRoute = createSettingsSectionRoute('display');

// 7. Quality & Download Profiles
const qualityRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/quality',
  loader: QualityScreen.load,
  component: function QualityRouteComponent() {
    return <QualityScreen.Component />;
  },
});

const qualityNewRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/quality/new',
  loader: QualityScreen.load,
  component: function QualityNewRouteComponent() {
    return <QualityScreen.Component ladder="new" />;
  },
});

const qualityLadderRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/quality/$ladder',
  beforeLoad: ({ params }) => {
    if (!DIGITS_RE.test(params.ladder)) {
      redirectToSeries();
    }
  },
  loader: QualityScreen.load,
  component: function QualityLadderRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const ladder = readStringRecord(params, 'ladder');
    return <QualityScreen.Component {...(ladder === undefined ? {} : { ladder })} />;
  },
});

const profilesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/profiles',
  loader: ProfilesScreen.load,
  component: function ProfilesRouteComponent() {
    return <ProfilesScreen.Component />;
  },
});

const profilesLadderRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/profiles/$ladder',
  beforeLoad: ({ params }) => {
    if (!DIGITS_RE.test(params.ladder)) {
      redirectToSeries();
    }
  },
  loader: ProfilesScreen.load,
  component: function ProfilesLadderRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const ladder = readStringRecord(params, 'ladder');
    return <ProfilesScreen.Component {...(ladder === undefined ? {} : { ladder })} />;
  },
});

const profilesNewPresetRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/profiles/new/$preset',
  loader: ProfilesScreen.load,
  component: function ProfilesNewPresetRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const preset = readStringRecord(params, 'preset');
    return <ProfilesScreen.Component {...(preset === undefined ? {} : { preset })} />;
  },
});

// 8. Audio, Options, Downloader, Backups, Notifications
const audioRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/audio',
  loader: AudioScreen.load,
  component: AudioScreen.Component,
});

const optionsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/options',
  loader: OptionsScreen.load,
  component: OptionsScreen.Component,
});

const downloaderRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/downloader',
  loader: DownloaderScreen.load,
  component: function DownloaderRouteComponent() {
    return <DownloaderScreen.Component />;
  },
});

const downloaderYamlRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/downloader/yaml',
  loader: DownloaderScreen.load,
  component: function DownloaderYamlRouteComponent() {
    return <DownloaderScreen.Component view="yaml" />;
  },
});

const backupsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/backups',
  loader: BackupsScreen.load,
  component: BackupsScreen.Component,
});

const notificationsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/notifications',
  loader: NotificationsScreen.load,
  component: NotificationsScreen.Component,
});

// 9. Legacy /inbox route opens the Notification Bell overlay over Home.
const inboxRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/inbox',
  loader: HomeScreen.load,
  component: function InboxBellRouteComponent() {
    const { openBell } = useNavigation();
    useEffect(() => {
      openBell();
    }, [openBell]);
    return <HomeScreen.Component />;
  },
});

// Catch-all redirect to /
const catchAllRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '$',
  beforeLoad: () => {
    redirectToHome();
  },
  component: () => null,
});

export const routeTree = rootRoute.addChildren([
  indexRoute,
  seriesRoute,
  seriesDetailRoute,
  seriesEpisodesRoute,
  episodeDetailRoute,
  seriesSetupRoute,
  moviesRoute,
  movieDetailRoute,
  scheduleRoute,
  downloadsRoute,
  downloadsWaitingRoute,
  downloadsLogRoute,
  catchUpRoute,
  upgradesRoute,
  statsRoute,
  languagesRoute,
  servicesRoute,
  devicesRoute,
  settingsRoute,
  settingsConnectionsRoute,
  settingsDownloadsRoute,
  settingsAutomationRoute,
  settingsAvailabilityRoute,
  settingsMaintenanceRoute,
  settingsAccountRoute,
  settingsDisplayRoute,
  qualityRoute,
  qualityNewRoute,
  qualityLadderRoute,
  profilesRoute,
  profilesLadderRoute,
  profilesNewPresetRoute,
  audioRoute,
  optionsRoute,
  downloaderRoute,
  downloaderYamlRoute,
  backupsRoute,
  notificationsRoute,
  inboxRoute,
  catchAllRoute,
]);

export interface CreateAppRouterOptions {
  history?: RouterHistory;
}

let fallbackHistoryInstalled = false;
let inputTrackerInstalled = false;
let lastInputWasKeyboard = false;
let suppressNextTransition = false;

function installInputTracker(): void {
  if (inputTrackerInstalled || typeof window === 'undefined') {
    return;
  }
  inputTrackerInstalled = true;
  window.addEventListener(
    'keydown',
    () => {
      lastInputWasKeyboard = true;
    },
    true,
  );
  window.addEventListener(
    'pointerdown',
    () => {
      lastInputWasKeyboard = false;
    },
    true,
  );
}

export function isLastInputKeyboard(): boolean {
  return lastInputWasKeyboard;
}

export function suppressNextViewTransition(): void {
  suppressNextTransition = true;
}

function installFallbackHistoryIndex(): void {
  if (
    fallbackHistoryInstalled ||
    typeof window === 'undefined' ||
    ('navigation' in window && Boolean((window as { navigation?: unknown }).navigation))
  ) {
    return;
  }
  fallbackHistoryInstalled = true;
  let maxIndex = -1;
  let currentIndex = -1;
  const origReplace = window.history.replaceState.bind(window.history);
  window.history.replaceState = (
    data: unknown,
    unused: string,
    url?: string | URL | null,
  ) => {
    const obj = data && typeof data === 'object' ? (data as Record<string, unknown>) : {};
    const nextData =
      'index' in obj ? obj : { ...obj, index: currentIndex >= 0 ? currentIndex : ++maxIndex };
    origReplace(nextData, unused, url);
  };
  const mark = () => {
    const s = window.history.state as { index?: unknown } | null;
    if (typeof s?.index === 'number') {
      currentIndex = s.index;
      if (s.index > maxIndex) {
        maxIndex = s.index;
      }
    } else {
      currentIndex = ++maxIndex;
      origReplace({ ...(s && typeof s === 'object' ? s : {}), index: currentIndex }, '');
    }
  };
  mark();
  window.addEventListener('popstate', mark);
  window.addEventListener('hashchange', mark);
}

function createDownStreamHashHistory(): RouterHistory {
  installFallbackHistoryIndex();
  const history = createHashHistory();
  const baseCreateHref = history.createHref.bind(history);
  history.createHref = (path: string) => baseCreateHref(path).replace(/^\/(?=#)/, '');
  return history;
}

export function createAppRouter(options: CreateAppRouterOptions = {}) {
  installInputTracker();
  const router = createRouter({
    routeTree,
    history: options.history ?? createDownStreamHashHistory(),
    defaultPreload: 'intent',
    defaultPreloadStaleTime: ROUTER_PRELOAD_STALE_TIME_MS,
    parseSearch: parsePlainSearch,
    stringifySearch: stringifyPlainSearch,
  });

  // Snapshot keyboard vs pointer intent synchronously when navigation begins, before async loaders run.
  let navAllowTransition = true;
  router.subscribe('onBeforeNavigate', () => {
    if (suppressNextTransition) {
      suppressNextTransition = false;
      navAllowTransition = false;
    } else {
      navAllowTransition = !lastInputWasKeyboard;
    }
  });

  let activeTransition: ViewTransition | null = null;
  const routerAny = router as unknown as {
    shouldViewTransition?: unknown;
    startViewTransition: (fn: () => unknown) => unknown;
  };
  routerAny.startViewTransition = (fn: () => unknown) => {
    const requested = routerAny.shouldViewTransition ?? router.options.defaultViewTransition;
    routerAny.shouldViewTransition = undefined;
    const reducedMotion =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const should = Boolean(requested) && navAllowTransition && !reducedMotion;
    if (activeTransition) {
      try {
        activeTransition.skipTransition();
      } catch {
        // Ignore already-settled transitions.
      }
      activeTransition = null;
    }
    if (
      should &&
      typeof document !== 'undefined' &&
      typeof document.startViewTransition === 'function'
    ) {
      const state = { ran: false };
      const wrapped = () => {
        state.ran = true;
        return fn();
      };
      const vt = (
        document.startViewTransition as (cb: () => unknown) => ViewTransition | undefined
      )(wrapped);
      if (vt) {
        activeTransition = vt;
        void vt.finished.finally(() => {
          if (activeTransition === vt) {
            activeTransition = null;
          }
        });
      }
      if (!vt && !state.ran && typeof window !== 'undefined') {
        window.dispatchEvent(new Event('downstream:transition-skipped'));
      }
      return vt?.updateCallbackDone;
    }
    return fn();
  };

  return router;
}

export type AppRouter = ReturnType<typeof createAppRouter>;
