import { CancelledError } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  UnauthorizedError,
  createSessionController,
  type DocumentVisibilityLike,
  type EventSourceLike,
  type EventSourceMessageLike,
} from '../api/index';
import { createQueryBridge } from './bridge';
import { SESSION_IDENTITY_KEY, deriveSessionIdentity, type StorageLike } from './drafts';
import { queryKeys, type RunHistoryRow } from './keys';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function textResponse(body: string, status: number): Response {
  return new Response(body, {
    status,
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}

function urlOf(input: RequestInfo | URL): string {
  return typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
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

  emit(data: unknown, lastEventId = ''): void {
    this.onmessage?.({
      data: typeof data === 'string' ? data : JSON.stringify(data),
      lastEventId,
    });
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

class MemoryStorage implements StorageLike {
  private readonly map = new Map<string, string>();

  get length(): number {
    return this.map.size;
  }

  key(index: number): string | null {
    return [...this.map.keys()][index] ?? null;
  }

  getItem(key: string): string | null {
    return this.map.get(key) ?? null;
  }

  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }

  removeItem(key: string): void {
    this.map.delete(key);
  }
}

describe('session-scoped QueryClient bridge', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('deduplicates overlapping reads and still revalidates on subsequent visits (staleTime 0)', async () => {
    let resolveFirst!: (res: Response) => void;
    let movieCalls = 0;
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = urlOf(input);
      if (url === '/api/movies') {
        movieCalls += 1;
        if (movieCalls === 1) {
          return new Promise<Response>((resolve) => {
            resolveFirst = resolve;
          });
        }
        return Promise.resolve(
          jsonResponse({ radarr: true, movies: [{ tmdbId: 1, title: 'Updated' }] }),
        );
      }
      return Promise.resolve(jsonResponse({}));
    });

    const session = createSessionController({ fetchImpl: fetchMock });
    const bridge = createQueryBridge({
      session,
      createEventSource: (u) => new FakeEventSource(u),
      getDocument: () => new FakeVisibilityDocument(),
      getStorage: () => new MemoryStorage(),
    });
    session.enterApp();

    // Two overlapping consumers share one in-flight HTTP request.
    const p1 = bridge.fetchShared<{ movies: Array<{ title: string }> }>('/api/movies');
    const p2 = bridge.fetchShared<{ movies: Array<{ title: string }> }>('/api/movies');
    expect(movieCalls).toBe(1);

    resolveFirst(jsonResponse({ radarr: true, movies: [{ tmdbId: 1, title: 'Initial' }] }));
    const [r1, r2] = await Promise.all([p1, p2]);
    expect(r1.movies[0]?.title).toBe('Initial');
    expect(r2.movies[0]?.title).toBe('Initial');

    // Immediate next route visit revalidates externally edited data because staleTime is 0.
    const r3 = await bridge.fetchShared<{ movies: Array<{ title: string }> }>('/api/movies');
    expect(movieCalls).toBe(2);
    expect(r3.movies[0]?.title).toBe('Updated');

    bridge.dispose();
  });

  it('prevents older in-flight /api/state responses from overwriting newer saves or signIns updates', async () => {
    let resolveHeldState!: (res: Response) => void;
    let stateCalls = 0;

    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input, init) => {
      const url = urlOf(input);
      if (url === '/api/state') {
        stateCalls += 1;
        if (stateCalls === 1) {
          return Promise.resolve(
            jsonResponse({
              config: { versions: { settings: 'v1' }, settings: { sonarr_downloads: '/old' } },
              authentication: { ATVP: { needs_user_action: true } },
              series: [{ tvdbId: 1 }, { tvdbId: 2 }],
            }),
          );
        }
        if (stateCalls === 2) {
          return new Promise<Response>((resolve) => {
            resolveHeldState = resolve;
          });
        }
        return Promise.resolve(
          jsonResponse({
            config: { versions: { settings: 'v3' }, settings: { sonarr_downloads: '/external' } },
            authentication: { ATVP: { needs_user_action: false } },
            series: [{ tvdbId: 1 }],
          }),
        );
      }
      if (url === '/api/ui/config' && init?.method === 'PUT') {
        return Promise.resolve(
          jsonResponse({
            versions: { settings: 'v2' },
            settings: { sonarr_downloads: '/saved-newer' },
          }),
        );
      }
      return Promise.resolve(jsonResponse({}));
    });

    const session = createSessionController({ fetchImpl: fetchMock });
    const bridge = createQueryBridge({
      session,
      createEventSource: (u) => new FakeEventSource(u),
      getDocument: () => new FakeVisibilityDocument(),
      getStorage: () => new MemoryStorage(),
    });
    session.enterApp();

    const initial = await bridge.fetchState();
    expect(initial?.config?.settings?.['sonarr_downloads']).toBe('/old');

    // Start refresh #2 and hold it in flight.
    const heldRefresh = bridge.fetchState();

    // While refresh #2 is in flight, both a config save AND a fresh signIns() update happen.
    await bridge.saveConfig(
      initial?.config ?? { versions: {} },
      'settings',
      { sonarr_downloads: '/saved-newer' },
    );
    bridge.updateSignIns({ ATVP: { needs_user_action: false } });

    // Now the older refresh #2 arrives with stale config AND stale authentication.
    resolveHeldState(
      jsonResponse({
        config: { versions: { settings: 'v1' }, settings: { sonarr_downloads: '/stale-server' } },
        authentication: { ATVP: { needs_user_action: true } },
        series: [{ tvdbId: 1 }],
      }),
    );

    const afterHeld = await heldRefresh;
    expect(afterHeld?.series).toHaveLength(1);
    expect(afterHeld?.config?.settings?.['sonarr_downloads']).toBe('/saved-newer');
    expect(afterHeld?.authentication?.['ATVP']?.['needs_user_action']).toBe(false);
    expect(bridge.queryClient.getQueryData(queryKeys.state)).toEqual(afterHeld);

    // Subsequent refresh #3 started AFTER the save picks up external edits.
    const fresh = await bridge.fetchState();
    expect(fresh?.config?.settings?.['sonarr_downloads']).toBe('/external');

    bridge.dispose();
  });

  it('cancels in-flight work on 401 and clears ds:* storage strictly AFTER unmount cleanup runs', async () => {
    const storage = new MemoryStorage();
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input, init) => {
      const url = urlOf(input);
      if (url === '/api/counts') {
        return Promise.resolve(textResponse('Sign in first', 401));
      }
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener(
          'abort',
          () => {
            const reason: unknown = init.signal?.reason;
            reject(reason instanceof Error ? reason : new DOMException('Aborted', 'AbortError'));
          },
          { once: true },
        );
      });
    });

    const session = createSessionController({ fetchImpl: fetchMock });
    const bridge = createQueryBridge({
      session,
      createEventSource: (u) => new FakeEventSource(u),
      getDocument: () => new FakeVisibilityDocument(),
      getStorage: () => storage,
    });
    session.enterApp({
      configured: true,
      logged_in: true,
      expires: 1800000000,
      password_changed: 1700000000,
    });

    // Seed caches, Setup draft, module reset hook, and persisted Series filter.
    bridge.queryClient.setQueryData(queryKeys.runs.list, [{ id: 'old-run' }]);
    bridge.drafts.setSetupDraft(900001, { service: 'ATVP', title: 'Draft Title' });
    let downloadsCleared = false;
    bridge.registerResetHook(() => {
      downloadsCleared = true;
    });
    storage.setItem('ds:series:state', JSON.stringify({ filter: 'miss' }));
    storage.setItem('other:key', 'keep');

    const events: string[] = [];
    session.subscribe((snap) => {
      if (snap.status === 'signin') {
        void bridge.resetSession({
          beforeClearStorage: () => {
            events.push('unmount');
            // Simulate series.js leave() rewriting ds:series:state during unmount!
            storage.setItem('ds:series:state', JSON.stringify({ filter: 'rewritten-on-leave' }));
          },
        });
        events.push('post-reset');
      }
    });

    const pendingState = bridge.fetchState();
    const failingCounts = bridge.fetchCounts();

    const [countsResult, stateResult] = await Promise.allSettled([failingCounts, pendingState]);
    expect(countsResult.status).toBe('rejected');
    expect(stateResult.status).toBe('rejected');
    if (countsResult.status === 'rejected') {
      expect(
        countsResult.reason instanceof UnauthorizedError ||
          countsResult.reason instanceof CancelledError,
      ).toBe(true);
    }
    if (stateResult.status === 'rejected') {
      expect(
        stateResult.reason instanceof UnauthorizedError ||
          stateResult.reason instanceof CancelledError,
      ).toBe(true);
    }
    expect(bridge.queryClient.isFetching()).toBe(0);

    expect(events).toEqual(['unmount', 'post-reset']);
    expect(downloadsCleared).toBe(true);
    expect(bridge.queryClient.getQueryData(queryKeys.runs.list)).toBeUndefined();
    expect(bridge.drafts.getSetupDraft(900001)).toBeNull();
    // Critical ordering assertion: ds:series:state written inside unmount MUST be gone!
    expect(storage.getItem('ds:series:state')).toBeNull();
    expect(storage.getItem(SESSION_IDENTITY_KEY)).toBeNull();
    expect(storage.getItem('other:key')).toBe('keep');

    bridge.dispose();
  });

  it('excludes sign-in exclusive paths from speculative reads and SSE reconnect probes during active sign-in', async () => {
    vi.useFakeTimers();
    const streams: FakeEventSource[] = [];
    const requestedUrls: string[] = [];

    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = urlOf(input);
      requestedUrls.push(url);
      if (url === '/api/counts') {
        return Promise.resolve(
          jsonResponse({ running: 0, queued: 0, approvals: [], audio_questions: 0 }),
        );
      }
      return Promise.resolve(jsonResponse({ running: 0, queued: 0, approvals: [] }));
    });

    const session = createSessionController({ fetchImpl: fetchMock });
    const bridge = createQueryBridge({
      session,
      createEventSource: (u) => {
        const es = new FakeEventSource(u);
        streams.push(es);
        return es;
      },
      getDocument: () => new FakeVisibilityDocument(),
      getStorage: () => new MemoryStorage(),
    });
    session.enterApp();

    const release = bridge.signInLock.begin('ATVP');

    // Speculative reads & prefetches must skip all 3 exclusive endpoints.
    await bridge.prefetchSpeculative('/api/busy');
    await bridge.prefetchSpeculative('/api/status?auth=1');
    await bridge.prefetchSpeculative('/api/status?full=1');
    const skipped = await bridge.fetchShared('/api/busy', { speculative: true });
    expect(skipped).toBeUndefined();

    // SSE reconnect error probe must probe /api/counts, NOT /api/busy, while sign-in lock is held.
    streams[0]?.fail();
    await vi.advanceTimersByTimeAsync(1000);
    expect(requestedUrls).not.toContain('/api/busy');
    expect(requestedUrls).not.toContain('/api/status?auth=1');
    expect(requestedUrls).not.toContain('/api/status?full=1');
    expect(requestedUrls).toContain('/api/counts');

    // Releasing the lock restores speculative reads and normal /api/busy reconnect probe.
    release();
    await bridge.prefetchSpeculative('/api/status?auth=1');
    expect(requestedUrls).toContain('/api/status?auth=1');

    bridge.dispose();
  });

  it('patches individual run rows on SSE progress and invalidates only affected keys on terminal changes', () => {
    const streams: FakeEventSource[] = [];
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      jsonResponse({ running: 1, queued: 0, approvals: [], audio_questions: 0 }),
    );
    const session = createSessionController({ fetchImpl: fetchMock });
    const bridge = createQueryBridge({
      session,
      createEventSource: (u) => {
        const es = new FakeEventSource(u);
        streams.push(es);
        return es;
      },
      getDocument: () => new FakeVisibilityDocument(),
      getStorage: () => new MemoryStorage(),
    });
    session.enterApp();

    const untouchedRow: RunHistoryRow = { id: 'run-history-old', outcome: 'downloaded' };
    const activeRow: RunHistoryRow = {
      id: 'run-1',
      tvdbId: 900001,
      episodeId: 1001,
      live: { progress: 10 },
    };
    bridge.queryClient.setQueryData(queryKeys.runs.list, [activeRow, untouchedRow]);
    bridge.queryClient.setQueryData(queryKeys.state, { series: [] });
    bridge.queryClient.setQueryData(queryKeys.movies, { radarr: true, movies: [] });
    bridge.queryClient.setQueryData(queryKeys.inbox, { items: [] });
    bridge.queryClient.setQueryData(queryKeys.services.status('auth'), { downloader: { ok: true } });

    const invalidateSpy = vi.spyOn(bridge.queryClient, 'invalidateQueries');

    // Initial SSE snapshot sets baseline without broad invalidation.
    streams[0]?.emit([{ id: 'run-1', tvdbId: 900001, episodeId: 1001, live: { progress: 25 } }], '1~0');
    expect(invalidateSpy).not.toHaveBeenCalled();

    // Progress-only SSE tick patches matching run row in-place, keeps untouched row reference,
    // and invalidates ZERO queries.
    streams[0]?.emit([{ id: 'run-1', tvdbId: 900001, episodeId: 1001, live: { progress: 65 } }], '1~0');
    expect(invalidateSpy).not.toHaveBeenCalled();
    const updatedRuns = bridge.queryClient.getQueryData<RunHistoryRow[]>(queryKeys.runs.list);
    expect(updatedRuns?.[0]?.['live']).toEqual({ progress: 65 });
    expect(updatedRuns?.[1]).toBe(untouchedRow);

    // Terminal run end (run-1 finishes) invalidates only run/counts/leftovers/inbox/busy, NOT state/movies/services.
    streams[0]?.emit([], '1~0');
    const invalidatedKeysAfterEnd = invalidateSpy.mock.calls.map(
      (call) => (call[0] as { queryKey?: unknown }).queryKey,
    );
    expect(invalidatedKeysAfterEnd).toContainEqual(queryKeys.runs.list);
    expect(invalidatedKeysAfterEnd).toContainEqual(queryKeys.runs.live);
    expect(invalidatedKeysAfterEnd).toContainEqual(queryKeys.counts);
    expect(invalidatedKeysAfterEnd).toContainEqual(queryKeys.leftovers);
    expect(invalidatedKeysAfterEnd).toContainEqual(queryKeys.inbox);
    expect(invalidatedKeysAfterEnd).not.toContainEqual(queryKeys.state);
    expect(invalidatedKeysAfterEnd).not.toContainEqual(queryKeys.movies);
    expect(invalidatedKeysAfterEnd).not.toContainEqual(queryKeys.services.status('auth'));

    // Movie ended marker change (queue suffix 1~0 -> 1~1) invalidates movies without touching state/services.
    invalidateSpy.mockClear();
    streams[0]?.emit([], '1~1');
    const invalidatedKeysAfterMovie = invalidateSpy.mock.calls.map(
      (call) => (call[0] as { queryKey?: unknown }).queryKey,
    );
    expect(invalidatedKeysAfterMovie).toContainEqual(queryKeys.movies);
    expect(invalidatedKeysAfterMovie).not.toContainEqual(queryKeys.state);
    expect(invalidatedKeysAfterMovie).not.toContainEqual(queryKeys.services.status('auth'));

    bridge.dispose();
  });

  it('detects proxy_user change on visibility resume and resets session caches and storage', async () => {
    const doc = new FakeVisibilityDocument();
    const storage = new MemoryStorage();
    let activeProxyUser = 'alice';

    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = urlOf(input);
      if (url === '/api/session') {
        return Promise.resolve(
          jsonResponse({
            configured: true,
            logged_in: true,
            proxy_user: activeProxyUser,
            expires: null,
            password_changed: 1700000000,
          }),
        );
      }
      return Promise.resolve(
        jsonResponse({ running: 0, queued: 0, approvals: [], audio_questions: 0 }),
      );
    });

    const session = createSessionController({ fetchImpl: fetchMock });
    const bridge = createQueryBridge({
      session,
      createEventSource: (u) => new FakeEventSource(u),
      getDocument: () => doc,
      getStorage: () => storage,
    });

    await session.loadSession();
    bridge.verifySessionStorage(session.getSnapshot().session);
    const aliceGen = session.getGeneration();
    storage.setItem('ds:series:state', JSON.stringify({ filter: 'miss' }));
    bridge.queryClient.setQueryData(queryKeys.runs.list, [{ id: 'alice-run' }]);

    let resets = 0;
    session.subscribe((snap) => {
      if (snap.status === 'app' && snap.generation !== aliceGen) {
        resets += 1;
        void bridge.resetSession({ nextSession: snap.session });
      }
    });

    const sessionCalls = () =>
      fetchMock.mock.calls.filter(([input]) => urlOf(input) === '/api/session').length;

    // Visibility resume with same proxy_user preserves everything.
    expect(sessionCalls()).toBe(1);
    doc.setHidden(true);
    doc.setHidden(false);
    await vi.waitFor(() => {
      expect(sessionCalls()).toBe(2);
    });
    expect(session.getGeneration()).toBe(aliceGen);
    expect(resets).toBe(0);
    expect(storage.getItem('ds:series:state')).toContain('"filter":"miss"');

    // Visibility resume after proxy_user switches to bob triggers full session reset.
    activeProxyUser = 'bob';
    doc.setHidden(true);
    doc.setHidden(false);
    await vi.waitFor(() => {
      expect(session.getSnapshot().proxyUser).toBe('bob');
    });
    expect(sessionCalls()).toBe(3);
    expect(session.getGeneration()).toBeGreaterThan(aliceGen);
    expect(resets).toBe(1);
    expect(bridge.queryClient.getQueryData(queryKeys.runs.list)).toBeUndefined();
    expect(storage.getItem('ds:series:state')).toBeNull();
    expect(storage.getItem(SESSION_IDENTITY_KEY)).toBe(
      deriveSessionIdentity(session.getSnapshot().session),
    );

    bridge.dispose();
  });
});
