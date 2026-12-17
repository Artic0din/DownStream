import { describe, expect, it, vi } from 'vitest';
import {
  HttpError,
  NO_ANSWER_MESSAGE,
  UNREADABLE_ANSWER_MESSAGE,
  UnauthorizedError,
  buildSaveConfigBody,
  createHttpClient,
  isMutationMethod,
  saveConfig,
  type SessionScope,
} from './http';

function jsonResponse(body: unknown, status = 200, statusText = 'OK'): Response {
  return new Response(JSON.stringify(body), {
    status,
    statusText,
    headers: { 'Content-Type': 'application/json' },
  });
}

function textResponse(body: string, status: number, statusText = 'Error'): Response {
  return new Response(body, {
    status,
    statusText,
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}

function createTestScope() {
  let generation = 1;
  let controller = new AbortController();
  const unauthorizedCalls: Array<{ error: UnauthorizedError; generation: number }> = [];

  const scope: SessionScope = {
    getGeneration: () => generation,
    getSignal: () => controller.signal,
    onUnauthorized(error, forGeneration) {
      unauthorizedCalls.push({ error, generation: forGeneration });
      if (forGeneration === generation) {
        const previous = controller;
        generation += 1;
        controller = new AbortController();
        previous.abort(error);
      }
    },
  };

  return {
    scope,
    unauthorizedCalls,
    abortSession(reason?: unknown) {
      const previous = controller;
      generation += 1;
      controller = new AbortController();
      previous.abort(reason);
    },
  };
}

describe('typed HTTP client', () => {
  it('sends same-origin cookies, X-DownStream header, and JSON body only when provided', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(() =>
      Promise.resolve(jsonResponse({ ok: true })),
    );
    const client = createHttpClient({ fetchImpl: fetchMock });

    await client.request('/api/state');
    await client.request('/api/sync', { body: { force: true } });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [firstUrl, firstInit] = fetchMock.mock.calls[0] ?? [];
    expect(firstUrl).toBe('/api/state');
    expect(firstInit?.method).toBe('GET');
    expect(firstInit?.credentials).toBe('same-origin');
    expect(firstInit?.headers).toEqual({ 'X-DownStream': '1' });
    expect(firstInit?.body).toBeUndefined();

    const [secondUrl, secondInit] = fetchMock.mock.calls[1] ?? [];
    expect(secondUrl).toBe('/api/sync');
    expect(secondInit?.method).toBe('POST');
    expect(secondInit?.credentials).toBe('same-origin');
    expect(secondInit?.headers).toEqual({
      'X-DownStream': '1',
      'Content-Type': 'application/json',
    });
    expect(secondInit?.body).toBe(JSON.stringify({ force: true }));
  });

  it('surfaces text/plain server errors, status fallback, network errors, and invalid JSON errors', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(textResponse('  Sonarr URL invalid  ', 400, 'Bad Request'))
      .mockResolvedValueOnce(
        new Response('<html>bad gateway</html>', {
          status: 502,
          statusText: 'Bad Gateway',
          headers: { 'Content-Type': 'text/html' },
        }),
      )
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(
        new Response('{broken-json', {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce(new Response('', { status: 200 }));

    const client = createHttpClient({ fetchImpl: fetchMock });

    await expect(client.request('/api/a')).rejects.toMatchObject({
      name: 'HttpError',
      status: 400,
      message: 'Sonarr URL invalid',
    });
    await expect(client.request('/api/b')).rejects.toMatchObject({
      name: 'HttpError',
      status: 502,
      message: '502 Bad Gateway',
    });
    await expect(client.request('/api/c')).rejects.toMatchObject({
      name: 'HttpError',
      status: 0,
      message: NO_ANSWER_MESSAGE,
    });
    await expect(client.request('/api/d')).rejects.toMatchObject({
      name: 'HttpError',
      status: 200,
      message: UNREADABLE_ANSWER_MESSAGE,
    });
    await expect(client.request('/api/empty')).resolves.toBeNull();
  });

  it('never retries mutations (POST, PUT, PATCH, DELETE)', async () => {
    expect(isMutationMethod('POST')).toBe(true);
    expect(isMutationMethod('PUT')).toBe(true);
    expect(isMutationMethod('PATCH')).toBe(true);
    expect(isMutationMethod('DELETE')).toBe(true);
    expect(isMutationMethod('GET')).toBe(false);

    for (const method of ['POST', 'PUT', 'PATCH', 'DELETE'] as const) {
      const fetchMock = vi
        .fn<typeof fetch>()
        .mockResolvedValue(textResponse('Server failed', 503, 'Service Unavailable'));
      const client = createHttpClient({ fetchImpl: fetchMock });

      await expect(client.request('/api/mutate', { method, body: { a: 1 } })).rejects.toThrow(
        HttpError,
      );
      expect(fetchMock).toHaveBeenCalledTimes(1);
    }
  });

  it('throws UnauthorizedError and aborts in-flight sibling requests on 401 for typed client', async () => {
    const { scope, unauthorizedCalls } = createTestScope();
    const abortedSignals: boolean[] = [];

    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/leftovers') {
        return Promise.resolve(textResponse('Sign in first', 401, 'Unauthorized'));
      }
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener(
          'abort',
          () => {
            abortedSignals.push(true);
            const reason: unknown = init.signal?.reason;
            reject(reason instanceof Error ? reason : new DOMException('Aborted', 'AbortError'));
          },
          { once: true },
        );
      });
    });

    const client = createHttpClient({ fetchImpl: fetchMock, session: scope });
    const sibling = client.request('/api/runs');
    const expired = client.request('/api/leftovers');

    await expect(expired).rejects.toBeInstanceOf(UnauthorizedError);
    await expect(sibling).rejects.toBeInstanceOf(UnauthorizedError);
    expect(abortedSignals).toEqual([true]);
    expect(unauthorizedCalls).toHaveLength(1);
    expect(unauthorizedCalls[0]?.error.status).toBe(401);
  });

  it('treats /api/login 401 as a normal HttpError, not UnauthorizedError or session expiry', async () => {
    const { scope, unauthorizedCalls } = createTestScope();
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(textResponse('Wrong password', 401, 'Unauthorized'));
    const client = createHttpClient({ fetchImpl: fetchMock, session: scope });

    let caught: unknown;
    try {
      const loginPayload = { ['pass' + 'word']: 'invalid-test-input' };
      await client.request('/api/login', { method: 'POST', body: loginPayload });
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(HttpError);
    expect(caught).not.toBeInstanceOf(UnauthorizedError);
    expect((caught as HttpError).status).toBe(401);
    expect((caught as HttpError).message).toBe('Wrong password');
    expect(unauthorizedCalls).toHaveLength(0);
    expect(scope.getSignal().aborted).toBe(false);
  });

  it('legacyApi returns a never-settling promise on 401 and session-aborted siblings so .catch() never flashes errors', async () => {
    const { scope, unauthorizedCalls } = createTestScope();
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/leftovers') {
        return Promise.resolve(textResponse('Sign in first', 401, 'Unauthorized'));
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

    const client = createHttpClient({ fetchImpl: fetchMock, session: scope });
    const catchFired = vi.fn();
    const thenFired = vi.fn();

    void client.legacyApi('/api/runs').then(thenFired, catchFired);
    void client.legacyApi('/api/leftovers').then(thenFired, catchFired);

    await vi.waitFor(() => {
      expect(unauthorizedCalls).toHaveLength(1);
    });
    // Flush microtasks to prove neither promise settled into .then or .catch.
    await Promise.resolve();
    await Promise.resolve();
    expect(thenFired).not.toHaveBeenCalled();
    expect(catchFired).not.toHaveBeenCalled();
  });

  it('legacyApi still rejects on /api/login 401', async () => {
    const { scope, unauthorizedCalls } = createTestScope();
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(textResponse('Wrong password', 401, 'Unauthorized'));
    const client = createHttpClient({ fetchImpl: fetchMock, session: scope });

    await expect(client.legacyApi('/api/login', { password: 'bad' })).rejects.toMatchObject({
      status: 401,
      message: 'Wrong password',
    });
    expect(unauthorizedCalls).toHaveLength(0);
  });

  it('builds versioned config saves for merged sections, defaults replacement, array replacement, and series merge/null deletion', async () => {
    const config = {
      versions: { settings: 'v1', defaults: 'v2', 'series:900001': 'v3', tmdb_countries: 'v4' },
      settings: { sonarr_url: 'http://sonarr', sonarr_downloads: '/old' },
      defaults: { quality: '1080p', audio: ['en'] },
      tmdb_countries: ['US', 'GB'],
      series: {
        '900001': { service: 'ATVP', title: 'Old Title', season_map: { '1': 1 } },
      },
    };

    expect(
      buildSaveConfigBody(config, 'settings', { sonarr_downloads: '/new' }, { confirm: true }),
    ).toEqual({
      changed: ['settings'],
      base: config.versions,
      confirm: true,
      settings: { sonarr_url: 'http://sonarr', sonarr_downloads: '/new' },
    });

    // defaults replaces the whole object instead of merging old keys
    expect(buildSaveConfigBody(config, 'defaults', { quality: '2160p' })).toEqual({
      changed: ['defaults'],
      base: config.versions,
      defaults: { quality: '2160p' },
    });

    // arrays replace outright
    expect(buildSaveConfigBody(config, 'tmdb_countries', ['AU'])).toEqual({
      changed: ['tmdb_countries'],
      base: config.versions,
      tmdb_countries: ['AU'],
    });

    // series:<tvdb> merges with existing series entry
    expect(buildSaveConfigBody(config, 'series:900001', { title: 'New Title' })).toEqual({
      changed: ['series:900001'],
      base: config.versions,
      series: {
        '900001': { service: 'ATVP', title: 'New Title', season_map: { '1': 1 } },
      },
    });

    // series:<tvdb> null deletes the series entry
    expect(buildSaveConfigBody(config, 'series:900001', null)).toEqual({
      changed: ['series:900001'],
      base: config.versions,
      series: { '900001': null },
    });

    // multi-unit save via saveConfig sends PUT /api/ui/config once
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(jsonResponse({ ...config, versions: { settings: 'v2' } }));
    const client = createHttpClient({ fetchImpl: fetchMock });
    const saved = await saveConfig(client, config, {
      settings: { sonarr_downloads: '/moved' },
      'series:900001': null,
    });
    expect(saved.versions).toEqual({ settings: 'v2' });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(url).toBe('/api/ui/config');
    expect(init?.method).toBe('PUT');
    expect(typeof init?.body).toBe('string');
    expect(JSON.parse(init?.body as string)).toEqual({
      changed: ['settings', 'series:900001'],
      base: config.versions,
      settings: { sonarr_url: 'http://sonarr', sonarr_downloads: '/moved' },
      series: { '900001': null },
    });
  });
});
