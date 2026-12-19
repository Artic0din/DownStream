import { useRouter, useRouterState } from '@tanstack/react-router';
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from 'react';
import { say, type IconName } from '../ui/index';
import { useAppRuntime, useAppState } from './AppRuntimeContext';

export const LIBRARY_TAB_STORAGE_KEY = 'ds:library:tab';
export const RETURN_TITLE_STORAGE_KEY = 'ds:return:title';

const DEFAULT_STALE_UPDATE_MESSAGE =
  'Save changes before reloading.';

export type LibraryTab = 'series' | 'movies';
export type BellTab = 'requests' | 'updates' | 'activity';
export type BellSubview = 'main' | 'log';

export interface CommandTargetItem {
  readonly kind: 'series' | 'movie' | 'episode' | 'run' | 'service' | 'other';
  readonly id?: string;
  readonly title: string;
  readonly href?: string;
}

export interface CommandAction {
  readonly id: string;
  readonly label: string;
  readonly group?: string;
  readonly hint?: string;
  readonly icon?: IconName;
  readonly keywords?: readonly string[];
  readonly run: () => void;
}

export interface GlobalSearchReturnState {
  readonly query: string;
  readonly scrollTop: number;
  readonly itemSelector?: string;
  readonly originPath?: string;
}

export interface ReturnAnchor {
  readonly scrollTop: number;
  readonly focusSelector?: string;
  readonly fromGlobalSearch?: GlobalSearchReturnState;
}

export type ActiveOverlay =
  | { readonly kind: 'none' }
  | {
      readonly kind: 'bell';
      readonly tab: BellTab;
      readonly subview: BellSubview;
      readonly returnFocus: HTMLElement | null;
      readonly savedScrollTop: number;
    }
  | {
      readonly kind: 'global-search';
      readonly returnFocus: HTMLElement | null;
      readonly query: string;
      readonly scrollTop: number;
    }
  | {
      readonly kind: 'command-palette';
      readonly returnFocus: HTMLElement | null;
      readonly contextItem?: CommandTargetItem | null;
    };

export interface OpenBellOptions {
  tab?: BellTab;
  subview?: BellSubview;
  returnFocus?: HTMLElement | null;
}

export interface CloseOverlayOptions {
  restoreFocus?: boolean;
  restoreScroll?: boolean;
}

export interface OpenGlobalSearchOptions {
  query?: string;
  scrollTop?: number;
  returnFocus?: HTMLElement | null;
  focusItemSelector?: string;
}

export interface OpenCommandPaletteOptions {
  contextItem?: CommandTargetItem | null;
  returnFocus?: HTMLElement | null;
}

export interface NavigationContextValue {
  readonly overlay: ActiveOverlay;
  readonly lastLibraryTab: LibraryTab;
  readonly activeTitleLabel: string | null;
  readonly setActiveTitleLabel: (label: string | null) => void;
  readonly nextSyncLabel: string | null;
  readonly setNextSyncLabel: (label: string | null) => void;
  readonly staleUpdateMessage: string | null;
  readonly updateBannerCollapsed: boolean;
  readonly dismissUpdateForLater: () => void;
  readonly reviewUpdate: () => void;
  readonly reloadApp: () => void;
  readonly openBell: (options?: OpenBellOptions) => void;
  readonly closeBell: (options?: CloseOverlayOptions) => void;
  readonly setBellTab: (tab: BellTab) => void;
  readonly setBellSubview: (subview: BellSubview) => void;
  readonly openGlobalSearch: (options?: OpenGlobalSearchOptions) => void;
  readonly closeGlobalSearch: (options?: CloseOverlayOptions) => void;
  readonly updateGlobalSearch: (patch: { query?: string; scrollTop?: number }) => void;
  readonly pendingSearchItemSelector: string | null;
  readonly clearPendingSearchItemSelector: () => void;
  readonly openCommandPalette: (options?: OpenCommandPaletteOptions) => void;
  readonly closeCommandPalette: (options?: CloseOverlayOptions) => void;
  readonly saveReturnAnchor: (routeKey: string, anchor: ReturnAnchor) => void;
  readonly peekReturnAnchor: (routeKey: string) => ReturnAnchor | undefined;
  readonly consumeReturnAnchor: (routeKey: string) => ReturnAnchor | undefined;
  readonly goBackTo: (fallbackPath: string) => void;
  readonly registerCommandProvider: (id: string, getItems: () => CommandAction[]) => () => void;
  readonly getCommandItems: () => CommandAction[];
  readonly commandProviderVersion: number;
}

