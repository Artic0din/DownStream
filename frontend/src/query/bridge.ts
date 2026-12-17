import type { QueryClient } from '@tanstack/react-query';
import {
  UnauthorizedError,
  createLiveController,
  parseSessionPayload,
  type ConfigSnapshot,
  type CountsPayload,
  type DocumentVisibilityLike,
  type EventSourceLike,
  type LiveController,
  type LiveRunCard,
  type RequestOptions,
  type SessionController,
  type SessionPayload,
} from '../api/index';
import {
  createAppQueryClient,
  createSignInLock,
  isSignInExclusivePath,
  speculativePrefetch,
  type SignInLock,
} from './client';
import {
  clearSessionStorageKeys,
  createSetupDraftStore,
  stampSessionStorageIdentity,
  verifySessionStorageIdentity,
  type SetupDraftStore,
  type StorageLike,
} from './drafts';
import {
  countsQueryOptions,
  matchSharedQueryPath,
  queryKeys,
  type RunHistoryRow,
  type StatePayload,
} from './keys';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function createSessionChangedError(): Error {
  if (typeof DOMException !== 'undefined') {
    return new DOMException('Session changed', 'AbortError');
  }
  const error = new Error('Session changed');
  error.name = 'AbortError';
  return error;
}

function defaultGetDocument(): DocumentVisibilityLike | null {
  return typeof document === 'undefined' ? null : document;
}

function defaultGetStorage(): StorageLike | null {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage;
  } catch {
    return null;
  }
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

export interface QueryBridgeOptions {
  session: SessionController;
  queryClient?: QueryClient;
  signInLock?: SignInLock;
  drafts?: SetupDraftStore;
  createEventSource?: (url: string) => EventSourceLike;
  getDocument?: () => DocumentVisibilityLike | null;
  getStorage?: () => StorageLike | null;
  getNavTurn?: () => number;
  now?: () => number;
  onStateUpdate?: (state: StatePayload, allowMoviesNavUpdate: boolean) => void;
  onStateSync?: (state: StatePayload | null) => void;
  onNavChange?: () => void;
}

export interface ResetSessionOptions {
  beforeClearStorage?: () => void;
  nextSession?: SessionPayload | null;
  clearStorage?: boolean;
}

export interface SharedFetchOptions {
  legacy?: boolean;
  speculative?: boolean;
}

export interface QueryBridge {
  readonly session: SessionController;
  readonly queryClient: QueryClient;
  readonly signInLock: SignInLock;
  readonly drafts: SetupDraftStore;
  readonly live: LiveController;
  getState(): StatePayload | null;
  getCache(): Record<string, unknown>;
  fetchState(options?: { legacy?: boolean }): Promise<StatePayload | null>;
  fetchCounts(options?: { legacy?: boolean }): Promise<CountsPayload>;
  fetchShared<T = unknown>(path: string, options?: SharedFetchOptions): Promise<T>;
  prefetchSpeculative(path: string): Promise<void>;
  updateSignIns(authentication: Record<string, Record<string, unknown>>): void;
  saveConfig<T extends ConfigSnapshot = ConfigSnapshot>(
    config: ConfigSnapshot,
    unit: string | Record<string, unknown>,
    edits?: unknown,
    extra?: Record<string, unknown>,
    options?: { legacy?: boolean },
  ): Promise<T>;
  markNavSaved(): void;
  applyLiveFrame(cards: LiveRunCard[], queue: string): void;
  registerResetHook(hook: () => void): () => void;
  resetSession(options?: ResetSessionOptions): Promise<void>;
  verifySessionStorage(sessionPayload: SessionPayload | null): boolean;
  stampSessionStorage(sessionPayload: SessionPayload | null): void;
  syncSessionIdentity(): Promise<void>;
  checkSessionOnResume(): Promise<boolean>;
  dispose(): void;
}

