import { describe, expect, it, vi } from 'vitest';
import { HttpError, UnauthorizedError } from './http';
import { createSessionController, type PushSubscriptionLike } from './session';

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

describe('session boundary controller', () => {
  it('routes /api/session into setup, proxy-authenticated app, and config_error sign-in states', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        jsonResponse({
          configured: false,
          logged_in: false,
          setup: { country: 'AU', timezone: 'Australia/Melbourne', downloader_mode: 'local' },
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          configured: true,
          logged_in: true,
          proxy_user: 'ryan',
          expires: null,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          configured: true,
          logged_in: false,
          config_error: true,
        }),
      );

    const session = createSessionController({ fetchImpl: fetchMock });
    expect(session.getSnapshot().status).toBe('loading');

    await session.loadSession();
    expect(session.getSnapshot().status).toBe('setup');
    expect(session.getSnapshot().session?.setup?.country).toBe('AU');

    await session.loadSession();
    expect(session.getSnapshot().status).toBe('app');
    expect(session.getSnapshot().proxyUser).toBe('ryan');
    expect(session.getSnapshot().configError).toBe(false);

    await session.loadSession();
    expect(session.getSnapshot().status).toBe('signin');
    expect(session.getSnapshot().configError).toBe(true);
    expect(session.getSnapshot().expired).toBe(false);
  });

  it('handles login failure (401 without expiry) vs login success', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(textResponse('Wrong password', 401))
      .mockResolvedValueOnce(jsonResponse({ logged_in: true }));

    const session = createSessionController({ fetchImpl: fetchMock });
    session.enterSignIn();
    const events: string[] = [];
    session.subscribe((snap) => events.push(snap.status));

    await expect(session.login('bad')).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof HttpError &&
        !(err instanceof UnauthorizedError) &&
        err.status === 401 &&
        err.message === 'Wrong password',
    );
    expect(session.getSnapshot().status).toBe('signin');
    expect(events).toEqual([]);

    await expect(session.login('good')).resolves.toBe(true);
    expect(session.getSnapshot().status).toBe('app');
    expect(events).toEqual(['app']);
  });

  it('aborts in-flight requests and transitions once on 401 expiry', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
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
    session.enterApp();
    const signalBefore = session.getSignal();
    const transitions: Array<{ status: string; expired: boolean }> = [];
    session.subscribe((snap) => transitions.push({ status: snap.status, expired: snap.expired }));

    const pendingState = session.http.request('/api/state');
    const expiredCounts = session.http.request('/api/counts');

    await expect(expiredCounts).rejects.toBeInstanceOf(UnauthorizedError);
    await expect(pendingState).rejects.toBeInstanceOf(UnauthorizedError);

    expect(signalBefore.aborted).toBe(true);
    expect(session.getSnapshot().status).toBe('signin');
    expect(session.getSnapshot().expired).toBe(true);
    expect(transitions).toEqual([{ status: 'signin', expired: true }]);

    // Redundant expiry while already on signin does not fire another transition.
    session.expire();
    expect(transitions).toHaveLength(1);
  });

  it('unsubscribes push and handles 200, 503 note, and non-503 logout failures', async () => {
    const unsubscribe = vi.fn<() => Promise<boolean>>().mockResolvedValue(true);
    const sub: PushSubscriptionLike = {
      endpoint: 'https://push.example/sub-1',
      unsubscribe,
    };

    // 1. Clean 200 sign-out
    const fetchOk = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse({ logged_in: false }));
    const sessionOk = createSessionController({
      fetchImpl: fetchOk,
      getPushSubscription: () => Promise.resolve(sub),
    });
    sessionOk.enterApp();
    const okResult = await sessionOk.signOut();
    expect(okResult).toEqual({ ok: true, note: null, stale: false });
    expect(unsubscribe).toHaveBeenCalledTimes(1);
    const logoutBody = fetchOk.mock.calls[0]?.[1]?.body;
    expect(typeof logoutBody).toBe('string');
    expect(JSON.parse(logoutBody as string)).toEqual({
      endpoint: 'https://push.example/sub-1',
    });
    expect(sessionOk.getSnapshot().status).toBe('signin');
    expect(sessionOk.getSnapshot().signInNote).toBeNull();

    // 2. 503 logout failure: still unsubscribes push and signs out with server warning note
    unsubscribe.mockClear();
    const fetch503 = vi
      .fn<typeof fetch>()
      .mockResolvedValue(textResponse('Signed out of this browser, not saved', 503));
    const session503 = createSessionController({
      fetchImpl: fetch503,
      getPushSubscription: () => Promise.resolve(sub),
    });
    session503.enterApp();
    const warnResult = await session503.signOut();
    expect(warnResult).toEqual({
      ok: true,
      note: 'Signed out of this browser, not saved',
      stale: false,
    });
    expect(unsubscribe).toHaveBeenCalledTimes(1);
    expect(session503.getSnapshot().status).toBe('signin');
    expect(session503.getSnapshot().signInNote).toBe('Signed out of this browser, not saved');

    // 3. Non-503 logout failure: stays in app and does not unsubscribe push
    unsubscribe.mockClear();
    const fetch500 = vi
      .fn<typeof fetch>()
      .mockResolvedValue(textResponse('Database unavailable', 500));
    const session500 = createSessionController({
      fetchImpl: fetch500,
      getPushSubscription: () => Promise.resolve(sub),
    });
    session500.enterApp();
    const failResult = await session500.signOut();
    expect(failResult.ok).toBe(false);
    expect(failResult.stale).toBe(false);
    if (!failResult.ok && !failResult.stale) {
      expect(failResult.error.message).toBe('Database unavailable');
    }
    expect(unsubscribe).not.toHaveBeenCalled();
    expect(session500.getSnapshot().status).toBe('app');
  });

  it('prevents stale responses from earlier generations winning during rapid session changes', async () => {
    const resolvers: Array<(res: Response) => void> = [];
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolvers.push(resolve);
        }),
    );

    const session = createSessionController({ fetchImpl: fetchMock });
    const seen: string[] = [];
    session.subscribe((snap) => seen.push(`${snap.status}:${String(snap.generation)}`));

    // Start two overlapping /api/session checks; first resolves AFTER second.
    const first = session.loadSession();
    const second = session.loadSession();

    resolvers[1]?.(jsonResponse({ configured: true, logged_in: true, proxy_user: 'new-user' }));
    await expect(second).resolves.toMatchObject({ logged_in: true, proxy_user: 'new-user' });

    resolvers[0]?.(jsonResponse({ configured: true, logged_in: false }));
    await expect(first).resolves.toBeNull();
    expect(session.getSnapshot().status).toBe('app');
    expect(session.getSnapshot().proxyUser).toBe('new-user');

    // Rapid sign-out -> immediate re-login; stale 401 from old generation must be ignored.
    const oldGen = session.getGeneration();
    session.enterSignIn();
    session.enterApp();
    const currentGen = session.getGeneration();

    session.expire(new UnauthorizedError('Stale 401'), oldGen);
    expect(session.getSnapshot().status).toBe('app');
    expect(session.getGeneration()).toBe(currentGen);

    // Stale signOut from previous session must not clobber a newer login.
    const pendingLogout = session.signOut();
    await vi.waitFor(() => {
      expect(resolvers.length).toBeGreaterThanOrEqual(3);
    });
    session.enterApp({ configured: true, logged_in: true, proxy_user: 'relogged' });
    resolvers[2]?.(jsonResponse({ logged_in: false }));
    await expect(pendingLogout).resolves.toEqual({ ok: false, stale: true });
    expect(session.getSnapshot().status).toBe('app');
    expect(session.getSnapshot().proxyUser).toBe('relogged');
    expect(seen.at(-1)).toBe(`app:${String(session.getGeneration())}`);
  });

  it('clears ds:return:title on explicit signOut but preserves it on session expiry', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(jsonResponse({ logged_in: false }));
    const session = createSessionController({ fetchImpl: fetchMock });

    sessionStorage.setItem('ds:return:title', 'Dune: Part Two');
    session.enterApp();
    session.expire(new UnauthorizedError('Sign in first'));
    expect(session.getSnapshot().status).toBe('signin');
    expect(session.getSnapshot().expired).toBe(true);
    expect(sessionStorage.getItem('ds:return:title')).toBe('Dune: Part Two');

    session.enterApp();
    const res = await session.signOut();
    expect(res).toEqual({ ok: true, note: null, stale: false });
    expect(session.getSnapshot().status).toBe('signin');
    expect(session.getSnapshot().expired).toBe(false);
    expect(sessionStorage.getItem('ds:return:title')).toBeNull();
  });
});
