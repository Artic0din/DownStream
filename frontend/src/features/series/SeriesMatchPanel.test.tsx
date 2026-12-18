import { act, useRef, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from '@tanstack/react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { HttpError } from '../../api/index';
import {
  AppRuntimeProvider,
  NavigationProvider,
  createAppRuntime,
  type AppRuntime,
} from '../../app/index';
import { queryKeys } from '../../query/index';
import {
  ServiceOfferList,
  buildSignInHref,
  formatDiskPills,
  seriesAvailability,
  type ServiceOfferItem,
} from '../../ui/AvailabilityParts';
import { resetAnnouncer } from '../../ui/index';
import { MovieDetailScreen } from '../movies/MovieDetailScreen';
import { seasonLines } from './AvailableServices';
import { EpisodeDetailView } from './EpisodeDetailView';
import {
  SeriesMatchPanel,
  buildMatchSaveEdits,
  buildSavedMatchDraft,
  deriveSonarrSeasons,
  formatLiveMappingPreview,
  formatMappingSummary,
  isMatchDraftDirty,
  validateMatchDraft,
} from './SeriesMatchPanel';
import { SeriesOverviewView } from './SeriesOverviewView';
import type { AppStateData, SeriesConfigEntry, SeriesEpisode, SeriesItem } from './types';

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let appEl: HTMLDivElement;
let liveEl: HTMLDivElement;
let root: Root | null = null;
let activeRuntime: AppRuntime | null = null;

function mount(element: React.ReactNode): void {
  act(() => {
    root = createRoot(appEl);
    root.render(element);
  });
}

function setSelectValue(select: HTMLSelectElement, value: string): void {
  act(() => {
    select.value = value;
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
}

const SAMPLE_SERIES: SeriesItem = {
  id: 12,
  tvdbId: 900001,
  title: 'Severance',
  year: 2022,
  seasonCount: 2,
  order: 'dvd',
  orders: { official: 'Aired', dvd: 'DVD' },
};

const SAMPLE_EPISODES: SeriesEpisode[] = [
  {
    id: 101,
    seasonNumber: 1,
    episodeNumber: 1,
    title: 'Good News About Hell',
    hasFile: true,
    monitored: true,
  },
  {
    id: 102,
    seasonNumber: 1,
    episodeNumber: 2,
    title: 'Half Loop',
    hasFile: true,
    monitored: true,
  },
  {
    id: 201,
    seasonNumber: 2,
    episodeNumber: 1,
    title: 'Hello, Ms. Cobel',
    hasFile: false,
    monitored: true,
  },
];

const SAMPLE_CONFIG: SeriesConfigEntry = {
  service: 'ATVP',
  title: 'Severance',
  season_map: { '1': 1, '2': 2 },
  sonarr_order: 'official',
};

function makeState(overrides: Partial<AppStateData> = {}): AppStateData {
  return {
    config: {
      versions: {},
      settings: {},
      series: { '900001': SAMPLE_CONFIG },
    },
    series: [SAMPLE_SERIES],
    services: ['ATVP', 'AMZN', 'NF'],
    service_names: { ATVP: 'Apple TV+', AMZN: 'Prime Video', NF: 'Netflix' },
    authentication: { NF: { needs_user_action: true } },
    health: {},
    sonarrs_of: {},
    network_services: {},
    ...overrides,
  };
}

function makeRuntime(state: AppStateData): AppRuntime {
  const fetchImpl: typeof fetch = vi.fn(() =>
    Promise.resolve(
      new Response(JSON.stringify(state), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    ),
  );
  const runtime = createAppRuntime({ fetchImpl });
  runtime.queryClient.setQueryData(queryKeys.state, state);
  activeRuntime = runtime;
  return runtime;
}

beforeEach(() => {
  document.body.replaceChildren();
  appEl = document.createElement('div');
  appEl.id = 'app';
  appEl.className = 'app';
  liveEl = document.createElement('div');
  liveEl.id = 'live';
  liveEl.className = 'sr';
  liveEl.setAttribute('role', 'status');
  document.body.append(appEl, liveEl);
  window.location.hash = '#/series/900001';
  window.scrollTo = vi.fn();
});

afterEach(() => {
  if (root) {
    const current = root;
    root = null;
    act(() => {
      current.unmount();
    });
  }
  activeRuntime?.dispose();
  activeRuntime = null;
  resetAnnouncer();
  vi.restoreAllMocks();
});

describe('ServiceOfferList and formatDiskPills', () => {
  it('omits file size when backend provides no bytes and formats present values accurately', () => {
    expect(formatDiskPills({ height: 1080, audio: 'EAC3', channels: '5.1' })).toEqual({
      video: '1080p',
      audio: 'Dolby Digital+ 5.1',
      size: '',
      summary: '1080p · Dolby Digital+ 5.1',
    });

    expect(
      formatDiskPills({
        height: 2160,
        track: { range: 'DV' },
        audio: 'ATMOS',
        size: 18_600_000_000,
      }),
    ).toEqual({
      video: '2160p Dolby Vision',
      audio: 'ATMOS',
      size: '18.6 GB',
      summary: '2160p Dolby Vision · ATMOS',
    });
  });

  it('renders action buttons and sign-in pill navigating to services return URL', () => {
    const onUpgrade = vi.fn();
    const items: ServiceOfferItem[] = [
      {
        key: 'atvp',
        tag: 'ATVP',
        facts: ['4K Dolby Vision', 'Dolby Atmos'],
        secondaryLine: 'Audio: English',
        actionKind: 'upgrade',
        onAction: onUpgrade,
      },
      {
        key: 'nf',
        tag: 'NF',
        needsSignIn: true,
        signInHref: buildSignInHref('NF', '#/movies/550'),
      },
    ];

    mount(
      <ServiceOfferList
        items={items}
        variant="cards"
        resolveServiceName={(tag) => ({ ATVP: 'Apple TV+', NF: 'Netflix' })[tag] ?? tag}
      />,
    );

    const upgradeBtn = appEl.querySelector<HTMLButtonElement>('[data-offer-action="ATVP"]');
    expect(upgradeBtn?.textContent).toBe('Upgrade');
    act(() => {
      upgradeBtn?.click();
    });
    expect(onUpgrade).toHaveBeenCalledTimes(1);

    const signInBtn = appEl.querySelector<HTMLButtonElement>('[data-signin="NF"]');
    expect(signInBtn?.className).toContain('warn-pill');
    expect(signInBtn?.textContent).toBe('Sign in');
    act(() => {
      signInBtn?.click();
    });
    expect(window.location.hash).toBe('#/services?signin=NF&return=%23%2Fmovies%2F550');
  });
});

describe('SeriesMatchPanel pure helpers', () => {
  it('validates unmapped seasons, computes live preview, and builds clean save edits', () => {
    const seasons = deriveSonarrSeasons(SAMPLE_SERIES, SAMPLE_EPISODES, SAMPLE_CONFIG, null);
    expect(seasons).toEqual([
      { season: 1, count: 2 },
      { season: 2, count: 1 },
    ]);

    const saved = buildSavedMatchDraft(SAMPLE_SERIES, SAMPLE_CONFIG, seasons);
    expect(isMatchDraftDirty(saved, saved, seasons)).toBe(false);
    expect(validateMatchDraft(saved, seasons)).toBe('');
    expect(formatLiveMappingPreview(saved, seasons)).toBe('S02E01 → S02E01');

    const unmapped = { ...saved, seasonMap: { '1': '1', '2': '' } };
    expect(isMatchDraftDirty(unmapped, saved, seasons)).toBe(true);
    expect(validateMatchDraft(unmapped, seasons)).toBe('Map all seasons before continuing.');

    const shifted = {
      ...saved,
      service: 'AMZN',
      seasonMap: { '1': '1', '2': '3' },
      fallbackService: 'NF',
      fallbackTitle: 'Severance Alt',
    };
    expect(formatLiveMappingPreview(shifted, seasons)).toBe('S02E01 → S03E01');
    expect(
      formatMappingSummary(
        shifted,
        seasons,
        (t) => ({ AMZN: 'Prime Video', NF: 'Netflix' })[t] ?? t,
      ),
    ).toBe('Prime Video · S1 → S1 · S2 → S3 · Fallback Netflix');

    expect(buildMatchSaveEdits(shifted, SAMPLE_SERIES, SAMPLE_CONFIG, seasons)).toEqual({
      service: 'AMZN',
      service_options: {},
      season_pages: {},
      episode_map: {},
      season_offset: 0,
      season_offset_from: 1,
      episode_offset: 0,
      title: 'Severance',
      season_map: { '2': 3 },
      sonarr_order: 'dvd',
      release_time: '',
      release_day: 0,
      release_zone: '',
      fallback: { service: 'NF', title: 'Severance Alt' },
    });
  });
});

describe('SeriesMatchPanel interactions', () => {
  it('validates unmapped seasons after service switch, confirms save in-panel, and surfaces 409 conflicts', async () => {
    const state = makeState();
    const runtime = makeRuntime(state);
    const saveSpy = vi
      .spyOn(runtime, 'saveConfig')
      .mockRejectedValueOnce(new HttpError('Config changed elsewhere', 409))
      .mockResolvedValueOnce(state.config);
    const onSavedForRecheck = vi.fn();
    const onConfigUpdated = vi.fn();
    const onClose = vi.fn();

    mount(
      <AppRuntimeProvider runtime={runtime}>
        <SeriesMatchPanel
          open
          state={state}
          series={SAMPLE_SERIES}
          config={SAMPLE_CONFIG}
          episodes={SAMPLE_EPISODES}
          onClose={onClose}
          onSavedForRecheck={onSavedForRecheck}
          onConfigUpdated={onConfigUpdated}
        />
      </AppRuntimeProvider>,
    );

    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.match-panel');
    expect(dialog).not.toBeNull();
    expect(dialog?.textContent).toContain('New episodes held');

    // Open manual match and switch service -> clears season mappings
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-manual]')?.click();
    });
    const serviceSelect = dialog?.querySelector<HTMLSelectElement>('select[aria-label="Service"]');
    expect(serviceSelect).not.toBeNull();
    if (serviceSelect) {
      setSelectValue(serviceSelect, 'AMZN');
    }

    // Reviewing before mapping triggers inline role="alert"
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-review]')?.click();
    });
    expect(dialog?.querySelector('[role="alert"]')?.textContent).toContain(
      'Map all seasons before continuing.',
    );

    // Use suggested populates mappings -> Review changes enters in-panel confirmation
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-suggest]')?.click();
    });
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-review]')?.click();
    });
    expect(dialog?.textContent).toContain('Save this match?');
    expect(dialog?.textContent).toContain('New episodes will resume.');

    // First save fails with 409 -> stays open and renders alert inline
    await act(async () => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-confirm-save]')?.click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(saveSpy).toHaveBeenCalledTimes(1);
    expect(dialog?.querySelector('[role="alert"]')?.textContent).toContain(
      'Config changed elsewhere',
    );
    expect(onClose).not.toHaveBeenCalled();

    // Second save succeeds -> calls callbacks and closes panel
    await act(async () => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-confirm-save]')?.click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(saveSpy).toHaveBeenCalledTimes(2);
    expect(onSavedForRecheck).toHaveBeenCalledWith(900001);
    expect(onConfigUpdated).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('supports Keep numbering in-panel confirmation and Discard unsaved changes with focus restore', async () => {
    const state = makeState();
    const runtime = makeRuntime(state);
    const saveSpy = vi.spyOn(runtime, 'saveConfig').mockResolvedValue(state.config);
    const onConfigUpdated = vi.fn();

    function Harness() {
      const [open, setOpen] = useState(true);
      const triggerRef = useRef<HTMLButtonElement | null>(null);
      return (
        <AppRuntimeProvider runtime={runtime}>
          <button
            ref={triggerRef}
            id="trigger-btn"
            type="button"
            onClick={() => {
              setOpen(true);
            }}
          >
            Check numbering
          </button>
          <SeriesMatchPanel
            open={open}
            state={state}
            series={SAMPLE_SERIES}
            config={SAMPLE_CONFIG}
            episodes={SAMPLE_EPISODES}
            triggerRef={triggerRef}
            onClose={() => {
              setOpen(false);
            }}
            onSavedForRecheck={vi.fn()}
            onConfigUpdated={onConfigUpdated}
          />
        </AppRuntimeProvider>
      );
    }

    mount(<Harness />);
    let dialog = appEl.querySelector<HTMLDialogElement>('dialog.match-panel');
    expect(dialog).not.toBeNull();

    // Edit season 2 mapping, click Close -> in-panel discard confirmation
    const s2Select = dialog?.querySelector<HTMLSelectElement>(
      'select[aria-label="Season 2 mapping"]',
    );
    if (s2Select) {
      setSelectValue(s2Select, '1');
    }
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-close]')?.click();
    });
    expect(dialog?.textContent).toContain('Discard unsaved changes?');

    // Confirm Discard closes panel and restores focus to trigger button
    await act(async () => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-confirm-discard]')?.click();
      await Promise.resolve();
    });
    expect(appEl.querySelector('dialog.match-panel')).toBeNull();
    expect(document.activeElement?.id).toBe('trigger-btn');

    // Reopen and use Keep numbering -> saves sonarr_order update
    act(() => {
      appEl.querySelector<HTMLButtonElement>('#trigger-btn')?.click();
    });
    dialog = appEl.querySelector<HTMLDialogElement>('dialog.match-panel');
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-keep]')?.click();
    });
    expect(dialog?.textContent).toContain('Keep saved numbering?');

    await act(async () => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-confirm-keep]')?.click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(saveSpy).toHaveBeenCalledWith(state.config, 'series:900001', { sonarr_order: 'dvd' });
    expect(onConfigUpdated).toHaveBeenCalledTimes(1);
    expect(appEl.querySelector('dialog.match-panel')).toBeNull();
  });

  it('saves setup draft before navigating to sign-in when chosen service needs auth', async () => {
    const state = makeState();
    const runtime = makeRuntime(state);

    mount(
      <AppRuntimeProvider runtime={runtime}>
        <SeriesMatchPanel
          open
          state={state}
          series={SAMPLE_SERIES}
          config={SAMPLE_CONFIG}
          episodes={SAMPLE_EPISODES}
          onClose={vi.fn()}
          onSavedForRecheck={vi.fn()}
          onConfigUpdated={vi.fn()}
        />
      </AppRuntimeProvider>,
    );
    await act(async () => {
      await Promise.resolve();
    });

    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.match-panel');
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-manual]')?.click();
    });
    const serviceSelect = dialog?.querySelector<HTMLSelectElement>('select[aria-label="Service"]');
    if (serviceSelect) {
      setSelectValue(serviceSelect, 'NF');
    }

    const signInBtn = dialog?.querySelector<HTMLButtonElement>('[data-match-signin="NF"]');
    expect(signInBtn?.textContent).toBe('Sign in');
    act(() => {
      signInBtn?.click();
    });

    expect(runtime.drafts.getSetupDraft(900001)).toEqual({
      service: 'NF',
      title: 'Severance',
    });
    expect(window.location.hash).toBe(
      '#/services?signin=NF&return=%23%2Fseries%2F900001%2Fsetup',
    );
  });
});

