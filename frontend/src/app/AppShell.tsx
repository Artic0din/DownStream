import { Link, Outlet, useLocation } from '@tanstack/react-router';
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { StatePayload } from '../query/index';
import {
  Badge,
  Banner,
  ConfirmProvider,
  Icon,
  SyncButton,
  Wordmark,
  needing,
  say,
  type IconName,
} from '../ui/index';
import {
  useAppRuntime,
  useAppState,
  useCounts,
  useLiveRuns,
  useSync,
} from './AppRuntimeContext';
import { resolveRouteMeta } from './routeMeta';

interface NavEntry {
  readonly to: string;
  readonly label: string;
  readonly icon: IconName;
  readonly children?: readonly NavEntry[];
}

const SECTIONS: readonly NavEntry[] = [
  { to: '/series', label: 'Series', icon: 'series' },
  { to: '/movies', label: 'Movies', icon: 'play' },
  { to: '/schedule', label: 'Schedule', icon: 'cal' },
  {
    to: '/downloads',
    label: 'Downloads',
    icon: 'down',
    children: [
      { to: '/downloads/catchup', label: 'Catch-Up', icon: 'catchup' },
      { to: '/downloads/upgrades', label: 'Upgrades', icon: 'up' },
      { to: '/downloads/languages', label: 'Languages', icon: 'lang' },
      { to: '/downloads/stats', label: 'Stats', icon: 'stats' },
    ],
  },
  {
    to: '/services',
    label: 'Services',
    icon: 'key',
    children: [{ to: '/services/devices', label: 'Devices', icon: 'chip' }],
  },
  { to: '/settings', label: 'Settings', icon: 'gear' },
];

const INBOX_ENTRY: NavEntry = {
  to: '/inbox',
  label: 'Inbox',
  icon: 'tray',
};

const SIDEBAR_ENTRIES: readonly NavEntry[] = [...SECTIONS, INBOX_ENTRY];

const DEFAULT_STALE_MESSAGE =
  'DownStream was updated. Save any changes, then reload to load the latest files.';

function matchesSection(pathname: string, target: string): boolean {
  return pathname === target || pathname.startsWith(`${target}/`);
}

function collectUsedServices(state: StatePayload | undefined): Set<string> {
  const used = new Set<string>();
  const seriesMap = state?.config?.series;
  if (!seriesMap) {
    return used;
  }
  for (const config of Object.values(seriesMap)) {
    if (!config || typeof config !== 'object') {
      continue;
    }
    const primary = config['service'];
    if (typeof primary === 'string' && primary) {
      used.add(primary);
    }
    const fallback = config['fallback'];
    if (
      fallback &&
      typeof fallback === 'object' &&
      !Array.isArray(fallback) &&
      (fallback as Record<string, unknown>)['title'] &&
      typeof (fallback as Record<string, unknown>)['service'] === 'string'
    ) {
      used.add((fallback as Record<string, unknown>)['service'] as string);
    }
    const sources = config['sources'];
    if (Array.isArray(sources)) {
      for (const source of sources) {
        if (
          source &&
          typeof source === 'object' &&
          typeof (source as Record<string, unknown>)['service'] === 'string'
        ) {
          used.add((source as Record<string, unknown>)['service'] as string);
        }
      }
    }
    const seasonPages = config['season_pages'];
    if (seasonPages && typeof seasonPages === 'object' && !Array.isArray(seasonPages)) {
      for (const page of Object.values(seasonPages as Record<string, unknown>)) {
        if (
          page &&
          typeof page === 'object' &&
          typeof (page as Record<string, unknown>)['service'] === 'string'
        ) {
          used.add((page as Record<string, unknown>)['service'] as string);
        }
      }
    }
  }
  return used;
}

