import { useNavigate, useRouterState } from '@tanstack/react-router';
import { useCallback, useEffect, useRef, useState } from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import { queryKeys, type StatePayload } from '../../query/index';
import { FailedScreen, Icon, Skeleton, say } from '../../ui/index';
import { SeriesEpisodesView } from './SeriesEpisodesView';
import { SeriesOverviewView } from './SeriesOverviewView';
import { asAppState } from './seriesHelpers';

export interface SeriesDetailScreenProps {
  tvdb: string;
  view?: 'episodes' | 'setup';
}

// Tracks a series saved from Setup so Overview automatically triggers Check Episodes once.
let pendingRecheckTvdb = 0;

export function SeriesDetailScreen({ tvdb, view }: SeriesDetailScreenProps) {
  const runtime = useAppRuntime();
  const navigate = useNavigate();
  const isLeaving = useRouterState({
    select: (s) =>
      s.status === 'pending' && (s.resolvedLocation?.pathname ?? '') !== s.location.pathname,
  });
  const { state: rawState, isError: rawIsError, error, errorUpdatedAt, refetch } = useAppState();
  const isError = rawIsError && !isLeaving;
  const state = asAppState(rawState);
  const [configEpoch, setConfigEpoch] = useState(0);
  const lastAnnouncedErrAtRef = useRef(0);
  const refreshedSetupKeyRef = useRef('');
  const hadInflightStateOnMountRef = useRef(
    runtime.queryClient.getQueryState(queryKeys.state)?.fetchStatus === 'fetching',
  );

  useEffect(() => {
    return runtime.registerResetHook(() => {
      pendingRecheckTvdb = 0;
    });
  }, [runtime]);

  // Announce background state refresh errors when cached state is already on screen.
  useEffect(() => {
    if (state && isError && errorUpdatedAt > lastAnnouncedErrAtRef.current) {
      lastAnnouncedErrAtRef.current = errorUpdatedAt;
      say(error instanceof Error ? error.message : String(error));
    }
  }, [state, isError, error, errorUpdatedAt]);

  // If navigating here while an older /api/state request is still in-flight (e.g. hung on #/series,
  // or a sibling screen's state refresh still running after a config change), fetch fresh state
  // immediately and guard against the older in-flight query overwriting it later.
  const hasState = Boolean(state);
  useEffect(() => {
    const viewKey = `${tvdb}:${view ?? ''}`;
    if (hasState && refreshedSetupKeyRef.current === viewKey) {
      return;
    }
    // By effect time useAppState has started its own refresh. Only bypass an older request.
    if (!hadInflightStateOnMountRef.current) {
      return;
    }
    refreshedSetupKeyRef.current = viewKey;
    let alive = true;
    let unsub: (() => void) | null = null;
    void runtime.http
      .request<StatePayload>('/api/state')
      .then((fresh) => {
        if (!alive) {
          return;
        }
        const staleStillRunning =
          runtime.queryClient.getQueryState(queryKeys.state)?.fetchStatus === 'fetching';
        runtime.queryClient.setQueryData<StatePayload>(queryKeys.state, fresh);
        if (staleStillRunning) {
          let restoring = false;
          let protectedSnapshot: StatePayload = fresh;
          unsub = runtime.queryClient.getQueryCache().subscribe((event) => {
            if (
              restoring ||
              (event.query.queryKey as readonly unknown[])[0] !== queryKeys.state[0]
            ) {
              return;
            }
            if (event.type === 'removed') {
              unsub?.();
              unsub = null;
              return;
            }
            if (event.type !== 'updated') {
              return;
            }
            if (event.action.type === 'fetch' || event.action.type === 'error') {
              unsub?.();
              unsub = null;
              return;
            }
            if (event.action.type === 'success') {
              if (event.action.manual) {
                const manualData = event.action.data as StatePayload | undefined;
                if (manualData) {
                  protectedSnapshot = manualData;
                }
                return;
              }
              const current = runtime.queryClient.getQueryData<StatePayload>(queryKeys.state);
              if (current !== protectedSnapshot) {
                restoring = true;
                runtime.queryClient.setQueryData<StatePayload>(
                  queryKeys.state,
                  protectedSnapshot,
                );
                restoring = false;
              }
              unsub?.();
              unsub = null;
            }
          });
        }
      })
      .catch(() => {});
    return () => {
      alive = false;
      // Keep the one-shot stale-overwrite guard alive until the older fetch settles or a new query starts.
    };
  }, [runtime, hasState, tvdb, view]);

  const handleSavedForRecheck = useCallback((tvdbId: number) => {
    pendingRecheckTvdb = tvdbId;
  }, []);

  const handleConsumeAutoCheck = useCallback(() => {
    pendingRecheckTvdb = 0;
  }, []);

  const handleConfigUpdated = useCallback(() => {
    setConfigEpoch((n) => n + 1);
    window.dispatchEvent(new Event('downstream:redraw'));
  }, []);

  const numericTvdb = Number(tvdb);
  const series = state?.series.find((s) => s.tvdbId === numericTvdb);

  if (!state && isError) {
    const status = error instanceof HttpError ? error.status : 0;
    const message = error instanceof Error ? error.message : String(error);
    return (
      <FailedScreen
        label="Series"
        title={status === 502 ? 'Can’t Reach Sonarr' : 'Can’t Load Series'}
        message={message}
        onRetry={() => {
          void refetch();
        }}
      />
    );
  }

  if (!state || (isLeaving && !series)) {
    if (view === 'episodes') {
      return (
        <>
          <div className="eptop">
            <div className="navrow">
              <a className="back" href={`#/series/${tvdb}`}>
                <Icon name="back" />
                Series
              </a>
            </div>
            <div className="titlebar">
              <h1 className="large" id="view-h" tabIndex={-1}>
                Episodes
              </h1>
            </div>
          </div>
          <div className="eplist">
            <div className="sec" aria-hidden="true">
              <i className="sk" />
            </div>
            <div className="eps" aria-hidden="true">
              {Array.from({ length: 6 }, (_, idx) => (
                <div className="ep" key={idx}>
                  <span />
                  <div className="thumb sk" />
                  <div>
                    <i className="sk sk-t" />
                    <i className="sk sk-s" />
                  </div>
                  <span />
                </div>
              ))}
            </div>
            <span className="sr" role="status">
              Loading episodes
            </span>
          </div>
          <div className="selbar material" role="toolbar" aria-label="Selection">
            <span className="sel-info">
              <span data-count="" role="status">
                Select Episodes
              </span>
              <span className="sel-spans num" data-spans="" hidden />
            </span>
            <span className="sel-acts">
              <button className="btn primary" type="button" data-get="" disabled>
                <Icon name="down" />
                Download
              </button>
              <button className="btn" type="button" data-tracks="" disabled>
                Choose Tracks
              </button>
              <button
                className="btn sm"
                type="button"
                data-clear-sel=""
                aria-label="Clear selection"
                hidden
              >
                Clear
              </button>
            </span>
          </div>
        </>
      );
    }

    return (
      <>
        <h1 className="sr" id="view-h" tabIndex={-1}>
          Series
        </h1>
        <div className="sk feature-sk" aria-hidden="true" />
        <div className="sec" aria-hidden="true">
          <i className="sk" />
        </div>
        <Skeleton rows={3} />
      </>
    );
  }

  if (!series) {
    return (
      <FailedScreen
        label="Series"
        title="Can’t Find This Series"
        message="Sonarr doesn’t list it any more."
        onRetry={() => {
          void refetch();
        }}
      />
    );
  }

  const seriesConfig = state.config.series?.[tvdb];

  if (view === 'episodes' && seriesConfig && seriesConfig.managed !== false) {
    return (
      <SeriesEpisodesView
        key={`episodes-${tvdb}`}
        state={state}
        series={series}
        config={seriesConfig}
      />
    );
  }

  return (
    <SeriesOverviewView
      key={`overview-${tvdb}-${String(configEpoch)}`}
      state={state}
      series={series}
      config={seriesConfig}
      autoCheck={pendingRecheckTvdb === series.tvdbId}
      initialMatchOpen={view === 'setup'}
      onMatchClose={
        view === 'setup'
          ? () => {
              void navigate({
                to: '/series/$tvdb',
                params: { tvdb: String(series.tvdbId) },
                replace: true,
              });
            }
          : undefined
      }
      onConsumeAutoCheck={handleConsumeAutoCheck}
      onSavedForRecheck={handleSavedForRecheck}
      onConfigUpdated={handleConfigUpdated}
    />
  );
}
