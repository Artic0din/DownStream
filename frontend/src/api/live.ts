import {
  parseBusyPayload,
  parseCountsPayload,
  parseLiveRunsFrame,
  type CountsPayload,
  type LiveRunCard,
} from './schemas';
import type { SessionController } from './session';

export const LIVE_STREAM_URL = '/api/runs/live';
export const LIVE_BACKOFF_BASE_MS = 1000;
export const LIVE_BACKOFF_MAX_MS = 30_000;
export const COUNTS_MIN_INTERVAL_MS = 5000;

export interface EventSourceMessageLike {
  readonly data: string;
  readonly lastEventId?: string;
}

export interface EventSourceLike {
  onmessage: ((event: EventSourceMessageLike) => void) | null;
  onerror: ((event: Event) => void) | null;
  close(): void;
}

export interface DocumentVisibilityLike {
  readonly hidden: boolean;
  addEventListener(type: 'visibilitychange', listener: () => void): void;
  removeEventListener(type: 'visibilitychange', listener: () => void): void;
}

export type LiveConnectionState = 'connected' | 'reconnecting' | 'offline';
export type LiveListener = (runs: LiveRunCard[], queue: string) => void;
export type CountsListener = (counts: CountsPayload | null) => void;
export type ConnectionListener = (state: LiveConnectionState) => void;

export interface OnlineWindowLike {
  addEventListener(type: 'online' | 'offline', listener: () => void): void;
  removeEventListener(type: 'online' | 'offline', listener: () => void): void;
}

export interface LiveControllerOptions {
  session: SessionController;
  createEventSource?: (url: string) => EventSourceLike;
  getDocument?: () => DocumentVisibilityLike | null;
  getWindow?: () => OnlineWindowLike | null;
  isOnline?: () => boolean;
  now?: () => number;
  fetchCounts?: () => Promise<CountsPayload>;
  canProbeBusy?: () => boolean;
  onRuns?: LiveListener;
  onCounts?: CountsListener;
  onConnectionChange?: ConnectionListener;
}

export interface LiveController {
  subscribe(listener: LiveListener): () => void;
  subscribeCounts(listener: CountsListener): () => void;
  subscribeConnection(listener: ConnectionListener): () => void;
  askCounts(): Promise<CountsPayload | null>;
  reconnectNow(): void;
  getRuns(): LiveRunCard[] | null;
  getQueueMarker(): string;
  getCounts(): CountsPayload | null;
  getConnectionState(): LiveConnectionState;
  isConnected(): boolean;
  dispose(): void;
}

function defaultCreateEventSource(url: string): EventSourceLike {
  // EventSource.onmessage is mutable (invariant in TS), though we only write handlers
  // that accept the narrower EventSourceMessageLike subset of MessageEvent.
  return new EventSource(url) as unknown as EventSourceLike;
}

function defaultGetDocument(): DocumentVisibilityLike | null {
  return typeof document === 'undefined' ? null : document;
}

function defaultGetWindow(): OnlineWindowLike | null {
  return typeof window === 'undefined' ? null : window;
}

function defaultIsOnline(): boolean {
  if (typeof navigator === 'undefined') {
    return true;
  }
  return navigator.onLine;
}

