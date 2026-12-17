import {
  HttpError,
  UnauthorizedError,
  createHttpClient,
  type HttpClient,
  type SessionScope,
} from './http';
import { parseSessionPayload, type SessionPayload } from './schemas';

export type SessionStatus = 'loading' | 'setup' | 'signin' | 'app';

export interface SessionSnapshot {
  readonly status: SessionStatus;
  readonly generation: number;
  readonly proxyUser: string | null;
  readonly configError: boolean;
  readonly session: SessionPayload | null;
  readonly signInNote: string | null;
  readonly expired: boolean;
}

export type SignOutResult =
  | { readonly ok: true; readonly note: string | null; readonly stale: false }
  | { readonly ok: false; readonly stale: true }
  | { readonly ok: false; readonly stale: false; readonly error: Error };

export interface PushSubscriptionLike {
  readonly endpoint: string;
  unsubscribe(): Promise<unknown>;
}

export interface SessionControllerOptions {
  fetchImpl?: typeof fetch;
  getPushSubscription?: () => Promise<PushSubscriptionLike | null>;
}

export interface EnterSignInOptions {
  note?: string | null;
  configError?: boolean;
  expired?: boolean;
  session?: SessionPayload | null;
  reason?: unknown;
}

export interface ReconcileSessionOptions {
  detectIdentityChange?: boolean;
}

export interface SessionController extends SessionScope {
  readonly http: HttpClient;
  getSnapshot(): SessionSnapshot;
  isCurrent(generation: number): boolean;
  subscribe(listener: (snapshot: SessionSnapshot) => void): () => void;
  loadSession(): Promise<SessionPayload | null>;
  reconcileSession(payload: SessionPayload, options?: ReconcileSessionOptions): boolean;
  login(password: string): Promise<boolean>;
  signOut(): Promise<SignOutResult>;
  enterApp(session?: SessionPayload | null): void;
  enterSetup(session?: SessionPayload | null): void;
  enterSignIn(options?: EnterSignInOptions): void;
  expire(error?: UnauthorizedError, forGeneration?: number): void;
  dispose(): void;
}

const RETURN_TITLE_STORAGE_KEY = 'ds:return:title';

function clearReturnTitle(): void {
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.removeItem(RETURN_TITLE_STORAGE_KEY);
    }
  } catch {
    // Ignore storage access errors.
  }
}

async function defaultGetPushSubscription(): Promise<PushSubscriptionLike | null> {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) {
    return null;
  }
  try {
    const registration = await navigator.serviceWorker.getRegistration();
    const subscription = await registration?.pushManager.getSubscription();
    return subscription ?? null;
  } catch {
    return null;
  }
}

function createSessionAbortReason(message: string): Error {
  if (typeof DOMException !== 'undefined') {
    return new DOMException(message, 'AbortError');
  }
  const error = new Error(message);
  error.name = 'AbortError';
  return error;
}

