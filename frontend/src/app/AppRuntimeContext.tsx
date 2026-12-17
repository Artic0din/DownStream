import { QueryClientProvider, useQuery, type QueryClient } from '@tanstack/react-query';
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from 'react';
import {
  createLiveController,
  createSessionController,
  createSyncController,
  parseSessionPayload,
  type ConfigSnapshot,
  type CountsPayload,
  type HttpClient,
  type LiveConnectionState,
  type LiveController,
  type LiveRunCard,
  type SessionController,
  type SessionPayload,
  type SessionSnapshot,
  type SignOutResult,
  type SyncController,
  type SyncState,
} from '../api/index';
import {
  clearSessionStorageKeys,
  countsQueryOptions,
  createAppQueryClient,
  createSetupDraftStore,
  createSignInLock,
  queryKeys,
  stampSessionStorageIdentity,
  stateQueryOptions,
  verifySessionStorageIdentity,
  type SetupDraftStore,
  type SignInLock,
  type StatePayload,
} from '../query/index';
import { say } from '../ui/announcer';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function movieRunIds(cards: readonly LiveRunCard[]): string {
  return cards
    .filter((card) => card['tvdbId'] == null && card['episodeId'] == null)
    .map((card) => card.id)
    .sort()
    .join(',');
}

function movieEndedMarker(queue: string): string {
  const separator = queue.indexOf('~');
  return separator === -1 ? '' : queue.slice(separator + 1);
}

export interface LiveRunsState {
  readonly runs: LiveRunCard[] | null;
  readonly queue: string;
}

export interface AppRuntime {
  readonly session: SessionController;
  readonly http: HttpClient;
  readonly queryClient: QueryClient;
  readonly signInLock: SignInLock;
  readonly drafts: SetupDraftStore;
  readonly live: LiveController;
  readonly sync: SyncController;
  getLiveRunsSnapshot(): LiveRunsState;
  getSyncSnapshot(): SyncState;
  fetchState(signal?: AbortSignal): Promise<StatePayload>;
  updateSignIns(authentication: Record<string, Record<string, unknown>>): void;
  saveConfig<T extends ConfigSnapshot = ConfigSnapshot>(
    config: ConfigSnapshot,
    unit: string | Record<string, unknown>,
    edits?: unknown,
    extra?: Record<string, unknown>,
  ): Promise<T>;
  registerResetHook(hook: () => void): () => void;
  resetSession(
    nextSession?: SessionPayload | null,
    options?: { preserveReturnTitle?: boolean },
  ): Promise<void>;
  checkSessionOnResume(): Promise<boolean>;
  dispose(): void;
}

export interface CreateAppRuntimeOptions {
  session?: SessionController;
  queryClient?: QueryClient;
  signInLock?: SignInLock;
  drafts?: SetupDraftStore;
  fetchImpl?: typeof fetch;
}