async function mountInRouter(
  runtime: AppRuntime,
  initialPath: string,
  renderScreen: () => React.ReactNode,
): Promise<void> {
  const rootRoute = createRootRoute({
    component: () => (
      <AppRuntimeProvider runtime={runtime}>
        <NavigationProvider>{renderScreen()}</NavigationProvider>
      </AppRuntimeProvider>
    ),
  });
  const catchAll = createRoute({
    getParentRoute: () => rootRoute,
    path: '$',
    component: () => null,
  });
  const indexRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: '/',
    component: () => null,
  });
  const router = createRouter({
    routeTree: rootRoute.addChildren([indexRoute, catchAll]),
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  });
  await router.load();
  mount(<RouterProvider router={router} />);
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe('MovieDetailScreen, SeriesOverviewView, and EpisodeDetailView (details24 A)', () => {
  it('renders MovieDetailScreen with ServiceOfferList cards, Sign in pill, and replacement preview dialog', async () => {
    const state = makeState();
    const moviesPayload = {
      radarr: true,
      ended: 0,
      movies: [
        {
          id: 5,
          tmdbId: 550,
          title: 'Dune: Part Two',
          year: 2024,
          status: 'imported',
          digitalRelease: '2024-04-16T00:00:00Z',
          inCinemas: '2024-03-01T00:00:00Z',
          file: { height: 1080, audio: 'EAC3', channels: '5.1' },
          search: {
            searched: ['ATVP', 'NF'],
            searched_at: 1_700_000_000,
            matches: [
              {
                service: 'ATVP',
                title: 'Dune: Part Two',
                quality: '2160p DV · ATMOS',
                ladder_fit: true,
                decision: {
                  service: 'ATVP',
                  tier: 1,
                  score: 95,
                  stamp: 's1',
                  parts: [{ video: { height: 2160, range: 'DV' }, audio: { atmos: true } }],
                  unknown: [],
                  contributions: [],
                  comparison: {
                    current: { parts: [], unknown: [] },
                    gain: 20,
                    upgrade: true,
                    reason: 'Higher resolution',
                  },
                },
              },
            ],
            failures: [{ service: 'NF', reason: 'Sign in required' }],
          },
        },
      ],
    };

    const requests: Array<{ url: string; method: string; body: unknown }> = [];
    const runtime = makeRuntime(state);
    vi.spyOn(runtime.http, 'request').mockImplementation((url, opts) => {
      requests.push({ url, method: opts?.method ?? 'GET', body: opts?.body });
      if (url === '/api/state') {
        return Promise.resolve(state);
      }
      if (url === '/api/movies') {
        return Promise.resolve(moviesPayload);
      }
      if (url.includes('/runs') || url.includes('/jobs')) {
        return Promise.resolve([]);
      }
      return Promise.resolve({});
    });

    await mountInRouter(runtime, '/movies/550', () => <MovieDetailScreen tmdb="550" />);

    expect(appEl.querySelector('h1')?.textContent).toBe('Dune: Part Two');
    expect(appEl.textContent).toContain('Release Date ·');
    expect(appEl.textContent).toContain('On disk');
    expect(appEl.textContent).not.toContain('Download Best');
    expect(appEl.querySelector('[data-signin="NF"]')?.textContent).toBe('Sign in');

    // Open Replacement Preview dialog and confirm upgrade
    act(() => {
      appEl.querySelector<HTMLButtonElement>('[data-offer-action="ATVP"]')?.click();
    });
    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.detail-dialog');
    expect(dialog?.open).toBe(true);
    expect(dialog?.textContent).toContain('Upgrade preview');
    expect(dialog?.textContent).toContain('Replace 1080p · Dolby Digital+ 5.1 with');

    await act(async () => {
      dialog?.querySelector<HTMLButtonElement>('[data-confirm-download]')?.click();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(
      requests.some(
        (r) =>
          r.url === '/api/movies/550/download' &&
          r.method === 'POST' &&
          (r.body as Record<string, unknown>)['service'] === 'ATVP' &&
          (r.body as Record<string, unknown>)['replace'] === true,
      ),
    ).toBe(true);
  });

  it('renders SeriesOverviewView hold banner, season tabs, sticky batch toolbar, and quick picker', async () => {
    const state = makeState();
    const runtime = makeRuntime(state);
    const episodes: SeriesEpisode[] = [
      {
        id: 101,
        seasonNumber: 1,
        episodeNumber: 1,
        title: 'Good News About Hell',
        airDateUtc: '2022-02-18T00:00:00Z',
        hasFile: true,
        monitored: true,
        file: { height: 1080, audio: 'EAC3', channels: '5.1' },
      },
      {
        id: 201,
        seasonNumber: 2,
        episodeNumber: 1,
        title: 'Hello, Ms. Cobel',
        airDateUtc: '2025-01-17T00:00:00Z',
        hasFile: false,
        monitored: true,
      },
    ];

    vi.spyOn(runtime.http, 'request').mockImplementation((url) => {
      if (url === '/api/state') {
        return Promise.resolve(state);
      }
      if (url.includes('/runs') || url.includes('/jobs')) {
        return Promise.resolve([]);
      }
      if (url.includes('/episodes')) {
        return Promise.resolve(episodes);
      }
      if (url.includes('/availability')) {
        return Promise.resolve({ services: [], episode: {
            state: 'Available',
            offers: [{ service: 'ATVP', catalog: 'subscription', code: 'S02E01', listing_id: 'apple-1', video: '2160p DV' }],
            failures: [],
          } });
      }
      if (url.includes('/upgrades')) {
        return Promise.resolve({ scan: {}, items: [] });
      }
      return Promise.resolve(null);
    });

    await mountInRouter(runtime, '/series/900001', () => (
      <SeriesOverviewView
        state={state}
        series={SAMPLE_SERIES}
        config={SAMPLE_CONFIG}
        autoCheck={false}
        onConsumeAutoCheck={vi.fn()}
        onSavedForRecheck={vi.fn()}
        onConfigUpdated={vi.fn()}
      />
    ));

    expect(appEl.querySelector('[data-match-banner]')?.textContent).toContain('New episodes held');
    expect(appEl.querySelector('[data-open-match]')?.textContent).toBe('Check numbering');
    expect(appEl.querySelector('[data-season-tab="2"]')?.getAttribute('aria-pressed')).toBe('true');

    // Toggle Missing (1) -> enables Review (1) -> opens Review modal grouped under Download missing
    act(() => {
      appEl.querySelector<HTMLButtonElement>('[data-batch-missing]')?.click();
    });
    const reviewBtn = appEl.querySelector<HTMLButtonElement>('[data-batch-review]');
    expect(reviewBtn?.textContent).toBe('Review (1)');
    expect(reviewBtn?.disabled).toBe(false);
    act(() => {
      reviewBtn?.click();
    });
    expect(appEl.textContent).toContain('Download missing');

    // Open episode Quick Picker dialog reusing ServiceOfferList
    await act(async () => {
      appEl.querySelector<HTMLButtonElement>('[data-ep-pick="201"]')?.click();
      await Promise.resolve();
    });
    expect(appEl.querySelector('[data-offer-action="ATVP"]')?.textContent).toBe('Download');
  });

  it('renders EpisodeDetailView with poster, status pills, and ServiceOfferList download preview', async () => {
    const state = makeState();
    const runtime = makeRuntime(state);
    const episodes: SeriesEpisode[] = [
      {
        id: 201,
        seasonNumber: 2,
        episodeNumber: 1,
        title: 'Hello, Ms. Cobel',
        airDateUtc: '2025-01-17T00:00:00Z',
        hasFile: false,
        monitored: true,
      },
    ];
    const downloaded: Array<{ url: string; body: unknown }> = [];

    vi.spyOn(runtime.http, 'request').mockImplementation((url, opts) => {
      if (url === '/api/state') {
        return Promise.resolve(state);
      }
      if (url.includes('/runs') || url.includes('/jobs')) {
        return Promise.resolve([]);
      }
      if (url === '/api/ui/download') {
        downloaded.push({ url, body: opts?.body });
        return Promise.resolve({ job_id: 'job-1' });
      }
      if (url.includes('/episodes')) {
        return Promise.resolve(episodes);
      }
      if (url.includes('/availability')) {
        return Promise.resolve({
          episode: {
            state: 'Available',
            offers: [{ service: 'ATVP', catalog: 'subscription', code: 'S02E01', listing_id: 'apple-1', video: '2160p DV' }],
            failures: [],
          },
          services: [
            {
              service: 'ATVP',
              status: 'found',
              seasons: { '2': { quality: { video: '2160p DV', audio: 'ATMOS' } } },
            },
          ],
        });
      }
      if (url.includes('/upgrades')) {
        return Promise.resolve({ items: [] });
      }
      if (url === '/api/probe/qualities') {
        return Promise.resolve({ qualities: {}, titles: [] });
      }
      return Promise.resolve(null);
    });

    await mountInRouter(runtime, '/series/900001/episodes/201', () => (
      <EpisodeDetailView tvdb="900001" episodeId="201" />
    ));

    expect(appEl.querySelector('h1')?.textContent).toBe('Hello, Ms. Cobel');
    expect(appEl.textContent).toContain('Severance · S02E01');
    expect(appEl.textContent).toContain('Missing');

    act(() => {
      appEl.querySelector<HTMLButtonElement>('[data-offer-action="ATVP"]')?.click();
    });
    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.detail-dialog');
    expect(dialog?.open).toBe(true);
    expect(dialog?.textContent).toContain('Download preview');

    await act(async () => {
      dialog?.querySelector<HTMLButtonElement>('[data-ep-confirm-download]')?.click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(downloaded).toHaveLength(1);
    expect(downloaded[0]?.body).toMatchObject({ service: 'ATVP', listing_id: 'apple-1' });
    expect((downloaded[0]?.body as Record<string, unknown>)['episodeIds']).toEqual([201]);
  });
});


describe('Available Services', () => {
  it('splits estimates at a gap, unknown season or mixed verified quality', () => {
    const hd = { quality: { video: '1080p' } };
    const lines = seasonLines({
      service: 'STAN', status: 'found',
      seasons: {
        1: hd, 2: hd, 4: hd, 5: {}, 6: hd,
        7: { ...hd, verified: { S07E01: '1080p', S07E02: '720p' } },
        8: { quality: { video: '720p' } }, 9: { quality: { video: '720p' } },
      },
    });
    expect(lines.map(l => [l.seasons, l.label])).toEqual([
      [[1, 2], '1080p (estimate)'], [[4], '1080p (estimate)'], [[5], 'Quality unknown'],
      [[6], '1080p (estimate)'], [[7], 'Mixed Quality'], [[8, 9], '720p (estimate)'],
    ]);
    expect(lines[4]?.verified).toEqual({ S07E01: '1080p', S07E02: '720p' });
  });

  it('uses exact catalog numbering, never a sibling sample or title for a missing episode', () => {
    const result = seriesAvailability(
      { sources: [{ service: 'ATVP', title: '911', service_options: { '--catalog': 'itunes' }, season_map: { 10: 9 } }] },
      [{ id: 1, seasonNumber: 10, episodeNumber: 1, title: 'Premiere' },
       { id: 2, seasonNumber: 10, episodeNumber: 2, title: 'Second' }],
      null,
      { services: [
        { service: 'ATVP', status: 'found', catalog: 'subscription', url: '911',
          seasons: { 10: { episode_titles: ['Premiere', 'Second'], access: { S10E02: 'payment_required' } } } },
        { service: 'ATVP', display_service: 'ITUNES', catalog: 'itunes', status: 'found', url: '911',
          seasons: { 9: { quality: { video: '2160p' }, access: { S09E01: 'eligible' } } } },
      ] },
    );
    expect(result.episodes.get(1)?.services).toEqual([expect.objectContaining({ service: 'ITUNES', resolution: '' })]);
    expect(result.episodes.get(2)?.services).toEqual([]);
  });
});