const NavigationContext = createContext<NavigationContextValue | null>(null);

function isDetailRoute(pathname: string): boolean {
  return /^\/series\/\d+(?:\/|$)/.test(pathname) || /^\/movies\/\d+(?:\/|$)/.test(pathname);
}

function readStoredLibraryTab(): LibraryTab {
  try {
    if (typeof sessionStorage === 'undefined') {
      return 'series';
    }
    const stored = sessionStorage.getItem(LIBRARY_TAB_STORAGE_KEY);
    return stored === 'movies' ? 'movies' : 'series';
  } catch {
    return 'series';
  }
}

function writeStoredLibraryTab(tab: LibraryTab): void {
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.setItem(LIBRARY_TAB_STORAGE_KEY, tab);
    }
  } catch {
    // Ignore storage access errors.
  }
}

function writeReturnTitle(label: string | null): void {
  try {
    if (typeof sessionStorage === 'undefined') {
      return;
    }
    if (label && label.trim().length > 0) {
      sessionStorage.setItem(RETURN_TITLE_STORAGE_KEY, label.trim());
    } else {
      sessionStorage.removeItem(RETURN_TITLE_STORAGE_KEY);
    }
  } catch {
    // Ignore storage access errors.
  }
}

function readStateUpdateMessage(rawUpdate: unknown): string | null {
  if (!rawUpdate) {
    return null;
  }
  if (typeof rawUpdate === 'string') {
    return rawUpdate.trim() || null;
  }
  if (typeof rawUpdate === 'object' && !Array.isArray(rawUpdate)) {
    const rec = rawUpdate as Record<string, unknown>;
    if (rec['available'] === false) {
      return null;
    }
    const message = typeof rec['message'] === 'string' ? rec['message'].trim() : '';
    if (message) {
      return message;
    }
    const version =
      typeof rec['latest'] === 'string'
        ? rec['latest'].trim()
        : typeof rec['version'] === 'string'
          ? rec['version'].trim()
          : '';
    if (version) {
      return `Version ${version} is ready. Save changes before reloading.`;
    }
    if (rec['available'] === true) {
      return DEFAULT_STALE_UPDATE_MESSAGE;
    }
  }
  return null;
}

function readActiveElement(): HTMLElement | null {
  if (typeof document === 'undefined') {
    return null;
  }
  return document.activeElement instanceof HTMLElement ? document.activeElement : null;
}

function restoreElementFocus(el: HTMLElement | null): void {
  if (!el || !el.isConnected) {
    return;
  }
  queueMicrotask(() => {
    if (el.isConnected) {
      el.focus({ preventScroll: true });
    }
  });
}

export interface NavigationProviderProps {
  scrollRef?: RefObject<HTMLDivElement | null>;
  children: ReactNode;
}

