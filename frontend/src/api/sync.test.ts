import { afterEach, describe, expect, it, vi } from 'vitest';
import { createSessionController } from './session';
import { SYNCED_BADGE_MS, SYNC_POLL_INTERVAL_MS, createSyncController } from './sync';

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

describe('sync polling controller', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('polls every 3s while syncing and shows Synced badge for 2s when finished', async () => {
    vi.useFakeTimers();
    let running = true;
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/sync') {
        return Promise.resolve(jsonResponse({ running: true }));
      }
      return Promise.resolve(jsonResponse({ running, updated: null }));
    });

    const session = createSessionController({ fetchImpl: fetchMock });
    const announced: string[] = [];
    const sync = createSyncController({
      session,
      onAnnounce: (msg) => announced.push(msg),
    });
    session.enterApp();

    await sync.triggerSync();
    expect(sync.isSyncing()).toBe(true);
    expect(sync.getState()).toEqual({ syncing: true, synced: false, err: '' });
    expect(announced).toEqual(['Syncing']);

    // Duplicate trigger while syncing is a no-op
    await sync.triggerSync();
    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/sync')).toHaveLength(1);

    // Finish on next 3s poll
    running = false;
    await vi.advanceTimersByTimeAsync(SYNC_POLL_INTERVAL_MS);
    expect(sync.isSyncing()).toBe(false);
    expect(sync.getState()).toEqual({ syncing: false, synced: true, err: '' });
    expect(announced).toEqual(['Syncing', 'Synced']);

    // Synced badge clears after 2s
    await vi.advanceTimersByTimeAsync(SYNCED_BADGE_MS);
    expect(sync.getState()).toEqual({ syncing: false, synced: false, err: '' });

    sync.dispose();
  });

  it('treats 409 as running, suppresses lost-answer error when /api/log is running, and suppresses stale errors after route turn changes', async () => {
    let currentTurn = 1;
    const fetchMock = vi
      .fn<typeof fetch>()
      // 1. 409 conflict on /api/sync + running: true on /api/log
      .mockResolvedValueOnce(textResponse('A sync is already running', 409))
      .mockResolvedValueOnce(jsonResponse({ running: true, updated: null }))
      // 2. Finish sync
      .mockResolvedValueOnce(jsonResponse({ running: false, updated: null }))
      // 3. Lost answer on /api/sync + running: true on /api/log -> no error
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(jsonResponse({ running: true, updated: null }))
      // 4. Finish sync
      .mockResolvedValueOnce(jsonResponse({ running: false, updated: null }))
      // 5. Refused 502 after navigating away (turn changed) -> no error, no Synced
      .mockImplementationOnce(() => {
        currentTurn = 2;
        return Promise.resolve(textResponse('Sonarr did not answer', 502));
      })
      .mockResolvedValueOnce(jsonResponse({ running: false, updated: null }));

    const session = createSessionController({ fetchImpl: fetchMock });
    const announced: string[] = [];
    const sync = createSyncController({
      session,
      getTurn: () => currentTurn,
      onAnnounce: (msg) => announced.push(msg),
    });
    session.enterApp();

    await sync.triggerSync();
    expect(sync.isSyncing()).toBe(true);
    expect(sync.getError()).toBe('');

    await sync.checkSync();
    expect(sync.isSyncing()).toBe(false);

    // Lost answer but server is running
    await sync.triggerSync();
    expect(sync.isSyncing()).toBe(true);
    expect(sync.getError()).toBe('');

    await sync.checkSync();
    expect(sync.isSyncing()).toBe(false);

    // Refused after turn changed
    announced.length = 0;
    await sync.triggerSync();
    expect(sync.isSyncing()).toBe(false);
    expect(sync.getError()).toBe('');
    expect(announced).toEqual([]);

    sync.dispose();
  });

  it('resets state and stops polling cleanly on sign-out', async () => {
    vi.useFakeTimers();
    const logResolvers: Array<(res: Response) => void> = [];
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/sync') {
        return Promise.resolve(jsonResponse({ running: true }));
      }
      return new Promise<Response>((resolve) => {
        logResolvers.push(resolve);
      });
    });

    const session = createSessionController({ fetchImpl: fetchMock });
    const listener = vi.fn();
    const sync = createSyncController({ session });
    sync.onSync(listener);
    session.enterApp();

    const triggerPromise = sync.triggerSync();
    await vi.waitFor(() => {
      expect(logResolvers).toHaveLength(1);
    });
    logResolvers[0]?.(jsonResponse({ running: true, updated: null }));
    await triggerPromise;
    expect(sync.isSyncing()).toBe(true);

    // Sign out resets state and stops 3s polling
    listener.mockClear();
    session.enterSignIn();
    expect(sync.isSyncing()).toBe(false);
    expect(sync.getState()).toEqual({ syncing: false, synced: false, err: '' });

    const callsAfterSignOut = fetchMock.mock.calls.length;
    await vi.advanceTimersByTimeAsync(SYNC_POLL_INTERVAL_MS * 3);
    expect(fetchMock.mock.calls.length).toBe(callsAfterSignOut);
    expect(listener).not.toHaveBeenCalled();

    sync.dispose();
  });

  it('notifies subscribers when clearError clears a sync error', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(textResponse('Sonarr did not answer', 502))
      .mockResolvedValueOnce(jsonResponse({ running: false, updated: null }));

    const session = createSessionController({ fetchImpl: fetchMock });
    const listener = vi.fn();
    const sync = createSyncController({ session });
    sync.onSync(listener);
    session.enterApp();

    await sync.triggerSync();
    expect(sync.getError()).toContain('Sonarr did not answer');

    listener.mockClear();
    sync.clearError();
    expect(sync.getError()).toBe('');
    expect(listener).toHaveBeenCalledWith({ syncing: false, synced: false, err: '' });

    // Clearing again when no error exists is a no-op
    listener.mockClear();
    sync.clearError();
    expect(listener).not.toHaveBeenCalled();

    sync.dispose();
  });
});
