import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { localDayKey, shiftLocalDayKey } from './scheduleHelpers';

const mockOpenBell = vi.fn();
const mockSetNextSyncLabel = vi.fn();
const mockGoBackTo = vi.fn();
const mockSaveReturnAnchor = vi.fn();
const mockConsumeReturnAnchor = vi.fn(() => undefined);
const mockAsk = vi.fn(() => Promise.resolve({ queued: [999], words: 'Queued' }));

const requestMock = vi.fn<(path: string, opts?: unknown) => Promise<unknown>>();
const resetHooks = new Set<() => void>();

const mockState = {
  config: {
    settings: { timezone: 'Australia/Melbourne' },
    series: {
      '101': { service: 'ATVP' },
    },
    hidden_series: [] as number[],
  },
  series: [
    { id: 1, tvdbId: 101, title: 'Severance', poster: '/posters/sev.jpg' },
    { id: 2, tvdbId: 102, title: 'Silo', poster: null },
  ],
  service_names: { ATVP: 'Apple TV+' },
  health: {},
  sonarrs_of: {},
  network_services: {},
};

const mockRuntime = {
  http: { request: requestMock },
  queryClient: { setQueryData: vi.fn() },
  registerResetHook: (fn: () => void) => {
    resetHooks.add(fn);
    return () => {
      resetHooks.delete(fn);
    };
  },
};

const mockAppStateResult = { state: mockState };

const mockNavigation = {
  goBackTo: mockGoBackTo,
  openBell: mockOpenBell,
  setNextSyncLabel: mockSetNextSyncLabel,
  saveReturnAnchor: mockSaveReturnAnchor,
  consumeReturnAnchor: mockConsumeReturnAnchor,
};

vi.mock('../../app/index', () => ({
  useAppRuntime: () => mockRuntime,
  useAppState: () => mockAppStateResult,
  useNavigation: () => mockNavigation,
}));

vi.mock('../series/useDownloadAsk', () => ({
  useDownloadAsk: () => ({
    ask: mockAsk,
    reviewSheet: null,
  }),
}));

import { ScheduleScreen } from './ScheduleScreen';

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root | null = null;

function mountScreen(): void {
  act(() => {
    root = createRoot(container);
    root.render(<ScheduleScreen />);
  });
}

async function flush(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  for (const hook of resetHooks) {
    hook();
  }
  document.body.replaceChildren();
  container = document.createElement('div');
  container.id = 'app';
  container.setAttribute('data-screen', 'schedule');
  document.body.append(container);
});

afterEach(() => {
  if (root) {
    const current = root;
    root = null;
    act(() => {
      current.unmount();
    });
  }
});