export function createAppRuntime(options: CreateAppRuntimeOptions = {}): AppRuntime {
  const session =
    options.session ??
    createSessionController(
      options.fetchImpl === undefined ? {} : { fetchImpl: options.fetchImpl },
    );
  const queryClient = options.queryClient ?? createAppQueryClient();
  const signInLock = options.signInLock ?? createSignInLock();
  const drafts = options.drafts ?? createSetupDraftStore();
  const resetHooks = new Set<() => void>();

  let saveSeq = 0;
  let appliedSaveSeq = 0;
  let hasSeenLiveFrame = false;
  let prevRunIds = '';
  let prevPromptSig = '';
  let prevQueue = '';
  let prevMovieIds = '';
  let prevMovieEnded = '';
  let checkingResume: Promise<boolean> | null = null;
  let resumeSeq = 0;
  let disposed = false;

  let cachedLiveRuns: LiveRunsState = { runs: null, queue: '' };
  let cachedSyncState: SyncState = { syncing: false, synced: false, err: '' };

  function resetLiveTrackers(): void {
    hasSeenLiveFrame = false;
    prevRunIds = '';
    prevPromptSig = '';
    prevQueue = '';
    prevMovieIds = '';
    prevMovieEnded = '';
    cachedLiveRuns = { runs: null, queue: '' };
  }

  function applyLiveFrame(cards: LiveRunCard[], queue: string): void {
    cachedLiveRuns = { runs: cards, queue };
    const cardById = new Map<string, LiveRunCard>(cards.map((card) => [card.id, card]));

    queryClient.setQueryData<Array<Record<string, unknown>>>(
      queryKeys.runs.list,
      (previous) => {
        if (!previous) {
          return previous;
        }
        let patched = false;
        const next: Array<Record<string, unknown>> = [];
        for (const row of previous) {
          const rowId = typeof row['id'] === 'string' ? row['id'] : '';
          const liveCard = rowId ? cardById.get(rowId) : undefined;
          if (liveCard) {
            patched = true;
            next.push({ ...row, ...liveCard });
          } else {
            next.push(row);
          }
        }
        return patched ? next : previous;
      },
    );

    queryClient.setQueryData<LiveRunCard[]>(queryKeys.runs.live, (previous) => {
      if (!previous) {
        return [...cards];
      }
      const waitingOnly = previous.filter(
        (row) => Boolean(row['waiting']) && !cardById.has(row.id),
      );
      return [...cards, ...waitingOnly];
    });

    const nextRunIds = cards
      .map((card) => card.id)
      .sort()
      .join(',');
    const nextPromptSig = cards
      .map((card) => `${card.id}:${card.prompt?.id ?? ''}`)
      .sort()
      .join(',');
    const nextMovieIds = movieRunIds(cards);
    const nextMovieEnded = movieEndedMarker(queue);

    if (hasSeenLiveFrame) {
      const runIdsChanged = nextRunIds !== prevRunIds;
      const promptChanged = nextPromptSig !== prevPromptSig;
      const queueChanged = queue !== prevQueue;
      const movieChanged = nextMovieIds !== prevMovieIds || nextMovieEnded !== prevMovieEnded;

      if (runIdsChanged || queueChanged) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.runs.list, exact: true });
        void queryClient.invalidateQueries({ queryKey: queryKeys.runs.live, exact: true });
        void queryClient.invalidateQueries({ queryKey: queryKeys.counts, exact: true });
        void queryClient.invalidateQueries({ queryKey: queryKeys.leftovers, exact: true });
        if (!signInLock.isActive()) {
          void queryClient.invalidateQueries({ queryKey: queryKeys.busy, exact: true });
        }
      }
      if (promptChanged || runIdsChanged || queueChanged) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.inbox, exact: true });
        if (promptChanged) {
          void queryClient.invalidateQueries({ queryKey: queryKeys.counts, exact: true });
        }
      }
      if (movieChanged) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.movies, exact: true });
      }
    }

    hasSeenLiveFrame = true;
    prevRunIds = nextRunIds;
    prevPromptSig = nextPromptSig;
    prevQueue = queue;
    prevMovieIds = nextMovieIds;
    prevMovieEnded = nextMovieEnded;
  }

  const live = createLiveController({
    session,
    fetchCounts: () => queryClient.query(countsQueryOptions(session.http)),
    canProbeBusy: () => !signInLock.isActive(),
    onRuns: (cards, queue) => {
      applyLiveFrame(cards, queue);
    },
    onCounts: (nextCounts) => {
      if (nextCounts !== null) {
        queryClient.setQueryData(queryKeys.counts, nextCounts);
      }
    },
  });

  const sync = createSyncController({
    session,
    onAnnounce: (message) => {
      say(message);
    },
    onChange: (next) => {
      cachedSyncState = next;
    },
  });
  cachedSyncState = sync.getState();

  let signInsEpoch = 0;
  let latestSignIns: Record<string, Record<string, unknown>> | null = null;

  async function fetchState(signal?: AbortSignal): Promise<StatePayload> {
    const startedEpoch = signInsEpoch;
    const data = await session.http.request<StatePayload>(
      '/api/state',
      signal === undefined ? undefined : { signal },
    );
    if (latestSignIns !== null && signInsEpoch > startedEpoch) {
      return { ...data, authentication: latestSignIns };
    }
    return data;
  }

  function updateSignIns(authentication: Record<string, Record<string, unknown>>): void {
    signInsEpoch += 1;
    latestSignIns = authentication;
    queryClient.setQueryData<StatePayload | undefined>(queryKeys.state, (prev) =>
      prev ? { ...prev, authentication } : prev,
    );
  }

  async function saveConfig<T extends ConfigSnapshot = ConfigSnapshot>(
    config: ConfigSnapshot,
    unit: string | Record<string, unknown>,
    edits?: unknown,
    extra: Record<string, unknown> = {},
  ): Promise<T> {
    const startGen = session.getGeneration();
    const mySaveSeq = ++saveSeq;
    const saved = await session.http.saveConfig<T>(config, unit, edits, extra);
    if (!session.isCurrent(startGen) || mySaveSeq < appliedSaveSeq) {
      return saved;
    }
    appliedSaveSeq = mySaveSeq;
    queryClient.setQueryData<StatePayload | undefined>(queryKeys.state, (prev) =>
      prev ? { ...prev, config: saved } : prev,
    );
    queryClient.setQueryData(queryKeys.config, (prev: unknown) =>
      isRecord(prev) ? { ...prev, config: saved } : prev,
    );
    return saved;
  }

  function registerResetHook(hook: () => void): () => void {
    resetHooks.add(hook);
    return () => {
      resetHooks.delete(hook);
    };
  }

  async function resetSession(
    nextSession: SessionPayload | null = null,
    resetOptions: { preserveReturnTitle?: boolean } = {},
  ): Promise<void> {
    let preservedReturnTitle: string | null = null;
    if (resetOptions.preserveReturnTitle && typeof sessionStorage !== 'undefined') {
      try {
        preservedReturnTitle = sessionStorage.getItem('ds:return:title');
      } catch {
        preservedReturnTitle = null;
      }
    }
    for (const hook of [...resetHooks]) {
      try {
        hook();
      } catch {
        // Keep session reset atomic even if a screen hook throws.
      }
    }
    signInLock.reset();
    saveSeq = 0;
    appliedSaveSeq = 0;
    signInsEpoch = 0;
    latestSignIns = null;
    resetLiveTrackers();
    cachedSyncState = sync.getState();
    await queryClient.cancelQueries();
    queryClient.clear();
    drafts.clearSetupDrafts();
    clearSessionStorageKeys();
    if (preservedReturnTitle !== null && typeof sessionStorage !== 'undefined') {
      try {
        sessionStorage.setItem('ds:return:title', preservedReturnTitle);
      } catch {
        // Ignore storage write errors.
      }
    }
    if (nextSession !== null) {
      stampSessionStorageIdentity(nextSession);
    }
  }

  function checkSessionOnResume(): Promise<boolean> {
    if (disposed || session.getSnapshot().status !== 'app') {
      return Promise.resolve(false);
    }
    if (checkingResume !== null) {
      return checkingResume;
    }
    const startGen = session.getGeneration();
    const mySeq = ++resumeSeq;
    const promise = session.http
      .request('/api/session', {
        abortWithSession: false,
        validate: parseSessionPayload,
      })
      .then(
        (payload) => {
          if (disposed || mySeq !== resumeSeq || !session.isCurrent(startGen)) {
            return false;
          }
          const transitioned = session.reconcileSession(payload, {
            detectIdentityChange: true,
          });
          if (!transitioned) {
            verifySessionStorageIdentity(payload);
          }
          return transitioned;
        },
        () => false,
      )
      .finally(() => {
        if (checkingResume === promise) {
          checkingResume = null;
        }
      });
    checkingResume = promise;
    return promise;
  }

  const onVisibilityChange = () => {
    if (
      typeof document !== 'undefined' &&
      !document.hidden &&
      session.getSnapshot().status === 'app'
    ) {
      void checkSessionOnResume();
    }
  };

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange);
  }

  return {
    session,
    http: session.http,
    queryClient,
    signInLock,
    drafts,
    live,
    sync,
    getLiveRunsSnapshot: () => cachedLiveRuns,
    getSyncSnapshot: () => cachedSyncState,
    fetchState,
    updateSignIns,
    saveConfig,
    registerResetHook,
    resetSession,
    checkSessionOnResume,
    dispose(): void {
      if (disposed) {
        return;
      }
      disposed = true;
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange);
      }
      sync.dispose();
      live.dispose();
      signInLock.reset();
      drafts.clearSetupDrafts();
      resetHooks.clear();
      session.dispose();
    },
  };
}

