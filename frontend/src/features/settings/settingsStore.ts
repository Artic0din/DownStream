import type { AppRuntime } from '../../app/index';
import { queryKeys, type StatePayload } from '../../query/index';
import {
  buildSettingsUnits,
  computeWorkerRoutes,
  normField,
  toStr,
  type SettingsConfig,
  type SettingsDraft,
  type SettingsUiConfigResponse,
  type SettingsWarmCache,
} from './types';

export interface ActiveDraftReader {
  read: () => (SettingsDraft & {
    save?: (extra?: Record<string, unknown>) => Promise<void>;
  }) | null;
  /** The draft this screen holds, to change in place. */
  held: () => SettingsDraft | null;
  take: (failed: SettingsDraft) => void;
  drop: () => Promise<void> | void;
}

export function isDraftHeld(draft: SettingsDraft | null | undefined): boolean {
  if (!draft) {
    return false;
  }
  return Object.keys(draft.fields).length > 0 || Object.keys(draft.routes).length > 0;
}

/** Each edit as [setting name or service, what was typed, what `config` has]. */
export function editsAgainst(
  edits: Pick<SettingsDraft, 'fields' | 'routes'>,
  config: SettingsConfig,
): Array<[string, unknown, unknown]> {
  return [
    ...Object.entries(edits.fields).map(([name, typed]): [string, unknown, unknown] => [
      name,
      normField(name, typed),
      normField(name, config.settings[name]),
    ]),
    ...Object.entries(edits.routes).map(([tag, worker]): [string, unknown, unknown] => [
      tag,
      worker,
      config.service_defaults?.[tag]?.worker ?? '',
    ]),
  ];
}

/** What each edit was first typed over: as `known` remembers it, else what `shown` has. */
export function typedOver(
  edits: Pick<SettingsDraft, 'fields' | 'routes'>,
  known: Record<string, unknown>,
  shown: SettingsConfig,
): Record<string, unknown> {
  return Object.fromEntries(
    editsAgainst(edits, shown).map(([key, , value]) => [key, key in known ? known[key] : value]),
  );
}

export function mergeDraftOver(
  base: SettingsDraft,
  incoming: SettingsDraft | null,
): SettingsDraft {
  if (!incoming) {
    return base;
  }
  return {
    fields: { ...base.fields, ...incoming.fields },
    routes: { ...base.routes, ...incoming.routes },
    typedOver: { ...base.typedOver, ...incoming.typedOver },
    fieldErrors: incoming.fieldErrors.length > 0 ? incoming.fieldErrors : base.fieldErrors,
  };
}

export class SettingsStore {
  private readonly runtime: AppRuntime;
  private readonly listeners = new Set<() => void>();
  /** What each save on its way sends, the oldest first. */
  private readonly sending = new Map<SettingsDraft, { order: number; done: Promise<unknown> }>();
  /** By setting name or service, the newest save made here that was answered. */
  private answered: Record<string, number> = {};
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
        typedOver: snapshot.typedOver,
        fieldErrors: snapshot.fieldErrors,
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

  /** The edits whose setting another tab changed since they were first typed, going by `now`. */
  changedElsewhere(draft: SettingsDraft, now: SettingsConfig): string[] {
    // A save made here can be in `now` before its answer is taken in
    const ours = [...this.sending.keys()]
      .flatMap((sent) => editsAgainst(sent, now))
      .filter(([, typed, value]) => Object.is(value, typed))
      .map(([key]) => key);
    return editsAgainst(draft, now)
      .filter(
        ([key, typed, value]) =>
          !Object.is(value, typed) &&
          !Object.is(value, draft.typedOver[key]) &&
          !ours.includes(key),
      )
      .map(([key]) => key);
  }

  /** Notes a save on its way. `saving` ends once its answer is taken in. */
  startSave(sent: SettingsDraft, saving: Promise<unknown>): void {
    const end = () => this.sending.delete(sent);
    this.sending.set(sent, { order: this.saveOrder, done: saving.then(end, end) });
  }

  /** Until no save is on its way: what one saves, or puts back when it fails, belongs to the draft. */
  async savesAnswered(): Promise<void> {
    while (this.sending.size > 0) {
      await Promise.all([...this.sending.values()].map(({ done }) => done));
    }
  }

  /**
   * The settings as they are now, to save a draft over. The server refuses a save that names no
   * version it knows, and then writes none of it.
   */
  async baseFor(draft: SettingsDraft): Promise<SettingsConfig> {
    const { config } = await this.runtime.http.request<SettingsUiConfigResponse>('/api/ui/config');
    return this.changedElsewhere(draft, config).length > 0 ? { ...config, versions: {} } : config;
  }

  private held(): SettingsDraft | null {
    return this.reader ? this.reader.held() : this.draft;
  }

  /** What was typed while a save was on its way was typed over what it saved. */
  takeSaved(sent: SettingsDraft, saved: SettingsConfig, mineEra: number): void {
    if (mineEra !== this.era) {
      return;
    }
    const order = this.sending.get(sent)?.order ?? 0;
    const later = [...this.sending].filter(([, save]) => save.order > order).map(([draft]) => draft);
    const held = this.held();
    for (const [key, , value] of editsAgainst(sent, saved)) {
      if ((this.answered[key] ?? 0) > order) {
        continue; // a newer save of it was answered first
      }
      this.answered[key] = order;
      for (const draft of held ? [held, ...later] : later) {
        if (key in draft.typedOver) {
          draft.typedOver[key] = value;
        }
      }
    }
  }

  /** A worker renamed or removed here is not another tab's change: unsaved routing choices follow it. */
  followWorker(was: string, now: string, drawn: SettingsDraft | null): void {
    const drafts = [drawn, this.held(), ...this.sending.keys()].filter((draft) => draft !== null);
    const tags = new Set(drafts.flatMap((draft) => Object.keys(draft.routes)));
    for (const draft of drafts) {
      for (const tag of tags) {
        if (draft.typedOver[tag] === was) {
          draft.typedOver[tag] = now;
        }
      }
      draft.routes = Object.fromEntries(
        Object.entries(draft.routes)
          .filter(([, worker]) => now || worker !== was)
          .map(([tag, worker]) => [tag, worker === was ? now : worker]),
      );
    }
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
    this.era += 1; // a save or leave prompt from before the restore brings nothing back
    this.draft = null;
    this.warmCache = null;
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
    captured: SettingsDraft,
    extra: Record<string, unknown> = {},
  ): Promise<void> {
    const mineEra = this.era;
    await this.savesAnswered();
    const draft = this.getPending() ?? captured;
    const base = await this.baseFor(draft);
    if (mineEra !== this.era) {
      return; // a restore took the draft away
    }
    const units = buildSettingsUnits(draft.fields, computeWorkerRoutes(draft.routes, base));
    await this.saveSettings(base, units, extra);
    if (this.draft === draft) {
      this.draft = null;
      this.notify();
    }
  }

  reset(): void {
    this.era += 1;
    this.saveOrder = 0;
    this.answered = {};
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
