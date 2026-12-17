import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  LIVE_BACKOFF_MAX_MS,
  LIVE_STREAM_URL,
  createLiveController,
  type DocumentVisibilityLike,
  type EventSourceLike,
  type EventSourceMessageLike,
  type LiveConnectionState,
  type OnlineWindowLike,
} from './live';
import { createSessionController } from './session';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

class FakeEventSource implements EventSourceLike {
  readonly url: string;
  onmessage: ((event: EventSourceMessageLike) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  closed = false;

  constructor(url: string) {
    this.url = url;
  }

  close(): void {
    this.closed = true;
  }

  emit(data: string, lastEventId = ''): void {
    this.onmessage?.({ data, lastEventId });
  }

  fail(): void {
    this.onerror?.(new Event('error'));
  }
}

class FakeVisibilityDocument implements DocumentVisibilityLike {
  hidden = false;
  private readonly listeners = new Set<() => void>();

  addEventListener(_type: 'visibilitychange', listener: () => void): void {
    this.listeners.add(listener);
  }

  removeEventListener(_type: 'visibilitychange', listener: () => void): void {
    this.listeners.delete(listener);
  }

  setHidden(next: boolean): void {
    this.hidden = next;
    for (const listener of [...this.listeners]) {
      listener();
    }
  }
}

class FakeOnlineWindow implements OnlineWindowLike {
  online = true;
  private readonly onlineListeners = new Set<() => void>();
  private readonly offlineListeners = new Set<() => void>();

  addEventListener(type: 'online' | 'offline', listener: () => void): void {
    (type === 'online' ? this.onlineListeners : this.offlineListeners).add(listener);
  }

  removeEventListener(type: 'online' | 'offline', listener: () => void): void {
    (type === 'online' ? this.onlineListeners : this.offlineListeners).delete(listener);
  }

  setOnline(next: boolean): void {
    this.online = next;
    const set = next ? this.onlineListeners : this.offlineListeners;
    for (const listener of [...set]) {
      listener();
    }
  }
}

describe('session-scoped live SSE and counts controller', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('maintains one active stream per visible authenticated tab and feeds all subscribers', async () => {
    const streams: FakeEventSource[] = [];
    const doc = new FakeVisibilityDocument();
    const countsAnswer = { running: 1, queued: 0, approvals: [], audio_questions: 0, unread: 2 };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse(countsAnswer));
    const session = createSessionController({ fetchImpl: fetchMock });

    const live = createLiveController({
      session,
      createEventSource: (url) => {
        const es = new FakeEventSource(url);
        streams.push(es);
        return es;
      },
      getDocument: () => doc,
    });

    // Not authenticated yet: zero streams
    expect(streams).toHaveLength(0);
    expect(live.isConnected()).toBe(false);

    session.enterApp();
    expect(streams).toHaveLength(1);
    expect(streams[0]?.url).toBe(LIVE_STREAM_URL);
    expect(live.isConnected()).toBe(true);

    const firstEvents: Array<{ ids: string[]; queue: string }> = [];
    const secondEvents: Array<{ ids: string[]; queue: string }> = [];
    const stopFirst = live.subscribe((cards, queue) =>
      firstEvents.push({ ids: cards.map((c) => c.id), queue }),
    );
    const stopSecond = live.subscribe((cards, queue) =>
      secondEvents.push({ ids: cards.map((c) => c.id), queue }),
    );

    streams[0]?.emit(JSON.stringify([{ id: 'run-1' }]), 'q1');
    expect(firstEvents).toEqual([{ ids: ['run-1'], queue: 'q1' }]);
    expect(secondEvents).toEqual([{ ids: ['run-1'], queue: 'q1' }]);

    // Late subscriber immediately receives latest frame
    const lateEvents: Array<{ ids: string[]; queue: string }> = [];
    live.subscribe((cards, queue) => lateEvents.push({ ids: cards.map((c) => c.id), queue }));
    expect(lateEvents).toEqual([{ ids: ['run-1'], queue: 'q1' }]);

    // Unsubscribing listeners keeps the single stream open for navigation badges
    stopFirst();
    stopSecond();
    expect(streams).toHaveLength(1);
    expect(streams[0]?.closed).toBe(false);

    await vi.waitFor(() => {
      expect(live.getCounts()).toEqual(countsAnswer);
    });

    live.dispose();
  });