export function createSessionController(
  options: SessionControllerOptions = {},
): SessionController {
  const getPushSubscription = options.getPushSubscription ?? defaultGetPushSubscription;

  let generation = 0;
  let checkSeq = 0;
  let loginSeq = 0;
  let controller = new AbortController();
  let snapshot: SessionSnapshot = {
    status: 'loading',
    generation,
    proxyUser: null,
    configError: false,
    session: null,
    signInNote: null,
    expired: false,
  };
  const listeners = new Set<(next: SessionSnapshot) => void>();

  function notify(): void {
    const current = snapshot;
    for (const listener of [...listeners]) {
      listener(current);
    }
  }

  function transition(
    next: Omit<SessionSnapshot, 'generation'>,
    abortReason?: unknown,
  ): void {
    const previousController = controller;
    generation += 1;
    controller = new AbortController();
    snapshot = {
      ...next,
      generation,
    };
    if (!previousController.signal.aborted) {
      previousController.abort(
        abortReason ?? createSessionAbortReason('Session changed'),
      );
    }
    notify();
  }

  function getGeneration(): number {
    return generation;
  }

  function getSignal(): AbortSignal {
    return controller.signal;
  }

  function onUnauthorized(error: UnauthorizedError, forGeneration: number): void {
    expire(error, forGeneration);
  }

  const scope: SessionScope = {
    getGeneration,
    getSignal,
    onUnauthorized,
  };

  const http = createHttpClient({
    ...(options.fetchImpl === undefined ? {} : { fetchImpl: options.fetchImpl }),
    session: scope,
  });

  function enterApp(session: SessionPayload | null = null): void {
    transition({
      status: 'app',
      proxyUser: session?.proxy_user ?? null,
      configError: false,
      session,
      signInNote: null,
      expired: false,
    });
  }

  function enterSetup(session: SessionPayload | null = null): void {
    transition({
      status: 'setup',
      proxyUser: null,
      configError: false,
      session,
      signInNote: null,
      expired: false,
    });
  }

  function enterSignIn(signInOptions: EnterSignInOptions = {}): void {
    transition(
      {
        status: 'signin',
        proxyUser: signInOptions.session?.proxy_user ?? null,
        configError: signInOptions.configError ?? Boolean(signInOptions.session?.config_error),
        session: signInOptions.session ?? null,
        signInNote: signInOptions.note ?? null,
        expired: signInOptions.expired ?? false,
      },
      signInOptions.reason,
    );
  }

  function expire(error?: UnauthorizedError, forGeneration?: number): void {
    if (forGeneration !== undefined && forGeneration !== generation) {
      return;
    }
    if (snapshot.status === 'signin') {
      return;
    }
    const reason = error ?? new UnauthorizedError('Sign in first');
    enterSignIn({
      expired: true,
      note: null,
      configError: false,
      session: null,
      reason,
    });
  }

  function reconcileSession(
    payload: SessionPayload,
    reconcileOptions: ReconcileSessionOptions = {},
  ): boolean {
    if (!payload.configured) {
      enterSetup(payload);
      return true;
    }
    if (!payload.logged_in) {
      enterSignIn({
        session: payload,
        configError: Boolean(payload.config_error),
        expired: snapshot.status === 'app',
        note: null,
      });
      return true;
    }
    if (snapshot.status !== 'app') {
      enterApp(payload);
      return true;
    }
    const previous = snapshot.session;
    const prevProxy = previous?.proxy_user ?? null;
    const nextProxy = payload.proxy_user ?? null;
    const proxyChanged = previous !== null && prevProxy !== nextProxy;
    const identityChanged = Boolean(
      reconcileOptions.detectIdentityChange &&
        previous !== null &&
        ((previous.expires ?? null) !== (payload.expires ?? null) ||
          (previous.password_changed ?? null) !== (payload.password_changed ?? null)),
    );
    if (proxyChanged || identityChanged) {
      enterApp(payload);
      return true;
    }
    snapshot = {
      ...snapshot,
      session: payload,
      proxyUser: nextProxy,
    };
    return false;
  }

  async function loadSession(): Promise<SessionPayload | null> {
    const startGen = generation;
    const myCheck = ++checkSeq;
    let payload: SessionPayload;
    try {
      payload = await http.request('/api/session', {
        abortWithSession: false,
        validate: parseSessionPayload,
      });
    } catch (error: unknown) {
      if (error instanceof UnauthorizedError) {
        return null;
      }
      throw error;
    }
    if (myCheck !== checkSeq || generation !== startGen) {
      return null;
    }
    if (!payload.configured) {
      enterSetup(payload);
    } else if (payload.logged_in) {
      enterApp(payload);
    } else {
      enterSignIn({
        session: payload,
        configError: Boolean(payload.config_error),
        expired: false,
        note: null,
      });
    }
    return payload;
  }

  async function login(password: string): Promise<boolean> {
    const startGen = generation;
    const myLogin = ++loginSeq;
    await http.request('/api/login', {
      method: 'POST',
      body: { password },
      abortWithSession: false,
    });
    if (myLogin !== loginSeq || generation !== startGen) {
      return false;
    }
    enterApp(null);
    return true;
  }

  async function signOut(): Promise<SignOutResult> {
    const startGen = generation;
    const sub = await getPushSubscription().catch(() => null);
    if (generation !== startGen) {
      return { ok: false, stale: true };
    }
    let note: string | null = null;
    try {
      await http.request('/api/logout', {
        method: 'POST',
        body: sub ? { endpoint: sub.endpoint } : {},
        abortWithSession: true,
      });
    } catch (error: unknown) {
      if (error instanceof HttpError && error.status === 503) {
        note = error.message;
      } else {
        if (generation !== startGen) {
          return { ok: false, stale: true };
        }
        return {
          ok: false,
          stale: false,
          error: error instanceof Error ? error : new Error(String(error)),
        };
      }
    }
    if (generation !== startGen) {
      return { ok: false, stale: true };
    }
    await sub?.unsubscribe().catch(() => {});
    if (generation !== startGen) {
      return { ok: false, stale: true };
    }
    clearReturnTitle();
    enterSignIn({
      note,
      expired: false,
      configError: false,
      session: null,
      reason: createSessionAbortReason('Signed out'),
    });
    return { ok: true, note, stale: false };
  }

  function dispose(): void {
    generation += 1;
    if (!controller.signal.aborted) {
      controller.abort(createSessionAbortReason('Session disposed'));
    }
    listeners.clear();
  }

  return {
    http,
    getGeneration,
    getSignal,
    onUnauthorized,
    getSnapshot(): SessionSnapshot {
      return snapshot;
    },
    isCurrent(gen: number): boolean {
      return gen === generation;
    },
    subscribe(listener: (next: SessionSnapshot) => void): () => void {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    loadSession,
    reconcileSession,
    login,
    signOut,
    enterApp,
    enterSetup,
    enterSignIn,
    expire,
    dispose,
  };
}
