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
import { lazy, Suspense, type ComponentType, type ReactNode } from 'react';
import { AppShell } from '../app/AppShell';
import type { DownloaderScreenProps } from '../features/downloader/index';
import type { DownloadsScreenProps } from '../features/downloads/index';
import type { MoviesScreenProps } from '../features/movies/index';
import type { ProfilesScreenProps, QualityScreenProps } from '../features/quality/index';
import type { SeriesDetailScreenProps } from '../features/series/index';
import type { ServicesScreenProps } from '../features/services/index';
import type { SettingsPart, SettingsScreenProps } from '../features/settings/index';
import { ROUTER_PRELOAD_STALE_TIME_MS } from '../query/client';

const DIGITS_RE = /^\d+$/;
const RUN_ID_RE = /^[\w-]+$/;

function lazyScreen<P extends object>(
  loader: () => Promise<ComponentType<P>>,
): (props: P) => ReactNode {
  const LazyComponent = lazy(async () => ({ default: await loader() }));
  return function LazyRouteWrapper(props: P) {
    return (
      <Suspense fallback={null}>
        <LazyComponent {...props} />
      </Suspense>
    );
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
const SeriesScreen = lazyScreen(() =>
  import('../features/series/index').then((m) => m.SeriesScreen),
);
const SeriesDetailScreen = lazyScreen<SeriesDetailScreenProps>(() =>
  import('../features/series/index').then((m) => m.SeriesDetailScreen),
);
const MoviesScreen = lazyScreen<MoviesScreenProps>(() =>
  import('../features/movies/index').then((m) => m.MoviesScreen),
);
const ScheduleScreen = lazyScreen(() =>
  import('../features/schedule/index').then((m) => m.ScheduleScreen),
);
const InboxScreen = lazyScreen(() =>
  import('../features/inbox/index').then((m) => m.InboxScreen),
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
  beforeLoad: () => {
    redirectToSeries();
  },
  component: () => null,
});

// 1. Series & Series Detail
const seriesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/series',
  component: SeriesScreen,
});

const seriesDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/series/$tvdb',
  beforeLoad: ({ params }) => {
    if (!DIGITS_RE.test(params.tvdb)) {
      redirectToSeries();
    }
  },
  component: function SeriesDetailRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tvdb = readStringRecord(params, 'tvdb') ?? '';
    return <SeriesDetailScreen tvdb={tvdb} />;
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
  component: function SeriesEpisodesRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tvdb = readStringRecord(params, 'tvdb') ?? '';
    return <SeriesDetailScreen tvdb={tvdb} view="episodes" />;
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
  component: function SeriesSetupRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tvdb = readStringRecord(params, 'tvdb') ?? '';
    return <SeriesDetailScreen tvdb={tvdb} view="setup" />;
  },
});

// 2. Movies
const moviesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/movies',
  component: function MoviesRouteComponent() {
    return <MoviesScreen />;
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
  component: function MovieDetailRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const tmdb = readStringRecord(params, 'tmdb');
    return <MoviesScreen {...(tmdb === undefined ? {} : { tmdb })} />;
  },
});

// 3. Schedule
const scheduleRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/schedule',
  component: ScheduleScreen,
});

// 4. Downloads & sub-screens
const downloadsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads',
  component: function DownloadsRouteComponent() {
    return <DownloadsScreen />;
  },
});

const downloadsWaitingRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/waiting',
  component: function DownloadsWaitingRouteComponent() {
    return <DownloadsScreen view="waiting" />;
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
  component: function DownloadsLogRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const run = readStringRecord(params, 'run');
    return <DownloadsScreen {...(run === undefined ? {} : { run })} />;
  },
});

const catchUpRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/catchup',
  component: CatchUpScreen,
});

const upgradesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/upgrades',
  component: UpgradesScreen,
});

const statsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/stats',
  component: StatsScreen,
});

const languagesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/downloads/languages',
  component: LanguagesScreen,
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
  component: function ServicesRouteComponent() {
    const search: unknown = useSearch({ strict: false });
    const signin = readStringRecord(search, 'signin');
    const returnTo = readStringRecord(search, 'return');
    return (
      <ServicesScreen
        {...(signin === undefined ? {} : { signin })}
        {...(returnTo === undefined ? {} : { returnTo })}
      />
    );
  },
});

const devicesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/services/devices',
  component: DevicesScreen,
});

// 6. Settings & sections
function createSettingsSectionRoute(part: SettingsPart) {
  return createRoute({
    getParentRoute: () => rootRoute,
    path: `/settings/${part}`,
    component: function SettingsSectionComponent() {
      return <SettingsScreen part={part} />;
    },
  });
}

const settingsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings',
  component: function SettingsRouteComponent() {
    return <SettingsScreen />;
  },
});

const settingsConnectionsRoute = createSettingsSectionRoute('connections');
const settingsDownloadsRoute = createSettingsSectionRoute('downloads');
const settingsAutomationRoute = createSettingsSectionRoute('automation');
const settingsAvailabilityRoute = createSettingsSectionRoute('availability');
const settingsMaintenanceRoute = createSettingsSectionRoute('maintenance');
const settingsAccountRoute = createSettingsSectionRoute('account');

// 7. Quality & Download Profiles
const qualityRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/quality',
  component: function QualityRouteComponent() {
    return <QualityScreen />;
  },
});

const qualityNewRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/quality/new',
  component: function QualityNewRouteComponent() {
    return <QualityScreen ladder="new" />;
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
  component: function QualityLadderRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const ladder = readStringRecord(params, 'ladder');
    return <QualityScreen {...(ladder === undefined ? {} : { ladder })} />;
  },
});

const profilesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/profiles',
  component: function ProfilesRouteComponent() {
    return <ProfilesScreen />;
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
  component: function ProfilesLadderRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const ladder = readStringRecord(params, 'ladder');
    return <ProfilesScreen {...(ladder === undefined ? {} : { ladder })} />;
  },
});

const profilesNewPresetRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/profiles/new/$preset',
  component: function ProfilesNewPresetRouteComponent() {
    const params: unknown = useParams({ strict: false });
    const preset = readStringRecord(params, 'preset');
    return <ProfilesScreen {...(preset === undefined ? {} : { preset })} />;
  },
});

// 8. Audio, Options, Downloader, Backups, Notifications
const audioRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/audio',
  component: AudioScreen,
});

const optionsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/options',
  component: OptionsScreen,
});

const downloaderRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/downloader',
  component: function DownloaderRouteComponent() {
    return <DownloaderScreen />;
  },
});

const downloaderYamlRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/downloader/yaml',
  component: function DownloaderYamlRouteComponent() {
    return <DownloaderScreen view="yaml" />;
  },
});

const backupsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/backups',
  component: BackupsScreen,
});

const notificationsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/settings/notifications',
  component: NotificationsScreen,
});

// 9. Inbox
const inboxRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/inbox',
  component: InboxScreen,
});

// Catch-all redirect to /series
const catchAllRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '$',
  beforeLoad: () => {
    redirectToSeries();
  },
  component: () => null,
});

export const routeTree = rootRoute.addChildren([
  indexRoute,
  seriesRoute,
  seriesDetailRoute,
  seriesEpisodesRoute,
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

export function createAppRouter(options: CreateAppRouterOptions = {}) {
  return createRouter({
    routeTree,
    history: options.history ?? createHashHistory(),
    defaultPreload: 'intent',
    defaultPreloadStaleTime: ROUTER_PRELOAD_STALE_TIME_MS,
    parseSearch: parsePlainSearch,
    stringifySearch: stringifyPlainSearch,
  });
}

export type AppRouter = ReturnType<typeof createAppRouter>;