export function createQueryBridge(options: QueryBridgeOptions): QueryBridge {
  const { session } = options;
  const queryClient = options.queryClient ?? createAppQueryClient();
  const signInLock = options.signInLock ?? createSignInLock();
  const drafts = options.drafts ?? createSetupDraftStore();
  const getDocument = options.getDocument ?? defaultGetDocument;
  const getStorage = options.getStorage ?? defaultGetStorage;
  const getNavTurn = options.getNavTurn ?? (() => 0);

  const resetHooks = new Set<() => void>();
  const invalidationEpoch = new Map<string, number>();
  const inFlightShared = new Map<
    string,
    { epoch: number; navTurn: number; promise: Promise<unknown> }
  >();
  const committedOrder = new Map<string, { epoch: number; seq: number }>();
  let sharedSeq = 0;

  let stateData: StatePayload | null = null;
  let inFlightState: { navTurn: number; promise: Promise<StatePayload> } | null = null;
  let legacyCache: Record<string, unknown> = {};
  let asked = 0;
  let got = 0;
  let signedAt = 0;
  let configSavedAt = 0;
  let saveSeq = 0;
  let appliedSaveSeq = 0;
  let navSavedAt = 0;
  let latestAuth: Record<string, Record<string, unknown>> | null = null;
  let savedConfig: ConfigSnapshot | null = null;

  let hasSeenLiveFrame = false;
  let prevRunIds = '';
  let prevPromptSig = '';
  let prevQueue = '';
  let prevMovieIds = '';
  let prevMovieEnded = '';

  let checkingResume: Promise<boolean> | null = null;
  let resumeSeq = 0;
  let disposed = false;
  const isDisposed = (): boolean => disposed;

  function resetLiveTrackers(): void {
    hasSeenLiveFrame = false;
    prevRunIds = '';
    prevPromptSig = '';
    prevQueue = '';
    prevMovieIds = '';
    prevMovieEnded = '';
  }

  function invalidateKey(queryKey: readonly unknown[]): void {
    const keyId = JSON.stringify(queryKey);
    invalidationEpoch.set(keyId, (invalidationEpoch.get(keyId) ?? 0) + 1);
    void queryClient.invalidateQueries({ queryKey, exact: true });
  }

  function applyLiveFrame(cards: LiveRunCard[], queue: string): void {
    const cardById = new Map<string, LiveRunCard>(cards.map((card) => [card.id, card]));

    queryClient.setQueryData<RunHistoryRow[]>(queryKeys.runs.list, (previous) => {
      if (!previous) {
        return previous;
      }
      let patched = false;
      const next: RunHistoryRow[] = [];
      for (const row of previous) {
        const liveCard = cardById.get(row.id);
        if (liveCard) {
          patched = true;
          next.push({ ...row, ...liveCard });
        } else {
          next.push(row);
        }
      }
      return patched ? next : previous;
    });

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
        invalidateKey(queryKeys.runs.list);
        invalidateKey(queryKeys.runs.live);
        invalidateKey(queryKeys.counts);
        invalidateKey(queryKeys.leftovers);
        if (!signInLock.isActive()) {
          invalidateKey(queryKeys.busy);
        }
      }
      if (promptChanged || runIdsChanged || queueChanged) {
        invalidateKey(queryKeys.inbox);
        if (promptChanged) {
          invalidateKey(queryKeys.counts);
        }
      }
      if (movieChanged) {
        invalidateKey(queryKeys.movies);
      }
    }

    hasSeenLiveFrame = true;
    prevRunIds = nextRunIds;
    prevPromptSig = nextPromptSig;
    prevQueue = queue;
    prevMovieIds = nextMovieIds;
    prevMovieEnded = nextMovieEnded;
  }

  async function fetchCounts(fetchOptions?: { legacy?: boolean }): Promise<CountsPayload> {
    const startGen = session.getGeneration();
    try {
      return await queryClient.query(countsQueryOptions(session.http));
    } catch (error: unknown) {
      if (
        fetchOptions?.legacy &&
        (error instanceof UnauthorizedError || !session.isCurrent(startGen))
      ) {
        return new Promise<CountsPayload>(() => {});
      }
      throw error;
    }
  }

  const live = createLiveController({
    session,
    ...(options.createEventSource === undefined
      ? {}
      : { createEventSource: options.createEventSource }),
    getDocument,
    ...(options.now === undefined ? {} : { now: options.now }),
    fetchCounts: () => fetchCounts(),
    canProbeBusy: () => !signInLock.isActive(),
    onRuns: (cards, queue) => {
      applyLiveFrame(cards, queue);
      options.onNavChange?.();
    },
    onCounts: (nextCounts) => {
      if (nextCounts !== null) {
        queryClient.setQueryData(queryKeys.counts, nextCounts);
      }
      options.onNavChange?.();
    },
  });

  async function runStateRequest(signal?: AbortSignal): Promise<StatePayload> {
    const gen = session.getGeneration();
    const mine = ++asked;
    const answer = await session.http.request<StatePayload>(
      '/api/state',
      signal === undefined ? undefined : { signal },
    );
    if (!session.isCurrent(gen)) {
      throw createSessionChangedError();
    }
    if (mine < got && stateData !== null) {
      return stateData;
    }
    const merged: StatePayload = { ...answer };
    if (mine <= signedAt && latestAuth !== null) {
      merged.authentication = latestAuth;
    }
    if (mine <= configSavedAt && savedConfig !== null) {
      merged.config = savedConfig;
    }
    stateData = merged;
    got = mine;
    queryClient.setQueryData(queryKeys.state, merged);
    options.onStateUpdate?.(merged, mine > navSavedAt);
    return merged;
  }

  async function fetchState(fetchOptions?: { legacy?: boolean }): Promise<StatePayload | null> {
    const startGen = session.getGeneration();
    const currentTurn = getNavTurn();
    let requestPromise: Promise<StatePayload>;

    if (inFlightState !== null && inFlightState.navTurn === currentTurn) {
      requestPromise = inFlightState.promise;
    } else {
      const supersedePreviousTurn = inFlightState !== null;
      const promise = supersedePreviousTurn
        ? runStateRequest()
        : queryClient.query<StatePayload>({
            queryKey: queryKeys.state,
            staleTime: 0,
            queryFn: ({ signal }) => runStateRequest(signal),
          });
      const entry = { navTurn: currentTurn, promise };
      inFlightState = entry;
      void promise.then(
        () => {
          if (inFlightState === entry) {
            inFlightState = null;
          }
        },
        () => {
          if (inFlightState === entry) {
            inFlightState = null;
          }
        },
      );
      requestPromise = promise;
    }

    try {
      return await requestPromise;
    } catch (error: unknown) {
      if (
        fetchOptions?.legacy &&
        (error instanceof UnauthorizedError || !session.isCurrent(startGen))
      ) {
        return new Promise<StatePayload | null>(() => {});
      }
      throw error;
    }
  }

  function updateSignIns(authentication: Record<string, Record<string, unknown>>): void {
    latestAuth = authentication;
    signedAt = asked;
    if (stateData !== null) {
      stateData = {
        ...stateData,
        authentication,
      };
      queryClient.setQueryData(queryKeys.state, stateData);
      options.onStateSync?.(stateData);
      options.onNavChange?.();
    }
  }

  async function saveConfig<T extends ConfigSnapshot = ConfigSnapshot>(
    config: ConfigSnapshot,
    unit: string | Record<string, unknown>,
    edits?: unknown,
    extra: Record<string, unknown> = {},
    saveOptions?: { legacy?: boolean },
  ): Promise<T> {
    const startGen = session.getGeneration();
    const mySaveSeq = ++saveSeq;
    const currentCache = legacyCache;
    const saved = saveOptions?.legacy
      ? await session.http.legacySaveConfig<T>(config, unit, edits, extra)
      : await session.http.saveConfig<T>(config, unit, edits, extra);
    if (!session.isCurrent(startGen)) {
      if (saveOptions?.legacy) {
        return new Promise<T>(() => {});
      }
      return saved;
    }
    if (mySaveSeq < appliedSaveSeq) {
      return saved;
    }
    appliedSaveSeq = mySaveSeq;
    configSavedAt = asked;
    savedConfig = saved;
    currentCache['savedAt'] = asked;
    currentCache['config'] = saved;
    const lastSettings = currentCache['settings'];
    if (isRecord(lastSettings)) {
      const prevSaved = isRecord(lastSettings['saved']) ? lastSettings['saved'] : {};
      currentCache['settings'] = {
        ...lastSettings,
        saved: { ...prevSaved, config: saved },
      };
    }
    if (stateData !== null) {
      stateData = {
        ...stateData,
        config: saved,
      };
      queryClient.setQueryData(queryKeys.state, stateData);
      options.onStateSync?.(stateData);
    }
    queryClient.setQueryData(queryKeys.config, (old: unknown) =>
      isRecord(old) ? { ...old, config: saved } : old,
    );
    return saved;
  }

  async function fetchShared<T = unknown>(
    path: string,
    fetchOptions?: SharedFetchOptions,
  ): Promise<T> {
    const legacy = Boolean(fetchOptions?.legacy);
    if (fetchOptions?.speculative && !signInLock.canSpeculativelyRead(path)) {
      return undefined as T;
    }
    const matched = matchSharedQueryPath(path);
    if (!matched) {
      return legacy
        ? session.http.legacyApi<T>(path, undefined, 'GET')
        : session.http.request<T>(path, { method: 'GET' });
    }
    if (matched.queryKey === queryKeys.state) {
      return (await fetchState({ legacy })) as T;
    }
    if (matched.queryKey === queryKeys.counts) {
      return (await fetchCounts({ legacy })) as T;
    }

    const startGen = session.getGeneration();
    const currentTurn = getNavTurn();
    const keyId = JSON.stringify(matched.queryKey);
    const epoch = invalidationEpoch.get(keyId) ?? 0;
    const existing = inFlightShared.get(keyId);

    const isLatestCommit = (reqSeq: number): boolean => {
      const currentEpoch = invalidationEpoch.get(keyId) ?? 0;
      if (epoch !== currentEpoch) {
        return false;
      }
      const prev = committedOrder.get(keyId);
      return prev === undefined || epoch > prev.epoch || (epoch === prev.epoch && reqSeq >= prev.seq);
    };

    const executeRequest = (signal?: AbortSignal): Promise<T> => {
      const requestOptions: RequestOptions<T> = {
        ...(signal === undefined ? {} : { signal }),
        ...(matched.abortWithSession === undefined
          ? {}
          : { abortWithSession: matched.abortWithSession }),
        ...(matched.validate === undefined
          ? {}
          : { validate: matched.validate as (payload: unknown) => T }),
      };
      return session.http.request<T>(path, requestOptions);
    };

    const bypassCoalesce = signInLock.isActive() && isSignInExclusivePath(path);
    let requestPromise: Promise<T>;
    if (
      !bypassCoalesce &&
      existing !== undefined &&
      existing.epoch === epoch &&
      existing.navTurn === currentTurn
    ) {
      requestPromise = existing.promise as Promise<T>;
    } else {
      const supersedePrevious = existing !== undefined;
      const reqSeq = ++sharedSeq;
      const promise = supersedePrevious
        ? executeRequest().then((result) => {
            if (session.isCurrent(startGen) && isLatestCommit(reqSeq)) {
              committedOrder.set(keyId, { epoch, seq: reqSeq });
              queryClient.setQueryData(matched.queryKey, result);
            }
            return result;
          })
        : queryClient.query<T>({
            queryKey: matched.queryKey,
            staleTime: 0,
            queryFn: ({ signal }) =>
              executeRequest(signal).then((result) => {
                if (session.isCurrent(startGen)) {
                  if (isLatestCommit(reqSeq)) {
                    committedOrder.set(keyId, { epoch, seq: reqSeq });
                    return result;
                  }
                  const newer = queryClient.getQueryData<T>(matched.queryKey);
                  if (newer !== undefined) {
                    return newer;
                  }
                }
                return result;
              }),
          });
      const entry = { epoch, navTurn: currentTurn, promise };
      inFlightShared.set(keyId, entry);
      void promise.then(
        () => {
          if (inFlightShared.get(keyId) === entry) {
            inFlightShared.delete(keyId);
          }
        },
        () => {
          if (inFlightShared.get(keyId) === entry) {
            inFlightShared.delete(keyId);
          }
        },
      );
      requestPromise = promise;
    }

    try {
      const data = await requestPromise;
      if (matched.queryKey === queryKeys.session && session.isCurrent(startGen)) {
        const payload = data as unknown as SessionPayload;
        const transitioned = session.reconcileSession(payload, { detectIdentityChange: false });
        if (!transitioned) {
          stampSessionStorageIdentity(payload, getStorage());
        } else if (legacy) {
          return await new Promise<T>(() => {});
        }
      }
      return data;
    } catch (error: unknown) {
      if (legacy && (error instanceof UnauthorizedError || !session.isCurrent(startGen))) {
        return new Promise<T>(() => {});
      }
      throw error;
    }
  }

  function prefetchSpeculative(path: string): Promise<void> {
    if (!signInLock.canSpeculativelyRead(path)) {
      return Promise.resolve();
    }
    const matched = matchSharedQueryPath(path);
    if (!matched) {
      return Promise.resolve();
    }
    return speculativePrefetch(queryClient, signInLock, path, {
      queryKey: matched.queryKey,
      staleTime: 0,
      queryFn: ({ signal }) => {
        const requestOptions: RequestOptions = {
          signal,
          ...(matched.abortWithSession === undefined
            ? {}
            : { abortWithSession: matched.abortWithSession }),
          ...(matched.validate === undefined ? {} : { validate: matched.validate }),
        };
        return session.http.request(path, requestOptions);
      },
    });
  }

  function registerResetHook(hook: () => void): () => void {
    resetHooks.add(hook);
    return () => {
      resetHooks.delete(hook);
    };
  }

  async function resetSession(resetOptions: ResetSessionOptions = {}): Promise<void> {
    // 1. Run screen unmount / cleanup FIRST so cleanup writers (e.g. series.js keep()) finish
    //    before ds:* sessionStorage keys are purged.
    try {
      resetOptions.beforeClearStorage?.();
    } catch {
      // Never skip sign-in lock reset, cache clear, or ds:* purge if unmount cleanup throws.
    }

    // 2. Clear active sign-in lock so the next session starts unblocked.
    signInLock.reset();

    // 3. Cancel all in-flight queries and wipe the QueryClient cache.
    const cancelPromise = queryClient.cancelQueries();
    queryClient.clear();

    // 4. Reset all registered module-level legacy caches.
    for (const hook of [...resetHooks]) {
      try {
        hook();
      } catch {
        // Keep resetting remaining modules if one throws.
      }
    }

    // 5. Clear session-scoped in-memory Setup drafts and bridge state.
    drafts.clearSetupDrafts();
    stateData = null;
    inFlightState = null;
    inFlightShared.clear();
    invalidationEpoch.clear();
    committedOrder.clear();
    legacyCache = {};
    got = ++asked;
    signedAt = 0;
    configSavedAt = 0;
    appliedSaveSeq = ++saveSeq;
    navSavedAt = 0;
    latestAuth = null;
    savedConfig = null;
    checkingResume = null;
    resumeSeq += 1;
    resetLiveTrackers();
    options.onStateSync?.(null);

    // 6. Clear ds:* sessionStorage keys strictly AFTER unmount/cleanup callbacks ran.
    const storage = getStorage();
    if (resetOptions.clearStorage !== false) {
      clearSessionStorageKeys(storage);
    }
    if (resetOptions.nextSession) {
      stampSessionStorageIdentity(resetOptions.nextSession, storage);
    }

    await cancelPromise;
  }

  function verifySessionStorage(sessionPayload: SessionPayload | null): boolean {
    return verifySessionStorageIdentity(sessionPayload, getStorage());
  }

  function stampSessionStorage(sessionPayload: SessionPayload | null): void {
    stampSessionStorageIdentity(sessionPayload, getStorage());
  }

  async function syncSessionIdentity(): Promise<void> {
    if (isDisposed() || session.getSnapshot().status !== 'app') {
      return;
    }
    const gen = session.getGeneration();
    try {
      const payload = await session.http.request('/api/session', {
        abortWithSession: false,
        validate: parseSessionPayload,
      });
      if (isDisposed() || !session.isCurrent(gen) || session.getSnapshot().status !== 'app') {
        return;
      }
      const transitioned = session.reconcileSession(payload, { detectIdentityChange: false });
      if (!transitioned) {
        stampSessionStorageIdentity(payload, getStorage());
      }
    } catch {
      // Ignore transient network failures during background identity sync.
    }
  }

  function checkSessionOnResume(): Promise<boolean> {
    if (isDisposed() || session.getSnapshot().status !== 'app') {
      return Promise.resolve(false);
    }
    if (checkingResume !== null) {
      return checkingResume;
    }
    const gen = session.getGeneration();
    const mySeq = ++resumeSeq;
    const request = session.http
      .request('/api/session', {
        abortWithSession: false,
        validate: parseSessionPayload,
      })
      .then(
        (payload) => {
          if (
            isDisposed() ||
            mySeq !== resumeSeq ||
            !session.isCurrent(gen) ||
            session.getSnapshot().status !== 'app'
          ) {
            return false;
          }
          const transitioned = session.reconcileSession(payload, { detectIdentityChange: true });
          if (!transitioned) {
            stampSessionStorageIdentity(payload, getStorage());
          }
          return transitioned;
        },
        () => false,
      )
      .finally(() => {
        if (checkingResume === request) {
          checkingResume = null;
        }
      });
    checkingResume = request;
    return request;
  }

  const onVisibilityChange = () => {
    const doc = getDocument();
    if (!doc || isDisposed() || session.getSnapshot().status !== 'app') {
      return;
    }
    if (doc.hidden) {
      checkingResume = null;
      resumeSeq += 1;
      return;
    }
    void checkSessionOnResume();
  };

  const doc = getDocument();
  doc?.addEventListener('visibilitychange', onVisibilityChange);

  return {
    session,
    queryClient,
    signInLock,
    drafts,
    live,
    getState(): StatePayload | null {
      return stateData;
    },
    getCache(): Record<string, unknown> {
      return legacyCache;
    },
    fetchState,
    fetchCounts,
    fetchShared,
    prefetchSpeculative,
    updateSignIns,
    saveConfig,
    markNavSaved(): void {
      navSavedAt = asked;
    },
    applyLiveFrame,
    registerResetHook,
    resetSession,
    verifySessionStorage,
    stampSessionStorage,
    syncSessionIdentity,
    checkSessionOnResume,
    dispose(): void {
      if (disposed) {
        return;
      }
      disposed = true;
      doc?.removeEventListener('visibilitychange', onVisibilityChange);
      live.dispose();
      resetHooks.clear();
      signInLock.reset();
      drafts.clearSetupDrafts();
      queryClient.clear();
    },
  };
}
