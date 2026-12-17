import {
  QueryClient,
  type QueryExecuteOptions,
  type QueryKey,
} from '@tanstack/react-query';

export const ROUTER_PRELOAD_STALE_TIME_MS = 30_000;

export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 0,
        refetchOnMount: 'always',
        retry: false,
      },
      mutations: {
        retry: false,
      },
    },
  });
}

/**
 * Endpoints whose backend handlers call authentication_setups() and can consume a
 * one-shot terminal service sign-in result (sync.py / web.py). Speculative reads
 * and router preloads must never touch them while a service sign-in is active.
 */
export function isSignInExclusivePath(path: string): boolean {
  let url: URL;
  try {
    url = new URL(path, 'http://downstream.local');
  } catch {
    return false;
  }
  const { pathname, searchParams } = url;
  if (pathname === '/api/busy') {
    return true;
  }
  if (pathname === '/api/status') {
    return searchParams.get('auth') === '1' || searchParams.get('full') === '1';
  }
  return false;
}

export interface SignInLock {
  begin(owner?: string): () => void;
  end(owner?: string): void;
  isActive(): boolean;
  canSpeculativelyRead(path: string): boolean;
  reset(): void;
}

export function createSignInLock(): SignInLock {
  const activeTokens = new Set<symbol>();
  const ownerTokens = new Map<string, symbol[]>();

  function releaseToken(token: symbol, owner?: string): void {
    activeTokens.delete(token);
    if (owner !== undefined) {
      const list = ownerTokens.get(owner);
      if (list) {
        const index = list.indexOf(token);
        if (index !== -1) {
          list.splice(index, 1);
        }
        if (list.length === 0) {
          ownerTokens.delete(owner);
        }
      }
    }
  }

  return {
    begin(owner?: string): () => void {
      const token = Symbol(owner ?? 'service-sign-in');
      activeTokens.add(token);
      if (owner !== undefined) {
        const list = ownerTokens.get(owner) ?? [];
        list.push(token);
        ownerTokens.set(owner, list);
      }
      let released = false;
      return () => {
        if (released) {
          return;
        }
        released = true;
        releaseToken(token, owner);
      };
    },

    end(owner?: string): void {
      if (owner !== undefined) {
        const list = ownerTokens.get(owner);
        const token = list?.pop();
        if (token !== undefined) {
          activeTokens.delete(token);
        }
        if (list && list.length === 0) {
          ownerTokens.delete(owner);
        }
        return;
      }
      const iterator = activeTokens.values();
      let last: symbol | undefined;
      for (const token of iterator) {
        last = token;
      }
      if (last !== undefined) {
        activeTokens.delete(last);
        for (const [key, list] of ownerTokens.entries()) {
          const index = list.indexOf(last);
          if (index !== -1) {
            list.splice(index, 1);
            if (list.length === 0) {
              ownerTokens.delete(key);
            }
          }
        }
      }
    },

    isActive(): boolean {
      return activeTokens.size > 0;
    },

    canSpeculativelyRead(path: string): boolean {
      return activeTokens.size === 0 || !isSignInExclusivePath(path);
    },

    reset(): void {
      activeTokens.clear();
      ownerTokens.clear();
    },
  };
}

export function speculativePrefetch<
  TQueryFnData,
  TError = Error,
  TData = TQueryFnData,
  TQueryKey extends QueryKey = QueryKey,
>(
  queryClient: QueryClient,
  lock: SignInLock,
  path: string,
  options: QueryExecuteOptions<TQueryFnData, TError, TData, TQueryFnData, TQueryKey>,
): Promise<void> {
  if (!lock.canSpeculativelyRead(path)) {
    return Promise.resolve();
  }
  return queryClient.query(options).then(
    () => undefined,
    () => undefined,
  );
}
