import { act, useState } from 'react';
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
import { AvailableServices, seasonLines } from './AvailableServices';
import { EpisodeDetailView } from './EpisodeDetailView';
import { EpisodeOffers, type EpisodeChoice } from './EpisodeOffers';
import { SeriesMatchPanel } from './SeriesMatchPanel';
import { listingEdits, savedListings } from './listingEdits';
import { orderName } from './seriesHelpers';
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

function fillMap(text: string) {
  const field = appEl.querySelector<HTMLTextAreaElement>('textarea[name="season_map"]');
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set?.call(field, text);
    field?.dispatchEvent(new Event('input', { bubbles: true }));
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
      audio: 'Atmos',
      size: '18.6 GB',
      summary: '2160p Dolby Vision · Atmos',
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
    expect(signInBtn?.getAttribute('aria-label')).toBe('Sign in to Netflix');
    expect(signInBtn?.textContent).toBe('Sign in');
    act(() => {
      signInBtn?.click();
    });
    expect(window.location.hash).toBe('#/services?signin=NF&return=%23%2Fmovies%2F550');
  });
});

describe('Listing corrections', () => {
  it('keeps legacy numbering and sibling corrections separate, including same-URL catalogs', () => {
    const config = {
      ...SAMPLE_CONFIG,
      season_offset: 3,
      season_offset_from: 8,
      episode_offset: 1,
      season_pages: { 2: { service: 'NF', url: 'page', season: 1 } },
      episode_map: { S01E02: 'S01E03' },
      ladder: 'HD',
      fallback: { service: 'NF', title: 'Another edition', season_map: { 2: 4 } },
    };
    const owned = {
      service: 'ATVP',
      title: 'Severance',
      service_options: { '--catalog': 'itunes' },
    };
    const row = { service: 'ATVP', url: 'Severance', status: 'found', catalog: 'itunes' };
    const edits = listingEdits(config, row, owned, 'dvd');
    expect(edits.sources).toEqual([
      {
        service: 'ATVP',
        title: 'Severance',
        season_map: { 1: 1, 2: 2 },
        season_offset: 3,
        season_offset_from: 8,
        episode_offset: 1,
        season_pages: config.season_pages,
        episode_map: config.episode_map,
      },
      config.fallback,
      owned,
    ]);
    expect(edits.sonarr_order).toBe('official');
    expect(savedListings(listingEdits(edits, row, null, 'dvd'))).toEqual(edits.sources.slice(0, 2));
    expect(() => listingEdits(edits, { ...row, url: 'other' }, owned, 'dvd')).toThrow('already');
  });

  it('uses the order suffix once for both Sonarr naming formats', () => {
    const series = { ...SAMPLE_SERIES, orders: { official: 'Aired Order', dvd: 'DVD order' } };
    expect(orderName(series, 'official')).toBe('aired order');
    expect(orderName(series, 'dvd')).toBe('DVD order');
    expect(orderName(SAMPLE_SERIES, 'dvd')).toBe('DVD order');
  });
});