describe('ScheduleScreen', () => {
  it('preserves state across Day/Week toggles, jumps day on filter change, and recovers from Radarr outage', async () => {
    const todayKey = localDayKey(Date.now());
    const day0 = new Date();
    day0.setHours(19, 30, 0, 0);
    const day2 = new Date();
    day2.setDate(day2.getDate() + 2);
    day2.setHours(20, 0, 0, 0);
    const day3 = new Date();
    day3.setDate(day3.getDate() + 3);
    day3.setHours(21, 0, 0, 0);
    const day2Key = shiftLocalDayKey(todayKey, 2);

    let failMovies = true;
    const nextSyncIso = new Date(Date.now() + 12 * 60_000).toISOString();

    requestMock.mockImplementation((path: string) => {
      if (path.startsWith('/api/calendar')) {
        return Promise.resolve([
          {
            tvdbId: 101,
            series: 'Severance',
            sxxeyy: 'S02E02',
            title: 'Goodbye',
            release: day0.toISOString(),
            airDateUtc: day0.toISOString(),
            managed: true,
          },
          {
            tvdbId: 102,
            series: 'Silo',
            sxxeyy: 'S02E05',
            title: 'Descent',
            release: day2.toISOString(),
            airDateUtc: day3.toISOString(),
            managed: false,
          },
        ]);
      }
      if (path === '/api/schedule') {
        return Promise.resolve({
          nextSync: nextSyncIso,
          missing: [
            {
              tvdbId: 101,
              episodeId: 999,
              series: 'Severance',
              sxxeyy: 'S01E03',
              release: day0.toISOString(),
              run: 'run-42',
            },
          ],
        });
      }
      if (path === '/api/movies') {
        if (failMovies) {
          return Promise.reject(new Error('Radarr offline'));
        }
        return Promise.resolve({
          movies: [
            {
              tmdbId: 501,
              title: 'Dune: Part Two',
              digitalRelease: day2Key,
            },
          ],
        });
      }
      return Promise.resolve({});
    });

    mountScreen();
    await flush();

    // Summary bar shows both Radarr outage & 1 late episode, and updates Bell nextSyncLabel.
    const toggleBtn = container.querySelector<HTMLButtonElement>('.sched-issues-toggle');
    expect(toggleBtn?.textContent).toContain('Movies unavailable · 1 late episode');
    expect(toggleBtn?.getAttribute('aria-expanded')).toBe('false');
    expect(mockSetNextSyncLabel).toHaveBeenCalledWith('Next sync in 12 min');

    // Clicking Next sync opens Bell on Activity tab.
    const nextBtn = container.querySelector<HTMLButtonElement>('.sched-next-btn');
    act(() => {
      nextBtn?.click();
    });
    expect(mockOpenBell).toHaveBeenCalledWith({ tab: 'activity' });

    // TV remains usable during Radarr outage.
    expect(container.textContent).toContain('Severance');
    expect(container.textContent).toContain('Melbourne time');

    // Expand issues: shows Radarr outage row + late episode Run log & Download button.
    act(() => {
      toggleBtn?.click();
    });
    expect(toggleBtn?.getAttribute('aria-expanded')).toBe('true');
    expect(container.textContent).toContain('Movie releases unavailable');
    expect(container.querySelector('a[href="#/downloads/log/run-42"]')?.textContent).toBe('Run log');

    // Retry Radarr outage recovers movies in place.
    failMovies = false;
    const retryBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'Retry',
    );
    expect(retryBtn).toBeTruthy();
    act(() => {
      retryBtn?.click();
    });
    await flush();
    expect(container.textContent).not.toContain('Movie releases unavailable');
    expect(toggleBtn?.textContent).toContain('1 late episode');

    // Select Movies filter -> jumps selectedDayIndex to day 2 where Dune: Part Two lives.
    const filterSelect = container.querySelector<HTMLSelectElement>('select[aria-label="Filter releases"]');
    expect(filterSelect).not.toBeNull();
    act(() => {
      if (filterSelect) {
        filterSelect.value = 'movies';
        filterSelect.dispatchEvent(new Event('change', { bubbles: true }));
      }
    });
    expect(
      container.querySelector('button[data-day="2"]')?.getAttribute('aria-pressed'),
    ).toBe('true');
    expect(container.textContent).toContain('Dune: Part Two');

    // Switch Day -> Week -> Day preserves selectedDayIndex (2), releaseFilter ('movies'), and issuesExpanded (true).
    const weekBtn = Array.from(container.querySelectorAll('.sched-switch button')).find(
      (b) => b.textContent === 'Week',
    ) as HTMLButtonElement | undefined;
    const dayBtn = Array.from(container.querySelectorAll('.sched-switch button')).find(
      (b) => b.textContent === 'Day',
    ) as HTMLButtonElement | undefined;

    act(() => {
      weekBtn?.click();
    });
    expect(weekBtn?.getAttribute('aria-pressed')).toBe('true');
    expect(container.textContent).toContain('Dune: Part Two');

    act(() => {
      dayBtn?.click();
    });
    expect(dayBtn?.getAttribute('aria-pressed')).toBe('true');
    expect(
      container.querySelector('button[data-day="2"]')?.getAttribute('aria-pressed'),
    ).toBe('true');
    expect(toggleBtn?.getAttribute('aria-expanded')).toBe('true');

    // Changing week resets selectedDayIndex to 0.
    const nextWeekBtn = container.querySelector<HTMLButtonElement>('button[data-week="1"]');
    act(() => {
      nextWeekBtn?.click();
    });
    await flush();
    expect(
      container.querySelector('button[data-day="0"]')?.getAttribute('aria-pressed'),
    ).toBe('true');
  });
});
