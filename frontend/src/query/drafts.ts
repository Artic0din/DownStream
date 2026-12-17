import type { SessionPayload } from '../api/index';

export const SESSION_STORAGE_PREFIX = 'ds:';
export const SESSION_IDENTITY_KEY = 'ds:session:id';

export interface SetupDraft {
  service: string;
  title: string;
  sources?: unknown[];
  priority?: string[];
  srcDirty?: boolean;
}

export interface SetupDraftStore {
  getSetupDraft(tvdb: string | number): SetupDraft | null;
  setSetupDraft(tvdb: string | number, draft: SetupDraft): void;
  takeSetupDraft(tvdb: string | number): SetupDraft | null;
  clearSetupDrafts(): void;
}

function normalizeTvdbKey(tvdb: string | number): string {
  return String(tvdb);
}

function cloneDraft(draft: SetupDraft): SetupDraft {
  const cloned: SetupDraft = {
    service: draft.service,
    title: draft.title,
  };
  if (draft.sources !== undefined) {
    cloned.sources = structuredClone(draft.sources);
  }
  if (draft.priority !== undefined) {
    cloned.priority = [...draft.priority];
  }
  if (draft.srcDirty !== undefined) {
    cloned.srcDirty = draft.srcDirty;
  }
  return cloned;
}

export function createSetupDraftStore(): SetupDraftStore {
  const drafts = new Map<string, SetupDraft>();

  return {
    getSetupDraft(tvdb: string | number): SetupDraft | null {
      const found = drafts.get(normalizeTvdbKey(tvdb));
      return found ? cloneDraft(found) : null;
    },

    setSetupDraft(tvdb: string | number, draft: SetupDraft): void {
      drafts.set(normalizeTvdbKey(tvdb), cloneDraft(draft));
    },

    takeSetupDraft(tvdb: string | number): SetupDraft | null {
      const key = normalizeTvdbKey(tvdb);
      const found = drafts.get(key);
      if (!found) {
        return null;
      }
      drafts.delete(key);
      return cloneDraft(found);
    },

    clearSetupDrafts(): void {
      drafts.clear();
    },
  };
}

export interface StorageLike {
  readonly length: number;
  key(index: number): string | null;
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

function defaultSessionStorage(): StorageLike | null {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage;
  } catch {
    return null;
  }
}

/**
 * Derive a non-secret session identity stamp from /api/session metadata so
 * same-session reloads preserve UI state (like Series filters/scroll) while
 * account switches, re-logins, or password changes drop stale ds:* keys.
 */
export function deriveSessionIdentity(session: SessionPayload | null): string | null {
  if (!session || !session.logged_in) {
    return null;
  }
  return JSON.stringify([
    session.proxy_user ?? '',
    session.expires ?? null,
    session.password_changed ?? null,
  ]);
}

export function clearSessionStorageKeys(
  storage: StorageLike | null = defaultSessionStorage(),
): void {
  if (!storage) {
    return;
  }
  try {
    const keys: string[] = [];
    for (let i = 0; i < storage.length; i += 1) {
      const name = storage.key(i);
      if (name !== null && name.startsWith(SESSION_STORAGE_PREFIX)) {
        keys.push(name);
      }
    }
    for (const name of keys) {
      storage.removeItem(name);
    }
  } catch {
    // Ignore storage access errors in restricted contexts.
  }
}

export function stampSessionStorageIdentity(
  session: SessionPayload | null,
  storage: StorageLike | null = defaultSessionStorage(),
): void {
  if (!storage) {
    return;
  }
  const identity = deriveSessionIdentity(session);
  if (identity === null) {
    return;
  }
  try {
    storage.setItem(SESSION_IDENTITY_KEY, identity);
  } catch {
    // Ignore storage quota/access errors.
  }
}

/**
 * Verify that persisted ds:* sessionStorage keys belong to the current session.
 * Returns true when the stored identity matches (same-session reload/resume);
 * returns false and drops all ds:* keys before stamping the new identity when
 * the session changed or was unstamped.
 */
export function verifySessionStorageIdentity(
  session: SessionPayload | null,
  storage: StorageLike | null = defaultSessionStorage(),
): boolean {
  const identity = deriveSessionIdentity(session);
  if (!storage) {
    return identity !== null;
  }
  if (identity === null) {
    clearSessionStorageKeys(storage);
    return false;
  }
  let stored: string | null;
  try {
    stored = storage.getItem(SESSION_IDENTITY_KEY);
  } catch {
    return false;
  }
  if (stored === identity) {
    return true;
  }
  clearSessionStorageKeys(storage);
  stampSessionStorageIdentity(session, storage);
  return false;
}