export function NavigationProvider({ scrollRef, children }: NavigationProviderProps) {
  const router = useRouter();
  const runtime = useAppRuntime();
  const { state } = useAppState();
  const pathname = useRouterState({
    select: (s) => (s.resolvedLocation ?? s.location).pathname,
  });

  const [overlay, setOverlay] = useState<ActiveOverlay>({ kind: 'none' });
  const overlayRef = useRef<ActiveOverlay>(overlay);
  useEffect(() => {
    overlayRef.current = overlay;
  }, [overlay]);

  const [storedLibraryTab, setStoredLibraryTab] = useState<LibraryTab>(readStoredLibraryTab);
  const [rawTitleLabel, setRawTitleLabel] = useState<string | null>(null);
  const [nextSyncLabel, setNextSyncLabel] = useState<string | null>(null);
  const [preloadUpdateMessage, setPreloadUpdateMessage] = useState<string | null>(null);
  const [updateBannerCollapsed, setUpdateBannerCollapsed] = useState(false);
  const [pendingSearchItemSelector, setPendingSearchItemSelector] = useState<string | null>(null);
  const [commandProviderVersion, setCommandProviderVersion] = useState(0);

  const anchorsRef = useRef<Map<string, ReturnAnchor>>(new Map());
  const providersRef = useRef<Map<string, () => CommandAction[]>>(new Map());

  const getScrollContainer = useCallback((): HTMLElement | null => {
    if (scrollRef?.current) {
      return scrollRef.current;
    }
    return typeof document === 'undefined'
      ? null
      : document.querySelector<HTMLElement>('.scroll');
  }, [scrollRef]);

  const getScrollTop = useCallback((): number => {
    return getScrollContainer()?.scrollTop ?? 0;
  }, [getScrollContainer]);

  const restoreScrollTop = useCallback(
    (scrollTop: number) => {
      const container = getScrollContainer();
      if (!container) {
        return;
      }
      container.scrollTop = scrollTop;
      requestAnimationFrame(() => {
        if (container.isConnected) {
          container.scrollTop = scrollTop;
        }
      });
    },
    [getScrollContainer],
  );

  const lastLibraryTab: LibraryTab =
    pathname === '/movies' || pathname.startsWith('/movies/')
      ? 'movies'
      : pathname === '/series' || pathname.startsWith('/series/')
        ? 'series'
        : storedLibraryTab;

  // Persist lastLibraryTab to sessionStorage and mirror into state via router subscription.
  useEffect(() => {
    writeStoredLibraryTab(lastLibraryTab);
  }, [lastLibraryTab]);

  useEffect(() => {
    return router.subscribe('onResolved', (event) => {
      const nextPath = event.toLocation.pathname;
      if (nextPath === '/movies' || nextPath.startsWith('/movies/')) {
        setStoredLibraryTab('movies');
        writeStoredLibraryTab('movies');
      } else if (nextPath === '/series' || nextPath.startsWith('/series/')) {
        setStoredLibraryTab('series');
        writeStoredLibraryTab('series');
      }
      // A saved search lasts until its title is left, or it would reopen when the title is opened another way.
      if (!isDetailRoute(nextPath)) {
        for (const [routeKey, anchor] of anchorsRef.current) {
          if (anchor.fromGlobalSearch) {
            anchorsRef.current.delete(routeKey);
          }
        }
      }
    });
  }, [router]);

  const activeTitleLabel = isDetailRoute(pathname) ? rawTitleLabel : null;

  // Clear persisted ds:return:title when navigating off detail routes.
  useEffect(() => {
    if (!isDetailRoute(pathname)) {
      writeReturnTitle(null);
    }
  }, [pathname]);

  // Clear in-memory anchors & sync label on session reset.
  useEffect(() => {
    return runtime.registerResetHook(() => {
      anchorsRef.current.clear();
      setOverlay({ kind: 'none' });
      setNextSyncLabel(null);
      setRawTitleLabel(null);
      setPendingSearchItemSelector(null);
    });
  }, [runtime]);

  const setActiveTitleLabel = useCallback(
    (label: string | null) => {
      setRawTitleLabel(label);
      if (isDetailRoute(pathname)) {
        writeReturnTitle(label);
      } else if (label === null) {
        writeReturnTitle(null);
      }
    },
    [pathname],
  );

  const stateUpdateMessage = useMemo(
    () => readStateUpdateMessage(state?.['update']),
    [state],
  );
  const staleUpdateMessage = preloadUpdateMessage ?? stateUpdateMessage;

  const openBell = useCallback(
    (options: OpenBellOptions = {}) => {
      const current = overlayRef.current;
      const returnFocus =
        options.returnFocus !== undefined
          ? options.returnFocus
          : current.kind === 'bell'
            ? current.returnFocus
            : readActiveElement();
      const savedScrollTop =
        current.kind === 'bell' ? current.savedScrollTop : getScrollTop();
      setOverlay({
        kind: 'bell',
        tab: options.tab ?? (current.kind === 'bell' ? current.tab : 'requests'),
        subview: options.subview ?? 'main',
        returnFocus,
        savedScrollTop,
      });
    },
    [getScrollTop],
  );

  const closeBell = useCallback(
    (options: CloseOverlayOptions = {}) => {
      const current = overlayRef.current;
      if (current.kind !== 'bell') {
        return;
      }
      setOverlay({ kind: 'none' });
      if (options.restoreScroll !== false) {
        restoreScrollTop(current.savedScrollTop);
      }
      if (options.restoreFocus !== false) {
        restoreElementFocus(current.returnFocus);
      }
    },
    [restoreScrollTop],
  );

  const setBellTab = useCallback((tab: BellTab) => {
    setOverlay((prev) =>
      prev.kind === 'bell'
        ? {
            ...prev,
            tab,
            subview: 'main',
          }
        : prev,
    );
  }, []);

  const setBellSubview = useCallback((subview: BellSubview) => {
    setOverlay((prev) =>
      prev.kind === 'bell'
        ? {
            ...prev,
            subview,
          }
        : prev,
    );
  }, []);

  const openGlobalSearch = useCallback((options: OpenGlobalSearchOptions = {}) => {
    const current = overlayRef.current;
    const returnFocus =
      options.returnFocus !== undefined
        ? options.returnFocus
        : current.kind === 'global-search'
          ? current.returnFocus
          : readActiveElement();
    if (options.focusItemSelector !== undefined) {
      setPendingSearchItemSelector(options.focusItemSelector);
    } else {
      setPendingSearchItemSelector(null);
    }
    setOverlay({
      kind: 'global-search',
      returnFocus,
      query: options.query ?? (current.kind === 'global-search' ? current.query : ''),
      scrollTop: options.scrollTop ?? (current.kind === 'global-search' ? current.scrollTop : 0),
    });
  }, []);

  const closeGlobalSearch = useCallback((options: CloseOverlayOptions = {}) => {
    const current = overlayRef.current;
    if (current.kind !== 'global-search') {
      return;
    }
    setPendingSearchItemSelector(null);
    setOverlay({ kind: 'none' });
    if (options.restoreFocus !== false) {
      restoreElementFocus(current.returnFocus);
    }
  }, []);

  const updateGlobalSearch = useCallback((patch: { query?: string; scrollTop?: number }) => {
    setOverlay((prev) =>
      prev.kind === 'global-search'
        ? {
            ...prev,
            ...(patch.query !== undefined ? { query: patch.query } : {}),
            ...(patch.scrollTop !== undefined ? { scrollTop: patch.scrollTop } : {}),
          }
        : prev,
    );
  }, []);

  const clearPendingSearchItemSelector = useCallback(() => {
    setPendingSearchItemSelector(null);
  }, []);

  const openCommandPalette = useCallback((options: OpenCommandPaletteOptions = {}) => {
    const current = overlayRef.current;
    const returnFocus =
      options.returnFocus !== undefined
        ? options.returnFocus
        : current.kind === 'command-palette'
          ? current.returnFocus
          : readActiveElement();
    setOverlay({
      kind: 'command-palette',
      returnFocus,
      ...(options.contextItem !== undefined ? { contextItem: options.contextItem } : {}),
    });
  }, []);

  const closeCommandPalette = useCallback((options: CloseOverlayOptions = {}) => {
    const current = overlayRef.current;
    if (current.kind !== 'command-palette') {
      return;
    }
    setOverlay({ kind: 'none' });
    if (options.restoreFocus !== false) {
      restoreElementFocus(current.returnFocus);
    }
  }, []);

  const dismissUpdateForLater = useCallback(() => {
    setUpdateBannerCollapsed(true);
  }, []);

  const reviewUpdate = useCallback(() => {
    setUpdateBannerCollapsed(false);
    openBell({ tab: 'activity', subview: 'main' });
  }, [openBell]);

  const reloadApp = useCallback(() => {
    window.location.reload();
  }, []);

  // Listen for vite:preloadError and surface inside the Bell Activity view without losing form drafts.
  // Do NOT call event.preventDefault(): Vite 8's __vitePreload swallows the rejection and resolves
  // import() to undefined when defaultPrevented is true, which bypasses lazyScreen's catch handler
  // and crashes React.lazy with error #306.
  useEffect(() => {
    const onPreloadError = () => {
      setPreloadUpdateMessage(DEFAULT_STALE_UPDATE_MESSAGE);
      setUpdateBannerCollapsed(false);
      say(`Update available. ${DEFAULT_STALE_UPDATE_MESSAGE}`);
      openBell({ tab: 'activity', subview: 'main' });
    };
    window.addEventListener('vite:preloadError', onPreloadError);
    return () => {
      window.removeEventListener('vite:preloadError', onPreloadError);
    };
  }, [openBell]);

  const saveReturnAnchor = useCallback((routeKey: string, anchor: ReturnAnchor) => {
    anchorsRef.current.set(routeKey, anchor);
  }, []);

  const peekReturnAnchor = useCallback((routeKey: string): ReturnAnchor | undefined => {
    return anchorsRef.current.get(routeKey);
  }, []);

  const consumeReturnAnchor = useCallback((routeKey: string): ReturnAnchor | undefined => {
    const found = anchorsRef.current.get(routeKey);
    if (found !== undefined) {
      anchorsRef.current.delete(routeKey);
    }
    return found;
  }, []);

  const goBackTo = useCallback(
    (fallbackPath: string) => {
      const currentAnchor = anchorsRef.current.get(pathname);
      if (currentAnchor?.fromGlobalSearch) {
        const searchState = currentAnchor.fromGlobalSearch;
        anchorsRef.current.delete(pathname);
        const target = searchState.originPath || fallbackPath;
        if (target && target !== pathname) {
          void router.navigate({ to: target, viewTransition: true });
        }
        queueMicrotask(() => {
          openGlobalSearch({
            query: searchState.query,
            scrollTop: searchState.scrollTop,
            ...(searchState.itemSelector !== undefined
              ? { focusItemSelector: searchState.itemSelector }
              : {}),
          });
        });
        return;
      }
      void router.navigate({ to: fallbackPath, viewTransition: true });
    },
    [openGlobalSearch, pathname, router],
  );

  const registerCommandProvider = useCallback(
    (id: string, getItems: () => CommandAction[]): (() => void) => {
      providersRef.current.set(id, getItems);
      setCommandProviderVersion((n) => n + 1);
      return () => {
        if (providersRef.current.get(id) === getItems) {
          providersRef.current.delete(id);
          setCommandProviderVersion((n) => n + 1);
        }
      };
    },
    [],
  );

  const getCommandItems = useCallback((): CommandAction[] => {
    const items: CommandAction[] = [];
    for (const provider of providersRef.current.values()) {
      try {
        items.push(...provider());
      } catch {
        // Ignore failing command provider.
      }
    }
    return items;
  }, []);

  const value = useMemo<NavigationContextValue>(
    () => ({
      overlay,
      lastLibraryTab,
      activeTitleLabel,
      setActiveTitleLabel,
      nextSyncLabel,
      setNextSyncLabel,
      staleUpdateMessage,
      updateBannerCollapsed,
      dismissUpdateForLater,
      reviewUpdate,
      reloadApp,
      openBell,
      closeBell,
      setBellTab,
      setBellSubview,
      openGlobalSearch,
      closeGlobalSearch,
      updateGlobalSearch,
      pendingSearchItemSelector,
      clearPendingSearchItemSelector,
      openCommandPalette,
      closeCommandPalette,
      saveReturnAnchor,
      peekReturnAnchor,
      consumeReturnAnchor,
      goBackTo,
      registerCommandProvider,
      getCommandItems,
      commandProviderVersion,
    }),
    [
      overlay,
      lastLibraryTab,
      activeTitleLabel,
      setActiveTitleLabel,
      nextSyncLabel,
      staleUpdateMessage,
      updateBannerCollapsed,
      dismissUpdateForLater,
      reviewUpdate,
      reloadApp,
      openBell,
      closeBell,
      setBellTab,
      setBellSubview,
      openGlobalSearch,
      closeGlobalSearch,
      updateGlobalSearch,
      pendingSearchItemSelector,
      clearPendingSearchItemSelector,
      openCommandPalette,
      closeCommandPalette,
      saveReturnAnchor,
      peekReturnAnchor,
      consumeReturnAnchor,
      goBackTo,
      registerCommandProvider,
      getCommandItems,
      commandProviderVersion,
    ],
  );

  return <NavigationContext.Provider value={value}>{children}</NavigationContext.Provider>;
}

export function useNavigation(): NavigationContextValue {
  const ctx = useContext(NavigationContext);
  if (!ctx) {
    throw new Error('useNavigation must be used within NavigationProvider');
  }
  return ctx;
}
