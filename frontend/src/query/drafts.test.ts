import { describe, expect, it } from 'vitest';
import {
  SESSION_IDENTITY_KEY,
  clearSessionStorageKeys,
  createSetupDraftStore,
  deriveSessionIdentity,
  stampSessionStorageIdentity,
  verifySessionStorageIdentity,
  type StorageLike,
} from './drafts';

class MemoryStorage implements StorageLike {
  private readonly data = new Map<string, string>();

  get length(): number {
    return this.data.size;
  }

  key(index: number): string | null {
    return [...this.data.keys()][index] ?? null;
  }

  getItem(key: string): string | null {
    return this.data.get(key) ?? null;
  }

  setItem(key: string, value: string): void {
    this.data.set(key, value);
  }

  removeItem(key: string): void {
    this.data.delete(key);
  }
}

describe('session-scoped Setup drafts and storage identity', () => {
  it('stores, clones, consumes, and clears Setup drafts strictly in memory', () => {
    const store = createSetupDraftStore();
    const beforeSessionLen = sessionStorage.length;
    const beforeLocalLen = localStorage.length;

    const input = {
      service: 'ATVP',
      title: 'Harbor Lights',
      url: 'harbor-lights',
      catalog: 'itunes',
      numbering: {
        season_map: '1: 2',
        episode_map: '',
        season_offset: '0',
        season_offset_from: '1',
        episode_offset: '0',
        programmes: false,
        programme_map: '',
        season_pages: '',
      },
    };
    store.setSetupDraft(900001, input);

    // Mutating the original object must not mutate stored draft.
    input.title = 'Mutated Outside';
    input.numbering.season_map = '';

    expect(store.getSetupDraft('900001')).toEqual({
      service: 'ATVP',
      title: 'Harbor Lights',
      url: 'harbor-lights',
      catalog: 'itunes',
      numbering: {
        season_map: '1: 2',
        episode_map: '',
        season_offset: '0',
        season_offset_from: '1',
        episode_offset: '0',
        programmes: false,
        programme_map: '',
        season_pages: '',
      },
    });

    // Zero writes to sessionStorage or localStorage.
    expect(sessionStorage.length).toBe(beforeSessionLen);
    expect(localStorage.length).toBe(beforeLocalLen);

    // takeSetupDraft returns the draft once and removes it.
    expect(store.takeSetupDraft(900001)?.title).toBe('Harbor Lights');
    expect(store.getSetupDraft(900001)).toBeNull();
    expect(store.takeSetupDraft(900001)).toBeNull();

    // clearSetupDrafts purges every draft.
    store.setSetupDraft(1, { service: 'ATVP', title: 'One' });
    store.setSetupDraft(2, { service: 'DSNP', title: 'Two' });
    store.clearSetupDrafts();
    expect(store.getSetupDraft(1)).toBeNull();
    expect(store.getSetupDraft(2)).toBeNull();
  });

  it('preserves ds:series:state on same-session reload and clears ds:* on identity mismatch', () => {
    const storage = new MemoryStorage();
    const sessionA = {
      configured: true,
      logged_in: true,
      proxy_user: 'alice',
      expires: null,
      password_changed: 1700000000,
    };
    const sessionB = {
      configured: true,
      logged_in: true,
      proxy_user: 'bob',
      expires: null,
      password_changed: 1700000000,
    };
    const cookieSession1 = {
      configured: true,
      logged_in: true,
      expires: 1800000000,
      password_changed: 1700000000,
    };
    const cookieSession2 = {
      configured: true,
      logged_in: true,
      expires: 1800099999,
      password_changed: 1700000000,
    };

    // Unstamped leftover ds:series:state is cleared on first verification, unrelated key kept.
    storage.setItem('ds:series:state', JSON.stringify({ filter: 'miss' }));
    storage.setItem('unrelated:key', 'keep-me');
    expect(verifySessionStorageIdentity(sessionA, storage)).toBe(false);
    expect(storage.getItem('ds:series:state')).toBeNull();
    expect(storage.getItem(SESSION_IDENTITY_KEY)).toBe(deriveSessionIdentity(sessionA));
    expect(storage.getItem('unrelated:key')).toBe('keep-me');

    // Same-session reload preserves ds:series:state.
    storage.setItem(
      'ds:series:state',
      JSON.stringify({ filter: 'miss', view: 'list', scroll: 120 }),
    );
    expect(verifySessionStorageIdentity(sessionA, storage)).toBe(true);
    expect(storage.getItem('ds:series:state')).toContain('"filter":"miss"');

    // Proxy user change drops ds:series:state and stamps Bob's identity.
    expect(verifySessionStorageIdentity(sessionB, storage)).toBe(false);
    expect(storage.getItem('ds:series:state')).toBeNull();
    expect(storage.getItem(SESSION_IDENTITY_KEY)).toBe(deriveSessionIdentity(sessionB));
    expect(storage.getItem('unrelated:key')).toBe('keep-me');

    // Cookie session reload preserves state for matching expires, clears on rotated expires.
    stampSessionStorageIdentity(cookieSession1, storage);
    storage.setItem('ds:series:state', JSON.stringify({ q: 'harbor' }));
    expect(verifySessionStorageIdentity(cookieSession1, storage)).toBe(true);
    expect(storage.getItem('ds:series:state')).toContain('harbor');

    expect(verifySessionStorageIdentity(cookieSession2, storage)).toBe(false);
    expect(storage.getItem('ds:series:state')).toBeNull();

    // Logged-out session clears every ds:* key.
    storage.setItem('ds:series:state', JSON.stringify({ q: 'stale' }));
    expect(verifySessionStorageIdentity({ configured: true, logged_in: false }, storage)).toBe(
      false,
    );
    expect(storage.getItem('ds:series:state')).toBeNull();
    expect(storage.getItem(SESSION_IDENTITY_KEY)).toBeNull();

    // clearSessionStorageKeys only removes ds:* keys.
    storage.setItem('ds:one', '1');
    storage.setItem('ds:two', '2');
    clearSessionStorageKeys(storage);
    expect(storage.getItem('ds:one')).toBeNull();
    expect(storage.getItem('ds:two')).toBeNull();
    expect(storage.getItem('unrelated:key')).toBe('keep-me');
  });
});
