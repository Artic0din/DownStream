import type { AppRuntime } from '../../app/index';
import { queryKeys, type StatePayload } from '../../query/index';
import {
  buildSettingsUnits,
  computeWorkerRoutes,
  toStr,
  type SettingsConfig,
  type SettingsDraft,
  type SettingsWarmCache,
} from './types';

export interface ActiveDraftReader {
  read: () => (SettingsDraft & {
    save?: (extra?: Record<string, unknown>) => Promise<void>;
  }) | null;
  take: (failed: SettingsDraft) => void;
  drop: () => Promise<void> | void;
}

export function isDraftHeld(draft: SettingsDraft | null | undefined): boolean {
  if (!draft) {
    return false;
  }
  return Object.keys(draft.fields).length > 0 || Object.keys(draft.routes).length > 0;
}

export function mergeDraftOver(
  base: SettingsDraft,
  incoming: SettingsDraft | null,
): SettingsDraft {
  if (!incoming) {
    return base;
  }
  return {
    ...base,
    fields: { ...base.fields, ...incoming.fields },
    routes: { ...base.routes, ...incoming.routes },
    fieldErrors: incoming.fieldErrors.length > 0 ? incoming.fieldErrors : base.fieldErrors,
  };
}

export class SettingsStore {
  private readonly runtime: AppRuntime;
  private readonly listeners = new Set<() => void>();
  private draft: SettingsDraft | null = null;
  private warmCache: SettingsWarmCache | null = null;
  private reader: ActiveDraftReader | null = null;
  private leavingPromise: Promise<void> | null = null;
  private era = 0;
  private saveOrder = 0;
  private lastRadarrSave = 0;
  private latestRadarrUrl: string | undefined = undefined;
  private readonly unsubCache: () => void;
  private readonly onBeforeUnload: (event: BeforeUnloadEvent) => void;

  constructor(runtime: AppRuntime) {
    this.runtime = runtime;
    runtime.registerResetHook(() => {
      this.reset();
    });

    // Keep sidebar Movies visibility synced with the latest saved radarr_url
    // even when an in-flight /api/state resolves after the Settings save.
    this.unsubCache = runtime.queryClient.getQueryCache().subscribe((event) => {
      const firstKey: unknown = (event.query.queryKey as readonly unknown[])[0];
      if (
        this.latestRadarrUrl === undefined ||
        event.type !== 'updated' ||
        firstKey !== queryKeys.state[0]
      ) {
        return;
      }
      const data = event.query.state.data as StatePayload | undefined;
      if (!data?.config?.settings) {
        return;
      }
      const current = toStr(data.config.settings['radarr_url']);
      if (current !== this.latestRadarrUrl) {
        const nextUrl = this.latestRadarrUrl;
        runtime.queryClient.setQueryData<StatePayload>(queryKeys.state, (prev) => {
          if (!prev?.config) {
            return prev;
          }
          return {
            ...prev,
            config: {
              ...prev.config,
              settings: {
                ...(prev.config.settings ?? {}),
                radarr_url: nextUrl,
              },
            },
          };
        });
      }
    });

    this.onBeforeUnload = (event: BeforeUnloadEvent) => {
      if (this.getPending()) {
        event.preventDefault();
      }
    };
    if (typeof window !== 'undefined') {
      window.addEventListener('beforeunload', this.onBeforeUnload);
    }
  }

  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  notify(): void {
    for (const listener of [...this.listeners]) {
      listener();
    }
  }

  getEra(): number {
    return this.era;
  }

  getWarmCache(): SettingsWarmCache | null {
    return this.warmCache;
  }

  setWarmCache(next: SettingsWarmCache | null): void {
    this.warmCache = next;
  }

  getDraft(): SettingsDraft | null {
    return this.draft;
  }

  setDraft(next: SettingsDraft | null): void {
    this.draft = next;
    this.notify();
  }

  getReader(): ActiveDraftReader | null {
    return this.reader;
  }

