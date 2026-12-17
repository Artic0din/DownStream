import { Outlet, useMatches, useRouter, useRouterState } from '@tanstack/react-router';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
  type RefObject,
} from 'react';
import type { StatePayload } from '../query/index';
import { Badge, ConfirmProvider, Icon, needing, type IconName } from '../ui/index';
import {
  useAppRuntime,
  useAppState,
  useCounts,
  useLiveRuns,
  useSync,
} from './AppRuntimeContext';
import { CommandPalette } from './CommandPalette';
import { FloatingProgress } from './FloatingProgress';
import { GlobalSearchModal } from './GlobalSearchModal';
import { NavigationProvider, useNavigation } from './NavigationContext';
import { NotificationBell } from './NotificationBell';
import { resolveRouteMeta } from './routeMeta';

type TopNavId = 'home' | 'library' | 'schedule' | 'downloads' | 'settings';

interface TopNavItem {
  readonly id: TopNavId;
  readonly to: string;
  readonly label: string;
  readonly icon: IconName;
  readonly pinBottom?: boolean;
}

function isLibraryPath(pathname: string): boolean {
  return (
    pathname === '/series' ||
    pathname.startsWith('/series/') ||
    pathname === '/movies' ||
    pathname.startsWith('/movies/')
  );
}

function isDownloadsPath(pathname: string): boolean {
  return (
    pathname === '/downloads' ||
    pathname === '/downloads/waiting' ||
    pathname.startsWith('/downloads/log/') ||
    pathname === '/downloads/catchup' ||
    pathname === '/downloads/upgrades'
  );
}

function isSettingsPath(pathname: string): boolean {
  return (
    pathname === '/settings' ||
    pathname.startsWith('/settings/') ||
    pathname === '/services' ||
    pathname.startsWith('/services/') ||
    pathname === '/downloads/languages' ||
    pathname === '/downloads/stats'
  );
}

function isHomePath(pathname: string): boolean {
  return pathname === '/' || pathname === '/inbox';
}

function isSchedulePath(pathname: string): boolean {
  return pathname === '/schedule' || pathname.startsWith('/schedule/');
}

