import { describe, expect, it, vi } from 'vitest';
import {
  ROUTER_PRELOAD_STALE_TIME_MS,
  createAppQueryClient,
  createSignInLock,
  isSignInExclusivePath,
  speculativePrefetch,
} from './client';
import { matchSharedQueryPath, queryKeys } from './keys';

describe('query client, keys, and active sign-in lock', () => {
  it('configures staleTime 0 and refetchOnMount always with retry disabled', () => {
    const client = createAppQueryClient();
    const defaults = client.getDefaultOptions();
    expect(defaults.queries?.staleTime).toBe(0);
    expect(defaults.queries?.refetchOnMount).toBe('always');
    expect(defaults.queries?.retry).toBe(false);
    expect(defaults.mutations?.retry).toBe(false);
    expect(ROUTER_PRELOAD_STALE_TIME_MS).toBeGreaterThan(0);
  });

  it('identifies sign-in exclusive endpoints accurately', () => {
    expect(isSignInExclusivePath('/api/busy')).toBe(true);
    expect(isSignInExclusivePath('/api/status?auth=1')).toBe(true);
    expect(isSignInExclusivePath('/api/status?full=1')).toBe(true);
    expect(isSignInExclusivePath('/api/status?foo=bar&auth=1')).toBe(true);
    expect(isSignInExclusivePath('http://localhost:8788/api/status?full=1')).toBe(true);

    expect(isSignInExclusivePath('/api/status')).toBe(false);
    expect(isSignInExclusivePath('/api/status?auth=0')).toBe(false);
    expect(isSignInExclusivePath('/api/counts')).toBe(false);
    expect(isSignInExclusivePath('/api/state')).toBe(false);
    expect(isSignInExclusivePath('/api/runs')).toBe(false);
  });

  it('blocks speculative prefetches on sign-in exclusive paths while active sign-in lock is held', async () => {
    const client = createAppQueryClient();
    const lock = createSignInLock();
    const exclusiveFn = vi.fn<() => Promise<{ ok: boolean }>>().mockResolvedValue({ ok: true });
    const safeFn = vi.fn<() => Promise<{ running: number }>>().mockResolvedValue({ running: 1 });

    expect(lock.isActive()).toBe(false);
    expect(lock.canSpeculativelyRead('/api/busy')).toBe(true);

    const releaseFirst = lock.begin('ATVP');
    const releaseSecond = lock.begin('DSNP');
    expect(lock.isActive()).toBe(true);

    // Speculative prefetches for all three exclusive paths must be skipped with zero fetches.
    await speculativePrefetch(client, lock, '/api/busy', {
      queryKey: queryKeys.busy,
      queryFn: exclusiveFn,
    });
    await speculativePrefetch(client, lock, '/api/status?auth=1', {
      queryKey: queryKeys.services.status('auth'),
      queryFn: exclusiveFn,
    });
    await speculativePrefetch(client, lock, '/api/status?full=1', {
      queryKey: queryKeys.services.status('full'),
      queryFn: exclusiveFn,
    });
    expect(exclusiveFn).not.toHaveBeenCalled();

    // Non-exclusive paths still prefetch normally.
    await speculativePrefetch(client, lock, '/api/counts', {
      queryKey: queryKeys.counts,
      queryFn: safeFn,
    });
    expect(safeFn).toHaveBeenCalledTimes(1);

    // Releasing only one nested owner keeps lock held.
    releaseFirst();
    releaseFirst(); // idempotent
    expect(lock.isActive()).toBe(true);
    expect(lock.canSpeculativelyRead('/api/busy')).toBe(false);

    // Releasing final owner unlocks speculative reads.
    releaseSecond();
    expect(lock.isActive()).toBe(false);
    expect(lock.canSpeculativelyRead('/api/busy')).toBe(true);

    await speculativePrefetch(client, lock, '/api/busy', {
      queryKey: queryKeys.busy,
      queryFn: exclusiveFn,
    });
    expect(exclusiveFn).toHaveBeenCalledTimes(1);

    // end() and reset() release locks cleanly.
    lock.begin('ATVP');
    lock.end('ATVP');
    expect(lock.isActive()).toBe(false);

    lock.begin('ATVP');
    lock.begin('STAN');
    lock.reset();
    expect(lock.isActive()).toBe(false);
  });

  it('maps shared GET API paths to canonical typed query keys', () => {
    expect(matchSharedQueryPath('/api/session')?.queryKey).toEqual(queryKeys.session);
    expect(matchSharedQueryPath('/api/state')?.queryKey).toEqual(queryKeys.state);
    expect(matchSharedQueryPath('/api/counts')?.queryKey).toEqual(queryKeys.counts);
    expect(matchSharedQueryPath('/api/busy')?.queryKey).toEqual(queryKeys.busy);
    expect(matchSharedQueryPath('/api/runs')?.queryKey).toEqual(queryKeys.runs.list);
    expect(matchSharedQueryPath('/api/runs?live=1')?.queryKey).toEqual(queryKeys.runs.live);
    expect(matchSharedQueryPath('/api/leftovers')?.queryKey).toEqual(queryKeys.leftovers);
    expect(matchSharedQueryPath('/api/movies')?.queryKey).toEqual(queryKeys.movies);
    expect(matchSharedQueryPath('/api/inbox')?.queryKey).toEqual(queryKeys.inbox);
    expect(matchSharedQueryPath('/api/ui/config')?.queryKey).toEqual(queryKeys.config);
    expect(matchSharedQueryPath('/api/log')?.queryKey).toEqual(queryKeys.syncLog);
    expect(matchSharedQueryPath('/api/status')?.queryKey).toEqual(
      queryKeys.services.status('default'),
    );
    expect(matchSharedQueryPath('/api/status?auth=1')?.queryKey).toEqual(
      queryKeys.services.status('auth'),
    );
    expect(matchSharedQueryPath('/api/status?full=1')?.queryKey).toEqual(
      queryKeys.services.status('full'),
    );
    expect(matchSharedQueryPath('/api/cookies')?.queryKey).toEqual(queryKeys.services.cookies);
    expect(matchSharedQueryPath('/api/service-checks')?.queryKey).toEqual(
      queryKeys.services.checks,
    );

    expect(matchSharedQueryPath('/api/series/900001/episodes')).toBeNull();
    expect(matchSharedQueryPath('/api/runs?other=1')).toBeNull();
  });
});
