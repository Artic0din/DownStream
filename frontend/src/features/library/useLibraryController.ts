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
import { useNavigation, type CommandAction, type ReturnAnchor } from '../../app/index';
import type { ContextMenuState } from './LibraryContextMenu';
import {
  DEFAULT_LIBRARY_SORT,
  captureScrollAnchor,
  computeTopVisibleIndex,
  getViewportBounds,
  readLibraryState,
  restoreScrollAnchor,
  writeLibraryState,
  type LibraryKind,
  type LibrarySortKey,
  type LibraryViewMode,
  type ReleaseDateBucket,
  type ScrollAnchorSnapshot,
} from './libraryState';

const LIBRARY_BATCH_SIZE = 48;

export interface UseLibraryControllerOptions {
  readonly kind: LibraryKind;
  readonly routePath: '/series' | '/movies';
  readonly storageKey: string;
  readonly validStatuses: readonly string[];
  readonly ready: boolean;
  readonly itemCount: number;
  readonly rootRef: RefObject<HTMLDivElement | null>;
  readonly listRef: RefObject<HTMLDivElement | null>;
  readonly searchInputRef: RefObject<HTMLInputElement | null>;
  readonly getTitleByKey: (key: string) => string | undefined;
  readonly onOpenDetails: (key: string) => void;
  readonly onOpenQuickPicker: (key: string) => void;
}

export interface LibraryController {
  readonly query: string;
  readonly setQuery: (next: string) => void;
  readonly service: string;
  readonly setService: (next: string) => void;
  readonly status: string;
  readonly setStatus: (next: string) => void;
  readonly dateBucket: ReleaseDateBucket;
  readonly setDateBucket: (next: ReleaseDateBucket) => void;
  readonly sort: LibrarySortKey;
  readonly setSort: (next: LibrarySortKey) => void;
  readonly view: LibraryViewMode;
  readonly switchView: (next: LibraryViewMode) => void;
  readonly selecting: boolean;
  readonly toggleSelecting: () => void;
  readonly selectedIds: ReadonlySet<string>;
  readonly toggleSelected: (key: string) => void;
  readonly removeSelected: (key: string) => void;
  readonly clearSelection: () => void;
  readonly sortFilterOpen: boolean;
  readonly setSortFilterOpen: (open: boolean) => void;
  readonly batchReviewOpen: boolean;
  readonly setBatchReviewOpen: (open: boolean) => void;
  readonly contextMenu: ContextMenuState | null;
  readonly closeContextMenu: () => void;
  readonly handleItemContextMenu: (
    event: MouseEvent<HTMLElement>,
    key: string,
    title: string,
  ) => void;
  readonly handleOpenTitleAnchor: (key: string) => void;
  readonly renderLimit: number;
  readonly observeLastItem: (item: HTMLElement | null) => (() => void) | undefined;
  readonly topVisibleIndex: number;
  readonly showBackToTop: boolean;
  readonly scrollToTop: () => void;
  readonly resetFilters: () => void;
  readonly clearAllFiltersAndQuery: () => void;
}

function getScrollContainer(root: HTMLElement | null): HTMLElement | null {
  return (
    root?.closest<HTMLElement>('.scroll') ??
    (typeof document !== 'undefined' ? document.querySelector<HTMLElement>('.scroll') : null)
  );
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false;
  }
  return Boolean(target.closest('input, textarea, select, [contenteditable]'));
}

function findFirstInViewportLink(
  sc: HTMLElement,
  list: HTMLElement,
): HTMLElement | null {
  const [top, bottom] = getViewportBounds(sc, list);
  const style = getComputedStyle(sc);
  const padTop = parseFloat(style.scrollPaddingTop) || 0;
  const padBottom = parseFloat(style.scrollPaddingBottom) || 0;
  const items = Array.from(list.querySelectorAll<HTMLElement>('[data-item-key]'));
  const paddedCard = items.find((item) => {
    const r = item.getBoundingClientRect();
    return r.top >= top + padTop - 1 && r.bottom <= bottom - padBottom + 1;
  });
  if (paddedCard) {
    const link = paddedCard.querySelector<HTMLElement>('.lib-open');
    if (link) {
      return link;
    }
  }
  const links = Array.from(list.querySelectorAll<HTMLElement>('[data-item-key] .lib-open'));
  const paddedVisible = links.find((link) => {
    const r = link.getBoundingClientRect();
    return r.top >= top + padTop - 1 && r.bottom <= bottom - padBottom + 1;
  });
  if (paddedVisible) {
    return paddedVisible;
  }
  const fullyVisible = links.find((link) => {
    const r = link.getBoundingClientRect();
    return r.top >= top - 1 && r.bottom <= bottom + 1;
  });
  return (
    fullyVisible ??
    links.find((link) => {
      const r = link.getBoundingClientRect();
      return r.bottom > top + 1 && r.top < bottom - 1;
    }) ??
    links[0] ??
    null
  );
}