describe('SeriesMatchPanel interactions', () => {
  it('rejects invalid mappings, confirms only this listing and surfaces 409 conflicts', async () => {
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
          row={{ service: 'ATVP', url: 'Severance', status: 'found' }}
          state={state}
          series={SAMPLE_SERIES}
          config={SAMPLE_CONFIG}
          onClose={onClose}
          onSavedForRecheck={onSavedForRecheck}
          onConfigUpdated={onConfigUpdated}
        />
      </AppRuntimeProvider>,
    );

    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.match-panel');
    expect(dialog).not.toBeNull();
    expect(dialog?.querySelector('select')).toBeNull();
    fillMap('1: 3\n1: 4');
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-review]')?.click();
    });
    expect(dialog?.querySelector('[role="alert"]')?.textContent).toContain('distinct mapping');
    expect(saveSpy).not.toHaveBeenCalled();

    fillMap('1: 3');
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('[data-match-review]')?.click();
    });
    expect(dialog?.textContent).toContain('Save this match?');
    expect(dialog?.textContent).toContain('Check numbering in Available Services');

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

  it('asks before discarding edits and restores focus to the listing button', async () => {
    const state = makeState();
    const runtime = makeRuntime(state);
    function Harness() {
      const [open, setOpen] = useState(false);
      return (
        <AppRuntimeProvider runtime={runtime}>
          <button
            id="trigger-btn"
            type="button"
            onClick={() => {
              setOpen(true);
            }}
          >
            Edit match
          </button>
          {open && (
            <SeriesMatchPanel
              row={{ service: 'ATVP', url: 'Severance', status: 'found' }}
              state={state}
              series={SAMPLE_SERIES}
              config={SAMPLE_CONFIG}
              onClose={() => {
                setOpen(false);
              }}
              onSavedForRecheck={vi.fn()}
              onConfigUpdated={vi.fn()}
            />
          )}
        </AppRuntimeProvider>
      );
    }
    mount(<Harness />);
    const trigger = appEl.querySelector<HTMLButtonElement>('#trigger-btn');
    trigger?.focus();
    act(() => {
      trigger?.click();
    });
    fillMap('2: 1');
    act(() => {
      appEl.querySelector<HTMLButtonElement>('[data-match-close]')?.click();
    });
    expect(appEl.textContent).toContain('Discard unsaved changes?');
    await act(async () => {
      appEl.querySelector<HTMLButtonElement>('[data-match-confirm-discard]')?.click();
      await Promise.resolve();
    });
    expect(appEl.querySelector('dialog.match-panel')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('saves setup draft before navigating to sign-in when chosen service needs auth', async () => {
    const state = makeState();
    const runtime = makeRuntime(state);

    mount(
      <AppRuntimeProvider runtime={runtime}>
        <SeriesMatchPanel
          row={{ service: 'NF', status: 'needs_auth' }}
          state={state}
          series={SAMPLE_SERIES}
          config={SAMPLE_CONFIG}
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
    const signInBtn = dialog?.querySelector<HTMLButtonElement>('[data-match-signin="NF"]');
    expect(signInBtn?.textContent).toBe('Sign in');
    act(() => {
      signInBtn?.click();
    });

    expect(runtime.drafts.getSetupDraft(900001)).toMatchObject({
      service: 'NF',
      title: 'Severance',
    });
    expect(window.location.hash).toBe('#/services?signin=NF&return=%23%2Fseries%2F900001%2Fsetup');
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
          movieFileId: 567,
          title: 'Dune: Part Two',
          year: 2024,
          status: 'imported',
          digitalRelease: '2024-04-16T00:00:00Z',
          inCinemas: '2024-03-01T00:00:00Z',
          file: { height: 1080, audio: 'EAC3', channels: '5.1' },
          search: {
            searched: ['ATVP', 'NF'],
            searched_at: 1_700_000_000,
            movie_file_id: 567,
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
    expect(dialog?.textContent).toContain('Choose tracks');
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('.board-actions button:last-child')?.click();
    });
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
        return Promise.resolve({
          services: [],
          episode: {
            state: 'Available',
            offers: [
              {
                service: 'ATVP',
                catalog: 'subscription',
                code: 'S02E01',
                listing_id: 'apple-1',
                video: '2160p DV',
              },
            ],
            failures: [],
          },
        });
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
    const hold = appEl.querySelector<HTMLButtonElement>('[data-match-banner] button');
    expect(hold?.textContent).toBe('Check numbering');
    const save = vi.spyOn(runtime, 'saveConfig').mockResolvedValue(state.config);
    act(() => {
      hold?.click();
    });
    expect(appEl.textContent).toContain('Keep saved numbering?');
    await act(async () => {
      appEl.querySelector<HTMLButtonElement>('[role="alertdialog"] button[value="yes"]')?.click();
      await Promise.resolve();
    });
    expect(save).toHaveBeenCalledWith(state.config, 'series:900001', { sonarr_order: 'dvd' });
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

    const request = vi.spyOn(runtime.http, 'request').mockImplementation((url, opts) => {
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
            offers: [
              {
                service: 'ATVP',
                catalog: 'subscription',
                code: 'S02E01',
                listing_id: 'apple-1',
                video: '2160p DV',
              },
            ],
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

    expect(request).toHaveBeenCalledWith('/api/series/12/episodes');
    expect(request).toHaveBeenCalledWith('/api/series/900001/availability?episode=201');
    expect(appEl.querySelector('h1')?.textContent).toBe('Hello, Ms. Cobel');
    expect(appEl.textContent).toContain('Severance · S02E01');
    expect(appEl.textContent).toContain('Missing');

    act(() => {
      appEl.querySelector<HTMLButtonElement>('[data-offer-action="ATVP"]')?.click();
    });
    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.detail-dialog');
    expect(dialog?.open).toBe(true);
    expect(dialog?.textContent).toContain('Choose tracks');
    act(() => {
      dialog?.querySelector<HTMLButtonElement>('.board-actions button:last-child')?.click();
    });
    expect(dialog?.textContent).toContain('Download preview');

    await act(async () => {
      dialog?.querySelector<HTMLButtonElement>('[data-ep-confirm-download]')?.click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(downloaded).toHaveLength(1);
    expect(downloaded[0]?.body).toEqual({ episodeIds: [201], service: 'ATVP', listing_id: 'apple-1' });
  });
});

describe('Available Services', () => {
  it('restores a sign-in draft once when setup opens on the mounted overview', async () => {
    const state = makeState();
    const runtime = makeRuntime(state);
    const render = (focusServices: boolean) => (
      <AppRuntimeProvider runtime={runtime}>
        <AvailableServices
          state={state}
          series={SAMPLE_SERIES}
          config={SAMPLE_CONFIG}
          tracker={{
            listing: seriesAvailability(SAMPLE_CONFIG, [], null, null),
            availability: null,
            refreshing: false,
            refresh: vi.fn(),
            error: '',
            checking: new Set(),
            readListing: vi.fn(),
            setUpgrades: vi.fn(),
            onProbeLoaded: vi.fn(),
            onProbeChecked: vi.fn(),
          }}
          focusServices={focusServices}
          onSaved={vi.fn()}
          onSavedForRecheck={vi.fn()}
        />
      </AppRuntimeProvider>
    );
    const navigate = async (focus: boolean) => {
      act(() => root?.render(render(focus)));
      await act(async () => {
        await new Promise(requestAnimationFrame);
      });
    };
    mount(render(false));
    const heading = appEl.querySelector('h2');
    if (heading) heading.scrollIntoView = vi.fn();
    runtime.drafts.setSetupDraft(900001, { service: 'ATVP', catalog: 'itunes', title: 'Draft URL' });
    await navigate(true);
    expect(appEl.querySelector<HTMLInputElement>('[aria-label="Listing URL or ID"]')?.value).toBe('Draft URL');
    expect(appEl.querySelector('dialog.match-panel')?.textContent).toContain('iTunes');
    expect(runtime.drafts.getSetupDraft(900001)).toBeNull();
    fillMap('2: 1');
    await navigate(false);
    await navigate(true);
    expect(appEl.querySelector<HTMLTextAreaElement>('[name="season_map"]')?.value).toBe('2: 1');
    act(() => appEl.querySelector<HTMLButtonElement>('[data-match-close]')?.click());
    act(() => appEl.querySelector<HTMLButtonElement>('[data-match-confirm-discard]')?.click());
    await navigate(false);
    await navigate(true);
    expect(appEl.querySelector('dialog.match-panel')).toBeNull();
  });

  it.each([
    [{ service: 'ATVP', listing_id: 'owned' }, 'owned'],
    [{ service: 'ATVP', listing_id: 'removed', display_service: 'ITUNES' }, null],
    [{ service: 'ATVP', decision: { listing_id: 'owned', comparison: { reason: 'HD', gain: 1 } } }, 'owned'],
    [{ service: 'ATVP', display_service: 'ITUNES' }, 'owned'],
    [{ service: 'ITUNES' }, 'owned'],
    [{ service: 'ATVP' }, 'included'],
    [{}, null],
  ] as const)('keeps an upgrade on its own Apple listing for %j', async (upgrade, target) => {
    const runtime = makeRuntime(makeState());
    const offer = { service: 'ATVP', code: 'S01E01', video: '2160p' };
    vi.spyOn(runtime.http, 'request').mockResolvedValue({
      episode: {
        state: 'Available',
        offers: [
          { ...offer, catalog: 'subscription', listing_id: 'included' },
          { ...offer, catalog: 'itunes', listing_id: 'owned' },
        ],
        failures: [],
      },
    });
    const choices: EpisodeChoice[] = [];
    mount(
      <AppRuntimeProvider runtime={runtime}>
        <EpisodeOffers
          tvdb={900001}
          episode={{ id: 1, seasonNumber: 1, episodeNumber: 1, title: 'Pilot', hasFile: true, episodeFileId: 32, monitored: true }}
          upgrade={upgrade}
          variant="list"
          onSelect={(choice) => choices.push(choice)}
        />
      </AppRuntimeProvider>,
    );
    await act(async () => {
      await Promise.resolve();
    });
    const buttons = appEl.querySelectorAll<HTMLButtonElement>('[data-offer-action]');
    expect(buttons).toHaveLength(2);
    for (const button of buttons) button.click();
    expect(choices).toMatchObject(['included', 'owned'].map((listingId) => ({
      listingId,
      tag: 'ATVP',
      kind: listingId === target ? 'upgrade' : 'replace',
      upgrade: listingId === target ? upgrade : null,
    })));
  });

  it('splits estimates at a gap, unknown season or mixed verified quality', () => {
    const hd = { quality: { video: '1080p' } };
    const lines = seasonLines({
      service: 'STAN',
      status: 'found',
      seasons: {
        1: hd,
        2: hd,
        4: hd,
        5: {},
        6: hd,
        7: { ...hd, verified: { S07E01: '1080p', S07E02: '720p' } },
        8: { quality: { video: '720p' } },
        9: { quality: { video: '720p' } },
      },
    });
    expect(lines.map((l) => [l.seasons, l.label])).toEqual([
      [[1, 2], '1080p (estimate)'],
      [[4], '1080p (estimate)'],
      [[5], 'Quality unknown'],
      [[6], '1080p (estimate)'],
      [[7], 'Mixed Quality'],
      [[8, 9], '720p (estimate)'],
    ]);
    expect(lines[4]?.verified).toEqual({ S07E01: '1080p', S07E02: '720p' });
  });

  it('keeps legacy episode matches for included services when another is excluded', () => {
    const result = seriesAvailability(
      { service: 'STAN' },
      [{ id: 1, seasonNumber: 1, episodeNumber: 1 }, { id: 2, seasonNumber: 1, episodeNumber: 2 }],
      { available: { 1: { source: 'STAN' }, 2: { source: 'NF' } } },
      { services: [{ service: 'NF', status: 'found', excluded: true }] },
    );
    expect(result.episodes.get(1)?.services.map(s => s.service)).toEqual(['STAN']);
    expect(result.episodes.get(2)?.services).toEqual([]);
  });

  it('keeps an older single-source upgrade on its configured service when only another service is cached', () => {
    const result = seriesAvailability(
      { service: 'STAN' },
      [{ id: 1, seasonNumber: 1, episodeNumber: 1, hasFile: true }],
      null,
      { services: [{ service: 'NF', status: 'found' }] },
      [{ episodeId: 1, better: '2160p' }],
    );
    expect(result.episodes.get(1)?.services.map((offer) => offer.service)).toEqual(['STAN']);
  });

  it.each([true, false])('keeps a cached iTunes upgrade on its listing with episode access %s', (checked) => {
    const result = seriesAvailability(
      { service: 'ATVP' },
      [{ id: 1, seasonNumber: 1, episodeNumber: 1, hasFile: true }],
      null,
      {
        services: [
          {
            service: 'ATVP',
            status: 'found',
            catalog: 'subscription',
            listing_id: 'included',
            seasons: { 1: checked ? { access: { S01E01: 'denied' } } : {} },
          },
          {
            service: 'ATVP',
            status: 'found',
            catalog: 'itunes',
            display_service: 'ITUNES',
            listing_id: 'owned',
            seasons: { 1: checked ? { access: { S01E01: 'eligible' } } : {} },
          },
        ],
      },
      [{ episodeId: 1, service: 'ATVP', listing_id: 'owned', better: '2160p' }],
    );
    expect(result.episodes.get(1)?.services).toEqual([
      expect.objectContaining({ service: 'ITUNES', change: 'Upgrade to 2160p' }),
    ]);
  });

  it('uses exact catalog numbering, never a sibling sample or title for a missing episode', () => {
    const result = seriesAvailability(
      {
        sources: [
          {
            service: 'ATVP',
            title: '911',
            service_options: { '--catalog': 'itunes' },
            season_map: { 10: 9 },
          },
        ],
      },
      [
        { id: 1, seasonNumber: 10, episodeNumber: 1, title: 'Premiere' },
        { id: 2, seasonNumber: 10, episodeNumber: 2, title: 'Second' },
      ],
      null,
      {
        services: [
          {
            service: 'ATVP',
            status: 'found',
            catalog: 'subscription',
            url: '911',
            seasons: {
              10: {
                episode_titles: ['Premiere', 'Second'],
                access: { S10E02: 'payment_required' },
              },
            },
          },
          {
            service: 'ATVP',
            display_service: 'ITUNES',
            catalog: 'itunes',
            status: 'found',
            url: '911',
            seasons: { 9: { quality: { video: '2160p' }, access: { S09E01: 'eligible' } } },
          },
        ],
      },
    );
    expect(result.episodes.get(1)?.services).toEqual([
      expect.objectContaining({ service: 'ITUNES', resolution: '' }),
    ]);
    expect(result.episodes.get(2)?.services).toEqual([]);
  });
});
