import { useRouter, useRouterState } from '@tanstack/react-router';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  EmptyState,
  FailedScreen,
  Icon,
  SafeImage,
  ServiceLogos,
  Skeleton,
  plural,
  posterHue,
  say,
} from '../../ui/index';
import {
  BatchReviewDialog,
  LibraryContextMenu,
  LibraryHeader,
  LibraryToolbar,
  QuickPickerDialog,
  SERIES_STATUS_OPTIONS,
  SERIES_STORAGE_KEY,
  SortFilterDialog,
  buildActiveFilterChips,
  filterAndSortLibrary,
  parseReleaseTimestamp,
  parseReleaseYear,
  sortServiceTagsAlphabetically,
  useLibraryController,
  type BatchReviewItem,
  type LibrarySortableItem,
  type QuickPickerTarget,
  type SeriesStatusFilter,
} from '../library/index';
import {
  aired,
  asAppState,
  episodesPath,
  held,
  home,
  pct,
  progress,
  queued,
  release,
  running,
  soon,
  unmonitored,
  upcoming,
  uses,
} from './seriesHelpers';
import type {
  AppStateData,
  MergedRunCard,
  SeriesConfigEntry,
  SeriesEpisode,
  SeriesItem,
} from './types';
import { useDownloadAsk } from './useDownloadAsk';
import { useLiveMergedRuns } from './useLiveMergedRuns';

const VALID_SERIES_STATUSES: readonly string[] = SERIES_STATUS_OPTIONS.map((o) => o.value);

function signInForSeries(state: AppStateData, s: SeriesItem): string {
  const mine = uses(state.config.series?.[String(s.tvdbId)]);
  const auth = state.authentication ?? {};
  return (
    Object.keys(auth).find((k) => {
      const tag = k.split('@')[0] ?? '';
      return mine.includes(tag) && Boolean(auth[k]?.needs_user_action);
    }) ?? ''
  );
}

const premiereDate = new Intl.DateTimeFormat('en-AU', {
  day: 'numeric',
  month: 'short',
  year: 'numeric',
});

interface SeriesStatusBadge {
  readonly showQuality?: boolean;
  readonly label: string;
  readonly tone: 'default' | 'ok' | 'warn' | 'bad';
  readonly rank: number;
  readonly sub: string;
}

function seriesStatusSummary(
  state: AppStateData,
  s: SeriesItem,
  config: SeriesConfigEntry | undefined,
  mine: readonly MergedRunCard[],
  svc: (tag: string) => string,
): SeriesStatusBadge {
  const managed = config?.managed ?? Boolean(config);
  const run = mine.find(running);
  const rel = release(state, s.tvdbId, s.nextAiring);
  const nextLabel = rel && upcoming(rel) ? soon(rel) : '';
  const missingCount = managed && !unmonitored(s) ? (s.missing ?? 0) : 0;

  if (mine.some((c) => Boolean(c.prompt))) {
    return { label: 'Question', tone: 'warn', rank: 0, sub: 'Needs your answer' };
  }
  if (signInForSeries(state, s)) {
    return { label: 'Needs sign-in', tone: 'bad', rank: 1, sub: 'Sign-in required' };
  }
  if (state.health[String(s.tvdbId)]) {
    return {
      label: 'Failing',
      tone: 'bad',
      rank: 2,
      sub: state.health[String(s.tvdbId)]?.cause || 'Failing downloads',
    };
  }
  if (held(state, s)) {
    return { label: 'Held', tone: 'warn', rank: 3, sub: 'New episodes held' };
  }
  if (run) {
    const p = pct(progress(run));
    return { label: `Downloading · ${p}`, tone: 'ok', rank: 4, sub: `Downloading · ${p}` };
  }
  if (mine.some((c) => !queued(c))) {
    return { label: 'Finishing', tone: 'ok', rank: 4, sub: 'Finishing' };
  }
  if (mine.length > 0) {
    if (mine.some((c) => c.paused)) {
      return { label: 'Paused', tone: 'warn', rank: 5, sub: 'Paused' };
    }
    return { label: 'Queued', tone: 'default', rank: 5, sub: 'Queued' };
  }
  if (!managed) {
    return {
      label: 'Available',
      tone: 'default',
      rank: 8,
      sub: s.network || 'Available to manage',
    };
  }
  if (unmonitored(s)) {
    return { label: 'Unmonitored', tone: 'default', rank: 7, sub: 'Unmonitored' };
  }
  if (missingCount > 0) {
    return {
      label: `${String(missingCount)} missing`,
      tone: 'warn',
      rank: 3,
      sub: nextLabel || (config?.service ? svc(config.service) : s.network || ''),
    };
  }
  return {
    label: 'Managed',
    showQuality: true,
    tone: 'ok',
    rank: 6,
    sub: nextLabel || (config?.service ? svc(config.service) : s.network || ''),
  };
}