  flushReader(): void {
    if (!this.reader) {
      return;
    }
    const snapshot = this.reader.read();
    if (snapshot && (isDraftHeld(snapshot) || snapshot.fieldErrors.length > 0)) {
      this.draft = {
        fields: snapshot.fields,
        routes: snapshot.routes,
        fieldErrors: snapshot.fieldErrors,
        baseConfig: snapshot.baseConfig,
      };
    } else {
      this.draft = null;
    }
    this.reader = null;
  }

  peekDraft(): SettingsDraft | null {
    this.flushReader();
    return this.draft;
  }

  consumeDraft(): SettingsDraft | null {
    this.flushReader();
    const current = this.draft;
    this.draft = null;
    return current;
  }

  setReader(reader: ActiveDraftReader | null): void {
    this.reader = reader;
  }

  getPending(): (SettingsDraft & {
    save?: (extra?: Record<string, unknown>) => Promise<void>;
  }) | null {
    const current = this.reader ? this.reader.read() : this.draft;
    return isDraftHeld(current) ? current : null;
  }

  getLeavingPromise(): Promise<void> | null {
    return this.leavingPromise;
  }

  setLeavingPromise(promise: Promise<void> | null): void {
    this.leavingPromise = promise;
  }

  takeFailedSave(failed: SettingsDraft, mineEra: number): void {
    if (mineEra !== this.era) {
      return;
    }
    if (this.reader) {
      this.reader.take(failed);
    } else {
      this.draft = mergeDraftOver(failed, this.draft);
      this.notify();
    }
  }

  async dropAllDrafts(): Promise<void> {
    this.draft = null;
    this.notify();
    await this.reader?.drop();
  }

  async saveSettings(
    before: SettingsConfig,
    changes: Record<string, unknown>,
    extra: Record<string, unknown> = {},
  ): Promise<SettingsConfig> {
    const mineEra = this.era;
    const order = ++this.saveOrder;
    const saved = await this.runtime.saveConfig<SettingsConfig>(
      before,
      changes,
      undefined,
      extra,
    );
    const settingsPatch = changes['settings'];
    const radarrChanged =
      typeof settingsPatch === 'object' &&
      settingsPatch !== null &&
      !Array.isArray(settingsPatch) &&
      'radarr_url' in (settingsPatch as Record<string, unknown>);
    if (mineEra === this.era && radarrChanged && order > this.lastRadarrSave) {
      this.lastRadarrSave = order;
      const nextUrl = saved.settings.radarr_url ?? '';
      this.latestRadarrUrl = nextUrl;
      this.runtime.queryClient.setQueryData<StatePayload>(queryKeys.state, (prev) => {
        if (prev) {
          return {
            ...prev,
            config: saved,
          };
        }
        return {
          config: saved,
        };
      });
    }
    if (mineEra === this.era && this.warmCache) {
      this.warmCache = {
        ...this.warmCache,
        saved: {
          ...this.warmCache.saved,
          config: saved,
        },
      };
    }
    return saved;
  }

  async saveDraftDirect(
    draft: SettingsDraft,
    extra: Record<string, unknown> = {},
  ): Promise<SettingsConfig> {
    const units = buildSettingsUnits(
      draft.fields,
      computeWorkerRoutes(draft.routes, draft.baseConfig),
    );
    const saved = await this.saveSettings(draft.baseConfig, units, extra);
    if (this.draft === draft) {
      this.draft = null;
      this.notify();
    }
    return saved;
  }

  reset(): void {
    this.era += 1;
    this.saveOrder = 0;
    this.lastRadarrSave = 0;
    this.latestRadarrUrl = undefined;
    this.warmCache = null;
    this.draft = null;
    this.reader = null;
    this.leavingPromise = null;
    this.notify();
  }

  dispose(): void {
    this.unsubCache();
    if (typeof window !== 'undefined') {
      window.removeEventListener('beforeunload', this.onBeforeUnload);
    }
  }
}

const stores = new WeakMap<AppRuntime, SettingsStore>();

export function getSettingsStore(runtime: AppRuntime): SettingsStore {
  let store = stores.get(runtime);
  if (!store) {
    store = new SettingsStore(runtime);
    stores.set(runtime, store);
  }
  return store;
}