export function createLiveController(options: LiveControllerOptions): LiveController {
  const { session } = options;
  const createEventSource = options.createEventSource ?? defaultCreateEventSource;
  const getDocument = options.getDocument ?? defaultGetDocument;
  const getWindow = options.getWindow ?? defaultGetWindow;
  const isOnline = options.isOnline ?? defaultIsOnline;
  const now = options.now ?? (() => Date.now());

  let stream: EventSourceLike | null = null;
  let streamGen = -1;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let retries = 0;
  let consecutiveErrors = 0;
  let connectionState: LiveConnectionState = isOnline() ? 'connected' : 'offline';

  let runs: LiveRunCard[] | null = null;
  let queue = '';
  let counts: CountsPayload | null = null;
  let asking: Promise<CountsPayload | null> | null = null;
  let askAgain = false;
  let askedAt = 0;

  let lastGen = session.getSnapshot().generation;
  let lastStatus = session.getSnapshot().status;
  let disposed = false;

  const watchers = new Set<LiveListener>();
  const countsListeners = new Set<CountsListener>();
  const connectionListeners = new Set<ConnectionListener>();

  function setConnectionState(next: LiveConnectionState): void {
    if (connectionState === next) {
      return;
    }
    connectionState = next;
    options.onConnectionChange?.(next);
    for (const listener of [...connectionListeners]) {
      listener(next);
    }
  }

  function isHidden(): boolean {
    return Boolean(getDocument()?.hidden);
  }

  function isAuthenticated(): boolean {
    return !disposed && session.getSnapshot().status === 'app';
  }

  function stopStream(): void {
    if (retryTimer !== null) {
      globalThis.clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (stream !== null) {
      const closing = stream;
      stream = null;
      streamGen = -1;
      closing.onmessage = null;
      closing.onerror = null;
      closing.close();
    }
  }

  function resetState(clearWatchers: boolean): void {
    stopStream();
    retries = 0;
    consecutiveErrors = 0;
    setConnectionState(isOnline() ? 'connected' : 'offline');
    runs = null;
    queue = '';
    counts = null;
    asking = null;
    askAgain = false;
    askedAt = 0;
    if (clearWatchers) {
      watchers.clear();
    }
  }

  function notifyCounts(next: CountsPayload | null): void {
    options.onCounts?.(next);
    for (const listener of [...countsListeners]) {
      listener(next);
    }
  }

  function askCounts(): Promise<CountsPayload | null> {
    if (!isAuthenticated()) {
      return Promise.resolve(null);
    }
    askedAt = now();
    if (asking !== null) {
      askAgain = true;
      return asking;
    }
    const gen = session.getGeneration();
    const requestPromise = (
      options.fetchCounts
        ? options.fetchCounts()
        : session.http.request('/api/counts', { validate: parseCountsPayload })
    )
      .then(
        (answer) => {
          if (asking === requestPromise && session.isCurrent(gen) && isAuthenticated()) {
            counts = answer;
            notifyCounts(answer);
            return answer;
          }
          return null;
        },
        () => null,
      )
      .finally(() => {
        if (asking !== requestPromise) {
          return;
        }
        asking = null;
        if (askAgain && session.isCurrent(gen) && isAuthenticated()) {
          askAgain = false;
          void askCounts();
        } else {
          askAgain = false;
        }
      });
    asking = requestPromise;
    return requestPromise;
  }

  function probeAndReconnect(gen: number, expectedStream: EventSourceLike | null): void {
    if (!session.isCurrent(gen) || !isAuthenticated() || isHidden()) {
      return;
    }
    if (expectedStream !== null && expectedStream !== stream) {
      return;
    }
    const reconnect = () => {
      if (
        (expectedStream === null || expectedStream === stream) &&
        session.isCurrent(gen) &&
        isAuthenticated() &&
        !isHidden()
      ) {
        connect();
      }
    };
    // Probe /api/busy so an expired session transitions to sign-in instead of reconnecting forever.
    // During active service sign-in, probe /api/counts instead so we never consume a one-shot auth result.
    const probeBusy = options.canProbeBusy ? options.canProbeBusy() : true;
    const probe = probeBusy
      ? session.http.request('/api/busy', { validate: parseBusyPayload })
      : session.http.request('/api/counts', { validate: parseCountsPayload });
    void probe.then(reconnect, reconnect);
  }

  function connect(): void {
    if (!isAuthenticated() || isHidden()) {
      return;
    }
    stopStream();
    if (!isOnline()) {
      setConnectionState('offline');
    } else if (consecutiveErrors === 0) {
      setConnectionState('connected');
    }
    const gen = session.getGeneration();
    const mine = createEventSource(LIVE_STREAM_URL);
    stream = mine;
    streamGen = gen;

    mine.onmessage = (event: EventSourceMessageLike) => {
      if (mine !== stream || !session.isCurrent(gen) || !isAuthenticated()) {
        return;
      }
      const parsed = parseLiveRunsFrame(event.data);
      if (parsed === null) {
        return;
      }
      retries = 0;
      consecutiveErrors = 0;
      setConnectionState(isOnline() ? 'connected' : 'offline');
      const beforeIds = runs?.map((card) => card.id).join(',');
      const previousQueue = queue;
      runs = parsed;
      queue = typeof event.lastEventId === 'string' ? event.lastEventId : '';
      const nextIds = runs.map((card) => card.id).join(',');
      if (
        nextIds !== beforeIds ||
        queue !== previousQueue ||
        now() - askedAt > COUNTS_MIN_INTERVAL_MS
      ) {
        void askCounts();
      }
      options.onRuns?.(runs, queue);
      for (const listener of [...watchers]) {
        listener(runs, queue);
      }
    };

    mine.onerror = () => {
      if (mine !== stream || !session.isCurrent(gen)) {
        return;
      }
      mine.close();
      if (retryTimer !== null) {
        globalThis.clearTimeout(retryTimer);
        retryTimer = null;
      }
      if (isHidden() || !isAuthenticated()) {
        stream = null;
        streamGen = -1;
        return;
      }
      consecutiveErrors += 1;
      if (!isOnline() || consecutiveErrors >= 2) {
        setConnectionState('offline');
      } else {
        setConnectionState('reconnecting');
      }
      const delay = Math.min(LIVE_BACKOFF_MAX_MS, LIVE_BACKOFF_BASE_MS * 2 ** retries++);
      retryTimer = globalThis.setTimeout(() => {
        retryTimer = null;
        probeAndReconnect(gen, mine);
      }, delay);
    };
  }

  function reconnectNow(): void {
    if (!isAuthenticated() || isHidden()) {
      return;
    }
    stopStream();
    retries = 0;
    if (!isOnline()) {
      setConnectionState('offline');
      return;
    }
    setConnectionState('reconnecting');
    const gen = session.getGeneration();
    probeAndReconnect(gen, null);
    void askCounts();
  }

  const onVisibilityChange = () => {
    if (!isAuthenticated()) {
      return;
    }
    if (isHidden()) {
      stopStream();
      return;
    }
    retries = 0;
    if (stream === null || !session.isCurrent(streamGen)) {
      connect();
    }
    void askCounts();
  };

  const onOffline = () => {
    setConnectionState('offline');
  };

  const onOnline = () => {
    if (!isAuthenticated() || isHidden()) {
      setConnectionState('connected');
      return;
    }
    reconnectNow();
  };

  const doc = getDocument();
  doc?.addEventListener('visibilitychange', onVisibilityChange);
  const win = getWindow();
  win?.addEventListener('offline', onOffline);
  win?.addEventListener('online', onOnline);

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
    resetState(snap.status !== 'app');
    if (snap.status === 'app' && !isHidden()) {
      connect();
    }
  });

  if (session.getSnapshot().status === 'app' && !isHidden()) {
    connect();
  }

  return {
    subscribe(listener: LiveListener): () => void {
      watchers.add(listener);
      if (runs !== null && isAuthenticated()) {
        listener(runs, queue);
      }
      return () => {
        watchers.delete(listener);
      };
    },
    subscribeCounts(listener: CountsListener): () => void {
      countsListeners.add(listener);
      return () => {
        countsListeners.delete(listener);
      };
    },
    subscribeConnection(listener: ConnectionListener): () => void {
      connectionListeners.add(listener);
      return () => {
        connectionListeners.delete(listener);
      };
    },
    askCounts,
    reconnectNow,
    getRuns(): LiveRunCard[] | null {
      return runs;
    },
    getQueueMarker(): string {
      return queue;
    },
    getCounts(): CountsPayload | null {
      return counts;
    },
    getConnectionState(): LiveConnectionState {
      return connectionState;
    },
    isConnected(): boolean {
      return stream !== null && session.isCurrent(streamGen);
    },
    dispose(): void {
      if (disposed) {
        return;
      }
      disposed = true;
      doc?.removeEventListener('visibilitychange', onVisibilityChange);
      win?.removeEventListener('offline', onOffline);
      win?.removeEventListener('online', onOnline);
      unsubscribeSession();
      resetState(true);
      countsListeners.clear();
      connectionListeners.clear();
    },
  };
}
