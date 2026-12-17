import { Outlet, useMatches, useRouter, useRouterState } from '@tanstack/react-router';
import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
} from 'react';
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
  const router = useRouter();
  const resolvedPathname = useRouterState({
    select: (s) => (s.resolvedLocation ?? s.location).pathname,
  });
  const matches = useMatches();
  const pathname = resolvedPathname || '/series';
  const mainKey = matches[matches.length - 1]?.id ?? pathname;
  const routeMeta = useMemo(() => resolveRouteMeta(pathname), [pathname]);
  const [mainRev, setMainRev] = useState(0);
  const transitionSkippedRef = useRef(false);

  const runtime = useAppRuntime();
  const { state, hasRadarr } = useAppState();
  const { counts, askCounts } = useCounts();
  const { runs } = useLiveRuns();
  const { state: syncState, triggerSync, checkSync, clearError: clearSyncError } = useSync();

  const sideRef = useRef<HTMLElement | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const mainRef = useRef<HTMLElement | null>(null);
  const didMountRef = useRef(false);

  const [staleMessage, setStaleMessage] = useState<string | null>(null);
  const [staleDismissedPath, setStaleDismissedPath] = useState<string | null>(null);
  const visibleStaleMessage = staleMessage;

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

  // Keep [data-screen] on #app and default document.title synchronized before child screen effects run.
  useLayoutEffect(() => {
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

  // Listen for explicit screen redraws and skipped view transitions followed by navigation back.
  useEffect(() => {
    const onRedraw = () => {
      setMainRev((n) => n + 1);
    };
    const onSkipped = () => {
      transitionSkippedRef.current = true;
    };
    const unsubResolved = router.subscribe('onResolved', () => {
      if (transitionSkippedRef.current) {
        transitionSkippedRef.current = false;
        setMainRev((n) => n + 1);
      }
    });
    window.addEventListener('downstream:redraw', onRedraw);
    window.addEventListener('downstream:transition-skipped', onSkipped);
    return () => {
      unsubResolved();
      window.removeEventListener('downstream:redraw', onRedraw);
      window.removeEventListener('downstream:transition-skipped', onSkipped);
    };
  }, [router]);

  // Reset scroll position before child screen effects restore saved shelf scroll offsets.
  useLayoutEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = 0;
    }
  }, [mainKey]);

  // Route change effects: badge/sync refresh, focus h1, reveal sidebar item.
  useEffect(() => {
    clearSyncError();
    void askCounts();
    if (!routeMeta.skipCheckSync) {
      void checkSync();
    }
    revealCurrentPlace();

    if (!didMountRef.current) {
      didMountRef.current = true;
      return;
    }

    const main = mainRef.current;
    if (!main) {
      return;
    }

    let focusedHeading: HTMLElement | null = null;
    const focusHeading = () => {
      const heading = main.querySelector<HTMLElement>('h1:not([data-lazy-fallback])');
      if (!heading) {
        return;
      }
      if (focusedHeading && focusedHeading.isConnected) {
        return;
      }
      const active = document.activeElement;
      if (focusedHeading && active !== document.body && active !== null) {
        return;
      }
      if (
        !focusedHeading &&
        active &&
        active !== document.body &&
        active !== heading &&
        (active.closest('dialog[open]') ||
          (main.contains(active) && !active.hasAttribute('data-lazy-fallback')))
      ) {
        focusedHeading = heading;
        return;
      }
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
      focusedHeading = heading;
    };

    focusHeading();
    const observer = new MutationObserver(() => {
      focusHeading();
    });
    observer.observe(main, { childList: true, subtree: true });
    return () => {
      observer.disconnect();
    };
  }, [
    mainKey,
    pathname,
    routeMeta.skipCheckSync,
    askCounts,
    checkSync,
    clearSyncError,
    revealCurrentPlace,
  ]);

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
      setStaleMessage(DEFAULT_STALE_MESSAGE);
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

  const navigateNav = useCallback(
    (event: MouseEvent<HTMLAnchorElement>, to: string) => {
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      ) {
        return;
      }
      event.preventDefault();
      void router.navigate({ to, viewTransition: true });
    },
    [router],
  );

  const renderNavLink = (entry: NavEntry, isSidebar: boolean) => {
    const { need, plain, ariaLabel } = computeLinkA11y(entry, isSidebar);
    const isCurrent = isSidebar
      ? activeSideTarget === entry.to
      : activeTab?.to === entry.to;
    const isHidden = entry.to === '/movies' && !hasRadarr;

    return (
      <a
        key={entry.to}
        href={`#${entry.to}`}
        hidden={isHidden}
        aria-current={isCurrent ? 'page' : undefined}
        aria-label={ariaLabel}
        onClick={(event) => {
          navigateNav(event, entry.to);
        }}
      >
        <Icon name={entry.icon} />
        <span>{entry.label}</span>
        {need > 0 ? (
          <Badge count={need} variant="dot" />
        ) : plain > 0 ? (
          <Badge count={plain} variant="plain" />
        ) : null}
      </a>
    );
  };

  const inboxA11y = computeLinkA11y(INBOX_ENTRY, false);
  const inboxCurrent = activeTab?.to === INBOX_ENTRY.to;

  return (
    <ConfirmProvider routeKey={pathname}>
      <nav ref={sideRef} className="side material" aria-label="DownStream">
        <div className="brand" aria-hidden="true">
          <Wordmark />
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
            <Wordmark />
          </span>
          <span className="acts">
            <a
              className="icon-btn"
              href={`#${INBOX_ENTRY.to}`}
              aria-current={inboxCurrent ? 'page' : undefined}
              aria-label={inboxA11y.ariaLabel}
              onClick={(event) => {
                navigateNav(event, INBOX_ENTRY.to);
              }}
            >
              <Icon name={INBOX_ENTRY.icon} />
              <span className="sr">Inbox</span>
              {inboxA11y.need > 0 ? <Badge count={inboxA11y.need} variant="dot" /> : null}
            </a>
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
                      setStaleMessage(null);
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

        <main
          key={`${mainKey}:${String(mainRev)}`}
          ref={mainRef}
          className="main"
          id="main"
          data-session-gen={runtime.session.getGeneration()}
        >
          <Outlet />
        </main>
      </div>

      <nav className="tabbar material" aria-label="DownStream">
        {SECTIONS.map((entry) => renderNavLink(entry, false))}
      </nav>
    </ConfirmProvider>
  );
}
