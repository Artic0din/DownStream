import { HttpError } from './http';
import { parseSyncLogPayload, type SyncLogPayload } from './schemas';
import type { SessionController } from './session';

export const SYNC_POLL_INTERVAL_MS = 3000;
export const SYNCED_BADGE_MS = 2000;

export interface SyncState {
  readonly syncing: boolean;
  readonly synced: boolean;
  readonly err: string;
}

export type SyncListener = (state: SyncState) => void;

export interface SyncControllerOptions {
  session: SessionController;
  getTurn?: () => number;
  onAnnounce?: (message: string) => void;
  onChange?: (state: SyncState) => void;
}

export interface SyncController {
  getState(): SyncState;
  isSyncing(): boolean;
  getError(): string;
  clearError(): void;
  onSync(listener: SyncListener): () => void;
  checkSync(): Promise<void>;
  triggerSync(): Promise<void>;
  dispose(): void;
}

export function createSyncController(options: SyncControllerOptions): SyncController {
  const { session } = options;
  const getTurn = options.getTurn ?? (() => 0);

  let checking: Promise<void> | null = null;
  let syncing = false;
  let synced = false;
  let syncPosting = false;
  let err = '';
  let syncSeq = 0;
  let clearTurn = 0;
  let syncTimer: ReturnType<typeof setTimeout> | null = null;
  let pollTimer: ReturnType<typeof setInterval> | null = null;
  let lastGen = session.getSnapshot().generation;
  let lastStatus = session.getSnapshot().status;
  let disposed = false;

  const listeners = new Set<SyncListener>();

  function isAuthenticated(): boolean {
    return !disposed && session.getSnapshot().status === 'app';
  }

  function snapshot(): SyncState {
    return { syncing, synced, err };
  }

  function emit(): void {
    const state = snapshot();
    options.onChange?.(state);
    for (const listener of [...listeners]) {
      listener(state);
    }
  }

  function clearSyncedTimer(): void {
    if (syncTimer !== null) {
      globalThis.clearTimeout(syncTimer);
      syncTimer = null;
    }
  }

  function stopPolling(): void {
    if (pollTimer !== null) {
      globalThis.clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function startPolling(): void {
    stopPolling();
    pollTimer = globalThis.setInterval(() => {
      if (isAuthenticated() && syncing) {
        void checkSync();
      }
    }, SYNC_POLL_INTERVAL_MS);
  }

  function reset(): void {
    clearSyncedTimer();
    stopPolling();
    syncing = false;
    synced = false;
    syncPosting = false;
    err = '';
    checking = null;
    syncSeq += 1;
  }

  function applySyncLog(log: SyncLogPayload, seq: number, gen: number): void {
    if (!session.isCurrent(gen) || !isAuthenticated()) {
      return;
    }
    if (seq < syncSeq || syncPosting || syncing === log.running) {
      return;
    }
    if (syncing) {
      synced = true;
      options.onAnnounce?.('Synced');
      clearSyncedTimer();
      syncTimer = globalThis.setTimeout(() => {
        syncTimer = null;
        if (!session.isCurrent(gen) || !isAuthenticated()) {
          return;
        }
        synced = false;
        emit();
      }, SYNCED_BADGE_MS);
    }
    syncing = log.running;
    if (syncing) {
      err = '';
    }
    emit();
  }

  function checkSync(): Promise<void> {
    if (!isAuthenticated()) {
      return Promise.resolve();
    }
    if (checking !== null) {
      return checking;
    }
    const gen = session.getGeneration();
    const mine = ++syncSeq;
    const requestPromise = session.http
      .request('/api/log', { validate: parseSyncLogPayload })
      .then(
        (log) => {
          applySyncLog(log, mine, gen);
        },
        () => {},
      )
      .finally(() => {
        if (mine === syncSeq && session.isCurrent(gen)) {
          checking = null;
        }
      });
    checking = requestPromise;
    return requestPromise;
  }

  async function triggerSync(): Promise<void> {
    if (!isAuthenticated() || syncPosting || syncing) {
      return;
    }
    const gen = session.getGeneration();
    const visit = getTurn();
    const myClearTurn = clearTurn;
    err = '';
    syncPosting = true;
    syncing = true;
    synced = false;
    clearSyncedTimer();
    emit();

    const error = await session.http
      .request('/api/sync', { method: 'POST', body: {} })
      .then(
        () => null,
        (caught: unknown) => {
          if (caught instanceof HttpError && caught.status === 409) {
            return null;
          }
          return caught instanceof Error ? caught : new Error(String(caught));
        },
      );

    if (!session.isCurrent(gen)) {
      return;
    }
    if (!isAuthenticated()) {
      syncPosting = false;
      syncing = false;
      return;
    }

    syncPosting = false;
    syncing = error === null;
    const mine = ++syncSeq;
    checking = null;

    const log = await session.http
      .request('/api/log', { validate: parseSyncLogPayload })
      .catch(() => null);

    if (!session.isCurrent(gen) || !isAuthenticated()) {
      return;
    }

    if (log !== null) {
      applySyncLog(log, mine, gen);
    }
    const sameVisit = visit === getTurn() && myClearTurn === clearTurn;
    if (!syncing && error !== null && sameVisit) {
      err = error.message;
    }
    emit();
    if (sameVisit) {
      if (syncing) {
        options.onAnnounce?.('Syncing');
      } else if (error !== null) {
        options.onAnnounce?.(error.message);
      }
    }
  }

  const unsubscribeSession = session.subscribe((snap) => {
    if (disposed) {
      return;
    }
    const changed = snap.generation !== lastGen || snap.status !== lastStatus;
    lastGen = snap.generation;
    lastStatus = snap.status;
    if (!changed) {
      return;
    }
    reset();
    if (snap.status === 'app') {
      startPolling();
    }
  });

  if (session.getSnapshot().status === 'app') {
    startPolling();
  }

  return {
    getState: snapshot,
    isSyncing(): boolean {
      return syncing;
    },
    getError(): string {
      return err;
    },
    clearError(): void {
      clearTurn += 1;
      if (!err) {
        return;
      }
      err = '';
      emit();
    },
    onSync(listener: SyncListener): () => void {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    checkSync,
    triggerSync,
    dispose(): void {
      if (disposed) {
        return;
      }
      disposed = true;
      unsubscribeSession();
      reset();
      listeners.clear();
    },
  };
}