interface SeriesLibraryRecord extends LibrarySortableItem {
  readonly series: SeriesItem;
  readonly config: SeriesConfigEntry | undefined;
  readonly badge: SeriesStatusBadge;
  readonly dateLabel: string;
  readonly quality: string;
}

export function SeriesScreen() {
  const router = useRouter();
  const runtime = useAppRuntime();
  const isLeaving = useRouterState({
    select: (s) =>
      s.status === 'pending' && (s.resolvedLocation?.pathname ?? '') !== s.location.pathname,
  });
  const { state: rawState, svc, hasRadarr, isError: rawIsError, error, refetch } = useAppState();
  const isError = rawIsError && !isLeaving;
  const state = useMemo(() => asAppState(rawState), [rawState]);
  const cards = useLiveMergedRuns();
  const { ask, reviewSheet } = useDownloadAsk();

  const [pickerTvdb, setPickerTvdb] = useState<number | null>(null);
  const [dlBusyTvdb, setDlBusyTvdb] = useState<number | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const cardsByTvdb = useMemo(() => {
    const map = new Map<number, MergedRunCard[]>();
    for (const card of cards) {
      if (card.tvdbId == null) {
        continue;
      }
      const list = map.get(card.tvdbId);
      if (list) {
        list.push(card);
      } else {
        map.set(card.tvdbId, [card]);
      }
    }
    return map;
  }, [cards]);

  const promptedSet = useMemo(
    () =>
      new Set<number>(
        cards
          .filter((c) => Boolean(c.prompt) && c.tvdbId != null)
          .map((c) => c.tvdbId as number),
      ),
    [cards],
  );

  const records = useMemo<SeriesLibraryRecord[]>(() => {
    if (!state) {
      return [];
    }
    return state.series.map((s, idx) => {
      const cfg = state.config.series?.[String(s.tvdbId)];
      const mine = cardsByTvdb.get(s.tvdbId) ?? [];
      const serviceTags = sortServiceTagsAlphabetically(uses(cfg), svc);
      const badge = seriesStatusSummary(state, s, cfg, mine, svc);
      const releaseYear = parseReleaseYear(s.year);
      const releaseTimestamp = parseReleaseTimestamp([s.firstAired, s.year, s.nextAiring]);
      const premiere = s.firstAired ? Date.parse(s.firstAired.slice(0, 10) + 'T12:00:00') : NaN;
      const dateLabel = Number.isFinite(premiere)
        ? premiereDate.format(premiere)
        : s.year ? String(s.year) : '—';
      const heights = s.diskHeights ?? [];
      const quality = heights.length > 1
        ? `${String(heights[0])}p–${String(heights.at(-1))}p`
        : heights.length ? `${String(heights[0])}p` : '';
      const searchText = [s.title, ...(s.altTitles ?? []), s.network ?? '']
        .join(' ')
        .toLocaleLowerCase();

      return {
        key: String(s.tvdbId),
        title: s.title,
        searchText,
        services: serviceTags,
        releaseYear,
        releaseTimestamp,
        addedOrder: idx,
        statusRank: badge.rank,
        matchesStatus: (statusKey: string) => {
          const st = statusKey as SeriesStatusFilter;
          if (!st) {
            return true;
          }
          if (st === 'on') {
            return Boolean(cfg);
          }
          if (st === 'off') {
            return !cfg;
          }
          if (st === 'miss') {
            return Boolean(cfg) && !unmonitored(s) && Boolean(s.missing);
          }
          return (
            Boolean(cfg) &&
            (Boolean(signInForSeries(state, s)) ||
              Boolean(state.health[String(s.tvdbId)]) ||
              held(state, s) ||
              promptedSet.has(s.tvdbId))
          );
        },
        series: s,
        config: cfg,
        badge,
        dateLabel,
        quality,
      };
    });
  }, [state, cardsByTvdb, promptedSet, svc]);

  const recordByKey = useMemo(
    () => new Map<string, SeriesLibraryRecord>(records.map((r) => [r.key, r])),
    [records],
  );

  const serviceOptions = useMemo(() => {
    const tags = records.flatMap((r) => r.services);
    return sortServiceTagsAlphabetically(tags, svc).map((tag) => ({
      value: tag,
      label: svc(tag),
    }));
  }, [records, svc]);

  const getTitleByKey = useCallback(
    (key: string) => recordByKey.get(key)?.title,
    [recordByKey],
  );

  const openDetailsByKey = useCallback(
    (key: string) => {
      void router.navigate({ to: `/series/${key}`, viewTransition: true });
    },
    [router],
  );

  const openPickerByKey = useCallback((key: string) => {
    const id = Number(key);
    if (Number.isFinite(id)) {
      setPickerTvdb(id);
    }
  }, []);

  const controller = useLibraryController({
    kind: 'series',
    routePath: '/series',
    storageKey: SERIES_STORAGE_KEY,
    validStatuses: VALID_SERIES_STATUSES,
    ready: Boolean(state),
    itemCount: records.length,
    rootRef,
    listRef,
    searchInputRef,
    getTitleByKey,
    onOpenDetails: openDetailsByKey,
    onOpenQuickPicker: openPickerByKey,
  });

  const effectiveService = useMemo(
    () =>
      controller.service && serviceOptions.some((o) => o.value === controller.service)
        ? controller.service
        : '',
    [controller.service, serviceOptions],
  );

  const criteria = useMemo(
    () => ({
      q: controller.query,
      service: effectiveService,
      status: controller.status,
      dateBucket: controller.dateBucket,
      sort: controller.sort,
    }),
    [controller.query, effectiveService, controller.status, controller.dateBucket, controller.sort],
  );

  const visibleRecords = useMemo(
    () => filterAndSortLibrary(records, criteria),
    [records, criteria],
  );

  const renderedRecords = visibleRecords.slice(0, controller.renderLimit);
  const lastKey = renderedRecords.length < visibleRecords.length ? renderedRecords.at(-1)?.key : null;

  const activeChips = useMemo(
    () =>
      buildActiveFilterChips(criteria, {
        statusOptions: SERIES_STATUS_OPTIONS,
        resolveServiceName: svc,
      }),
    [criteria, svc],
  );

  const trimmedQuery = controller.query.trim();
  const noneTitle = trimmedQuery ? `No Results for “${trimmedQuery}”` : 'No Matching TV Shows';

  const hasSeries = Boolean(state && state.series.length > 0);
  useEffect(() => {
    if (hasSeries && visibleRecords.length === 0) {
      say(noneTitle, rootRef.current);
    }
  }, [hasSeries, visibleRecords.length, noneTitle]);

  const handleDownloadSeriesMissing = useCallback(
    async (s: SeriesItem) => {
      if (!state || dlBusyTvdb !== null) {
        return;
      }
      setDlBusyTvdb(s.tvdbId);
      try {
        const eps = await runtime.http.request<SeriesEpisode[]>(episodesPath(state, s));
        const sn = home(state, s).sonarr;
        const active = new Set(
          cards
            .filter((c) => (c.instance ?? '') === sn && c.episodeId != null)
            .map((c) => c.episodeId as number),
        );
        const ids = eps
          .filter(
            (x) =>
              x.seasonNumber > 0 &&
              x.monitored &&
              !x.hasFile &&
              aired(x) &&
              !active.has(x.id),
          )
          .map((x) => x.id);
        if (!ids.length) {
          say('Nothing missing');
          return;
        }
        const answer = await ask(ids, { sonarr: sn });
        if (answer.words) {
          say(answer.words);
        }
      } catch (caught: unknown) {
        say(caught instanceof Error ? caught.message : String(caught));
      } finally {
        setDlBusyTvdb(null);
      }
    },
    [state, dlBusyTvdb, runtime, cards, ask],
  );

  const batchItems = useMemo<BatchReviewItem[]>(() => {
    const out: BatchReviewItem[] = [];
    for (const key of controller.selectedIds) {
      const rec = recordByKey.get(key);
      if (!rec) {
        continue;
      }
      const missingCount =
        rec.config && !unmonitored(rec.series) ? (rec.series.missing ?? 0) : 0;
      const serviceNames = rec.services.map((t) => svc(t)).join(' · ');
      const actionable = Boolean(rec.config) && missingCount > 0;
      out.push({
        key: rec.key,
        title: rec.title,
        currentStatus: rec.badge.label,
        targetSummary: actionable
          ? `Download ${plural(missingCount, 'missing episode', 'missing episodes')}${serviceNames ? ` · ${serviceNames}` : ''}`
          : rec.config
            ? 'No missing episodes to queue'
            : 'Set up a service first',
        actionable,
      });
    }
    return out;
  }, [controller.selectedIds, recordByKey, svc]);

  const handleQueueBatch = useCallback(
    async (items: readonly BatchReviewItem[]) => {
      if (!state) {
        return;
      }
      let queuedCount = 0;
      for (const item of items) {
        const rec = recordByKey.get(item.key);
        if (!rec || !rec.config) {
          continue;
        }
        const eps = await runtime.http.request<SeriesEpisode[]>(episodesPath(state, rec.series));
        const sn = home(state, rec.series).sonarr;
        const active = new Set(
          cards
            .filter((c) => (c.instance ?? '') === sn && c.episodeId != null)
            .map((c) => c.episodeId as number),
        );
        const ids = eps
          .filter(
            (x) =>
              x.seasonNumber > 0 &&
              x.monitored &&
              !x.hasFile &&
              aired(x) &&
              !active.has(x.id),
          )
          .map((x) => x.id);
        if (ids.length > 0) {
          const res = await ask(ids, { sonarr: sn });
          if (res.queued.length > 0) {
            queuedCount += res.queued.length;
          }
        }
      }
      controller.clearSelection();
      say(
        queuedCount > 0
          ? `Queued ${plural(queuedCount, 'episode', 'episodes')}`
          : 'No missing episodes queued',
      );
    },
    [state, recordByKey, runtime, cards, ask, controller],
  );

  const pickerTarget = useMemo<QuickPickerTarget | null>(() => {
    if (pickerTvdb === null) {
      return null;
    }
    const rec = recordByKey.get(String(pickerTvdb));
    if (!rec) {
      return null;
    }
    return {
      kind: 'series',
      series: rec.series,
      config: rec.config,
      statusSummary: [rec.badge.label, rec.badge.sub !== rec.badge.label ? rec.badge.sub : '']
        .filter(Boolean)
        .join(' · '),
    };
  }, [pickerTvdb, recordByKey]);

  const showSelectionControls = controller.selecting || controller.selectedIds.size > 0;

  if (!state && isError) {
    const status = error instanceof HttpError ? error.status : 0;
    const message = error instanceof Error ? error.message : String(error);
    return (
      <FailedScreen
        label="Library"
        title={status === 502 ? 'Can’t Reach Sonarr' : 'Can’t Load TV Shows'}
        message={message}
        onRetry={() => {
          void refetch();
        }}
      />
    );
  }

  return (
    <div className="lib-root" ref={rootRef}>
      <LibraryHeader activeTab="series" hasRadarr={hasRadarr} />

      <LibraryToolbar
        filterPlaceholder="Filter TV Shows"
        filterAriaLabel="Filter TV Shows"
        query={controller.query}
        onQueryChange={controller.setQuery}
        searchInputRef={searchInputRef}
        activeFilterCount={activeChips.length}
        onOpenSortFilter={() => {
          controller.setSortFilterOpen(true);
        }}
        view={controller.view}
        onViewChange={controller.switchView}
        selecting={controller.selecting}
        selectedCount={controller.selectedIds.size}
        onToggleSelecting={controller.toggleSelecting}
        onClearSelection={controller.clearSelection}
        onOpenBatchReview={() => {
          controller.setBatchReviewOpen(true);
        }}
        chips={activeChips}
        onRemoveChip={(field) => {
          if (field === 'service') {
            controller.setService('');
          } else if (field === 'status') {
            controller.setStatus('');
          } else if (field === 'dateBucket') {
            controller.setDateBucket('');
          } else {
            controller.setSort('title-asc');
          }
        }}
        onResetFilters={controller.resetFilters}
        totalCount={visibleRecords.length}
        topVisibleIndex={controller.topVisibleIndex}
        showBackToTop={controller.showBackToTop}
        onBackToTop={controller.scrollToTop}
      />

      <div ref={listRef} data-body="">
        {!state ? (
          <Skeleton rows={4} />
        ) : state.series.length === 0 ? (
          <EmptyState
            icon="series"
            title="No Series in Sonarr"
            text="Add a show in Sonarr and it appears here."
          />
        ) : visibleRecords.length === 0 ? (
          <EmptyState
            icon="search"
            title={noneTitle}
            action={
              <button
                className="btn"
                type="button"
                data-clear=""
                onClick={controller.clearAllFiltersAndQuery}
              >
                Clear filters
              </button>
            }
          />
        ) : controller.view === 'grid' ? (
          <div className="lib-grid">
            {renderedRecords.map((rec) => {
              const selected = controller.selectedIds.has(rec.key);
              const href = `#/series/${rec.key}`;
              const to = `/series/${rec.key}`;
              const subLine = [
                rec.dateLabel !== '—' ? rec.dateLabel : '',
                !rec.series.firstAired && rec.badge.sub !== rec.badge.label ? rec.badge.sub : '',
                !rec.badge.showQuality ? rec.quality : '',
              ]
                .filter(Boolean)
                .join(' · ');

              return (
                <article
                  key={rec.key}
                  ref={rec.key === lastKey ? controller.observeLastItem : undefined}
                  data-item-key={rec.key}
                  className={selected ? 'lib-tile selected' : 'lib-tile'}
                  onContextMenu={(event) => {
                    controller.handleItemContextMenu(event, rec.key, rec.title);
                  }}
                >
                  <a
                    className="lib-open"
                    href={href}
                    onClick={(event) => {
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
                      controller.handleOpenTitleAnchor(rec.key);
                      void router.navigate({ to, viewTransition: true });
                    }}
                  >
                    <span
                      className={rec.series.poster ? 'lib-poster' : 'lib-poster faux'}
                      data-hue={rec.series.poster ? undefined : posterHue(rec.series.tvdbId)}
                      aria-hidden="true"
                    >
                      {rec.series.poster ? (
                        <SafeImage src={rec.series.poster} alt="" decoding="async" loading="lazy" />
                      ) : (
                        <span className="lib-poster-initials">
                          {rec.title
                            .split(/\s+/)
                            .slice(0, 2)
                            .map((w) => w[0] ?? '')
                            .join('')
                            .toUpperCase()}
                        </span>
                      )}
                    </span>
                    <b className="lib-tile-title">{rec.title}</b>
                    {subLine ? <small className="lib-tile-sub">{subLine}</small> : null}
                    {rec.series.firstAired && rec.badge.sub && rec.badge.sub !== rec.badge.label ? (
                      <small className="lib-tile-sub">{rec.badge.sub}</small>
                    ) : null}
                  </a>

                  <div className="lib-meta">
                    <span className={`lib-status-pill ${rec.badge.tone}`}>
                      {rec.badge.tone === 'ok' ? <Icon name="check" /> : null}
                      <span>{rec.quality && rec.badge.showQuality ? rec.quality : rec.badge.label}</span>
                    </span>
                    {rec.services.length > 0 ? (
                      <ServiceLogos tags={rec.services} resolveServiceName={svc} />
                    ) : null}
                  </div>

                  <footer className="lib-tile-foot">
                    {showSelectionControls ? (
                      <button
                        type="button"
                        className={selected ? 'lib-pick active' : 'lib-pick'}
                        aria-pressed={selected}
                        aria-label={`${selected ? 'Deselect' : 'Select'} ${rec.title}`}
                        onClick={() => {
                          controller.toggleSelected(rec.key);
                        }}
                      >
                        {selected ? <Icon name="check" /> : <span className="lib-pick-ring" />}
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="lib-choose-btn"
                      aria-label={`Choose download options for ${rec.title}`}
                      onClick={() => {
                        setPickerTvdb(rec.series.tvdbId);
                      }}
                    >
                      <Icon name="down" />
                      <span>Choose</span>
                    </button>
                  </footer>
                </article>
              );
            })}
          </div>
        ) : (
          <div className="lib-list">
            <div className="lib-row head" aria-hidden="true">
              <span>Title</span>
              <span>Release Date</span>
              <span>On disk</span>
              <span>Services</span>
              <span>Actions</span>
            </div>
            {renderedRecords.map((rec) => {
              const selected = controller.selectedIds.has(rec.key);
              const href = `#/series/${rec.key}`;
              const to = `/series/${rec.key}`;

              return (
                <div
                  key={rec.key}
                  ref={rec.key === lastKey ? controller.observeLastItem : undefined}
                  data-item-key={rec.key}
                  className={selected ? 'lib-row selected' : 'lib-row'}
                  onContextMenu={(event) => {
                    controller.handleItemContextMenu(event, rec.key, rec.title);
                  }}
                >
                  <a
                    className="lib-open lib-row-info"
                    href={href}
                    onClick={(event) => {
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
                      controller.handleOpenTitleAnchor(rec.key);
                      void router.navigate({ to, viewTransition: true });
                    }}
                  >
                    <span
                      className={rec.series.poster ? 'lib-row-poster' : 'lib-row-poster faux'}
                      data-hue={rec.series.poster ? undefined : posterHue(rec.series.tvdbId)}
                      aria-hidden="true"
                    >
                      {rec.series.poster ? (
                        <SafeImage src={rec.series.poster} alt="" decoding="async" loading="lazy" />
                      ) : (
                        <span>{rec.title.slice(0, 2).toUpperCase()}</span>
                      )}
                    </span>
                    <span className="lib-row-copy">
                      <span className="lib-row-title">{rec.title}</span>
                      {rec.badge.sub ? <small className="lib-row-sub">{rec.badge.sub}</small> : null}
                    </span>
                  </a>

                  <span className="lib-row-date num">{rec.dateLabel}</span>

                  <span className="lib-row-qual">
                    <span className={`lib-status-pill ${rec.badge.tone}`}>{rec.badge.label}</span>
                  </span>

                  <span className="lib-row-logos">
                    {rec.services.length > 0 ? (
                      <ServiceLogos tags={rec.services} resolveServiceName={svc} />
                    ) : (
                      <small className="lib-muted">—</small>
                    )}
                  </span>

                  <div className="lib-row-actions">
                    {showSelectionControls ? (
                      <button
                        type="button"
                        className={selected ? 'lib-pick active' : 'lib-pick'}
                        aria-pressed={selected}
                        aria-label={`${selected ? 'Deselect' : 'Select'} ${rec.title}`}
                        onClick={() => {
                          controller.toggleSelected(rec.key);
                        }}
                      >
                        {selected ? <Icon name="check" /> : <span className="lib-pick-ring" />}
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="lib-row-dl"
                      aria-label={`Download options for ${rec.title}`}
                      title={`Download options for ${rec.title}`}
                      onClick={() => {
                        setPickerTvdb(rec.series.tvdbId);
                      }}
                    >
                      <Icon name="down" />
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      <SortFilterDialog
        open={controller.sortFilterOpen}
        onClose={() => {
          controller.setSortFilterOpen(false);
        }}
        service={effectiveService}
        onServiceChange={controller.setService}
        serviceOptions={serviceOptions}
        status={controller.status}
        onStatusChange={controller.setStatus}
        statusOptions={SERIES_STATUS_OPTIONS}
        statusLabel="Status"
        dateBucket={controller.dateBucket}
        onDateBucketChange={controller.setDateBucket}
        sort={controller.sort}
        onSortChange={controller.setSort}
        filteredCount={visibleRecords.length}
        onReset={controller.resetFilters}
      />

      <QuickPickerDialog
        target={pickerTarget}
        onClose={() => {
          setPickerTvdb(null);
        }}
        onDownloadSeriesMissing={handleDownloadSeriesMissing}
        seriesDownloadBusy={dlBusyTvdb !== null}
        onNavigateDetail={(to, key) => {
          controller.handleOpenTitleAnchor(key);
          void router.navigate({ to, viewTransition: true });
        }}
      />

      <BatchReviewDialog
        open={controller.batchReviewOpen}
        items={batchItems}
        onRemove={controller.removeSelected}
        onClearAll={controller.clearSelection}
        onClose={() => {
          controller.setBatchReviewOpen(false);
        }}
        onQueueDownloads={handleQueueBatch}
      />

      <LibraryContextMenu
        menu={controller.contextMenu}
        onClose={controller.closeContextMenu}
        onOpenDetails={(key) => {
          controller.handleOpenTitleAnchor(key);
          openDetailsByKey(key);
        }}
        onDownloadOptions={openPickerByKey}
        onToggleSelect={controller.toggleSelected}
      />

      {reviewSheet}
    </div>
  );
}
