import { queryOptions } from '@tanstack/react-query';
import {
  parseBusyPayload,
  parseCountsPayload,
  parseSessionPayload,
  parseSyncLogPayload,
  type BusyPayload,
  type ConfigSnapshot,
  type CountsPayload,
  type HttpClient,
  type LiveRunCard,
  type SessionPayload,
  type SyncLogPayload,
} from '../api/index';

export type ServiceStatusMode = 'default' | 'auth' | 'full';

export type StateConfig = ConfigSnapshot & {
  settings?: Record<string, unknown>;
  series?: Record<string, Record<string, unknown> | undefined>;
  quality_ladders?: unknown[];
  [key: string]: unknown;
};

export interface StatePayload {
  config?: StateConfig;
  series?: unknown[];
  authentication?: Record<string, Record<string, unknown>>;
  service_names?: Record<string, string>;
  health?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface RunHistoryRow {
  id: string;
  [key: string]: unknown;
}

export interface LeftoversPayload {
  items: unknown[];
  [key: string]: unknown;
}

export interface MoviesPayload {
  radarr: boolean;
  ended?: number;
  movies: Array<Record<string, unknown>>;
  [key: string]: unknown;
}

export interface InboxPayload {
  lastSync?: string | null;
  nextSync?: string;
  read_at?: string;
  unread?: number;
  items: Array<Record<string, unknown>>;
  [key: string]: unknown;
}

export interface UiConfigPayload {
  config: ConfigSnapshot;
  dl_options?: unknown[];
  service_names?: Record<string, string>;
  [key: string]: unknown;
}

export interface ServiceStatusPayload {
  downloader?: { ok: boolean; error?: string; proxy_refused?: number; [key: string]: unknown };
  authentication?: Record<string, Record<string, unknown>>;
  authentication_methods?: Record<string, string[]>;
  [key: string]: unknown;
}

export interface ServiceCookiesPayload {
  used: string[];
  files: Record<string, unknown[]>;
  error?: string;
  [key: string]: unknown;
}

export interface ServiceChecksPayload {
  running: boolean;
  services: Record<string, unknown>;
  [key: string]: unknown;
}

export const queryKeys = {
  session: ['session'] as const,
  state: ['state'] as const,
  counts: ['counts'] as const,
  busy: ['busy'] as const,
  runs: {
    all: ['runs'] as const,
    list: ['runs', 'list'] as const,
    live: ['runs', 'live'] as const,
  },
  leftovers: ['leftovers'] as const,
  movies: ['movies'] as const,
  inbox: ['inbox'] as const,
  config: ['ui', 'config'] as const,
  syncLog: ['sync', 'log'] as const,
  services: {
    all: ['services'] as const,
    status: (mode: ServiceStatusMode = 'default') => ['services', 'status', mode] as const,
    cookies: ['services', 'cookies'] as const,
    checks: ['services', 'checks'] as const,
  },
} as const;

export function sessionQueryOptions(http: HttpClient) {
  return queryOptions<SessionPayload>({
    queryKey: queryKeys.session,
    queryFn: ({ signal }) =>
      http.request('/api/session', {
        signal,
        abortWithSession: false,
        validate: parseSessionPayload,
      }),
    staleTime: 0,
  });
}

export function stateQueryOptions(http: HttpClient) {
  return queryOptions<StatePayload>({
    queryKey: queryKeys.state,
    queryFn: ({ signal }) => http.request<StatePayload>('/api/state', { signal }),
    staleTime: 0,
  });
}

export function countsQueryOptions(http: HttpClient) {
  return queryOptions<CountsPayload>({
    queryKey: queryKeys.counts,
    queryFn: ({ signal }) =>
      http.request('/api/counts', {
        signal,
        validate: parseCountsPayload,
      }),
    staleTime: 0,
  });
}

export function busyQueryOptions(http: HttpClient) {
  return queryOptions<BusyPayload>({
    queryKey: queryKeys.busy,
    queryFn: ({ signal }) =>
      http.request('/api/busy', {
        signal,
        validate: parseBusyPayload,
      }),
    staleTime: 0,
  });
}

export function runsListQueryOptions(http: HttpClient) {
  return queryOptions<RunHistoryRow[]>({
    queryKey: queryKeys.runs.list,
    queryFn: ({ signal }) => http.request<RunHistoryRow[]>('/api/runs', { signal }),
    staleTime: 0,
  });
}

export function runsLiveQueryOptions(http: HttpClient) {
  return queryOptions<LiveRunCard[]>({
    queryKey: queryKeys.runs.live,
    queryFn: ({ signal }) => http.request<LiveRunCard[]>('/api/runs?live=1', { signal }),
    staleTime: 0,
  });
}

export function leftoversQueryOptions(http: HttpClient) {
  return queryOptions<LeftoversPayload>({
    queryKey: queryKeys.leftovers,
    queryFn: ({ signal }) => http.request<LeftoversPayload>('/api/leftovers', { signal }),
    staleTime: 0,
  });
}

export function moviesQueryOptions(http: HttpClient) {
  return queryOptions<MoviesPayload>({
    queryKey: queryKeys.movies,
    queryFn: ({ signal }) => http.request<MoviesPayload>('/api/movies', { signal }),
    staleTime: 0,
  });
}

export function inboxQueryOptions(http: HttpClient) {
  return queryOptions<InboxPayload>({
    queryKey: queryKeys.inbox,
    queryFn: ({ signal }) => http.request<InboxPayload>('/api/inbox', { signal }),
    staleTime: 0,
  });
}

export function uiConfigQueryOptions(http: HttpClient) {
  return queryOptions<UiConfigPayload>({
    queryKey: queryKeys.config,
    queryFn: ({ signal }) => http.request<UiConfigPayload>('/api/ui/config', { signal }),
    staleTime: 0,
  });
}

export function syncLogQueryOptions(http: HttpClient) {
  return queryOptions<SyncLogPayload>({
    queryKey: queryKeys.syncLog,
    queryFn: ({ signal }) =>
      http.request('/api/log', {
        signal,
        validate: parseSyncLogPayload,
      }),
    staleTime: 0,
  });
}

export function serviceStatusPath(mode: ServiceStatusMode = 'default'): string {
  if (mode === 'auth') {
    return '/api/status?auth=1';
  }
  if (mode === 'full') {
    return '/api/status?full=1';
  }
  return '/api/status';
}

export function serviceStatusQueryOptions(http: HttpClient, mode: ServiceStatusMode = 'default') {
  return queryOptions<ServiceStatusPayload>({
    queryKey: queryKeys.services.status(mode),
    queryFn: ({ signal }) => http.request<ServiceStatusPayload>(serviceStatusPath(mode), { signal }),
    staleTime: 0,
  });
}

export function serviceCookiesQueryOptions(http: HttpClient) {
  return queryOptions<ServiceCookiesPayload>({
    queryKey: queryKeys.services.cookies,
    queryFn: ({ signal }) => http.request<ServiceCookiesPayload>('/api/cookies', { signal }),
    staleTime: 0,
  });
}

export function serviceChecksQueryOptions(http: HttpClient) {
  return queryOptions<ServiceChecksPayload>({
    queryKey: queryKeys.services.checks,
    queryFn: ({ signal }) => http.request<ServiceChecksPayload>('/api/service-checks', { signal }),
    staleTime: 0,
  });
}

export interface MatchedSharedQuery {
  readonly queryKey: readonly unknown[];
  readonly validate?: (payload: unknown) => unknown;
  readonly abortWithSession?: boolean;
}

export function matchSharedQueryPath(path: string): MatchedSharedQuery | null {
  let url: URL;
  try {
    url = new URL(path, 'http://downstream.local');
  } catch {
    return null;
  }
  const { pathname, searchParams } = url;
  const paramCount = [...searchParams.keys()].length;

  if (pathname === '/api/session' && paramCount === 0) {
    return {
      queryKey: queryKeys.session,
      validate: parseSessionPayload,
      abortWithSession: false,
    };
  }
  if (pathname === '/api/state' && paramCount === 0) {
    return { queryKey: queryKeys.state };
  }
  if (pathname === '/api/counts' && paramCount === 0) {
    return { queryKey: queryKeys.counts, validate: parseCountsPayload };
  }
  if (pathname === '/api/busy' && paramCount === 0) {
    return { queryKey: queryKeys.busy };
  }
  if (pathname === '/api/runs') {
    if (paramCount === 0) {
      return { queryKey: queryKeys.runs.list };
    }
    if (paramCount === 1 && searchParams.get('live') === '1') {
      return { queryKey: queryKeys.runs.live };
    }
    return null;
  }
  if (pathname === '/api/leftovers' && paramCount === 0) {
    return { queryKey: queryKeys.leftovers };
  }
  if (pathname === '/api/movies' && paramCount === 0) {
    return { queryKey: queryKeys.movies };
  }
  if (pathname === '/api/inbox' && paramCount === 0) {
    return { queryKey: queryKeys.inbox };
  }
  if (pathname === '/api/ui/config' && paramCount === 0) {
    return { queryKey: queryKeys.config };
  }
  if (pathname === '/api/log' && paramCount === 0) {
    return { queryKey: queryKeys.syncLog, validate: parseSyncLogPayload };
  }
  if (pathname === '/api/status') {
    if (paramCount === 0) {
      return { queryKey: queryKeys.services.status('default') };
    }
    if (paramCount === 1 && searchParams.get('auth') === '1') {
      return { queryKey: queryKeys.services.status('auth') };
    }
    if (paramCount === 1 && searchParams.get('full') === '1') {
      return { queryKey: queryKeys.services.status('full') };
    }
    return null;
  }
  if (pathname === '/api/cookies' && paramCount === 0) {
    return { queryKey: queryKeys.services.cookies };
  }
  if (pathname === '/api/service-checks' && paramCount === 0) {
    return { queryKey: queryKeys.services.checks };
  }
  return null;
}
