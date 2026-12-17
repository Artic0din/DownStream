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

export type LiveListener = (runs: LiveRunCard[], queue: string) => void;
export type CountsListener = (counts: CountsPayload | null) => void;

export interface LiveControllerOptions {
  session: SessionController;
  createEventSource?: (url: string) => EventSourceLike;
  getDocument?: () => DocumentVisibilityLike | null;
  now?: () => number;
  fetchCounts?: () => Promise<CountsPayload>;
  canProbeBusy?: () => boolean;
  onRuns?: LiveListener;
  onCounts?: CountsListener;
}

export interface LiveController {
  subscribe(listener: LiveListener): () => void;
  subscribeCounts(listener: CountsListener): () => void;
  askCounts(): Promise<CountsPayload | null>;
  getRuns(): LiveRunCard[] | null;
  getQueueMarker(): string;
  getCounts(): CountsPayload | null;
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

export function createLiveController(options: LiveControllerOptions): LiveController {
  const { session } = options;
  const createEventSource = options.createEventSource ?? defaultCreateEventSource;
  const getDocument = options.getDocument ?? defaultGetDocument;
  const now = options.now ?? (() => Date.now());

  let stream: EventSourceLike | null = null;
  let streamGen = -1;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let retries = 0;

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

  function connect(): void {
    if (!isAuthenticated() || isHidden()) {
      return;
    }
    stopStream();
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

    const reconnect = () => {
      if (mine === stream && session.isCurrent(gen) && isAuthenticated() && !isHidden()) {
        connect();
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
      const delay = Math.min(LIVE_BACKOFF_MAX_MS, LIVE_BACKOFF_BASE_MS * 2 ** retries++);
      retryTimer = globalThis.setTimeout(() => {
        retryTimer = null;
        if (mine !== stream || !session.isCurrent(gen) || !isAuthenticated() || isHidden()) {
          return;
        }
        // Probe /api/busy so an expired session transitions to sign-in instead of reconnecting forever.
        // During active service sign-in, probe /api/counts instead so we never consume a one-shot auth result.
        const probeBusy = options.canProbeBusy ? options.canProbeBusy() : true;
        const probe = probeBusy
          ? session.http.request('/api/busy', { validate: parseBusyPayload })
          : session.http.request('/api/counts', { validate: parseCountsPayload });
        void probe.then(reconnect, reconnect);
      }, delay);
    };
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

  const doc = getDocument();
  doc?.addEventListener('visibilitychange', onVisibilityChange);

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
    askCounts,
    getRuns(): LiveRunCard[] | null {
      return runs;
    },
    getQueueMarker(): string {
      return queue;
    },
    getCounts(): CountsPayload | null {
      return counts;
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
      unsubscribeSession();
      resetState(true);
      countsListeners.clear();
    },
  };
}