interface AppRuntimeContextValue {
  readonly runtime: AppRuntime;
  readonly sessionSnapshot: SessionSnapshot;
  readonly bootError: string | null;
  readonly retryBoot: () => void;
}

const AppRuntimeContext = createContext<AppRuntimeContextValue | null>(null);

export interface AppRuntimeProviderProps {
  runtime?: AppRuntime;
  autoBoot?: boolean;
  children: ReactNode;
}

export function AppRuntimeProvider({
  runtime: providedRuntime,
  autoBoot = true,
  children,
}: AppRuntimeProviderProps) {
  const [runtime] = useState<AppRuntime>(() => providedRuntime ?? createAppRuntime());
  const ownsRuntime = providedRuntime === undefined;

  const subscribeSession = useCallback(
    (onStoreChange: () => void) => runtime.session.subscribe(onStoreChange),
    [runtime],
  );
  const getSessionSnapshot = useCallback(
    () => runtime.session.getSnapshot(),
    [runtime],
  );

  const sessionSnapshot = useSyncExternalStore(
    subscribeSession,
    getSessionSnapshot,
    getSessionSnapshot,
  );

  const [bootError, setBootError] = useState<string | null>(null);
  const [bootAttempt, setBootAttempt] = useState(0);
  const prevSessionRef = useRef<{ status: SessionSnapshot['status']; generation: number }>({
    status: sessionSnapshot.status,
    generation: sessionSnapshot.generation,
  });

  const retryBoot = useCallback(() => {
    setBootError(null);
    setBootAttempt((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!autoBoot) {
      return;
    }
    let cancelled = false;
    void runtime.session.loadSession().catch((caught: unknown) => {
      if (!cancelled) {
        setBootError(caught instanceof Error ? caught.message : String(caught));
      }
    });
    return () => {
      cancelled = true;
    };
  }, [autoBoot, bootAttempt, runtime]);

  useEffect(() => {
    const prev = prevSessionRef.current;
    if (
      prev.generation === sessionSnapshot.generation &&
      prev.status === sessionSnapshot.status
    ) {
      return;
    }
    prevSessionRef.current = {
      status: sessionSnapshot.status,
      generation: sessionSnapshot.generation,
    };

    if (sessionSnapshot.status === 'app') {
      if (prev.status === 'app') {
        void runtime.resetSession(sessionSnapshot.session);
      } else if (prev.status === 'loading' || sessionSnapshot.session !== null) {
        verifySessionStorageIdentity(sessionSnapshot.session);
      } else {
        void runtime.session.http
          .request('/api/session', {
            abortWithSession: false,
            validate: parseSessionPayload,
          })
          .then((payload) => {
            if (!runtime.session.reconcileSession(payload, { detectIdentityChange: false })) {
              stampSessionStorageIdentity(payload);
            }
          })
          .catch(() => {});
      }
    } else if (sessionSnapshot.status === 'signin' || sessionSnapshot.status === 'setup') {
      void runtime.resetSession(null, {
        preserveReturnTitle: sessionSnapshot.status === 'signin' && sessionSnapshot.expired,
      });
    }
  }, [runtime, sessionSnapshot]);

  const disposeTimerRef = useRef<number | null>(null);
  useEffect(() => {
    if (disposeTimerRef.current !== null) {
      window.clearTimeout(disposeTimerRef.current);
      disposeTimerRef.current = null;
    }
    return () => {
      if (ownsRuntime) {
        disposeTimerRef.current = window.setTimeout(() => {
          disposeTimerRef.current = null;
          runtime.dispose();
        }, 0);
      }
    };
  }, [ownsRuntime, runtime]);

  return (
    <AppRuntimeContext.Provider
      value={{
        runtime,
        sessionSnapshot,
        bootError,
        retryBoot,
      }}
    >
      <QueryClientProvider client={runtime.queryClient}>{children}</QueryClientProvider>
    </AppRuntimeContext.Provider>
  );
}

function useAppRuntimeContext(): AppRuntimeContextValue {
  const ctx = useContext(AppRuntimeContext);
  if (!ctx) {
    throw new Error('AppRuntime hooks must be used within AppRuntimeProvider');
  }
  return ctx;
}

export function useAppRuntime(): AppRuntime {
  return useAppRuntimeContext().runtime;
}

export interface UseSessionResult {
  readonly snapshot: SessionSnapshot;
  readonly bootError: string | null;
  readonly retryBoot: () => void;
  readonly login: (password: string) => Promise<boolean>;
  readonly signOut: () => Promise<SignOutResult>;
  readonly enterApp: (session?: SessionPayload | null) => void;
  readonly enterSetup: (session?: SessionPayload | null) => void;
  readonly enterSignIn: SessionController['enterSignIn'];
}

export function useSession(): UseSessionResult {
  const { runtime, sessionSnapshot, bootError, retryBoot } = useAppRuntimeContext();
  const login = useCallback((password: string) => runtime.session.login(password), [runtime]);
  const signOut = useCallback(() => runtime.session.signOut(), [runtime]);
  const enterApp = useCallback(
    (payload?: SessionPayload | null) => {
      runtime.session.enterApp(payload);
    },
    [runtime],
  );
  const enterSetup = useCallback(
    (payload?: SessionPayload | null) => {
      runtime.session.enterSetup(payload);
    },
    [runtime],
  );
  const enterSignIn = useCallback<SessionController['enterSignIn']>(
    (opts) => {
      runtime.session.enterSignIn(opts);
    },
    [runtime],
  );

  return {
    snapshot: sessionSnapshot,
    bootError,
    retryBoot,
    login,
    signOut,
    enterApp,
    enterSetup,
    enterSignIn,
  };
}

export function useAppState() {
  const { runtime, sessionSnapshot } = useAppRuntimeContext();
  const query = useQuery({
    ...stateQueryOptions(runtime.http),
    queryFn: ({ signal }) => runtime.fetchState(signal),
    staleTime: 0,
    refetchOnMount: 'always',
    enabled: sessionSnapshot.status === 'app',
  });

  const svc = useCallback(
    (tag: string): string => query.data?.service_names?.[tag] ?? tag,
    [query.data],
  );

  const updateSignIns = useCallback(
    (authentication: Record<string, Record<string, unknown>>) => {
      runtime.updateSignIns(authentication);
    },
    [runtime],
  );

  const hasRadarr = Boolean(query.data?.config?.settings?.['radarr_url']);

  return {
    ...query,
    state: query.data,
    svc,
    hasRadarr,
    updateSignIns,
  };
}

export function useCounts(): {
  counts: CountsPayload | null;
  askCounts: () => Promise<CountsPayload | null>;
} {
  const runtime = useAppRuntime();
  const subscribe = useCallback(
    (onStoreChange: () => void) => runtime.live.subscribeCounts(onStoreChange),
    [runtime],
  );
  const getSnapshot = useCallback(() => runtime.live.getCounts(), [runtime]);
  const counts = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const askCounts = useCallback(() => runtime.live.askCounts(), [runtime]);

  return {
    counts,
    askCounts,
  };
}

export function useLiveRuns(): LiveRunsState {
  const runtime = useAppRuntime();
  const subscribe = useCallback(
    (onStoreChange: () => void) => runtime.live.subscribe(onStoreChange),
    [runtime],
  );
  const getSnapshot = useCallback(() => runtime.getLiveRunsSnapshot(), [runtime]);
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

export function useLiveConnection(): LiveConnectionState {
  const runtime = useAppRuntime();
  const subscribe = useCallback(
    (onStoreChange: () => void) => runtime.live.subscribeConnection(onStoreChange),
    [runtime],
  );
  const getSnapshot = useCallback(() => runtime.live.getConnectionState(), [runtime]);
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

export interface UseSyncResult {
  readonly state: SyncState;
  readonly syncing: boolean;
  readonly synced: boolean;
  readonly error: string;
  readonly triggerSync: () => Promise<void>;
  readonly checkSync: () => Promise<void>;
  readonly clearError: () => void;
}

export function useSync(): UseSyncResult {
  const runtime = useAppRuntime();
  const subscribe = useCallback(
    (onStoreChange: () => void) => runtime.sync.onSync(onStoreChange),
    [runtime],
  );
  const getSnapshot = useCallback(() => runtime.getSyncSnapshot(), [runtime]);
  const state = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const triggerSync = useCallback(() => runtime.sync.triggerSync(), [runtime]);
  const checkSync = useCallback(() => runtime.sync.checkSync(), [runtime]);
  const clearError = useCallback(() => {
    runtime.sync.clearError();
  }, [runtime]);

  return {
    state,
    syncing: state.syncing,
    synced: state.synced,
    error: state.err,
    triggerSync,
    checkSync,
    clearError,
  };
}

export function useSaveConfig() {
  const runtime = useAppRuntime();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<Error | null>(null);

  const saveConfig = useCallback(
    async <T extends ConfigSnapshot = ConfigSnapshot>(
      config: ConfigSnapshot,
      unit: string | Record<string, unknown>,
      edits?: unknown,
      extra: Record<string, unknown> = {},
    ): Promise<T> => {
      setSaving(true);
      setError(null);
      try {
        return await runtime.saveConfig<T>(config, unit, edits, extra);
      } catch (caught: unknown) {
        const err = caught instanceof Error ? caught : new Error(String(caught));
        setError(err);
        throw err;
      } finally {
        setSaving(false);
      }
    },
    [runtime],
  );

  return { saveConfig, saving, error };
}

export function useSignInLock(): SignInLock {
  return useAppRuntime().signInLock;
}

export function useSetupDrafts(): SetupDraftStore {
  return useAppRuntime().drafts;
}