function matchesTopNav(id: TopNavId, pathname: string): boolean {
  switch (id) {
    case 'home':
      return isHomePath(pathname);
    case 'library':
      return isLibraryPath(pathname);
    case 'schedule':
      return isSchedulePath(pathname);
    case 'downloads':
      return isDownloadsPath(pathname);
    case 'settings':
      return isSettingsPath(pathname);
  }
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

function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

interface AppShellInnerProps {
  scrollRef: RefObject<HTMLDivElement | null>;
}

function AppShellInner({ scrollRef }: AppShellInnerProps) {
  const router = useRouter();
  const resolvedPathname = useRouterState({
    select: (s) => (s.resolvedLocation ?? s.location).pathname,
  });
  const matches = useMatches();
  const pathname = resolvedPathname || '/';
  const mainKey = matches[matches.length - 1]?.id ?? pathname;
  const routeMeta = useMemo(() => resolveRouteMeta(pathname), [pathname]);
  const [mainRev, setMainRev] = useState(0);
  const transitionSkippedRef = useRef(false);

  const runtime = useAppRuntime();
  const { state, hasRadarr } = useAppState();
  const { counts, askCounts } = useCounts();
  const { runs } = useLiveRuns();
  const { checkSync, clearError: clearSyncError } = useSync();
  const {
    overlay,
    lastLibraryTab,
    staleUpdateMessage,
    openBell,
    openGlobalSearch,
    peekReturnAnchor,
    consumeReturnAnchor,
  } = useNavigation();

  const sideRef = useRef<HTMLElement | null>(null);
  const mainRef = useRef<HTMLElement | null>(null);
  const didMountRef = useRef(false);

  const navItems = useMemo<readonly TopNavItem[]>(
    () => [
      { id: 'home', to: '/', label: 'Home', icon: 'home' },
      {
        id: 'library',
        to: lastLibraryTab === 'movies' && hasRadarr ? '/movies' : '/series',
        label: 'Library',
        icon: 'library',
      },
      { id: 'schedule', to: '/schedule', label: 'Schedule', icon: 'cal' },
      { id: 'downloads', to: '/downloads', label: 'Downloads', icon: 'down' },
      { id: 'settings', to: '/settings', label: 'Settings', icon: 'gear', pinBottom: true },
    ],
    [lastLibraryTab, hasRadarr],
  );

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

  // Listen for explicit screen redraws and skipped view transitions.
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

  // Reset scroll position ONLY when no pending Back return anchor exists for this route.
  // Also run motion17 B opacity-only fade (125ms, 0.45 -> 1) and cancel overlapping animations on rapid nav.
  useLayoutEffect(() => {
    const hasAnchor = Boolean(peekReturnAnchor(pathname));
    if (!hasAnchor && scrollRef.current) {
      scrollRef.current.scrollTop = 0;
    }

    const mainEl = mainRef.current;
    if (!mainEl || typeof mainEl.animate !== 'function') {
      return;
    }
    if (typeof mainEl.getAnimations === 'function') {
      for (const anim of mainEl.getAnimations()) {
        anim.cancel();
      }
    }
    if (!didMountRef.current || prefersReducedMotion()) {
      return;
    }
    mainEl.animate(
      [{ opacity: 0.45 }, { opacity: 1 }],
      {
        duration: 125,
        easing: 'cubic-bezier(0.2, 0.75, 0.25, 1)',
        fill: 'none',
      },
    );
  }, [mainKey, pathname, peekReturnAnchor, scrollRef]);

  // Route change effects: badge/sync refresh, restore Back anchor or focus h1.
  useEffect(() => {
    clearSyncError();
    void askCounts();
    if (!routeMeta.skipCheckSync) {
      void checkSync();
    }

    if (!didMountRef.current) {
      didMountRef.current = true;
      return;
    }

    const pendingAnchor = peekReturnAnchor(pathname);
    if (pendingAnchor && !pendingAnchor.fromGlobalSearch) {
      const raf = requestAnimationFrame(() => {
        const anchor = consumeReturnAnchor(pathname);
        if (!anchor) {
          return;
        }
        if (scrollRef.current) {
          scrollRef.current.scrollTop = anchor.scrollTop;
        }
        if (anchor.focusSelector) {
          const target = mainRef.current?.querySelector<HTMLElement>(anchor.focusSelector);
          target?.focus({ preventScroll: true });
        }
      });
      return () => {
        cancelAnimationFrame(raf);
      };
    }

    if (pendingAnchor) {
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
    peekReturnAnchor,
    consumeReturnAnchor,
    scrollRef,
  ]);

  const { navNeedCounts, bellUnreadCount, bellPendingCount } = useMemo(() => {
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

    const audioQuestions = counts?.audio_questions ?? 0;
    const unread = counts?.unread ?? 0;
    const pending = waits + audioQuestions;

    const need: Record<TopNavId, number> = {
      home: 0,
      library: 0,
      schedule: 0,
      downloads: waits,
      settings: servicesNeeding + audioQuestions,
    };

    return {
      navNeedCounts: need,
      bellUnreadCount: unread,
      bellPendingCount: pending,
    };
  }, [runs, counts, state]);

  const bellBadgeCount = Math.max(bellUnreadCount, bellPendingCount);
  const bellHasUpdateDot = bellBadgeCount === 0 && Boolean(staleUpdateMessage);
  const bellAriaLabel =
    bellBadgeCount > 0
      ? `Notifications, ${String(bellBadgeCount)} unread`
      : staleUpdateMessage
        ? 'Notifications, update available'
        : 'Notifications';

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

  const renderNavLink = (item: TopNavItem) => {
    const isCurrent = matchesTopNav(item.id, pathname);
    const need = navNeedCounts[item.id];
    const ariaLabel = need > 0 ? needing(item.label, need) : undefined;
    return (
      <a
        key={item.id}
        href={`#${item.to}`}
        className={item.pinBottom ? 'nav-settings' : undefined}
        aria-current={isCurrent ? 'page' : undefined}
        aria-label={ariaLabel}
        onClick={(event) => {
          navigateNav(event, item.to);
        }}
      >
        <Icon name={item.icon} />
        <span>{item.label}</span>
        {need > 0 ? <Badge count={need} variant="dot" /> : null}
      </a>
    );
  };

  return (
    <ConfirmProvider routeKey={pathname}>
      <nav ref={sideRef} className="side" aria-label="DownStream">
        {navItems.map(renderNavLink)}
      </nav>

      <div className="top-utils">
        <button
          type="button"
          className="util-btn"
          data-global-search-trigger=""
          aria-label="Search everything"
          aria-expanded={overlay.kind === 'global-search'}
          onClick={(event) => {
            openGlobalSearch({ returnFocus: event.currentTarget });
          }}
        >
          <Icon name="search" />
        </button>
        <button
          type="button"
          className="util-btn"
          data-bell-trigger=""
          aria-label={bellAriaLabel}
          aria-expanded={overlay.kind === 'bell'}
          onClick={(event) => {
            openBell({ returnFocus: event.currentTarget });
          }}
        >
          <Icon name="bell" />
          {bellBadgeCount > 0 ? (
            <span className="util-badge num" aria-hidden="true">
              {bellBadgeCount > 99 ? '99+' : bellBadgeCount}
            </span>
          ) : bellHasUpdateDot ? (
            <span className="util-dot" aria-hidden="true" />
          ) : null}
        </button>
      </div>

      <div ref={scrollRef} className="scroll">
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

      <nav className="tabbar" aria-label="DownStream">
        {navItems.map(renderNavLink)}
      </nav>

      <NotificationBell />
      <GlobalSearchModal />
      <CommandPalette />
      <FloatingProgress />
    </ConfirmProvider>
  );
}

export function AppShell() {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  return (
    <NavigationProvider scrollRef={scrollRef}>
      <AppShellInner scrollRef={scrollRef} />
    </NavigationProvider>
  );
}