function isElementInScrollViewport(
  el: HTMLElement,
  sc: HTMLElement,
  list: HTMLElement,
): boolean {
  const [top, bottom] = getViewportBounds(sc, list);
  const r = el.getBoundingClientRect();
  return r.top >= top - 1 && r.bottom <= bottom + 1;
}

export function useLibraryController({
  kind,
  routePath,
  storageKey,
  validStatuses,
  ready,
  itemCount,
  rootRef,
  listRef,
  searchInputRef,
  getTitleByKey,
  onOpenDetails,
  onOpenQuickPicker,
}: UseLibraryControllerOptions): LibraryController {
  const {
    saveReturnAnchor,
    peekReturnAnchor,
    consumeReturnAnchor,
    registerCommandProvider,
  } = useNavigation();

  const initial = useMemo(
    () => readLibraryState(storageKey, validStatuses, 'grid'),
    [storageKey, validStatuses],
  );

  const [query, setQuery] = useState(initial.q);
  const [service, setService] = useState(initial.service);
  const [status, setStatus] = useState(initial.status);
  const [dateBucket, setDateBucket] = useState<ReleaseDateBucket>(initial.dateBucket);
  const [sort, setSort] = useState<LibrarySortKey>(initial.sort);
  const [view, setView] = useState<LibraryViewMode>(initial.view);
  const [selectedList, setSelectedList] = useState<string[]>(() => [...initial.selectedIds]);
  const [selecting, setSelecting] = useState(initial.selectedIds.length > 0);
  const [sortFilterOpen, setSortFilterOpen] = useState(false);
  const [batchReviewOpen, setBatchReviewOpen] = useState(false);
  const [contextMenu, setContextMenu] = useState<ContextMenuState | null>(null);
  const [renderLimit, setRenderLimit] = useState(() => {
    const savedTop = peekReturnAnchor(routePath)?.scrollTop ?? initial.scroll;
    if (savedTop === 0) {
      return LIBRARY_BATCH_SIZE;
    }
    return initial.renderLimit ?? Number.MAX_SAFE_INTEGER;
  });
  const observeLastItem = useCallback((item: HTMLElement | null) => {
    if (!item) {
      return;
    }
    const root = getScrollContainer(item);
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.at(-1)?.isIntersecting) {
          observer.disconnect();
          setRenderLimit((limit) => limit + LIBRARY_BATCH_SIZE);
        }
      },
      { root, rootMargin: `0px 0px ${String(root?.clientHeight ?? 0)}px` },
    );
    observer.observe(item);
    return () => {
      observer.disconnect();
    };
  }, []);
  const [topVisibleIndex, setTopVisibleIndex] = useState(0);
  const [showBackToTop, setShowBackToTop] = useState(false);

  const selectedIds = useMemo(() => new Set(selectedList), [selectedList]);

  const lastKeyRef = useRef<string | null>(null);
  const wasItemFocusedRef = useRef(false);
  const lastScrollTopRef = useRef<number>(initial.scroll);
  const scrollRestoredRef = useRef(false);
  const pendingReturnAnchorRef = useRef<ReturnAnchor | null>(null);
  const pendingViewAnchorRef = useRef<ScrollAnchorSnapshot | null>(null);
  const resizeAnchorRef = useRef<{ key: string; offset: number } | null>(null);
  const resizingRef = useRef(false);
  const resizeTimerRef = useRef<number | null>(null);

  const persistRef = useRef<() => void>(() => {});
  useEffect(() => {
    persistRef.current = () => {
      writeLibraryState(storageKey, {
        q: query,
        service,
        status,
        dateBucket,
        sort,
        view,
        selectedIds: selectedList,
        renderLimit,
        scroll: scrollRestoredRef.current ? lastScrollTopRef.current : initial.scroll,
      });
    };
    persistRef.current();
  }, [storageKey, query, service, status, dateBucket, sort, view, selectedList, renderLimit, initial.scroll]);

  // Defer anchor consumption to a microtask so AppShell's passive effect sees the anchor
  // and skips focusing <h1>, while we restore once library items are in the DOM.
  useEffect(() => {
    let cancelled = false;
    if (peekReturnAnchor(routePath)) {
      queueMicrotask(() => {
        if (cancelled) {
          return;
        }
        const consumed = consumeReturnAnchor(routePath);
        if (consumed && !consumed.fromGlobalSearch) {
          pendingReturnAnchorRef.current = consumed;
        }
      });
    }
    return () => {
      cancelled = true;
    };
  }, [routePath, peekReturnAnchor, consumeReturnAnchor]);

  const rememberResizeAnchor = useCallback(() => {
    if (resizingRef.current) {
      return;
    }
    const sc = getScrollContainer(rootRef.current);
    const list = listRef.current;
    if (!sc || !list || !sc.clientHeight) {
      return;
    }
    const [top, bottom] = getViewportBounds(sc, list);
    const isValid = (el: HTMLElement) => {
      const r = el.getBoundingClientRect();
      return r.top >= top - 1 && r.top < bottom - 30;
    };
    const active =
      document.activeElement instanceof HTMLElement
        ? document.activeElement.closest<HTMLElement>('[data-item-key]')
        : null;
    let item = active && list.contains(active) && isValid(active) ? active : null;
    if (!item) {
      for (const el of list.querySelectorAll<HTMLElement>('[data-item-key]')) {
        if (isValid(el)) {
          item = el;
          break;
        }
      }
    }
    const key = item?.dataset['itemKey'];
    if (item && key) {
      resizeAnchorRef.current = {
        key,
        offset: item.getBoundingClientRect().top - top,
      };
    }
  }, [listRef, rootRef]);

  const updateScrollPosition = useCallback(() => {
    const sc = getScrollContainer(rootRef.current);
    const list = listRef.current;
    if (!sc) {
      return;
    }
    setShowBackToTop(sc.scrollTop >= 60);
    if (scrollRestoredRef.current) {
      lastScrollTopRef.current = sc.scrollTop;
    }
    if (list && sc.clientHeight > 0) {
      setTopVisibleIndex(computeTopVisibleIndex(sc, list));
      rememberResizeAnchor();
    }
  }, [listRef, rememberResizeAnchor, rootRef]);

  useEffect(() => {
    if (!ready || scrollRestoredRef.current) {
      return;
    }
    let cancelled = false;
    const raf = requestAnimationFrame(() => {
      if (cancelled || scrollRestoredRef.current) {
        return;
      }
      scrollRestoredRef.current = true;
      const sc = getScrollContainer(rootRef.current);
      const list = listRef.current;
      const anchor = pendingReturnAnchorRef.current ?? consumeReturnAnchor(routePath);
      pendingReturnAnchorRef.current = null;
      if (anchor && !anchor.fromGlobalSearch) {
        if (sc) {
          sc.scrollTop = anchor.scrollTop;
          lastScrollTopRef.current = sc.scrollTop;
        }
        if (anchor.focusSelector) {
          const target = rootRef.current?.querySelector<HTMLElement>(anchor.focusSelector);
          if (target) {
            target.focus({ preventScroll: true });
            wasItemFocusedRef.current = true;
            if (sc && list && !isElementInScrollViewport(target, sc, list)) {
              target.scrollIntoView({ block: 'nearest' });
              lastScrollTopRef.current = sc.scrollTop;
            }
          } else if (sc && list) {
            const fallbackLink = findFirstInViewportLink(sc, list);
            if (fallbackLink) {
              fallbackLink.focus({ preventScroll: true });
              wasItemFocusedRef.current = true;
            } else {
              searchInputRef.current?.focus({ preventScroll: true });
              wasItemFocusedRef.current = false;
            }
          }
        }
      } else if (sc && initial.scroll > 0) {
        sc.scrollTop = initial.scroll;
        lastScrollTopRef.current = sc.scrollTop;
        if (list) {
          const visibleLink = findFirstInViewportLink(sc, list);
          if (visibleLink) {
            visibleLink.focus({ preventScroll: true });
            wasItemFocusedRef.current = true;
          }
        }
      }
      if (sc && list) {
        setShowBackToTop(sc.scrollTop >= 60);
        setTopVisibleIndex(computeTopVisibleIndex(sc, list));
        rememberResizeAnchor();
      }
    });
    return () => {
      cancelled = true;
      cancelAnimationFrame(raf);
    };
  }, [ready, routePath, initial.scroll, consumeReturnAnchor, rememberResizeAnchor, listRef, rootRef, searchInputRef]);

  useEffect(() => {
    if (!ready) {
      return;
    }
    const raf = requestAnimationFrame(() => {
      updateScrollPosition();
    });
    return () => {
      cancelAnimationFrame(raf);
    };
  }, [ready, itemCount, view, updateScrollPosition]);

  useLayoutEffect(() => {
    const snapshot = pendingViewAnchorRef.current;
    if (!snapshot) {
      return;
    }
    pendingViewAnchorRef.current = null;
    const sc = getScrollContainer(rootRef.current);
    const list = listRef.current;
    if (!sc || !list) {
      return;
    }
    restoreScrollAnchor(sc, list, snapshot);
    lastScrollTopRef.current = sc.scrollTop;
    setShowBackToTop(sc.scrollTop >= 60);
    setTopVisibleIndex(computeTopVisibleIndex(sc, list));
    rememberResizeAnchor();
  }, [view, rememberResizeAnchor, listRef, rootRef]);

  useLayoutEffect(() => {
    const sc = getScrollContainer(rootRef.current);
    const onScroll = () => {
      updateScrollPosition();
    };
    const onFocusIn = (event: FocusEvent) => {
      const target = event.target instanceof HTMLElement ? event.target : null;
      const item = target?.closest<HTMLElement>('[data-item-key]');
      const key = item?.dataset['itemKey'];
      if (key && listRef.current?.contains(item)) {
        lastKeyRef.current = key;
        wasItemFocusedRef.current = true;
        rememberResizeAnchor();
      } else {
        wasItemFocusedRef.current = false;
      }
    };
    const onResize = () => {
      resizingRef.current = true;
      const anchor = resizeAnchorRef.current;
      const list = listRef.current;
      if (anchor && sc && list && sc.clientHeight > 0 && sc.scrollTop > 0) {
        const el = Array.from(list.querySelectorAll<HTMLElement>('[data-item-key]')).find(
          (node) => node.dataset['itemKey'] === anchor.key,
        );
        if (el) {
          const [top, bottom] = getViewportBounds(sc, list);
          const clampedOffset = Math.min(anchor.offset, (bottom - top) * 0.45);
          sc.scrollTop += el.getBoundingClientRect().top - top - clampedOffset;
          lastScrollTopRef.current = sc.scrollTop;
        }
      }
      if (resizeTimerRef.current !== null) {
        window.clearTimeout(resizeTimerRef.current);
      }
      resizeTimerRef.current = window.setTimeout(() => {
        resizingRef.current = false;
        updateScrollPosition();
      }, 150);
    };
    const onPageHide = () => {
      persistRef.current();
    };
    const root = rootRef.current;
    const onTouchTile = (event: PointerEvent) => {
      if (event.pointerType !== 'touch' || !event.isPrimary) {
        return;
      }
      const target = event.target instanceof Element ? event.target : null;
      if (event.type === 'pointerdown') {
        target?.closest('.lib-open')?.classList.add('pressed');
      } else {
        target?.closest('.lib-open')?.classList.remove('pressed');
        root?.querySelectorAll('.lib-open.pressed').forEach((el) => {
          el.classList.remove('pressed');
        });
      }
    };

    sc?.addEventListener('scroll', onScroll, { passive: true });
    document.addEventListener('focusin', onFocusIn);
    window.addEventListener('resize', onResize);
    window.addEventListener('pagehide', onPageHide);
    root?.addEventListener('pointerdown', onTouchTile);
    root?.addEventListener('pointerup', onTouchTile);
    root?.addEventListener('pointercancel', onTouchTile);
    return () => {
      if (sc && scrollRestoredRef.current) {
        lastScrollTopRef.current = sc.scrollTop;
      }
      sc?.removeEventListener('scroll', onScroll);
      document.removeEventListener('focusin', onFocusIn);
      window.removeEventListener('resize', onResize);
      window.removeEventListener('pagehide', onPageHide);
      root?.removeEventListener('pointerdown', onTouchTile);
      root?.removeEventListener('pointerup', onTouchTile);
      root?.removeEventListener('pointercancel', onTouchTile);
      if (resizeTimerRef.current !== null) {
        window.clearTimeout(resizeTimerRef.current);
      }
      persistRef.current();
    };
  }, [updateScrollPosition, rememberResizeAnchor, listRef, rootRef]);

  // Recover focus when a live refresh removes the currently focused library item.
  useLayoutEffect(() => {
    if (!ready || !scrollRestoredRef.current || !wasItemFocusedRef.current) {
      return;
    }
    const list = listRef.current;
    const sc = getScrollContainer(rootRef.current);
    if (!list || !sc) {
      return;
    }
    const active = document.activeElement;
    if (active && active !== document.body && list.contains(active)) {
      return;
    }
    const prevTop = sc.scrollTop;
    const fallbackLink = findFirstInViewportLink(sc, list);
    if (fallbackLink) {
      fallbackLink.focus({ preventScroll: true });
      sc.scrollTop = prevTop;
      wasItemFocusedRef.current = true;
    } else {
      searchInputRef.current?.focus({ preventScroll: true });
      wasItemFocusedRef.current = false;
    }
  });

  const switchView = useCallback(
    (next: LibraryViewMode) => {
      if (next === view) {
        return;
      }
      const sc = getScrollContainer(rootRef.current);
      const list = listRef.current;
      if (sc && list) {
        pendingViewAnchorRef.current = captureScrollAnchor(sc, list, lastKeyRef.current);
      }
      setView(next);
    },
    [view, listRef, rootRef],
  );

  const toggleSelected = useCallback((key: string) => {
    lastKeyRef.current = key;
    setSelectedList((prev) => {
      if (prev.includes(key)) {
        return prev.filter((id) => id !== key);
      }
      return [...prev, key];
    });
  }, []);

  const removeSelected = useCallback((key: string) => {
    setSelectedList((prev) => prev.filter((id) => id !== key));
  }, []);

  const clearSelection = useCallback(() => {
    setSelectedList([]);
    setSelecting(false);
  }, []);

  const toggleSelecting = useCallback(() => {
    setSelecting((prev) => {
      if (prev) {
        setSelectedList([]);
      }
      return !prev;
    });
  }, []);

  const handleOpenTitleAnchor = useCallback(
    (key: string) => {
      lastKeyRef.current = key;
      const sc = getScrollContainer(rootRef.current);
      const scrollTop = sc?.scrollTop ?? lastScrollTopRef.current;
      lastScrollTopRef.current = scrollTop;
      saveReturnAnchor(routePath, {
        scrollTop,
        focusSelector: `[data-item-key="${key}"] .lib-open`,
      });
    },
    [routePath, saveReturnAnchor, rootRef],
  );

  const handleItemContextMenu = useCallback(
    (event: MouseEvent<HTMLElement>, key: string, title: string) => {
      event.preventDefault();
      lastKeyRef.current = key;
      setContextMenu({
        key,
        title,
        x: event.clientX,
        y: event.clientY,
        isSelected: selectedIds.has(key),
      });
    },
    [selectedIds],
  );

  const closeContextMenu = useCallback(() => {
    setContextMenu(null);
  }, []);

  const scrollToTop = useCallback(() => {
    const sc = getScrollContainer(rootRef.current);
    if (!sc) {
      return;
    }
    sc.scrollTop = 0;
    lastScrollTopRef.current = 0;
    updateScrollPosition();
  }, [updateScrollPosition, rootRef]);

  const resetFilters = useCallback(() => {
    setService('');
    setStatus('');
    setDateBucket('');
    setSort(DEFAULT_LIBRARY_SORT);
  }, []);

  const clearAllFiltersAndQuery = useCallback(() => {
    setQuery('');
    resetFilters();
    searchInputRef.current?.focus();
  }, [resetFilters, searchInputRef]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.isComposing ||
        event.metaKey ||
        event.ctrlKey ||
        event.altKey ||
        document.querySelector('dialog[open]')
      ) {
        return;
      }
      if (isEditableElement(event.target)) {
        return;
      }
      if (event.key === 'Escape' && (selectedList.length > 0 || selecting)) {
        event.preventDefault();
        clearSelection();
        return;
      }
      const targetEl = event.target instanceof HTMLElement ? event.target : null;
      const itemEl = targetEl?.closest<HTMLElement>('[data-item-key]');
      const key = itemEl?.dataset['itemKey'];
      if (!itemEl || !key || !listRef.current?.contains(itemEl) || event.repeat) {
        return;
      }
      const lower = event.key.toLowerCase();
      if (lower === 'x') {
        event.preventDefault();
        toggleSelected(key);
        return;
      }
      if (lower === 'd') {
        event.preventDefault();
        onOpenQuickPicker(key);
        return;
      }
      if (event.shiftKey && event.key === 'F10') {
        event.preventDefault();
        const rect = itemEl.getBoundingClientRect();
        const title = getTitleByKey(key) ?? 'Title';
        setContextMenu({
          key,
          title,
          x: rect.left + 16,
          y: rect.bottom + 4,
          isSelected: selectedIds.has(key),
        });
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [
    selectedList.length,
    selecting,
    clearSelection,
    toggleSelected,
    onOpenQuickPicker,
    getTitleByKey,
    selectedIds,
    listRef,
  ]);

  useEffect(() => {
    const providerId = `library:${kind}`;
    return registerCommandProvider(providerId, (): CommandAction[] => {
      const actions: CommandAction[] = [];
      const activeEl =
        document.activeElement instanceof HTMLElement
          ? document.activeElement.closest<HTMLElement>('[data-item-key]')
          : null;
      const focusedKey =
        activeEl && listRef.current?.contains(activeEl) ? activeEl.dataset['itemKey'] : undefined;
      const focusedTitle = focusedKey ? getTitleByKey(focusedKey) : undefined;

      if (focusedKey && focusedTitle) {
        actions.push(
          {
            id: `${providerId}:open:${focusedKey}`,
            label: `Open ${focusedTitle}`,
            group: focusedTitle,
            hint: 'Enter',
            icon: kind === 'movies' ? 'play' : 'series',
            run: () => {
              handleOpenTitleAnchor(focusedKey);
              onOpenDetails(focusedKey);
            },
          },
          {
            id: `${providerId}:dl:${focusedKey}`,
            label: `Download options for ${focusedTitle}`,
            group: focusedTitle,
            hint: 'D',
            icon: 'down',
            run: () => {
              onOpenQuickPicker(focusedKey);
            },
          },
          {
            id: `${providerId}:sel:${focusedKey}`,
            label: selectedIds.has(focusedKey)
              ? `Deselect ${focusedTitle}`
              : `Select ${focusedTitle}`,
            group: focusedTitle,
            hint: 'X',
            icon: 'check',
            run: () => {
              toggleSelected(focusedKey);
            },
          },
        );
      }

      if (selectedList.length > 0) {
        actions.push({
          id: `${providerId}:review`,
          label: `Review downloads (${String(selectedList.length)})`,
          group: 'Library',
          icon: 'down',
          run: () => {
            setBatchReviewOpen(true);
          },
        });
      }

      actions.push(
        {
          id: `${providerId}:select-mode`,
          label: selecting ? 'Cancel selection' : 'Select titles',
          group: 'Library',
          icon: 'check',
          run: toggleSelecting,
        },
        {
          id: `${providerId}:sort-filter`,
          label: 'Sort and filter',
          group: 'Library',
          icon: 'sliders',
          run: () => {
            setSortFilterOpen(true);
          },
        },
        {
          id: `${providerId}:toggle-view`,
          label: view === 'grid' ? 'Switch to List view' : 'Switch to Grid view',
          group: 'Library',
          icon: view === 'grid' ? 'list' : 'grid',
          run: () => {
            switchView(view === 'grid' ? 'list' : 'grid');
          },
        },
      );
      return actions;
    });
  }, [
    kind,
    registerCommandProvider,
    getTitleByKey,
    handleOpenTitleAnchor,
    onOpenDetails,
    onOpenQuickPicker,
    selectedIds,
    selectedList.length,
    selecting,
    toggleSelected,
    toggleSelecting,
    view,
    switchView,
    listRef,
  ]);

  return {
    query,
    setQuery,
    service,
    setService,
    status,
    setStatus,
    dateBucket,
    setDateBucket,
    sort,
    setSort,
    view,
    switchView,
    selecting,
    toggleSelecting,
    selectedIds,
    toggleSelected,
    removeSelected,
    clearSelection,
    sortFilterOpen,
    setSortFilterOpen,
    batchReviewOpen,
    setBatchReviewOpen,
    contextMenu,
    closeContextMenu,
    handleItemContextMenu,
    handleOpenTitleAnchor,
    renderLimit,
    observeLastItem,
    topVisibleIndex,
    showBackToTop,
    scrollToTop,
    resetFilters,
    clearAllFiltersAndQuery,
  };
}