  it('pauses on hidden tabs, resumes on visible, and ignores malformed SSE JSON', async () => {
    vi.useFakeTimers();
    const streams: FakeEventSource[] = [];
    const doc = new FakeVisibilityDocument();
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/counts') {
        return Promise.resolve(
          jsonResponse({ running: 0, queued: 0, approvals: [], audio_questions: 0 }),
        );
      }
      return Promise.resolve(jsonResponse({ running: 0, queued: 0, approvals: [] }));
    });
    const session = createSessionController({ fetchImpl: fetchMock });
    const received = vi.fn();

    const live = createLiveController({
      session,
      createEventSource: (url) => {
        const es = new FakeEventSource(url);
        streams.push(es);
        return es;
      },
      getDocument: () => doc,
    });

    // Hidden while entering app -> does not connect yet
    doc.setHidden(true);
    session.enterApp();
    expect(streams).toHaveLength(0);

    // Becoming visible opens one stream and asks counts
    doc.setHidden(false);
    expect(streams).toHaveLength(1);
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith('/api/counts', expect.anything());
    });

    live.subscribe(received);
    streams[0]?.emit('{not-json', '1');
    streams[0]?.emit('{"not":"array"}', '2');
    expect(received).not.toHaveBeenCalled();

    // Error schedules backoff; going hidden closes stream and clears pending retry timer
    streams[0]?.fail();
    expect(streams[0]?.closed).toBe(true);
    doc.setHidden(true);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(streams).toHaveLength(1);

    // Returning visible resets retries and opens a fresh stream
    doc.setHidden(false);
    expect(streams).toHaveLength(2);
    expect(streams[1]?.closed).toBe(false);

    live.dispose();
  });

  it('uses capped exponential backoff and probes /api/busy before reconnecting (401 goes to signin)', async () => {
    vi.useFakeTimers();
    const streams: FakeEventSource[] = [];
    const doc = new FakeVisibilityDocument();
    let busyStatus = 200;
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/busy') {
        if (busyStatus === 401) {
          return Promise.resolve(
            new Response('Sign in first', { status: 401, headers: { 'Content-Type': 'text/plain' } }),
          );
        }
        return Promise.resolve(jsonResponse({ running: 0, queued: 0, approvals: [] }));
      }
      return Promise.resolve(
        jsonResponse({ running: 0, queued: 0, approvals: [], audio_questions: 0 }),
      );
    });
    const session = createSessionController({ fetchImpl: fetchMock });
    const live = createLiveController({
      session,
      createEventSource: (url) => {
        const es = new FakeEventSource(url);
        streams.push(es);
        return es;
      },
      getDocument: () => doc,
    });
    session.enterApp();

    const expectedDelays = [1000, 2000, 4000, 8000, 16000, LIVE_BACKOFF_MAX_MS, LIVE_BACKOFF_MAX_MS];
    for (const delay of expectedDelays) {
      const before = streams.length;
      streams.at(-1)?.fail();
      await vi.advanceTimersByTimeAsync(delay - 1);
      expect(streams).toHaveLength(before);
      await vi.advanceTimersByTimeAsync(1);
      expect(streams).toHaveLength(before + 1);
    }

    // Now /api/busy returns 401 -> expires session and does NOT reopen stream
    const countBeforeExpiry = streams.length;
    busyStatus = 401;
    streams.at(-1)?.fail();
    await vi.advanceTimersByTimeAsync(LIVE_BACKOFF_MAX_MS);
    expect(session.getSnapshot().status).toBe('signin');
    expect(session.getSnapshot().expired).toBe(true);
    expect(streams).toHaveLength(countBeforeExpiry);
    expect(live.isConnected()).toBe(false);

    live.dispose();
  });

  it('refreshes counts on queue-only and movie-only marker changes, skips progress-only ticks within 5s, and refreshes after 5s', async () => {
    let clock = 10_000;
    const streams: FakeEventSource[] = [];
    const doc = new FakeVisibilityDocument();
    const countsCalls: string[] = [];
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      countsCalls.push(url);
      return Promise.resolve(
        jsonResponse({ running: 0, queued: 1, approvals: [], audio_questions: 0 }),
      );
    });
    const session = createSessionController({ fetchImpl: fetchMock });
    const live = createLiveController({
      session,
      createEventSource: (url) => {
        const es = new FakeEventSource(url);
        streams.push(es);
        return es;
      },
      getDocument: () => doc,
      now: () => clock,
    });
    session.enterApp();

    const markers: string[] = [];
    live.subscribe((_cards, marker) => markers.push(marker));

    // Initial empty frame triggers first counts fetch
    streams[0]?.emit('[]', '0~0');
    await vi.waitFor(() => {
      expect(countsCalls).toHaveLength(1);
    });

    // Same empty frame within 5s does not re-ask counts
    clock += 1000;
    streams[0]?.emit('[]', '0~0');
    await Promise.resolve();
    expect(countsCalls).toHaveLength(1);

    // Queue-only marker change refreshes counts immediately
    clock += 500;
    streams[0]?.emit('[]', 'abc123~0');
    await vi.waitFor(() => {
      expect(countsCalls).toHaveLength(2);
    });

    // Movie-only marker change refreshes counts immediately and propagates marker
    clock += 500;
    streams[0]?.emit('[]', 'abc123~1');
    await vi.waitFor(() => {
      expect(countsCalls).toHaveLength(3);
    });

    // Progress-only update for same run id within 5s skips counts
    streams[0]?.emit(JSON.stringify([{ id: 'r1', live: { progress: 10 } }]), 'abc123~1');
    await vi.waitFor(() => {
      expect(countsCalls).toHaveLength(4);
    });
    clock += 1000;
    streams[0]?.emit(JSON.stringify([{ id: 'r1', live: { progress: 50 } }]), 'abc123~1');
    await Promise.resolve();
    expect(countsCalls).toHaveLength(4);

    // >5s since last counts ask triggers refresh even with same run id & marker
    clock += 5001;
    streams[0]?.emit(JSON.stringify([{ id: 'r1', live: { progress: 75 } }]), 'abc123~1');
    await vi.waitFor(() => {
      expect(countsCalls).toHaveLength(5);
    });

    expect(markers).toEqual(['0~0', '0~0', 'abc123~0', 'abc123~1', 'abc123~1', 'abc123~1', 'abc123~1']);
    live.dispose();
  });

  it('closes cleanly on sign-out and rapid session changes with zero stale callbacks', async () => {
    const streams: FakeEventSource[] = [];
    const doc = new FakeVisibilityDocument();
    const countsResolvers: Array<(res: Response) => void> = [];
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          countsResolvers.push(resolve);
        }),
    );
    const session = createSessionController({ fetchImpl: fetchMock });
    const onCounts = vi.fn();
    const live = createLiveController({
      session,
      createEventSource: (url) => {
        const es = new FakeEventSource(url);
        streams.push(es);
        return es;
      },
      getDocument: () => doc,
      onCounts,
    });

    session.enterApp();
    const oldWatcher = vi.fn();
    live.subscribe(oldWatcher);
    void live.askCounts();
    void live.askCounts(); // queued follow-up

    const firstStream = streams[0];
    expect(firstStream).toBeDefined();

    // Sign out -> closes stream, clears watchers, resets state
    session.enterSignIn();
    expect(firstStream?.closed).toBe(true);
    expect(live.isConnected()).toBe(false);
    expect(live.getRuns()).toBeNull();
    expect(live.getCounts()).toBeNull();

    // Late frame on closed/old EventSource & late counts response produce zero callbacks
    firstStream?.emit(JSON.stringify([{ id: 'stale' }]), 'stale');
    countsResolvers[0]?.(
      jsonResponse({ running: 9, queued: 9, approvals: [], audio_questions: 9 }),
    );
    await Promise.resolve();
    await Promise.resolve();
    expect(oldWatcher).not.toHaveBeenCalled();
    expect(onCounts).not.toHaveBeenCalled();

    // Re-enter app opens one brand-new stream; oldWatcher is not called
    session.enterApp();
    expect(streams).toHaveLength(2);
    streams[1]?.emit(JSON.stringify([{ id: 'fresh' }]), 'fresh');
    expect(oldWatcher).not.toHaveBeenCalled();

    live.dispose();
  });

  it('tracks connected, reconnecting, and offline states and supports reconnectNow()', async () => {
    vi.useFakeTimers();
    const streams: FakeEventSource[] = [];
    const doc = new FakeVisibilityDocument();
    const win = new FakeOnlineWindow();
    const fetchCalls: string[] = [];
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      fetchCalls.push(url);
      if (url === '/api/busy') {
        return Promise.resolve(jsonResponse({ running: 0, queued: 0, approvals: [] }));
      }
      return Promise.resolve(
        jsonResponse({ running: 0, queued: 0, approvals: [], audio_questions: 0 }),
      );
    });
    const session = createSessionController({ fetchImpl: fetchMock });
    const seenStates: LiveConnectionState[] = [];

    const live = createLiveController({
      session,
      createEventSource: (url) => {
        const es = new FakeEventSource(url);
        streams.push(es);
        return es;
      },
      getDocument: () => doc,
      getWindow: () => win,
      isOnline: () => win.online,
    });

    const unsub = live.subscribeConnection((state) => {
      seenStates.push(state);
    });

    expect(live.getConnectionState()).toBe('connected');
    session.enterApp();
    expect(live.getConnectionState()).toBe('connected');

    // First error -> reconnecting
    streams[0]?.fail();
    expect(live.getConnectionState()).toBe('reconnecting');

    // Advance backoff so stream #2 opens, then second consecutive error -> offline
    await vi.advanceTimersByTimeAsync(1000);
    expect(streams).toHaveLength(2);
    streams[1]?.fail();
    expect(live.getConnectionState()).toBe('offline');

    // reconnectNow() clears backoff, sets reconnecting, probes /api/busy, reconnects SSE, and calls askCounts()
    const callsBefore = fetchCalls.length;
    live.reconnectNow();
    expect(live.getConnectionState()).toBe('reconnecting');
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchCalls.slice(callsBefore)).toContain('/api/busy');
    expect(fetchCalls.slice(callsBefore)).toContain('/api/counts');
    expect(streams).toHaveLength(3);

    // Valid message restores connected state
    streams[2]?.emit('[]', 'ok-1');
    expect(live.getConnectionState()).toBe('connected');

    // Browser offline/online events transition to offline and auto-reconnect
    win.setOnline(false);
    expect(live.getConnectionState()).toBe('offline');
    win.setOnline(true);
    expect(live.getConnectionState()).toBe('reconnecting');
    await vi.advanceTimersByTimeAsync(0);
    expect(streams).toHaveLength(4);
    streams[3]?.emit('[]', 'ok-2');
    expect(live.getConnectionState()).toBe('connected');

    expect(seenStates).toEqual([
      'reconnecting',
      'offline',
      'reconnecting',
      'connected',
      'offline',
      'reconnecting',
      'connected',
    ]);

    unsub();
    live.dispose();
  });
});
