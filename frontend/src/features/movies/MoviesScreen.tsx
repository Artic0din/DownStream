import { useRouter } from '@tanstack/react-router';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import { queryKeys, type MoviesPayload } from '../../query/index';
import {
  EmptyState,
  FailedScreen,
  Icon,
  ServiceLogos,
  Skeleton,
  day,
  plural,
  posterHue,
  qualityName,
  resolutionOf,
  say,
} from '../../ui/index';
import {
  BatchReviewDialog,
  LibraryContextMenu,
  LibraryHeader,
  LibraryPoster,
  LibraryToolbar,
  MOVIES_STORAGE_KEY,
  MOVIE_STATUS_OPTIONS,
  QuickPickerDialog,
  SortFilterDialog,
  buildActiveFilterChips,
  filterAndSortLibrary,
  parseReleaseTimestamp,
  parseReleaseYear,
  sortServiceTagsAlphabetically,
  useLibraryController,
  type BatchReviewItem,
  type LibrarySortableItem,
  type MovieStatusFilter,
  type QuickPickerTarget,
} from '../library/index';
import { MovieDetailScreen } from './MovieDetailScreen';
import {
  asMoviesPayload,
  bestHit,
  displayTag,
  endedMarker,
  isUpgradeHit,
  movieRunIds,
  searchCoversFile,
  statusWord,
  type MovieItem,
  type TypedMoviesPayload,
} from './movieHelpers';

export interface MoviesScreenProps {
  tmdb?: string;
}

const VALID_MOVIE_STATUSES: readonly string[] = MOVIE_STATUS_OPTIONS.map((o) => o.value);

function formatMovieDate(movie: MovieItem): string {
  const raw = movie.digitalRelease || movie.physicalRelease || movie.inCinemas;
  if (raw) {
    const dateOnly = /^(\d{4})-(\d{2})-(\d{2})/.exec(raw);
    const parsed = dateOnly
      ? new Date(Number(dateOnly[1]), Number(dateOnly[2]) - 1, Number(dateOnly[3]))
      : new Date(raw);
    if (Number.isFinite(parsed.getTime())) {
      return day(parsed, { day: 'numeric', month: 'short', year: 'numeric' });
    }
  }
  return movie.year ? String(movie.year) : '—';
}

interface MovieStatusBadge {
  readonly label: string;
  readonly tone: 'default' | 'ok' | 'warn' | 'bad';
  readonly rank: number;
  readonly hasUpgrade: boolean;
}

function movieStatusSummary(movie: MovieItem): MovieStatusBadge {
  const hit = bestHit(movie);
  const upgrade = isUpgradeHit(hit);
  if (movie.why && movie.status === 'missing') {
    return { label: 'Failed', tone: 'bad', rank: 0, hasUpgrade: false };
  }
  if (movie.status === 'downloading') {
    return { label: 'Downloading', tone: 'ok', rank: 2, hasUpgrade: false };
  }
  if (movie.status === 'imported') {
    const height = movie.file?.height ?? null;
    const baseRes =
      height != null && height > 0
        ? height >= 2160
          ? '4K'
          : `${String(height)}p`
        : resolutionOf(movie.file?.video);
    const label = baseRes || 'On disk';
    return {
      label: upgrade ? `${label} · Upgrade` : label,
      tone: 'ok',
      rank: upgrade ? 3 : 5,
      hasUpgrade: upgrade,
    };
  }
  return { label: 'Missing', tone: 'warn', rank: 1, hasUpgrade: false };
}

interface MovieLibraryRecord extends LibrarySortableItem {
  readonly movie: MovieItem;
  readonly badge: MovieStatusBadge;
  readonly dateLabel: string;
}

function NoRadarrView({ hasRadarr }: { readonly hasRadarr: boolean }) {
  return (
    <div className="lib-root">
      <LibraryHeader activeTab="movies" hasRadarr={hasRadarr} />
      <EmptyState
        icon="play"
        title="Radarr Isn’t Set Up"
        action={
          <a className="btn primary" href="#/settings/connections">
            Set Up Radarr
          </a>
        }
      />
    </div>
  );
}