export function AppShell() {
  const location = useLocation();
  const pathname = location.pathname || '/series';
  const routeMeta = useMemo(() => resolveRouteMeta(pathname), [pathname]);

  const runtime = useAppRuntime();
  const { state, hasRadarr } = useAppState();
  const { counts, askCounts } = useCounts();
  const { runs } = useLiveRuns();
  const { state: syncState, triggerSync, checkSync, clearError: clearSyncError } = useSync();

  const sideRef = useRef<HTMLElement | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const mainRef = useRef<HTMLElement | null>(null);
  const didMountRef = useRef(false);

  const [isKeyboard, setIsKeyboard] = useState(false);
  const [staleBanner, setStaleBanner] = useState<{ path: string; message: string } | null>(null);
  const [staleDismissedPath, setStaleDismissedPath] = useState<string | null>(null);
  const visibleStaleMessage = staleBanner?.path === pathname ? staleBanner.message : null;

  const activeTab = useMemo(
    () => SIDEBAR_ENTRIES.find((entry) => matchesSection(pathname, entry.to)),
    [pathname],
  );
  const activeSideTarget = useMemo(() => {
    const child = activeTab?.children?.find((entry) => matchesSection(pathname, entry.to));
    return child?.to ?? activeTab?.to ?? null;
  }, [activeTab, pathname]);

  const revealCurrentPlace = useCallback(() => {
    const side = sideRef.current;
    const current = side?.querySelector<HTMLElement>('[aria-current]');
    if (!side || !current || !current.offsetHeight) {
      return;
    }
    const top = side.getBoundingClientRect().top + side.clientTop;
    const bottom = top + side.clientHeight;
    const box = current.getBoundingClientRect();
    if (box.top < top) {
      side.scrollTop -= Math.ceil(top - box.top);
    } else if (box.bottom > bottom) {
      side.scrollTop += Math.ceil(box.bottom - bottom);
    }
  }, []);

  // Track keyboard vs pointer for per-navigation View Transitions.
  useEffect(() => {
    const onKeyDown = () => {
      setIsKeyboard(true);
    };
    const onPointerDown = () => {
      setIsKeyboard(false);
    };
    window.addEventListener('keydown', onKeyDown, true);
    window.addEventListener('pointerdown', onPointerDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener('pointerdown', onPointerDown, true);
    };
  }, []);

  // Keep [data-screen] on #app and document.title synchronized with the current route.
  useEffect(() => {
    const appEl = document.getElementById('app');
    if (appEl) {
      appEl.dataset['screen'] = routeMeta.screen;
    }
    document.title = `${routeMeta.label} – DownStream`;
    return () => {
      if (appEl) {
        delete appEl.dataset['screen'];
      }
    };
  }, [routeMeta]);

  // Route change effects: scroll reset, badge/sync refresh, focus h1, reveal sidebar item.
  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = 0;
    }
    clearSyncError();
    void askCounts();
    if (!routeMeta.skipCheckSync) {
      void checkSync();
    }
    revealCurrentPlace();

    if (didMountRef.current) {
      const heading = mainRef.current?.querySelector<HTMLElement>('h1');
      if (heading) {
        heading.tabIndex = -1;
        heading.focus({ preventScroll: true });
      }
    } else {
      didMountRef.current = true;
    }
  }, [pathname, routeMeta.skipCheckSync, askCounts, checkSync, clearSyncError, revealCurrentPlace]);

  // Reveal current sidebar entry when Movies visibility toggles or viewport resizes.
  useEffect(() => {
    revealCurrentPlace();
  }, [hasRadarr, revealCurrentPlace]);

  useEffect(() => {
    window.addEventListener('resize', revealCurrentPlace);
    return () => {
      window.removeEventListener('resize', revealCurrentPlace);
    };
  }, [revealCurrentPlace]);

  // Non-destructive stale-chunk reload banner on vite:preloadError.
  useEffect(() => {
    const onPreloadError = (event: Event) => {
      event.preventDefault();
      if (staleDismissedPath === pathname) {
        return;
      }
      setStaleBanner({ path: pathname, message: DEFAULT_STALE_MESSAGE });
      say(`Update Available. ${DEFAULT_STALE_MESSAGE}`);
    };
    window.addEventListener('vite:preloadError', onPreloadError);
    return () => {
      window.removeEventListener('vite:preloadError', onPreloadError);
    };
  }, [pathname, staleDismissedPath]);

  // Compute navigation badge counts matching app.js nav().
  const { needCounts, plainCounts } = useMemo(() => {
    const waits =
      runs?.filter(
        (card) =>
          Boolean(card.prompt) ||
          Boolean(counts?.approvals.some((approval) => approval.run === card.id)),
      ).length ?? 0;

    const usedServices = collectUsedServices(state);
    const servicesNeeding = Object.entries(state?.authentication ?? {}).filter(
      ([tag, authInfo]) => Boolean(authInfo['needs_user_action']) && usedServices.has(tag),
    ).length;

    const need: Record<string, number> = {
      '/downloads': waits + (counts?.audio_questions ?? 0),
      '/services': servicesNeeding,
      '/inbox': counts?.unread ?? 0,
      '/downloads/languages': counts?.audio_questions ?? 0,
    };
    const plain: Record<string, number> = {
      '/series': state?.series?.length ?? 0,
      '/downloads': counts ? counts.running + counts.queued : 0,
    };
    return { needCounts: need, plainCounts: plain };
  }, [runs, counts, state]);

  const computeLinkA11y = (entry: NavEntry, isSidebar: boolean) => {
    const need = needCounts[entry.to] ?? 0;
    const plain = !need && isSidebar ? (plainCounts[entry.to] ?? 0) : 0;
    let ariaLabel: string | undefined;
    if (need > 0) {
      ariaLabel =
        entry.to === INBOX_ENTRY.to
          ? `${entry.label}, ${String(need)} unread`
          : needing(entry.label, need);
    } else if (plain > 0) {
      ariaLabel = `${entry.label}, ${String(plain)}`;
    }
    return { need, plain, ariaLabel };
  };

  const renderNavLink = (entry: NavEntry, isSidebar: boolean) => {
    const { need, plain, ariaLabel } = computeLinkA11y(entry, isSidebar);
    const isCurrent = isSidebar
      ? activeSideTarget === entry.to
      : activeTab?.to === entry.to;
    const isHidden = entry.to === '/movies' && !hasRadarr;

    return (
      <Link
        key={entry.to}
        to={entry.to}
        viewTransition={!isKeyboard}
        hidden={isHidden}
        aria-current={isCurrent ? 'page' : undefined}
        aria-label={ariaLabel}
      >
        <Icon name={entry.icon} />
        <span>{entry.label}</span>
        {need > 0 ? (
          <Badge count={need} variant="dot" />
        ) : plain > 0 ? (
          <Badge count={plain} variant="plain" />
        ) : null}
      </Link>
    );
  };

  const inboxA11y = computeLinkA11y(INBOX_ENTRY, false);
  const inboxCurrent = activeTab?.to === INBOX_ENTRY.to;

  return (
    <ConfirmProvider routeKey={pathname}>
      <nav ref={sideRef} className="side material" aria-label="DownStream">
        <div className="brand" aria-hidden="true">
          <Wordmark decorative />
        </div>
        {SIDEBAR_ENTRIES.map((entry) => (
          <Fragment key={entry.to}>
            {renderNavLink(entry, true)}
            {entry.children ? (
              <div className="kids" role="group" aria-label={entry.label}>
                {entry.children.map((child) => renderNavLink(child, true))}
              </div>
            ) : null}
          </Fragment>
        ))}
        <div className="side-foot">
          <SyncButton
            size="block"
            state={syncState}
            onTrigger={() => {
              void triggerSync();
            }}
          />
        </div>
      </nav>

      <div ref={scrollRef} className="scroll">
        <header className="mbar narrow-only">
          <span className="mbrand" aria-hidden="true">
            <Wordmark decorative />
          </span>
          <span className="acts">
            <Link
              className="icon-btn"
              to={INBOX_ENTRY.to}
              viewTransition={!isKeyboard}
              aria-current={inboxCurrent ? 'page' : undefined}
              aria-label={inboxA11y.ariaLabel}
            >
              <Icon name={INBOX_ENTRY.icon} />
              <span className="sr">Inbox</span>
              {inboxA11y.need > 0 ? <Badge count={inboxA11y.need} variant="dot" /> : null}
            </Link>
            <SyncButton
              size="sm"
              state={syncState}
              onTrigger={() => {
                void triggerSync();
              }}
            />
          </span>
        </header>

        {visibleStaleMessage ? (
          <div className="stale-host" data-stale-banner="">
            <Banner
              tone="bad"
              icon="alert"
              title="Update Available"
              text={visibleStaleMessage}
              action={
                <span className="acts">
                  <button
                    className="btn sm"
                    type="button"
                    data-dismiss-stale=""
                    onClick={() => {
                      setStaleDismissedPath(pathname);
                      setStaleBanner(null);
                    }}
                  >
                    Dismiss
                  </button>
                  <button
                    className="btn sm primary"
                    type="button"
                    data-reload=""
                    onClick={() => {
                      window.location.reload();
                    }}
                  >
                    Reload
                  </button>
                </span>
              }
            />
          </div>
        ) : null}

        <main ref={mainRef} className="main" id="main" data-session-gen={runtime.session.getGeneration()}>
          <Outlet />
        </main>
      </div>

      <nav className="tabbar material" aria-label="DownStream">
        {SECTIONS.map((entry) => renderNavLink(entry, false))}
      </nav>
    </ConfirmProvider>
  );
}
