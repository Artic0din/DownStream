import { createMemoryHistory } from '@tanstack/react-router';
import { describe, expect, it } from 'vitest';
import { resolveRouteMeta } from '../app/routeMeta';
import { createAppRouter, parsePlainSearch, stringifyPlainSearch } from './router';

describe('plain URLSearchParams search codec', () => {
  it('parses deep-link service sign-in search without JSON quotes', () => {
    const parsed = parsePlainSearch('?signin=ATVP&return=%23%2Fseries%2F900001%2Fsetup');
    expect(parsed).toEqual({
      signin: 'ATVP',
      return: '#/series/900001/setup',
    });
  });

  it('stringifies plain search params without JSON serialization', () => {
    const search = stringifyPlainSearch({
      signin: 'ATVP',
      return: '#/series/900001/setup',
      ignored: undefined,
    });
    expect(search).toBe('?signin=ATVP&return=%23%2Fseries%2F900001%2Fsetup');
    expect(search).not.toContain('%22');
  });

  it('round-trips empty search cleanly', () => {
    expect(parsePlainSearch('')).toEqual({});
    expect(stringifyPlainSearch({})).toBe('');
  });
});

describe('TanStack hash router routes', () => {
  const validRoutes: ReadonlyArray<{
    readonly path: string;
    readonly expectedPath: string;
    readonly expectedScreen: string;
    readonly expectedLabel: string;
  }> = [
    { path: '/', expectedPath: '/', expectedScreen: 'home', expectedLabel: 'Home' },
    { path: '/series', expectedPath: '/series', expectedScreen: 'series', expectedLabel: 'Series' },
    { path: '/series/900001', expectedPath: '/series/900001', expectedScreen: 'detail', expectedLabel: 'Series' },
    { path: '/series/900001/episodes', expectedPath: '/series/900001/episodes', expectedScreen: 'detail', expectedLabel: 'Series' },
    { path: '/series/900001/episodes/42', expectedPath: '/series/900001/episodes/42', expectedScreen: 'detail', expectedLabel: 'Series' },
    { path: '/series/900001/setup', expectedPath: '/series/900001/setup', expectedScreen: 'detail', expectedLabel: 'Series' },
    { path: '/movies', expectedPath: '/movies', expectedScreen: 'series detail movies', expectedLabel: 'Movies' },
    { path: '/movies/550', expectedPath: '/movies/550', expectedScreen: 'series detail movies', expectedLabel: 'Movies' },
    { path: '/schedule', expectedPath: '/schedule', expectedScreen: 'schedule', expectedLabel: 'Schedule' },
    { path: '/downloads', expectedPath: '/downloads', expectedScreen: 'downloads', expectedLabel: 'Downloads' },
    { path: '/downloads/waiting', expectedPath: '/downloads/waiting', expectedScreen: 'downloads', expectedLabel: 'Downloads' },
    { path: '/downloads/log/run-42_ok', expectedPath: '/downloads/log/run-42_ok', expectedScreen: 'downloads', expectedLabel: 'Downloads' },
    { path: '/downloads/catchup', expectedPath: '/downloads/catchup', expectedScreen: 'catchup', expectedLabel: 'Catch-Up' },
    { path: '/downloads/upgrades', expectedPath: '/downloads/upgrades', expectedScreen: 'upgrades', expectedLabel: 'Upgrades' },
    { path: '/downloads/stats', expectedPath: '/downloads/stats', expectedScreen: 'stats', expectedLabel: 'Stats' },
    { path: '/downloads/languages', expectedPath: '/downloads/languages', expectedScreen: 'languages', expectedLabel: 'Languages' },
    { path: '/services', expectedPath: '/services', expectedScreen: 'services', expectedLabel: 'Services' },
    { path: '/services/devices', expectedPath: '/services/devices', expectedScreen: 'devices', expectedLabel: 'Devices' },
    { path: '/settings', expectedPath: '/settings', expectedScreen: 'settings', expectedLabel: 'Settings' },
    { path: '/settings/connections', expectedPath: '/settings/connections', expectedScreen: 'settings', expectedLabel: 'Connections' },
    { path: '/settings/downloads', expectedPath: '/settings/downloads', expectedScreen: 'settings', expectedLabel: 'Downloads' },
    { path: '/settings/automation', expectedPath: '/settings/automation', expectedScreen: 'settings', expectedLabel: 'Automation' },
    { path: '/settings/availability', expectedPath: '/settings/availability', expectedScreen: 'settings', expectedLabel: 'Availability' },
    { path: '/settings/maintenance', expectedPath: '/settings/maintenance', expectedScreen: 'settings', expectedLabel: 'Maintenance' },
    { path: '/settings/account', expectedPath: '/settings/account', expectedScreen: 'settings', expectedLabel: 'Account & Security' },
    { path: '/settings/display', expectedPath: '/settings/display', expectedScreen: 'settings', expectedLabel: 'Display' },
    { path: '/settings/quality', expectedPath: '/settings/quality', expectedScreen: 'quality', expectedLabel: 'Quality' },
    { path: '/settings/quality/new', expectedPath: '/settings/quality/new', expectedScreen: 'quality', expectedLabel: 'Quality' },
    { path: '/settings/quality/3', expectedPath: '/settings/quality/3', expectedScreen: 'quality', expectedLabel: 'Quality' },
    { path: '/settings/profiles', expectedPath: '/settings/profiles', expectedScreen: 'quality', expectedLabel: 'Download Profiles' },
    { path: '/settings/profiles/7', expectedPath: '/settings/profiles/7', expectedScreen: 'quality', expectedLabel: 'Download Profiles' },
    { path: '/settings/profiles/new/uhd', expectedPath: '/settings/profiles/new/uhd', expectedScreen: 'quality', expectedLabel: 'Download Profiles' },
    { path: '/settings/audio', expectedPath: '/settings/audio', expectedScreen: 'audio', expectedLabel: 'Audio' },
    { path: '/settings/options', expectedPath: '/settings/options', expectedScreen: 'options', expectedLabel: 'Options' },
    { path: '/settings/downloader', expectedPath: '/settings/downloader', expectedScreen: 'downloader', expectedLabel: 'Downloader' },
    { path: '/settings/downloader/yaml', expectedPath: '/settings/downloader/yaml', expectedScreen: 'downloader', expectedLabel: 'Downloader' },
    { path: '/settings/backups', expectedPath: '/settings/backups', expectedScreen: 'backups', expectedLabel: 'Backups' },
    { path: '/settings/notifications', expectedPath: '/settings/notifications', expectedScreen: 'notifications', expectedLabel: 'Notifications' },
    { path: '/inbox', expectedPath: '/inbox', expectedScreen: 'inbox', expectedLabel: 'Inbox' },
  ];

  it.each(validRoutes)(
    'matches $path and resolves screen metadata',
    async ({ path, expectedPath, expectedScreen, expectedLabel }) => {
      const history = createMemoryHistory({ initialEntries: [path] });
      const router = createAppRouter({ history });
      await router.load();
      expect(router.state.location.pathname).toBe(expectedPath);
      const meta = resolveRouteMeta(router.state.location.pathname);
      expect(meta.screen).toBe(expectedScreen);
      expect(meta.label).toBe(expectedLabel);
    },
  );

  it('preserves plain URLSearchParams on /services deep links', async () => {
    const history = createMemoryHistory({
      initialEntries: ['/services?signin=ATVP&return=%23%2Fseries%2F900001%2Fsetup'],
    });
    const router = createAppRouter({ history });
    await router.load();

    expect(router.state.location.pathname).toBe('/services');
    expect(router.state.location.search).toEqual({
      signin: 'ATVP',
      return: '#/series/900001/setup',
    });
    expect(router.state.location.searchStr).toBe(
      '?signin=ATVP&return=%23%2Fseries%2F900001%2Fsetup',
    );
  });

  it('redirects unknown catch-all routes to Home (/)', async () => {
    const history = createMemoryHistory({ initialEntries: ['/unknown/route'] });
    const router = createAppRouter({ history });
    await router.load();
    expect(router.state.location.pathname).toBe('/');
  });

  it.each([
    '/series/not-a-number',
    '/series/abc/setup',
    '/series/900001/episodes/not-a-number',
    '/movies/not-a-number',
    '/settings/quality/invalid',
    '/settings/profiles/invalid',
  ])('redirects invalid param path %s to /series', async (initialPath) => {
    const history = createMemoryHistory({ initialEntries: [initialPath] });
    const router = createAppRouter({ history });
    await router.load();
    expect(router.state.location.pathname).toBe('/series');
  });
});