function MoviesShelfView() {
  const router = useRouter();
  const runtime = useAppRuntime();
  const { svc, hasRadarr } = useAppState();

  const cachedPayload = asMoviesPayload(runtime.queryClient.getQueryData(queryKeys.movies));
  const [payload, setPayload] = useState<TypedMoviesPayload | null>(
    cachedPayload?.radarr ? cachedPayload : null,
  );
  const [loadError, setLoadError] = useState<Error | null>(null);
  const [pickerTmdb, setPickerTmdb] = useState<number | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const mountedRef = useRef(true);
  const askedRef = useRef(0);
  const shownRef = useRef(0); // the newest refresh that succeeded: only then is an older answer stale
  const seenEndedRef = useRef<number | null>(null);
  const lastEndedRef = useRef<number | null>(null);

  const fetchMovies = useCallback(
    (initialSnapshot: TypedMoviesPayload | null = null, refresh = false) => {
      const run = (snapshot: TypedMoviesPayload | null) => {
        const now = ++askedRef.current;
        const source = snapshot
          ? Promise.resolve(snapshot)
          : runtime.http
              .request<MoviesPayload>(refresh ? '/api/movies?refresh=1' : '/api/movies')
              .then((res) => asMoviesPayload(res) ?? { radarr: false, movies: [] });

        void source.then(
          (data) => {
            if (!mountedRef.current || now <= shownRef.current) {
              return;
            }
            shownRef.current = now;
            const isFirst = seenEndedRef.current === null;
            if (!snapshot) {
              runtime.queryClient.setQueryData(queryKeys.movies, data);
              seenEndedRef.current = data.ended ?? 0;
            }
            setLoadError(null);
            setPayload((prev) => {
              if (
                prev &&
                prev.radarr === data.radarr &&
                JSON.stringify(prev.movies) === JSON.stringify(data.movies)
              ) {
                return prev;
              }
              return data;
            });

            if (snapshot) {
              run(null);
              return;
            }
            // any difference, not only a higher count: a restarted server can count from lower down
            if (isFirst && lastEndedRef.current !== null && lastEndedRef.current !== seenEndedRef.current) {
              seenEndedRef.current = lastEndedRef.current;
              run(null);
            }
          },
          (caught: unknown) => {
            if (!mountedRef.current || now !== askedRef.current) {
              return;
            }
            const err = caught instanceof Error ? caught : new Error(String(caught));
            setLoadError(err);
          },
        );
      };
      run(initialSnapshot);
    },
    [runtime],
  );

  useEffect(() => {
    mountedRef.current = true;
    const initialSnap = asMoviesPayload(runtime.queryClient.getQueryData(queryKeys.movies));
    fetchMovies(initialSnap?.radarr ? initialSnap : null);

    let lastIds: string | null = null;
    const stopLive = runtime.live.subscribe((cards, queue) => {
      const nowIds = movieRunIds(cards);
      const nextEnded = endedMarker(queue);
      // no answer yet, and none may come if the server restarted: the stream's own last count is compared
      const more = nextEnded !== (seenEndedRef.current ?? lastEndedRef.current ?? nextEnded);
      lastEndedRef.current = nextEnded;
      if (more || (lastIds !== null && nowIds !== lastIds)) {
        if (more) {
          seenEndedRef.current = nextEnded;
        }
        fetchMovies(null);
      }
      lastIds = nowIds;
    });

    return () => {
      mountedRef.current = false;
      stopLive();
    };
  }, [runtime, fetchMovies]);

  const movies = payload?.radarr ? payload.movies : null;

  const records = useMemo<MovieLibraryRecord[]>(() => {
    if (!movies) {
      return [];
    }
    return movies.map((m, idx) => {
      const matchTags = sortServiceTagsAlphabetically(
        (m.search?.matches ?? []).map((hit) => displayTag(hit)),
        svc,
      );
      const badge = movieStatusSummary(m);
      const dateLabel = formatMovieDate(m);
      const releaseYear =
        parseReleaseYear(m.digitalRelease) ??
        parseReleaseYear(m.physicalRelease) ??
        parseReleaseYear(m.inCinemas) ??
        parseReleaseYear(m.year);
      const releaseTimestamp = parseReleaseTimestamp([
        m.digitalRelease,
        m.physicalRelease,
        m.inCinemas,
        m.year,
      ]);

      return {
        key: String(m.tmdbId),
        title: m.title,
        searchText: [m.title, m.year != null ? String(m.year) : '']
          .join(' ')
          .toLocaleLowerCase(),
        services: matchTags,
        releaseYear,
        releaseTimestamp,
        addedOrder: idx,
        statusRank: badge.rank,
        matchesStatus: (statusKey: string) => {
          const st = statusKey as MovieStatusFilter;
          if (!st) {
            return true;
          }
          if (st === 'upgrades') {
            return badge.hasUpgrade;
          }
          return m.status === st;
        },
        movie: m,
        badge,
        dateLabel,
      };
    });
  }, [movies, svc]);

  const recordByKey = useMemo(
    () => new Map<string, MovieLibraryRecord>(records.map((r) => [r.key, r])),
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
      void router.navigate({ to: `/movies/${key}`, viewTransition: true });
    },
    [router],
  );

  const openPickerByKey = useCallback((key: string) => {
    const id = Number(key);
    if (Number.isFinite(id)) {
      setPickerTmdb(id);
    }
  }, []);

  const controller = useLibraryController({
    kind: 'movies',
    routePath: '/movies',
    storageKey: MOVIES_STORAGE_KEY,
    validStatuses: VALID_MOVIE_STATUSES,
    ready: movies !== null,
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
        statusOptions: MOVIE_STATUS_OPTIONS,
        resolveServiceName: svc,
      }),
    [criteria, svc],
  );

  const batchItems = useMemo<BatchReviewItem[]>(() => {
    const out: BatchReviewItem[] = [];
    for (const key of controller.selectedIds) {
      const rec = recordByKey.get(key);
      if (!rec) {
        continue;
      }
      const hit = bestHit(rec.movie);
      const downloading = rec.movie.status === 'downloading';
      const actionable = Boolean(hit) && !downloading;
      const qual = hit
        ? qualityName(hit.quality) || (hit.height ? `${String(hit.height)}p` : '')
        : '';
      const targetSummary = downloading
        ? 'Already downloading'
        : hit
          ? [svc(displayTag(hit)), qual].filter(Boolean).join(' · ')
          : searchCoversFile(rec.movie)
            ? 'Check availability first'
            : 'Check availability for this file first';

      out.push({
        key: rec.key,
        title: rec.title,
        currentStatus: statusWord(rec.movie),
        targetSummary,
        actionable,
      });
    }
    return out;
  }, [controller.selectedIds, recordByKey, svc]);

  const handleQueueBatch = useCallback(
    async (items: readonly BatchReviewItem[]) => {
      let queuedCount = 0;
      for (const item of items) {
        const rec = recordByKey.get(item.key);
        if (!rec) {
          continue;
        }
        const hit = bestHit(rec.movie);
        if (!hit || rec.movie.status === 'downloading') {
          continue;
        }
        const imported = rec.movie.status === 'imported';
        const body: Record<string, unknown> = {
          service: hit.service,
          title: hit.title,
          ...(hit.catalog ? { catalog: hit.catalog } : {}),
          ...(hit.decision?.stamp !== undefined ? { profile_stamp: hit.decision.stamp } : {}),
          ...(imported
            ? { replace: true, movieFileId: hit.decision?.movieFileId ?? rec.movie.search?.movie_file_id }
            : {}),
          ...(isUpgradeHit(hit) ? { profile_upgrade: true } : {}),
        };
        await runtime.http.request(`/api/movies/${String(rec.movie.tmdbId)}/download`, {
          method: 'POST',
          body,
        });
        queuedCount += 1;
      }
      controller.clearSelection();
      fetchMovies(null);
      say(
        queuedCount > 0
          ? `Queued ${plural(queuedCount, 'movie', 'movies')}`
          : 'No movies queued',
      );
    },
    [recordByKey, runtime, controller, fetchMovies],
  );

  const pickerTarget = useMemo<QuickPickerTarget | null>(() => {
    if (pickerTmdb === null) {
      return null;
    }
    const rec = recordByKey.get(String(pickerTmdb));
    if (!rec) {
      return null;
    }
    return {
      kind: 'movie',
      movie: rec.movie,
    };
  }, [pickerTmdb, recordByKey]);

  const showSelectionControls = controller.selecting || controller.selectedIds.size > 0;

  if (payload && !payload.radarr) {
    return <NoRadarrView hasRadarr={hasRadarr} />;
  }

  if (!payload && loadError) {
    const status = loadError instanceof HttpError ? loadError.status : 0;
    return (
      <FailedScreen
        label="Library"
        title={status === 502 ? 'Can’t Reach Radarr' : 'Can’t Load Movies'}
        message={loadError.message}
        onRetry={() => {
          fetchMovies(null);
        }}
      />
    );
  }

  const trimmedQuery = controller.query.trim();

  return (
    <div className="lib-root" ref={rootRef}>
      <LibraryHeader activeTab="movies" hasRadarr={hasRadarr} />

      <LibraryToolbar
        filterPlaceholder="Filter Movies"
        filterAriaLabel="Filter Movies"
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
        {!movies ? (
          <Skeleton rows={4} />
        ) : movies.length === 0 ? (
          <EmptyState
            icon="play"
            title="No Movies in Radarr"
            text="Add a movie in Radarr and it appears here."
          />
        ) : visibleRecords.length === 0 ? (
          <EmptyState
            icon="search"
            title={trimmedQuery ? `No Results for “${trimmedQuery}”` : 'No Matching Movies'}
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
              const href = `#/movies/${rec.key}`;
              const to = `/movies/${rec.key}`;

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
                      className={rec.movie.poster ? 'lib-poster' : 'lib-poster faux'}
                      data-hue={rec.movie.poster ? undefined : posterHue(rec.movie.tmdbId)}
                      aria-hidden="true"
                    >
                      {rec.movie.poster ? (
                        <LibraryPoster src={rec.movie.poster} />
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
                    {rec.dateLabel !== '—' ? (
                      <small className="lib-tile-sub">{rec.dateLabel}</small>
                    ) : null}
                  </a>

                  <div className="lib-meta">
                    <span className={`lib-status-pill ${rec.badge.tone}`}>
                      {rec.badge.tone === 'ok' ? <Icon name="check" /> : null}
                      <span>{rec.badge.label}</span>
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
                        setPickerTmdb(rec.movie.tmdbId);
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
              const href = `#/movies/${rec.key}`;
              const to = `/movies/${rec.key}`;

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
                      className={rec.movie.poster ? 'lib-row-poster' : 'lib-row-poster faux'}
                      data-hue={rec.movie.poster ? undefined : posterHue(rec.movie.tmdbId)}
                      aria-hidden="true"
                    >
                      {rec.movie.poster ? (
                        <LibraryPoster src={rec.movie.poster} />
                      ) : (
                        <span>{rec.title.slice(0, 2).toUpperCase()}</span>
                      )}
                    </span>
                    <span className="lib-row-copy">
                      <span className="lib-row-title">{rec.title}</span>
                      {rec.movie.year ? (
                        <small className="lib-row-sub num">{String(rec.movie.year)}</small>
                      ) : null}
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
                        setPickerTmdb(rec.movie.tmdbId);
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
        statusOptions={MOVIE_STATUS_OPTIONS}
        statusLabel="On disk"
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
          setPickerTmdb(null);
        }}
        onMoviesChanged={(refresh) => {
          fetchMovies(null, refresh);
        }}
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
    </div>
  );
}

export function MoviesScreen({ tmdb }: MoviesScreenProps) {
  if (!tmdb) {
    return <MoviesShelfView />;
  }
  return <MovieDetailScreen key={tmdb} tmdb={tmdb} />;
}
