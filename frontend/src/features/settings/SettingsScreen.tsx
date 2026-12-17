import { Link } from '@tanstack/react-router';
import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type SyntheticEvent,
} from 'react';
import { HttpError, type SessionPayload } from '../../api/index';
import {
  getThemePreference,
  setThemePreference,
  useAppRuntime,
  useAppState,
  useCounts,
  useSession,
  type ThemePreference,
} from '../../app/index';
import {
  FailedScreen,
  Field,
  Glyph,
  GoRow,
  Icon,
  PasswordSheet,
  Skeleton,
  connectedSummary,
  day,
  language,
  say,
  useConfirm,
  when,
} from '../../ui/index';
import {
  ChangePasswordSheet,
  DownloadBackupSheet,
  InstantUpdatesSheet,
  NewApiKeySheet,
  RestoreBackupSheet,
  SonarrSheet,
  WhatsNewSheet,
  WorkerSheet,
  type ChangelogData,
} from './SettingsDialogs';
import { SettingsLeaveSheet } from './SettingsLeaveSheet';
import {
  getSettingsStore,
  isDraftHeld,
  mergeDraftOver,
  type SettingsStore,
} from './settingsStore';
import {
  BOOL_FIELDS,
  KEY_FIELDS,
  LIBRARIES,
  LIST_FIELDS,
  MASK,
  MODE_FIELDS,
  NUM_FIELDS,
  PARTS,
  PART_FIELDS,
  TESTED_FIELDS,
  TEST_URLS,
  buildSettingsUnits,
  computeWorkerRoutes,
  normField,
  prioOf,
  toStr,
  type HealthItem,
  type LibrarySpec,
  type RecheckLibraryState,
  type RechecksMap,
  type SettingsConfig,
  type SettingsDraft,
  type SettingsHealth,
  type SettingsPart,
  type SettingsScreenProps,
  type SettingsUiConfigResponse,
  type SettingsValues,
  type SettingsWarmCache,
  type SonarrInstance,
} from './types';

const RECHECKS_URL = '/api/availability/rechecks';

type FormFieldMap = Record<string, string | boolean | string[]>;
type TestedService = 'sonarr' | 'radarr' | 'downloader';

interface ConnectionTestState {
  status: 'idle' | 'testing' | 'ok' | 'bad';
  info?: { version?: string | null; services?: number };
  error?: string;
}

function qualitySummary(settings: SettingsValues): string {
  const ladder = settings.quality_ladder;
  return ladder && ladder !== 'off' ? ladder : 'Off';
}

function audioSummary(settings: SettingsValues): string {
  const raw = typeof settings.audio_accept === 'string' ? settings.audio_accept : '';
  return raw
    .split(/[,\s]+/)
    .filter(Boolean)
    .map(language)
    .join(', ');
}

function backupsSummary(settings: SettingsValues): string {
  const days = settings.backup_every_days;
  if (!days) {
    return 'Off';
  }
  return `Every ${String(days)} ${days === 1 ? 'Day' : 'Days'}`;
}

function readPartFieldsFromSettings(
  part: SettingsPart,
  settings: SettingsValues,
  overlay?: Record<string, unknown>,
): FormFieldMap {
  const combined: Record<string, unknown> = { ...settings, ...(overlay ?? {}) };
  const result: FormFieldMap = {};
  for (const name of PART_FIELDS[part]) {
    if (BOOL_FIELDS.has(name)) {
      result[name] = Boolean(combined[name]);
    } else if (LIST_FIELDS.has(name)) {
      result[name] = prioOf(combined[name]);
    } else if (KEY_FIELDS.has(name)) {
      result[name] = overlay && name in overlay ? toStr(overlay[name]) : '';
    } else {
      result[name] = toStr(combined[name]);
    }
  }
  return result;
}

function readRoutesFromConfig(
  cfg: SettingsConfig,
  services: readonly string[],
  overlay?: Record<string, string>,
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const tag of services) {
    out[tag] = overlay?.[tag] ?? cfg.service_defaults?.[tag]?.worker ?? '';
  }
  return out;
}

function computePartEdits(
  part: SettingsPart,
  formFields: FormFieldMap,
  baseSettings: SettingsValues,
): Record<string, unknown> {
  const mode = String(formFields['downloader_mode'] ?? baseSettings.downloader_mode ?? 'remote');
  const hiddenMode = part === 'connections' ? MODE_FIELDS[mode === 'local' ? 'remote' : 'local'] : [];
  const out: Record<string, unknown> = {};

  for (const name of PART_FIELDS[part]) {
    if (hiddenMode.includes(name)) {
      continue;
    }
    const raw = formFields[name];
    if (BOOL_FIELDS.has(name)) {
      const checked = Boolean(raw);
      if (checked !== Boolean(baseSettings[name])) {
        out[name] = checked;
      }
    } else if (LIST_FIELDS.has(name)) {
      const next = prioOf(raw);
      if (next.join(',') !== prioOf(baseSettings[name]).join(',')) {
        out[name] = next;
      }
    } else if (KEY_FIELDS.has(name)) {
      const str = String(raw ?? '');
      if (str && str !== baseSettings[name]) {
        out[name] = str;
      }
    } else if (NUM_FIELDS.has(name)) {
      const str = String(raw ?? '');
      const num = Number(str);
      if (str !== '' && num !== Number(baseSettings[name] ?? 0)) {
        out[name] = num;
      }
    } else {
      const str = String(raw ?? '');
      if (str !== toStr(baseSettings[name])) {
        out[name] = str;
      }
    }
  }

  return out;
}

function splitDraftForPart(
  draft: SettingsDraft | null,
  part: SettingsPart,
  at: boolean,
): SettingsDraft | null {
  if (!draft) {
    return null;
  }
  const allowed = new Set<string>(PART_FIELDS[part]);
  const fields: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(draft.fields)) {
    if (allowed.has(key) === at) {
      fields[key] = value;
    }
  }
  const routes = (part === 'connections') === at ? { ...draft.routes } : {};
  const fieldErrors = draft.fieldErrors.filter(([fieldName]) => {
    const belongsHere = !fieldName || allowed.has(fieldName);
    return belongsHere === at;
  });
  return {
    fields,
    routes,
    fieldErrors,
    baseConfig: draft.baseConfig,
  };
}

function computeMovedErrors(
  draft: SettingsDraft | null,
  currentSettings: SettingsValues,
): Array<readonly [string, string]> {
  if (!draft) {
    return [];
  }
  const errors: Array<readonly [string, string]> = [];
  for (const [name, typed] of Object.entries(draft.fields)) {
    if (KEY_FIELDS.has(name)) {
      continue;
    }
    const nowVal = normField(name, currentSettings[name]);
    const baseVal = normField(name, draft.baseConfig.settings[name]);
    const typedVal = normField(name, typed);
    if (nowVal !== baseVal && nowVal !== typedVal) {
      errors.push([name, 'Changed elsewhere since you typed this. Save puts yours in its place.']);
    }
  }
  return errors;
}

function sameFormValue(a: string | boolean | string[] | undefined, b: string | boolean | string[] | undefined): boolean {
  if (Array.isArray(a) || Array.isArray(b)) {
    return prioOf(a).join(',') === prioOf(b).join(',');
  }
  return a === b;
}

function deriveServices(
  saved: SettingsUiConfigResponse,
  serviceNames: Record<string, string>,
): string[] {
  const cfg = saved.config;
  const fromSeries = Object.values(cfg.series ?? {}).flatMap((series) => {
    if (!series) {
      return [];
    }
    const tags: string[] = [];
    if (typeof series['service'] === 'string' && series['service']) {
      tags.push(series['service']);
    }
    if (Array.isArray(series['sources'])) {
      for (const src of series['sources']) {
        if (
          typeof src === 'object' &&
          src !== null &&
          typeof (src as Record<string, unknown>)['service'] === 'string'
        ) {
          tags.push((src as Record<string, unknown>)['service'] as string);
        }
      }
    }
    return tags;
  });
  const known = [
    ...(saved.services ?? []),
    ...Object.keys(cfg.service_defaults ?? {}),
    ...fromSeries,
    ...(cfg.settings.service_priority ?? []),
  ];
  const labelOf = (tag: string) => serviceNames[tag] ?? tag;
  return [...new Set(known)].sort((a, b) => labelOf(a).localeCompare(labelOf(b)));
}

function partHasDraftEdits(draft: SettingsDraft | null, targetPart: string): boolean {
  if (!draft) {
    return false;
  }
  if (targetPart === 'profiles') {
    return false;
  }
  const fields: readonly string[] | undefined =
    targetPart in PART_FIELDS ? PART_FIELDS[targetPart as SettingsPart] : undefined;
  if (!fields) {
    return false;
  }
  const allowed = new Set<string>(fields);
  if (Object.keys(draft.fields).some((name) => allowed.has(name))) {
    return true;
  }
  if (targetPart === 'connections' && Object.keys(draft.routes).length > 0) {
    return true;
  }
  return false;
}

function isWarmCacheUsable(
  warm: SettingsWarmCache | null,
  kept: SettingsDraft | null,
  needsSession: boolean,
  needsHealth: boolean,
  part: SettingsPart | undefined,
): warm is SettingsWarmCache {
  if (!warm) {
    return false;
  }
  if (isDraftHeld(kept) || (kept?.fieldErrors.length ?? 0) > 0) {
    return false;
  }
  if (needsSession && !warm.me) {
    return false;
  }
  if (needsHealth && !warm.health) {
    return false;
  }
  if (part === 'availability' && !warm.runs) {
    return false;
  }
  return true;
}

export function SettingsScreen({ part }: SettingsScreenProps) {
  const runtime = useAppRuntime();
  const { state: appState } = useAppState();
  const { counts } = useCounts();
  const { signOut } = useSession();
  const confirm = useConfirm();
  const store: SettingsStore = useMemo(() => getSettingsStore(runtime), [runtime]);
  const [themePref, setThemePref] = useState<ThemePreference>(() => getThemePreference());

  const partName = useMemo(
    () => PARTS.find(([key]) => key === part)?.[1] ?? 'Settings',
    [part],
  );
  const needsHealth = !part || part === 'connections';
  const needsSession = !part || part === 'account';

  // Read warm cache + kept draft once on mount via state initializer (pure render)
  const [initialBoot] = useState(() => {
    const kept = store.peekDraft();
    const warm = store.getWarmCache();
    const usableWarm = isWarmCacheUsable(warm, kept, needsSession, needsHealth, part)
      ? warm
      : null;
    return { kept, warm: usableWarm };
  });

  const initialKeptRef = useRef<SettingsDraft | null>(initialBoot.kept);
  const initialWarmRef = useRef<SettingsWarmCache | null>(initialBoot.warm);

  const [loading, setLoading] = useState(() => initialBoot.warm === null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [pageError, setPageError] = useState<string | null>(null);

  const [config, setConfig] = useState<SettingsConfig | null>(
    () => initialBoot.warm?.saved.config ?? null,
  );
  const [sessionData, setSessionData] = useState<SessionPayload | null>(
    () => initialBoot.warm?.me ?? null,
  );
  const [health, setHealth] = useState<SettingsHealth>(
    () => initialBoot.warm?.health ?? {},
  );
  const [serviceNames, setServiceNames] = useState<Record<string, string>>(
    () => initialBoot.warm?.saved.service_names ?? {},
  );
  const [services, setServices] = useState<string[]>(() =>
    initialBoot.warm
      ? deriveServices(
          initialBoot.warm.saved,
          initialBoot.warm.saved.service_names ?? {},
        )
      : [],
  );
  const [rechecks, setRechecks] = useState<RechecksMap>(
    () => initialBoot.warm?.runs ?? {},
  );
  const [startingRechecks, setStartingRechecks] = useState<Set<string>>(() => new Set());

  const [formFields, setFormFields] = useState<FormFieldMap>(() => {
    if (!part || !initialBoot.warm) {
      return {};
    }
    return readPartFieldsFromSettings(part, initialBoot.warm.saved.config.settings);
  });
  const [formRoutes, setFormRoutes] = useState<Record<string, string>>(() => {
    if (part !== 'connections' || !initialBoot.warm) {
      return {};
    }
    const svcs = deriveServices(
      initialBoot.warm.saved,
      initialBoot.warm.saved.service_names ?? {},
    );
    return readRoutesFromConfig(initialBoot.warm.saved.config, svcs);
  });
  const [restDraft, setRestDraft] = useState<SettingsDraft | null>(null);
  const [hubDraft, setHubDraft] = useState<SettingsDraft | null>(() =>
    !part ? initialBoot.kept : null,
  );
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [savingBtn, setSavingBtn] = useState(false);

  const [testStates, setTestStates] = useState<Record<TestedService, ConnectionTestState>>({
    sonarr: { status: 'idle' },
    radarr: { status: 'idle' },
    downloader: { status: 'idle' },
  });

  // Modals / sheets
  const [workerIdx, setWorkerIdx] = useState<number | null>(null);
  const [sonarrIdx, setSonarrIdx] = useState<number | null>(null);
  const [instantUpdatesOpen, setInstantUpdatesOpen] = useState(false);
  const [changePwOpen, setChangePwOpen] = useState(false);
  const [newApiKeyOpen, setNewApiKeyOpen] = useState(false);
  const [downloadBackupOpen, setDownloadBackupOpen] = useState(false);
  const [restoreBackupOpen, setRestoreBackupOpen] = useState(false);
  const [whatsNewData, setWhatsNewData] = useState<ChangelogData | null>(null);
  const [proxyConfirmOpen, setProxyConfirmOpen] = useState(false);

  // Account action busy states
  const [deletingKey, setDeletingKey] = useState(false);
  const [signingOutOthers, setSigningOutOthers] = useState(false);
  const [signingOut, setSigningOut] = useState(false);

  // Priority add dropdown value
  const [prioPick, setPrioPick] = useState('');

  // Refs for async safety and draft synchronization
  const mountedRef = useRef(true);
  const touchedRef = useRef(false);
  const discardedRef = useRef(false);
  const formRef = useRef<HTMLFormElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const accountGroupRef = useRef<HTMLDivElement | null>(null);
  const openerActRef = useRef<string | null>(null);
  const prioBoxRef = useRef<HTMLDivElement | null>(null);

  const configRef = useRef(config);
  const formFieldsRef = useRef(formFields);
  const formRoutesRef = useRef(formRoutes);
  const restDraftRef = useRef(restDraft);
  const hubDraftRef = useRef(hubDraft);
  const fieldErrorsRef = useRef(fieldErrors);
  const formErrorRef = useRef(formError);
  const servicesRef = useRef(services);
  const partRef = useRef(part);

  const inFlightSaveRef = useRef<{
    changes: Record<string, unknown>;
    done: Promise<void>;
  } | null>(null);
  const loadSeqRef = useRef(0);
  const recheckRevRef = useRef(0);
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const testSeqRef = useRef<Record<TestedService, number>>({
    sonarr: 0,
    radarr: 0,
    downloader: 0,
  });

  useEffect(() => {
    configRef.current = config;
  }, [config]);
  useEffect(() => {
    formFieldsRef.current = formFields;
  }, [formFields]);
  useEffect(() => {
    formRoutesRef.current = formRoutes;
  }, [formRoutes]);
  useEffect(() => {
    restDraftRef.current = restDraft;
  }, [restDraft]);
  useEffect(() => {
    hubDraftRef.current = hubDraft;
  }, [hubDraft]);
  useEffect(() => {
    fieldErrorsRef.current = fieldErrors;
  }, [fieldErrors]);
  useEffect(() => {
    formErrorRef.current = formError;
  }, [formError]);
  useEffect(() => {
    servicesRef.current = services;
  }, [services]);
  useEffect(() => {
    partRef.current = part;
  }, [part]);

  const svcLabel = useCallback(
    (tag: string) => serviceNames[tag] ?? tag,
    [serviceNames],
  );

  // Set document title for Settings sub-pages
  useEffect(() => {
    if (part) {
      document.title = `${partName} – DownStream`;
    }
  }, [part, partName]);

  // Clear field errors + form error
  const clearRefusals = useCallback(() => {
    setFieldErrors({});
    setFormError(null);
  }, []);

  const applyRefusals = useCallback((errors: ReadonlyArray<readonly [string, string]>) => {
    const nextFieldErrors: Record<string, string> = {};
    let nextFormError: string | null = null;
    for (const [name, msg] of errors) {
      if (name) {
        if (!(name in nextFieldErrors)) {
          nextFieldErrors[name] = msg;
        }
      } else {
        nextFormError = msg;
      }
    }
    setFieldErrors(nextFieldErrors);
    setFormError(nextFormError);
  }, []);

  // Present fresh data into state (merging any kept draft)
  const present = useCallback(
    (data: SettingsWarmCache, keptDraft: SettingsDraft | null) => {
      const cfg = data.saved.config;
      const names = data.saved.service_names ?? {};
      const svcs = deriveServices(data.saved, names);

      setConfig(cfg);
      configRef.current = cfg;
      if (data.me) {
        setSessionData(data.me);
      }
      setHealth(data.health ?? {});
      setServiceNames(names);
      setServices(svcs);
      servicesRef.current = svcs;
      setRechecks(data.runs ?? {});
      setLoading(false);
      setLoadError(null);

      // Sync initial connection health badges
      setTestStates({
        sonarr: data.health?.sonarr?.ok
          ? {
              status: 'ok',
              info: {
                version: data.health.sonarr.version ?? null,
                ...(data.health.sonarr.services !== undefined
                  ? { services: data.health.sonarr.services }
                  : {}),
              },
            }
          : data.health?.sonarr?.ok === false
            ? { status: 'bad', error: data.health.sonarr.error ?? 'Not Connected' }
            : { status: 'idle' },
        radarr: data.health?.radarr?.ok
          ? {
              status: 'ok',
              info: {
                version: data.health.radarr.version ?? null,
                ...(data.health.radarr.services !== undefined
                  ? { services: data.health.radarr.services }
                  : {}),
              },
            }
          : data.health?.radarr?.ok === false
            ? { status: 'bad', error: data.health.radarr.error ?? 'Not Connected' }
            : { status: 'idle' },
        downloader: data.health?.downloader?.ok
          ? {
              status: 'ok',
              info: {
                version: data.health.downloader.version ?? null,
                ...(data.health.downloader.services !== undefined
                  ? { services: data.health.downloader.services }
                  : {}),
              },
            }
          : data.health?.downloader?.ok === false
            ? { status: 'bad', error: data.health.downloader.error ?? 'Not Connected' }
            : { status: 'idle' },
      });

      if (!part) {
        setHubDraft(keptDraft);
        hubDraftRef.current = keptDraft;
        setRestDraft(null);
        restDraftRef.current = null;
        return;
      }

      const here = splitDraftForPart(keptDraft, part, true);
      const rest = splitDraftForPart(keptDraft, part, false);
      const nextFields = readPartFieldsFromSettings(part, cfg.settings, here?.fields);
      const nextRoutes =
        part === 'connections' ? readRoutesFromConfig(cfg, svcs, here?.routes) : {};

      setFormFields(nextFields);
      formFieldsRef.current = nextFields;
      setFormRoutes(nextRoutes);
      formRoutesRef.current = nextRoutes;
      setRestDraft(isDraftHeld(rest) || (rest?.fieldErrors.length ?? 0) > 0 ? rest : null);
      restDraftRef.current =
        isDraftHeld(rest) || (rest?.fieldErrors.length ?? 0) > 0 ? rest : null;

      const movedErrors = computeMovedErrors(here, cfg.settings);
      const allErrors = [...movedErrors, ...(here?.fieldErrors ?? [])];
      applyRefusals(allErrors);
    },
    [applyRefusals, part],
  );

  // Recheck polling for Availability part
  const scheduleRecheckPoll = useCallback(
    (currentRechecks: RechecksMap) => {
      const queueNext = (map: RechecksMap) => {
        if (pollTimerRef.current !== null) {
          globalThis.clearTimeout(pollTimerRef.current);
          pollTimerRef.current = null;
        }
        if (partRef.current !== 'availability' || !mountedRef.current) {
          return;
        }
        const anyRunning = Object.values(map).some((s) => Boolean(s.running));
        const delay = anyRunning ? 1000 : 15000;
        pollTimerRef.current = globalThis.setTimeout(() => {
          const mine = ++recheckRevRef.current;
          void runtime.http
            .request<RechecksMap>(RECHECKS_URL)
            .then((latest) => {
              if (!mountedRef.current || mine !== recheckRevRef.current) {
                return;
              }
              setPageError(null);
              setRechecks((prev) => {
                const merged: RechecksMap = { ...prev };
                for (const [id, entry] of Object.entries(latest)) {
                  merged[id] = { ...(prev[id] ?? {}), ...entry };
                }
                queueNext(merged);
                return merged;
              });
            })
            .catch((caught: unknown) => {
              if (!mountedRef.current || mine !== recheckRevRef.current) {
                return;
              }
              setPageError(caught instanceof Error ? caught.message : String(caught));
              queueNext({});
            });
        }, delay);
      };
      queueNext(currentRechecks);
    },
    [runtime],
  );

  // Load settings data
  const loadData = useCallback(
    async (warm: SettingsWarmCache | null, keptOverride?: SettingsDraft | null) => {
      const mine = ++loadSeqRef.current;
      const keptToUse = keptOverride !== undefined ? keptOverride : initialKeptRef.current;
      try {
        const [saved, me, statusHealth, runs] = await Promise.all([
          runtime.http.request<SettingsUiConfigResponse>('/api/ui/config'),
          needsSession
            ? runtime.http.request<SessionPayload>('/api/session')
            : Promise.resolve(null),
          needsHealth
            ? runtime.http.request<SettingsHealth>('/api/status')
            : Promise.resolve(null),
          part === 'availability'
            ? runtime.http.request<RechecksMap>(`${RECHECKS_URL}?services=1`)
            : Promise.resolve(null),
        ]);
        if (!mountedRef.current || mine !== loadSeqRef.current) {
          return;
        }
        if (warm && warm !== store.getWarmCache()) {
          return;
        }
        const prevCache = store.getWarmCache();
        const fresh: SettingsWarmCache = {
          saved,
          me: me ?? prevCache?.me ?? null,
          health: statusHealth ?? prevCache?.health ?? null,
          runs: runs ?? prevCache?.runs ?? null,
        };
        store.setWarmCache(fresh);
        initialKeptRef.current = null;

        const formFocused = Boolean(formRef.current?.contains(document.activeElement));
        const isClean = !touchedRef.current && !formFocused;
        const hasSaving = inFlightSaveRef.current !== null;
        const hasPending = Boolean(store.getPending());

        if (
          !warm ||
          (isClean &&
            !hasSaving &&
            !hasPending &&
            JSON.stringify(warm) !== JSON.stringify(fresh))
        ) {
          present(fresh, keptToUse);
        }
        if (part === 'availability' && fresh.runs) {
          scheduleRecheckPoll(fresh.runs);
        }
      } catch (caught: unknown) {
        if (!mountedRef.current || mine !== loadSeqRef.current) {
          return;
        }
        store.setWarmCache(null);
        const message = caught instanceof Error ? caught.message : String(caught);
        if (warm) {
          setPageError(message);
        } else {
          setLoading(false);
          setLoadError(message);
        }
      }
    },
    [needsHealth, needsSession, part, present, runtime, scheduleRecheckPoll, store],
  );

  // Commit changes to server
  const commitSave = useCallback(
    async (
      extra: Record<string, unknown> = {},
      also: SettingsDraft | null = null,
    ): Promise<void> => {
      const currentConfig = configRef.current;
      const activePart = partRef.current;
      if (!currentConfig || !activePart) {
        return;
      }

      const askedFields = { ...formFieldsRef.current };
      const askedRoutes = { ...formRoutesRef.current };
      const beforeConfig = also && isDraftHeld(also) ? also.baseConfig : currentConfig;
      const localEdits = computePartEdits(activePart, askedFields, currentConfig.settings);
      const mergedFields = { ...(also?.fields ?? {}), ...localEdits };
      const mergedRoutesInput = { ...(also?.routes ?? {}), ...askedRoutes };
      const routed = computeWorkerRoutes(mergedRoutesInput, currentConfig);
      const changes = buildSettingsUnits(mergedFields, routed);
      const mineEra = store.getEra();

      const promise = (async () => {
        let saved: SettingsConfig;
        try {
          saved = await store.saveSettings(beforeConfig, changes, extra);
        } catch (caught: unknown) {
          const err = caught instanceof Error ? caught : new Error(String(caught));
          const status = caught instanceof HttpError ? caught.status : 0;
          const settingsPatch =
            typeof changes['settings'] === 'object' && changes['settings'] !== null
              ? (changes['settings'] as Record<string, unknown>)
              : {};
          const sdPatch =
            typeof changes['service_defaults'] === 'object' && changes['service_defaults'] !== null
              ? (changes['service_defaults'] as Record<string, { worker?: string }>)
              : {};
          const names = Object.keys(settingsPatch);
          const sentRoutes = Object.fromEntries(
            Object.entries(sdPatch).map(([tag, val]) => [tag, val.worker ?? '']),
          );
          const failedDraft: SettingsDraft = {
            fields: { ...settingsPatch },
            routes: sentRoutes,
            baseConfig: beforeConfig,
            fieldErrors: [[status === 400 && names.length === 1 ? (names[0] ?? '') : '', err.message]],
          };
          if (!mountedRef.current) {
            store.takeFailedSave(failedDraft, mineEra);
          }
          throw err;
        } finally {
          if (inFlightSaveRef.current?.changes === changes) {
            inFlightSaveRef.current = null;
          }
        }

        if (!mountedRef.current) {
          return;
        }
        setConfig(saved);
        configRef.current = saved;
        if (also) {
          setRestDraft(null);
          restDraftRef.current = null;
        }

        // Update untouched fields from saved config; keep any edits typed while save was in-flight
        setFormFields((prev) => {
          const next: FormFieldMap = { ...prev };
          for (const name of PART_FIELDS[activePart]) {
            if (sameFormValue(prev[name], askedFields[name])) {
              if (BOOL_FIELDS.has(name)) {
                next[name] = Boolean(saved.settings[name]);
              } else if (LIST_FIELDS.has(name)) {
                next[name] = prioOf(saved.settings[name]);
              } else if (KEY_FIELDS.has(name)) {
                next[name] = '';
              } else {
                next[name] = toStr(saved.settings[name]);
              }
            }
          }
          formFieldsRef.current = next;
          return next;
        });

        if (activePart === 'connections') {
          setFormRoutes((prev) => {
            const next: Record<string, string> = { ...prev };
            for (const tag of servicesRef.current) {
              if (prev[tag] === askedRoutes[tag]) {
                next[tag] = saved.service_defaults?.[tag]?.worker ?? '';
              }
            }
            formRoutesRef.current = next;
            return next;
          });
        }

        say('Saved');
      })();

      inFlightSaveRef.current = { changes, done: promise.catch(() => undefined) };
      return promise;
    },
    [store],
  );

  // Build current draft snapshot (matching settings.js read())
  const readCurrentDraft = useCallback(() => {
    const activePart = partRef.current;
    const currentConfig = configRef.current;
    if (!activePart || !currentConfig) {
      return hubDraftRef.current;
    }

    const sent = inFlightSaveRef.current?.changes ?? {};
    const sentSettings =
      typeof sent['settings'] === 'object' && sent['settings'] !== null
        ? (sent['settings'] as Record<string, unknown>)
        : {};
    const sentSd =
      typeof sent['service_defaults'] === 'object' && sent['service_defaults'] !== null
        ? (sent['service_defaults'] as Record<string, { worker?: string }>)
        : {};

    const afterConfig: SettingsConfig = {
      ...currentConfig,
      settings: { ...currentConfig.settings, ...sentSettings },
      service_defaults: { ...(currentConfig.service_defaults ?? {}), ...sentSd },
    };

    const fields = computePartEdits(activePart, formFieldsRef.current, afterConfig.settings);
    const routed =
      activePart === 'connections'
        ? computeWorkerRoutes(formRoutesRef.current, afterConfig)
        : {};
    const routes: Record<string, string> = {};
    for (const tag of Object.keys(routed)) {
      routes[tag] = formRoutesRef.current[tag] ?? '';
    }

    const errs: Array<readonly [string, string]> = [];
    for (const [k, msg] of Object.entries(fieldErrorsRef.current)) {
      errs.push([k, msg]);
    }
    if (formErrorRef.current) {
      errs.push(['', formErrorRef.current]);
    }

    const rest = restDraftRef.current;
    return {
      fields: { ...(rest?.fields ?? {}), ...fields },
      routes: { ...(rest?.routes ?? {}), ...routes },
      fieldErrors: [...(rest?.fieldErrors ?? []), ...errs],
      baseConfig: rest && isDraftHeld(rest) ? rest.baseConfig : afterConfig,
      save: async (extra?: Record<string, unknown>) => {
        await inFlightSaveRef.current?.done;
        await commitSave(extra, restDraftRef.current);
      },
    };
  }, [commitSave]);

  // Register live reader on the store and persist draft on unmount when staying inside /settings
  useEffect(() => {
    mountedRef.current = true;
    discardedRef.current = false;
    touchedRef.current = false;

    const myReader = {
      read: readCurrentDraft,
      take: (failed: SettingsDraft) => {
        const activePart = partRef.current;
        const currentConfig = configRef.current;
        if (!activePart || !currentConfig) {
          const merged = mergeDraftOver(failed, hubDraftRef.current);
          setHubDraft(merged);
          hubDraftRef.current = merged;
          if (!activePart && currentConfig) {
            void loadData(null, merged);
          }
          return;
        }
        const here = splitDraftForPart(failed, activePart, true);
        const rest = splitDraftForPart(failed, activePart, false);
        const typed = computePartEdits(activePart, formFieldsRef.current, currentConfig.settings);
        const routed = computeWorkerRoutes(formRoutesRef.current, currentConfig);

        if (here) {
          setFormFields((prev) => {
            const next = { ...prev };
            for (const [name, val] of Object.entries(here.fields)) {
              if (!(name in typed)) {
                if (BOOL_FIELDS.has(name)) {
                  next[name] = Boolean(val);
                } else if (LIST_FIELDS.has(name)) {
                  next[name] = prioOf(val);
                } else {
                  next[name] = toStr(val);
                }
              }
            }
            formFieldsRef.current = next;
            return next;
          });
          if (activePart === 'connections') {
            setFormRoutes((prev) => {
              const next = { ...prev };
              for (const [tag, worker] of Object.entries(here.routes)) {
                if (!(tag in routed)) {
                  next[tag] = worker;
                }
              }
              formRoutesRef.current = next;
              return next;
            });
          }
          const movedErrors = computeMovedErrors(here, currentConfig.settings);
          applyRefusals([...movedErrors, ...here.fieldErrors]);
        }

        if (rest && (isDraftHeld(rest) || rest.fieldErrors.length > 0)) {
          const mergedRest = mergeDraftOver(rest, restDraftRef.current);
          setRestDraft(mergedRest);
          restDraftRef.current = mergedRest;
        }
      },
      drop: async () => {
        setHubDraft(null);
        hubDraftRef.current = null;
        setRestDraft(null);
        restDraftRef.current = null;
        if (configRef.current) {
          await loadData(null, null);
        }
      },
    };
    store.setReader(myReader);
    store.setDraft(null);

    const warm = initialWarmRef.current;
    if (warm) {
      present(warm, initialKeptRef.current);
      if (part === 'availability' && warm.runs) {
        scheduleRecheckPoll(warm.runs);
      }
    }
    void loadData(warm);

    return () => {
      if (store.getReader() === myReader) {
        const leavingToSettings =
          typeof location !== 'undefined' && /^#\/settings(\/|$)/.test(location.hash);
        if (!discardedRef.current && leavingToSettings) {
          const snapshot = readCurrentDraft();
          if (snapshot && (isDraftHeld(snapshot) || snapshot.fieldErrors.length > 0)) {
            store.setDraft({
              fields: snapshot.fields,
              routes: snapshot.routes,
              fieldErrors: snapshot.fieldErrors,
              baseConfig: snapshot.baseConfig,
            });
          } else {
            store.setDraft(null);
          }
        }
        store.setReader(null);
      }
      mountedRef.current = false;
      if (pollTimerRef.current !== null) {
        globalThis.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, [applyRefusals, loadData, part, present, readCurrentDraft, scheduleRecheckPoll, store]);

  // Derived edited state for current part
  const currentEdits = useMemo(() => {
    if (!part || !config) {
      return {};
    }
    return computePartEdits(part, formFields, config.settings);
  }, [config, formFields, part]);

  const currentRouted = useMemo(() => {
    if (part !== 'connections' || !config) {
      return {};
    }
    return computeWorkerRoutes(formRoutes, config);
  }, [config, formRoutes, part]);

  const isDirty =
    Object.keys(currentEdits).length > 0 || Object.keys(currentRouted).length > 0;

  const sectionEdited = useCallback(
    (names: readonly string[], includesRoutes = false) => {
      if (names.some((name) => name in currentEdits)) {
        return true;
      }
      if (includesRoutes && Object.keys(currentRouted).length > 0) {
        return true;
      }
      return false;
    },
    [currentEdits, currentRouted],
  );

  // Field change handler
  const updateField = useCallback(
    (name: string, value: string | boolean | string[]) => {
      touchedRef.current = true;
      setFormFields((prev) => {
        const next = { ...prev, [name]: value };
        formFieldsRef.current = next;
        return next;
      });
      clearRefusals();

      // Clear test result if a tested field changed
      for (const what of ['sonarr', 'radarr', 'downloader'] as const) {
        if (TESTED_FIELDS[what].includes(name)) {
          testSeqRef.current[what] += 1;
          setTestStates((prev) => ({
            ...prev,
            [what]: { status: 'idle' },
          }));
        }
      }
    },
    [clearRefusals],
  );

  // Connection test handler
  const handleTestConnection = useCallback(
    async (what: TestedService) => {
      if (testStates[what].status === 'testing') {
        return;
      }
      const seq = ++testSeqRef.current[what];
      const payload: Record<string, string> = {};
      for (const key of TESTED_FIELDS[what]) {
        payload[key] = String(formFieldsRef.current[key] ?? '');
      }
      setTestStates((prev) => ({ ...prev, [what]: { status: 'testing' } }));
      try {
        const answer = await runtime.http.request<{ version?: string | null; services?: number }>(
          TEST_URLS[what],
          {
            method: 'POST',
            body: payload,
          },
        );
        if (!mountedRef.current || seq !== testSeqRef.current[what]) {
          return;
        }
        // Check if edited meanwhile
        if (
          TESTED_FIELDS[what].some(
            (key) => String(formFieldsRef.current[key] ?? '') !== payload[key],
          )
        ) {
          return;
        }
        setTestStates((prev) => ({
          ...prev,
          [what]: { status: 'ok', info: answer },
        }));
        say(connectedSummary(answer));
      } catch (caught: unknown) {
        if (!mountedRef.current || seq !== testSeqRef.current[what]) {
          return;
        }
        if (
          TESTED_FIELDS[what].some(
            (key) => String(formFieldsRef.current[key] ?? '') !== payload[key],
          )
        ) {
          return;
        }
        const msg = caught instanceof Error ? caught.message : String(caught);
        setTestStates((prev) => ({
          ...prev,
          [what]: { status: 'bad', error: msg },
        }));
        say(msg);
      }
    },
    [runtime, testStates],
  );

  // Form submit handler
  const handleSubmit = async (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!config || !part || savingBtn || !isDirty) {
      return;
    }
    if ('proxy_auth_header' in currentEdits || 'proxy_auth_from' in currentEdits) {
      setProxyConfirmOpen(true);
      return;
    }
    setSavingBtn(true);
    try {
      await commitSave();
      clearRefusals();
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const err = caught instanceof Error ? caught : new Error(String(caught));
      const status = caught instanceof HttpError ? caught.status : 0;
      const names = Object.keys(currentEdits);
      const target = status === 400 && names.length === 1 ? (names[0] ?? '') : '';
      applyRefusals([[target, err.message]]);
      say(err.message);
    } finally {
      if (mountedRef.current) {
        setSavingBtn(false);
      }
    }
  };

  // Extra Sonarr instances save (preserves unsaved form edits!)
  const handleSaveSonarrs = useCallback(
    async (sonarrs: SonarrInstance[], announcement: string) => {
      const currentConfig = configRef.current;
      if (!currentConfig) {
        return;
      }
      const mineEdits = computePartEdits('connections', formFieldsRef.current, currentConfig.settings);
      const askedFields = { ...formFieldsRef.current };
      const saved = await store.saveSettings(currentConfig, { settings: { sonarrs } });
      if (!mountedRef.current) {
        return;
      }
      setConfig(saved);
      configRef.current = saved;
      setFormFields((prev) => {
        const next: FormFieldMap = { ...prev };
        for (const name of PART_FIELDS.connections) {
          if (!(name in mineEdits) && sameFormValue(prev[name], askedFields[name])) {
            if (BOOL_FIELDS.has(name)) {
              next[name] = Boolean(saved.settings[name]);
            } else if (KEY_FIELDS.has(name)) {
              next[name] = '';
            } else {
              next[name] = toStr(saved.settings[name]);
            }
          }
        }
        formFieldsRef.current = next;
        return next;
      });
      say(announcement);
    },
    [store],
  );

  // Workers save (preserves unsaved form edits and updates renamed/removed worker routes!)
  const handleSaveWorkers = useCallback(
    async (
      units: Record<string, unknown>,
      announcement: string,
      wasName = '',
      nowName = '',
    ) => {
      const currentConfig = configRef.current;
      if (!currentConfig) {
        return;
      }
      const keep = readCurrentDraft();
      const saved = await store.saveSettings(currentConfig, units);
      if (keep && wasName) {
        const updatedRoutes: Record<string, string> = {};
        for (const [tag, worker] of Object.entries(keep.routes)) {
          if (worker === wasName) {
            if (nowName) {
              updatedRoutes[tag] = nowName;
            }
          } else {
            updatedRoutes[tag] = worker;
          }
        }
        keep.routes = updatedRoutes;
      }
      if (!mountedRef.current) {
        return;
      }
      setConfig(saved);
      configRef.current = saved;
      say(announcement);
      await loadData(null, keep);
    },
    [loadData, readCurrentDraft, store],
  );

  // Account renew session (preserving focus on active action button or heading)
  const renewSession = useCallback(async () => {
    const activeEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const activeAct =
      activeEl && accountGroupRef.current?.contains(activeEl)
        ? activeEl.dataset['act']
        : undefined;
    try {
      const me = await runtime.http.request<SessionPayload>('/api/session');
      if (!mountedRef.current) {
        return;
      }
      setPageError(null);
      setSessionData(me);
      const prevCache = store.getWarmCache();
      if (prevCache) {
        store.setWarmCache({ ...prevCache, me });
      }
      const focusAct = activeAct ?? openerActRef.current;
      openerActRef.current = null;
      if (focusAct) {
        queueMicrotask(() => {
          const nextBtn = accountGroupRef.current?.querySelector<HTMLElement>(
            `[data-act="${focusAct}"]`,
          );
          (nextBtn ?? headingRef.current)?.focus();
        });
      }
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      setPageError(caught instanceof Error ? caught.message : String(caught));
    }
  }, [runtime, store]);

  const handleDeleteApiKey = async () => {
    if (deletingKey) {
      return;
    }
    const ok = await confirm({ title: 'Delete the API key?', action: 'Delete' });
    if (!ok || !mountedRef.current) {
      return;
    }
    setDeletingKey(true);
    try {
      await runtime.http.request('/api/api-key/delete', { method: 'POST', body: {} });
      say('API key deleted');
      await renewSession();
      headingRef.current?.focus();
    } catch (caught: unknown) {
      setPageError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setDeletingKey(false);
    }
  };

  const handleSignOutOthers = async () => {
    if (signingOutOthers) {
      return;
    }
    const ok = await confirm({
      title: 'Sign Out Other Devices?',
      action: 'Sign Out',
      text: 'Every other browser signed in to DownStream has to sign in again.',
    });
    if (!ok || !mountedRef.current) {
      return;
    }
    setSigningOutOthers(true);
    try {
      await runtime.http.request('/api/logout-others', { method: 'POST', body: {} });
      say('Other devices signed out');
    } catch (caught: unknown) {
      setPageError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setSigningOutOthers(false);
    }
  };

  const handleSignOut = async () => {
    if (signingOut) {
      return;
    }
    const ok = await confirm({
      title: 'Sign out of this browser?',
      text: 'Downloads will keep running.',
      action: 'Sign out',
      cancelLabel: 'Cancel',
      danger: true,
    });
    if (!ok) {
      return;
    }
    setSigningOut(true);
    discardedRef.current = true;
    store.setDraft(null);
    const result = await signOut();
    if (!mountedRef.current) {
      return;
    }
    setSigningOut(false);
    if (!result.ok && !result.stale) {
      setPageError(result.error.message);
    }
  };

  const handleOpenWhatsNew = async () => {
    try {
      const data = await runtime.http.request<ChangelogData>('/api/changelog');
      if (!mountedRef.current) {
        return;
      }
      const firstVersion = data.releases?.[0]?.version;
      if (firstVersion) {
        void runtime.http
          .request('/api/news/seen', { method: 'POST', body: { ids: [firstVersion] } })
          .catch(() => undefined);
      }
      setWhatsNewData(data);
    } catch (caught: unknown) {
      if (mountedRef.current) {
        setPageError(caught instanceof Error ? caught.message : String(caught));
      }
    }
  };

  const handleForceRecheck = async (libraryId: 'movies' | 'tv', mode: 'full' | 'partial') => {
    if (pollTimerRef.current !== null) {
      globalThis.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    recheckRevRef.current += 1;
    setStartingRechecks((prev) => new Set([...prev, libraryId]));
    try {
      const nextState = await runtime.http.request<RecheckLibraryState>(RECHECKS_URL, {
        method: 'POST',
        body: { library: libraryId, mode },
      });
      if (!mountedRef.current) {
        return;
      }
      setPageError(null);
      setRechecks((prev) => ({
        ...prev,
        [libraryId]: { ...(prev[libraryId] ?? {}), ...nextState },
      }));
    } catch (caught: unknown) {
      if (mountedRef.current) {
        setPageError(caught instanceof Error ? caught.message : String(caught));
      }
    } finally {
      if (mountedRef.current) {
        setStartingRechecks((prev) => {
          const next = new Set(prev);
          next.delete(libraryId);
          return next;
        });
        scheduleRecheckPoll({ [libraryId]: { running: { mode, checked: 0, skipped: 0, failed: 0, total: 1 } } });
      }
    }
  };

  // Focus helper for service priority buttons
  const focusPrioSelector = (selector: string) => {
    queueMicrotask(() => {
      const box = prioBoxRef.current;
      if (!box) {
        return;
      }
      const target =
        box.querySelector<HTMLElement>(selector) ??
        box.querySelector<HTMLElement>('[data-prio-pick], button:not(:disabled)');
      target?.focus();
    });
  };

  // Priority list state & available services
  const prioList = useMemo(
    () => prioOf(formFields['service_priority']),
    [formFields],
  );
  const availPrioServices = useMemo(
    () => services.filter((tag) => !prioList.includes(tag)),
    [prioList, services],
  );
  const effectivePrioPick = availPrioServices.includes(prioPick)
    ? prioPick
    : (availPrioServices[0] ?? '');

  // Helper to render text/number/url/password field bound to formFields
  const renderField = (
    name: string,
    label: string,
    options: {
      of?: string;
      type?: string;
      placeholder?: string;
      min?: number;
      max?: number;
      maxLength?: number;
      hidden?: boolean;
      ariaLabel?: string;
    } = {},
  ) => {
    const val = String(formFields[name] ?? '');
    const isKey = KEY_FIELDS.has(name);
    const keySet = isKey && Boolean(config?.settings[`${name}_set`]);
    const ariaLabel = options.ariaLabel ?? (options.of ? `${options.of} ${label}` : undefined);
    const placeholderVal = isKey ? (keySet ? MASK : undefined) : options.placeholder;
    const node = (
      <Field
        key={name}
        name={name}
        label={label}
        type={options.type ?? (isKey ? 'password' : 'text')}
        value={val}
        error={fieldErrors[name]}
        autoComplete="off"
        spellCheck={false}
        {...(placeholderVal !== undefined ? { placeholder: placeholderVal } : {})}
        {...(options.min !== undefined ? { min: options.min } : {})}
        {...(options.max !== undefined ? { max: options.max } : {})}
        inputProps={{
          ...(ariaLabel ? { 'aria-label': ariaLabel } : {}),
          ...(options.maxLength !== undefined ? { maxLength: options.maxLength } : {}),
        }}
        onChange={(e) => {
          updateField(name, e.target.value);
        }}
      />
    );
    if (options.hidden) {
      return (
        <div key={name} hidden>
          {node}
        </div>
      );
    }
    return node;
  };

  const renderToggle = (name: string, label: string) => (
    <label className="cell" key={name}>
      <span>{label}</span>
      <input
        className="switch"
        type="checkbox"
        role="switch"
        name={name}
        checked={Boolean(formFields[name])}
        onChange={(e) => {
          updateField(name, e.target.checked);
        }}
      />
    </label>
  );

  const renderConnectionBadge = (what: TestedService) => {
    const ts = testStates[what];
    if (ts.status !== 'ok' || !ts.info) {
      return null;
    }
    return (
      <span className="status ok">
        <Glyph tone="ok" icon="check" />
        {connectedSummary(ts.info)}
      </span>
    );
  };

  const renderTestRow = (what: TestedService, displayName: string) => {
    const ts = testStates[what];
    return (
      <div className="cell">
        <div data-tested="">
          {ts.status === 'testing' ? (
            <span className="status">
              <span className="spin" aria-hidden="true" />
              Testing
            </span>
          ) : ts.status === 'bad' ? (
            <div className="s bad">{ts.error}</div>
          ) : (
            <span className="quiet">Connection</span>
          )}
        </div>
        <div className="trail">
          <button
            className="btn sm"
            type="button"
            data-test={what}
            aria-label={`Test ${displayName}`}
            aria-disabled={ts.status === 'testing' ? 'true' : undefined}
            onClick={() => {
              void handleTestConnection(what);
            }}
          >
            Test
          </button>
        </div>
      </div>
    );
  };

  const renderLibrarySection = (lib: LibrarySpec) => {
    const state = rechecks[lib.id];
    const eligible = state?.services ?? [];
    const selected = prioOf(formFields[lib.services]);
    const allTags = [...new Set([...eligible, ...selected])];
    const isLibEdited = sectionEdited([lib.days, lib.mode, lib.scope, lib.services]);
    const run = state?.running ?? null;
    const last = state?.last ?? null;
    const isStarting = startingRechecks.has(lib.id);

    const issue = !state
      ? 'Status unavailable'
      : !state.connected
        ? `Set up ${lib.id === 'movies' ? 'Radarr' : 'Sonarr'} in Connections`
        : eligible.length === 0 || (selected.length > 0 && !selected.some((t) => eligible.includes(t)))
          ? 'No selected services available'
          : '';

    const messageParts = [
      issue,
      isStarting
        ? 'Starting recheck…'
        : run
          ? `Running ${run.mode} recheck · ${String(run.checked + run.skipped + run.failed)} of ${String(run.total)}`
          : isLibEdited
            ? 'Save changes before rechecking'
            : '',
      last
        ? `Last ${last.mode} recheck · ${when(last.finished_at * 1000)} · ${String(last.checked)} checked · ${String(last.skipped)} skipped · ${String(last.failed)} failed`
        : 'No rechecks yet',
      last?.error ?? '',
    ].filter(Boolean);
    const statusText = messageParts.join(' · ');
    const statusBad = Boolean(issue || last?.failed || last?.error);
    const forceDisabled = Boolean(issue || isLibEdited || run || isStarting);

    return (
      <section key={lib.id} aria-labelledby={`set-${lib.id}`} data-library={lib.id}>
        <div className="sec">
          <h2 id={`set-${lib.id}`} data-edited={isLibEdited ? '' : undefined}>
            {lib.label}
          </h2>
        </div>
        <div className="group">
          {renderField(lib.days, 'Recheck Every (days, 0 for Off)', {
            type: 'number',
            min: 0,
            max: 365,
            ariaLabel: `${lib.label} Recheck Every (days, 0 for Off)`,
          })}
          <div className="fcell">
            <label htmlFor={lib.mode}>Scheduled Recheck</label>
            <select
              className="field"
              id={lib.mode}
              name={lib.mode}
              aria-label={`${lib.label} Scheduled Recheck`}
              value={String(formFields[lib.mode] ?? 'partial')}
              onChange={(e) => {
                updateField(lib.mode, e.target.value);
              }}
            >
              <option value="partial">Partial (changes only)</option>
              <option value="full">Full</option>
            </select>
          </div>
          <div className="fcell">
            <label htmlFor={lib.scope}>Titles</label>
            <select
              className="field"
              id={lib.scope}
              name={lib.scope}
              aria-label={`${lib.label} Titles`}
              value={String(formFields[lib.scope] ?? 'all')}
              onChange={(e) => {
                updateField(lib.scope, e.target.value);
              }}
            >
              <option value="all">All</option>
              <option value="monitored">Monitored</option>
              <option value="missing">Missing</option>
            </select>
          </div>
          <details data-tags="">
            <summary className="cell go">
              <span>Services</span>
              <span className="trail">
                <span data-selection="">
                  {selected.length > 0 ? `${String(selected.length)} selected` : 'All configured'}
                </span>
                <Icon name="chev" className="chev" />
              </span>
            </summary>
            <button
              type="button"
              className="cell go"
              data-all=""
              onClick={() => {
                updateField(lib.services, []);
              }}
            >
              All Configured Services
            </button>
            {allTags.map((tag) => (
              <label className="cell" key={tag}>
                <span>
                  {svcLabel(tag)}
                  {eligible.includes(tag) ? '' : ' (Unavailable)'}
                </span>
                <input
                  type="checkbox"
                  className="switch"
                  value={tag}
                  checked={selected.includes(tag)}
                  onChange={(e) => {
                    const next = e.target.checked
                      ? [...selected, tag]
                      : selected.filter((item) => item !== tag);
                    updateField(lib.services, next);
                  }}
                />
              </label>
            ))}
          </details>
          <div className="cell">
            <div className={statusBad ? 's bad' : 's'} role="status" aria-live="polite">
              {statusText}
            </div>
          </div>
          <button
            type="button"
            className="cell go"
            data-force="full"
            disabled={forceDisabled}
            onClick={() => {
              void handleForceRecheck(lib.id, 'full');
            }}
          >
            Force full recheck
          </button>
          <button
            type="button"
            className="cell go"
            data-force="partial"
            disabled={forceDisabled}
            onClick={() => {
              void handleForceRecheck(lib.id, 'partial');
            }}
          >
            Force partial recheck
          </button>
        </div>
      </section>
    );
  };

  // Back link and titlebar (kept mounted across loading -> loaded so h1 preserves focus)
  const prioAddId = useId();
  const backLink = part ? (
    <div className="navrow">
      <Link className="back" to="/settings" viewTransition>
        <Icon name="back" />
        Settings
      </Link>
    </div>
  ) : null;

  if (loadError !== null) {
    return (
      <>
        {backLink}
        <FailedScreen
          label={partName}
          title={`Can’t Load ${partName}`}
          message={loadError}
          showSignOut={!part}
          signingOut={signingOut}
          onSignOut={() => {
            void handleSignOut();
          }}
          onRetry={() => {
            setLoadError(null);
            setLoading(true);
            void loadData(null);
          }}
        />
      </>
    );
  }

  const header = (
    <>
      {backLink}
      <div className="titlebar">
        <h1 ref={headingRef} className="large" id="view-h" tabIndex={-1}>
          {partName}
        </h1>
      </div>
    </>
  );

  const leaveSheet = (
    <SettingsLeaveSheet
      store={store}
      onDiscard={() => {
        discardedRef.current = true;
        setHubDraft(null);
        hubDraftRef.current = null;
        setRestDraft(null);
        restDraftRef.current = null;
      }}
      onRefuse={(message, targetField) => {
        if (!part) {
          const cur = hubDraftRef.current;
          if (cur) {
            const updated: SettingsDraft = {
              ...cur,
              fieldErrors: [[targetField, message]],
            };
            setHubDraft(updated);
            hubDraftRef.current = updated;
          }
          return;
        }
        applyRefusals([[targetField, message]]);
      }}
    />
  );

  if (part === 'display') {
    const themeOptions: ReadonlyArray<{ readonly value: ThemePreference; readonly label: string }> = [
      { value: 'light', label: 'Light' },
      { value: 'dark', label: 'Dark' },
      { value: 'system', label: 'System' },
    ];
    return (
      <>
        {header}
        <div className="settings">
          <section aria-labelledby="set-appearance">
            <div className="sec">
              <h2 id="set-appearance">Appearance</h2>
            </div>
            <div className="group">
              <div className="fcell">
                <span className="theme-label">Theme</span>
                <div className="theme-seg" role="group" aria-label="Appearance">
                  {themeOptions.map((opt) => (
                    <button
                      key={opt.value}
                      type="button"
                      className="theme-opt"
                      aria-pressed={themePref === opt.value}
                      onClick={() => {
                        setThemePref(setThemePreference(opt.value));
                        say(`Appearance set to ${opt.label}`);
                      }}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>
            </div>
          </section>
        </div>
        {leaveSheet}
      </>
    );
  }

  if (loading || !config) {
    return (
      <>
        {header}
        {part ? (
          <div className="two">
            <div>
              <Skeleton rows={4} />
            </div>
            <div>
              <Skeleton rows={2} />
            </div>
          </div>
        ) : (
          <Skeleton rows={PARTS.length} />
        )}
        <span className="sr" role="status">
          Loading settings
        </span>
        {leaveSheet}
      </>
    );
  }

  // Hub view (`part === undefined`)
  if (!part) {
    const C = config.settings;
    const apiKey = sessionData?.api_key ?? { set: false, created: null };
    const linkState = (what: 'sonarr' | 'downloader'): string => {
      const h: HealthItem | undefined = health[what];
      if (h?.ok) {
        return 'Connected';
      }
      if (h?.ok === false) {
        return 'Not Connected';
      }
      return 'Not Checked';
    };
    const syncHours = C.sync_every_hours;
    const isDown = health.sonarr?.ok === false || health.downloader?.ok === false;
    const profilesCount = (config.quality_ladders ?? []).filter((l) => Boolean(l.profile)).length;
    const audioText = audioSummary(C);
    const themeLabel =
      themePref === 'light' ? 'Light' : themePref === 'dark' ? 'Dark' : 'System';
    const servicesAlertCount = Object.values(appState?.authentication ?? {}).filter((info) =>
      Boolean(info['needs_user_action']),
    ).length;
    const languagesPending = counts?.audio_questions ?? 0;

    interface SettingsHubItem {
      readonly key: string;
      readonly to: string;
      readonly label: string;
      readonly summary?: string;
      readonly summaryBad?: boolean;
      readonly draftPart?: string;
      readonly badgeCount?: number;
    }

    const hubItems: readonly SettingsHubItem[] = [
      {
        key: 'account',
        to: '/settings/account',
        label: 'Account',
        draftPart: 'account',
        summary: [
          sessionData?.password_changed ? `Password Changed ${day(sessionData.password_changed)}` : '',
          apiKey.set && apiKey.created ? `API Key Created ${day(apiKey.created)}` : 'No API Key',
        ]
          .filter(Boolean)
          .join(' · '),
      },
      {
        key: 'audio',
        to: '/settings/audio',
        label: 'Audio preferences',
        summary: audioText || 'Default',
      },
      {
        key: 'automation',
        to: '/settings/automation',
        label: 'Automation',
        draftPart: 'automation',
        summary: syncHours
          ? `Sync Every ${String(syncHours)} ${syncHours === 1 ? 'Hour' : 'Hours'}`
          : '',
      },
      {
        key: 'availability',
        to: '/settings/availability',
        label: 'Availability',
        draftPart: 'availability',
        summary: LIBRARIES.map((lib) => {
          const d = C[lib.days];
          return `${lib.label} ${d ? `every ${String(d)}d` : 'Off'}`;
        }).join(' · '),
      },
      {
        key: 'backups',
        to: '/settings/backups',
        label: 'Backups',
        summary: `Automatic Backups ${backupsSummary(C)}`,
      },
      {
        key: 'connections',
        to: '/settings/connections',
        label: 'Connections',
        draftPart: 'connections',
        summary: `Sonarr ${linkState('sonarr')} · Downloader ${linkState('downloader')}`,
        summaryBad: isDown,
      },
      {
        key: 'devices',
        to: '/services/devices',
        label: 'Devices',
      },
      {
        key: 'display',
        to: '/settings/display',
        label: 'Display',
        summary: `Appearance ${themeLabel}`,
      },
      {
        key: 'profiles',
        to: '/settings/profiles',
        label: 'Download Profiles',
        summary: `${String(profilesCount)} Saved · Quality ${qualitySummary(C)}`,
      },
      {
        key: 'downloader',
        to: '/settings/downloader',
        label: 'Downloader',
        summary: linkState('downloader'),
        summaryBad: health.downloader?.ok === false,
      },
      {
        key: 'languages',
        to: '/downloads/languages',
        label: 'Languages',
        summary:
          languagesPending > 0
            ? `${String(languagesPending)} waiting for choice`
            : 'All resolved',
        badgeCount: languagesPending,
      },
      {
        key: 'maintenance',
        to: '/settings/maintenance',
        label: 'Maintenance',
        draftPart: 'maintenance',
        summary: `Automatic Backups ${backupsSummary(C)}`,
      },
      {
        key: 'notifications',
        to: '/settings/notifications',
        label: 'Notification delivery',
      },
      {
        key: 'services',
        to: '/services',
        label: 'Services',
        ...(servicesAlertCount > 0
          ? { summary: `${String(servicesAlertCount)} need sign-in` }
          : {}),
        summaryBad: servicesAlertCount > 0,
        badgeCount: servicesAlertCount,
      },
      {
        key: 'stats',
        to: '/downloads/stats',
        label: 'Statistics',
      },
    ];

    return (
      <>
        {header}
        <p className="fnote bad" data-err="" role="alert">
          {pageError ? (
            <>
              <Icon name="alert" />
              {pageError}
            </>
          ) : null}
        </p>
        <div className="settings">
          <div className="group">
            {hubItems.map((item) => {
              const hasUnsaved = item.draftPart
                ? partHasDraftEdits(hubDraft, item.draftPart)
                : false;
              return (
                <Link className="cell go" key={item.key} to={item.to}>
                  <div>
                    <div className="t">{item.label}</div>
                    {item.summary ? (
                      <div className={`s ell${item.summaryBad ? ' bad' : ''}`}>
                        {item.summary}
                      </div>
                    ) : null}
                  </div>
                  <span className="trail">
                    {hasUnsaved ? <span className="status warn">Unsaved</span> : null}
                    {item.badgeCount && item.badgeCount > 0 ? (
                      <span className="dot num">{item.badgeCount}</span>
                    ) : null}
                    <Icon name="chev" className="chev" />
                  </span>
                </Link>
              );
            })}
          </div>
        </div>
        {leaveSheet}
      </>
    );
  }

  // Part columns
  let leftCol: ReactNode;
  let rightCol: ReactNode;

  if (part === 'connections') {
    const dlMode = String(formFields['downloader_mode'] ?? config.settings.downloader_mode ?? 'remote');
    const workers = config.settings.workers ?? [];
    const hasWorkers =
      workers.length > 0 ||
      Object.values(config.service_defaults ?? {}).some((entry) => Boolean(entry.worker));

    const workerOptions = (current: string): Array<readonly [string, string]> => {
      const opts: Array<readonly [string, string]> = [
        ['', 'Built-in'],
        ...workers.map(
          (w): readonly [string, string] => [
            w.name,
            w.enabled === false ? `${w.name} (Disabled)` : w.name,
          ],
        ),
      ];
      if (current && !opts.some(([val]) => val === current)) {
        opts.push([current, current]);
      }
      return opts;
    };

    leftCol = (
      <>
        <section aria-labelledby="set-sonarr">
          <div className="sec">
            <h2
              id="set-sonarr"
              data-edited={
                sectionEdited([
                  'sonarr_url',
                  'sonarr_api_key',
                  'sonarr_downloads',
                  'sonarr_name',
                  'sonarr_public_url',
                ])
                  ? ''
                  : undefined
              }
            >
              Sonarr
            </h2>
            {renderConnectionBadge('sonarr')}
          </div>
          <div className="group">
            {renderField('sonarr_url', 'URL', { type: 'url', of: 'Sonarr' })}
            {renderField('sonarr_api_key', 'API Key', { of: 'Sonarr' })}
            {renderField('sonarr_downloads', 'Downloads Folder', { of: 'Sonarr' })}
            {renderField('sonarr_name', 'Instance Name', { of: 'Sonarr' })}
            {renderField('sonarr_public_url', 'Browser Address', { type: 'url', of: 'Sonarr' })}
            {renderTestRow('sonarr', 'Sonarr')}
            <button
              className="cell go"
              type="button"
              data-connect-sonarr=""
              onClick={() => {
                setInstantUpdatesOpen(true);
              }}
            >
              <span>Set Up Instant Updates</span>
              <span className="trail">
                <Icon name="chev" className="chev" />
              </span>
            </button>
            {(config.settings.sonarrs ?? []).map((inst, idx) => (
              <button
                className="cell go"
                type="button"
                key={`${inst.name}-${String(idx)}`}
                data-sonarr-edit={String(idx)}
                onClick={() => {
                  setSonarrIdx(idx);
                }}
              >
                <div>
                  <div className="t">{inst.name}</div>
                  <div className="s ell">{inst.url}</div>
                </div>
                <span className="trail">
                  <Icon name="chev" className="chev" />
                </span>
              </button>
            ))}
            <button
              className="cell go"
              type="button"
              data-sonarr-edit="-1"
              onClick={() => {
                setSonarrIdx(-1);
              }}
            >
              <span>Add Sonarr Instance</span>
              <span className="trail">
                <Icon name="plus" />
              </span>
            </button>
          </div>
        </section>

        <section aria-labelledby="set-radarr">
          <div className="sec">
            <h2
              id="set-radarr"
              data-edited={
                sectionEdited(['radarr_url', 'radarr_api_key', 'radarr_downloads'])
                  ? ''
                  : undefined
              }
            >
              Radarr
            </h2>
            {renderConnectionBadge('radarr')}
          </div>
          <div className="group">
            {renderField('radarr_url', 'URL', { type: 'url', of: 'Radarr' })}
            {renderField('radarr_api_key', 'API Key', { of: 'Radarr' })}
            {renderField('radarr_downloads', 'Downloads Folder', { of: 'Radarr' })}
            {renderTestRow('radarr', 'Radarr')}
          </div>
        </section>

        <section aria-labelledby="set-downloader">
          <div className="sec">
            <h2
              id="set-downloader"
              data-edited={
                sectionEdited([
                  'downloader_mode',
                  'downloader_url',
                  'downloader_api_key',
                  'downloader_downloads',
                  'downloader_command',
                  'cookies_dir',
                  'cache_dir',
                  'downloader_config_dir',
                ])
                  ? ''
                  : undefined
              }
            >
              Downloader
            </h2>
            {renderConnectionBadge('downloader')}
          </div>
          <div className="group">
            <fieldset className="fcell">
              <legend>Runs</legend>
              <div className="seg">
                {(['remote', 'local'] as const).map((modeVal) => (
                  <label key={modeVal}>
                    <input
                      type="radio"
                      name="downloader_mode"
                      value={modeVal}
                      checked={dlMode === modeVal}
                      onChange={() => {
                        updateField('downloader_mode', modeVal);
                      }}
                    />
                    {modeVal === 'remote' ? 'Remote' : 'Local'}
                  </label>
                ))}
              </div>
            </fieldset>
            {renderField('downloader_url', 'URL', {
              type: 'url',
              of: 'Downloader',
              hidden: dlMode !== 'remote',
            })}
            {renderField('downloader_api_key', 'API Key', {
              of: 'Downloader',
              hidden: dlMode !== 'remote',
            })}
            {renderField('downloader_downloads', 'Downloads Folder', {
              of: 'Downloader',
              placeholder: config.settings.downloads ?? '',
              hidden: dlMode !== 'remote',
            })}
            {renderField('downloader_command', 'Command', {
              placeholder: 'downloader',
              hidden: dlMode !== 'local',
            })}
            {renderField('cookies_dir', 'Cookies Folder')}
            {renderField('cache_dir', 'Cache Folder')}
            {renderField('downloader_config_dir', 'Config Folder')}
            {renderTestRow('downloader', 'Downloader')}
            <GoRow to="/settings/downloader" label="Tools and Log" />
          </div>
        </section>
      </>
    );

    rightCol = (
      <>
        <section aria-labelledby="set-workers">
          <div className="sec">
            <h2 id="set-workers">Workers</h2>
          </div>
          <div className="group">
            {workers.map((worker, idx) => (
              <button
                className="cell go"
                type="button"
                key={`${worker.name}-${String(idx)}`}
                data-worker-edit={String(idx)}
                onClick={() => {
                  setWorkerIdx(idx);
                }}
              >
                <div>
                  <div className="t">{worker.name}</div>
                  <div className="s ell">
                    {worker.url}
                    {worker.enabled === false ? ' · Disabled' : ''}
                  </div>
                </div>
                <span className="trail">
                  <Icon name="chev" className="chev" />
                </span>
              </button>
            ))}
            <button
              className="cell go"
              type="button"
              data-worker-edit="-1"
              onClick={() => {
                setWorkerIdx(-1);
              }}
            >
              <span>Add Worker</span>
              <span className="trail">
                <Icon name="plus" />
              </span>
            </button>
          </div>
        </section>

        {hasWorkers && services.length > 0 ? (
          <section aria-labelledby="set-wk-svc">
            <div className="sec">
              <h2
                id="set-wk-svc"
                data-edited={sectionEdited([], true) ? '' : undefined}
              >
                Service Routing
              </h2>
            </div>
            <div className="group">
              {services.map((tag, idx) => {
                const current = formRoutes[tag] ?? '';
                return (
                  <div className="fcell" key={tag}>
                    <label htmlFor={`wk-svc-${String(idx)}`}>{svcLabel(tag)}</label>
                    <select
                      className="field"
                      id={`wk-svc-${String(idx)}`}
                      data-svc-worker={tag}
                      value={current}
                      onChange={(e) => {
                        touchedRef.current = true;
                        const nextVal = e.target.value;
                        setFormRoutes((prev) => {
                          const next = { ...prev, [tag]: nextVal };
                          formRoutesRef.current = next;
                          return next;
                        });
                        clearRefusals();
                      }}
                    >
                      {workerOptions(current).map(([val, label]) => (
                        <option key={val} value={val}>
                          {label}
                        </option>
                      ))}
                    </select>
                  </div>
                );
              })}
            </div>
          </section>
        ) : null}
      </>
    );
  } else if (part === 'downloads') {
    const defaultFlagCount = Object.keys(config.defaults ?? {}).length;
    leftCol = (
      <>
        <section aria-labelledby="set-ds">
          <div className="sec">
            <h2
              id="set-ds"
              data-edited={
                sectionEdited(['downloads', 'min_free_gb', 'tmdb_api_key', 'country', 'timezone'])
                  ? ''
                  : undefined
              }
            >
              DownStream
            </h2>
          </div>
          <div className="group">
            {renderField('downloads', 'Downloads Folder', { of: 'DownStream' })}
            {renderField('min_free_gb', 'Minimum Free Disk (GB)', {
              type: 'number',
              min: 0,
              max: 100000,
            })}
            {renderField('tmdb_api_key', 'TMDB API Key')}
            {renderField('country', 'Country', { maxLength: 2, placeholder: 'AU' })}
            {renderField('timezone', 'Time Zone', { placeholder: 'Australia/Melbourne' })}
          </div>
        </section>

        <section aria-labelledby="set-movies">
          <div className="sec">
            <h2
              id="set-movies"
              data-edited={sectionEdited(['movie_audio', 'movie_subtitles']) ? '' : undefined}
            >
              Movies
            </h2>
          </div>
          <div className="group">
            {renderField('movie_audio', 'Audio Languages', { placeholder: 'en, fr' })}
            {renderField('movie_subtitles', 'Subtitle Languages', { placeholder: 'en' })}
          </div>
        </section>
      </>
    );

    rightCol = (
      <>
        <section aria-labelledby="set-dl">
          <div className="sec">
            <h2 id="set-dl">Downloading</h2>
          </div>
          <div className="group">
            <GoRow
              to="/settings/quality"
              label="Quality"
              trail={<span className="ell">{qualitySummary(config.settings)}</span>}
            />
            <GoRow
              to="/settings/audio"
              label="Audio"
              trail={<span className="ell">{audioSummary(config.settings)}</span>}
            />
            <GoRow
              to="/settings/options"
              label="Download Options"
              trail={defaultFlagCount > 0 ? `${String(defaultFlagCount)} flags` : undefined}
            />
          </div>
        </section>

        <section aria-labelledby="set-prio">
          <div className="sec">
            <h2
              id="set-prio"
              data-edited={sectionEdited(['service_priority']) ? '' : undefined}
            >
              Service Priority
            </h2>
          </div>
          <div className="group" data-prio="" ref={prioBoxRef}>
            {prioList.length > 0 ? (
              prioList.map((tag, idx) => (
                <div className="cell lead prio-row" key={tag}>
                  <span className="prio-n num" aria-hidden="true">
                    {idx + 1}
                  </span>
                  <span className="t ell">{svcLabel(tag)}</span>
                  <div className="prio-a">
                    <button
                      type="button"
                      className="icon-btn"
                      data-prio-mv="-1"
                      data-i={String(idx)}
                      aria-label={`Move ${svcLabel(tag)} Up`}
                      disabled={idx === 0}
                      onClick={() => {
                        const target = idx - 1;
                        if (target < 0) {
                          return;
                        }
                        const next = [...prioList];
                        const curTag = next[idx];
                        const swapTag = next[target];
                        if (curTag === undefined || swapTag === undefined) {
                          return;
                        }
                        next[idx] = swapTag;
                        next[target] = curTag;
                        updateField('service_priority', next);
                        focusPrioSelector(
                          `[data-prio-mv="-1"][data-i="${String(target)}"]:not(:disabled), [data-prio-mv][data-i="${String(target)}"]:not(:disabled)`,
                        );
                        say(`${svcLabel(curTag)} moved to ${String(target + 1)}`);
                      }}
                    >
                      <Icon name="up" className="b" />
                    </button>
                    <button
                      type="button"
                      className="icon-btn"
                      data-prio-mv="1"
                      data-i={String(idx)}
                      aria-label={`Move ${svcLabel(tag)} Down`}
                      disabled={idx === prioList.length - 1}
                      onClick={() => {
                        const target = idx + 1;
                        if (target >= prioList.length) {
                          return;
                        }
                        const next = [...prioList];
                        const curTag = next[idx];
                        const swapTag = next[target];
                        if (curTag === undefined || swapTag === undefined) {
                          return;
                        }
                        next[idx] = swapTag;
                        next[target] = curTag;
                        updateField('service_priority', next);
                        focusPrioSelector(
                          `[data-prio-mv="1"][data-i="${String(target)}"]:not(:disabled), [data-prio-mv][data-i="${String(target)}"]:not(:disabled)`,
                        );
                        say(`${svcLabel(curTag)} moved to ${String(target + 1)}`);
                      }}
                    >
                      <Icon name="up" className="b flip" />
                    </button>
                    <button
                      type="button"
                      className="icon-btn"
                      data-prio-rm={String(idx)}
                      aria-label={`Remove ${svcLabel(tag)}`}
                      onClick={() => {
                        const next = prioList.filter((_, j) => j !== idx);
                        updateField('service_priority', next);
                        focusPrioSelector(
                          `[data-prio-rm="${String(Math.min(idx, next.length - 1))}"], [data-prio-pick]`,
                        );
                        say(`${svcLabel(tag)} removed`);
                      }}
                    >
                      <Icon name="trash" />
                    </button>
                  </div>
                </div>
              ))
            ) : (
              <div className="cell">
                <span className="quiet">No priority order set</span>
              </div>
            )}
            {availPrioServices.length > 0 ? (
              <div className="fcell">
                <label htmlFor={prioAddId}>Add Service</label>
                <div className="frow">
                  <select
                    className="field"
                    id={prioAddId}
                    data-prio-pick=""
                    value={effectivePrioPick}
                    onChange={(e) => {
                      setPrioPick(e.target.value);
                    }}
                  >
                    {availPrioServices.map((tag) => (
                      <option key={tag} value={tag}>
                        {svcLabel(tag)}
                      </option>
                    ))}
                  </select>
                  <button
                    className="btn sm"
                    type="button"
                    data-prio-add=""
                    onClick={() => {
                      if (!effectivePrioPick || prioList.includes(effectivePrioPick)) {
                        return;
                      }
                      const next = [...prioList, effectivePrioPick];
                      updateField('service_priority', next);
                      focusPrioSelector('[data-prio-pick], [data-prio-mv]');
                      say(`${svcLabel(effectivePrioPick)} added`);
                    }}
                  >
                    Add
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        </section>
      </>
    );
  } else if (part === 'automation') {
    leftCol = (
      <section aria-labelledby="set-auto">
        <div className="sec">
          <h2
            id="set-auto"
            data-edited={
              sectionEdited([
                'sync_every_hours',
                'auto_days',
                'burst_every_seconds',
                'burst_minutes',
                'late_warning_hours',
                'downloads_at_once',
                'release_learn',
              ])
                ? ''
                : undefined
            }
          >
            Syncing
          </h2>
        </div>
        <div className="group">
          {renderField('sync_every_hours', 'Sync Every (hours)', {
            type: 'number',
            min: 1,
            max: 24,
          })}
          {renderField('auto_days', 'Auto-Download Window (days)', {
            type: 'number',
            min: 1,
            max: 90,
          })}
          {renderField('burst_every_seconds', 'Frequent Release Checks (seconds)', {
            type: 'number',
            min: 10,
            max: 600,
          })}
          {renderField('burst_minutes', 'Frequent Release Checks For (minutes)', {
            type: 'number',
            min: 1,
            max: 120,
          })}
          {renderField('late_warning_hours', 'Late Warning (hours)', {
            type: 'number',
            min: 0,
            max: 720,
          })}
          {renderField('downloads_at_once', 'Downloads at Once', {
            type: 'number',
            min: 0,
            max: 10,
          })}
          {renderToggle('release_learn', 'Learn Release Times')}
        </div>
      </section>
    );

    rightCol = (
      <>
        <section aria-labelledby="set-win">
          <div className="sec">
            <h2
              id="set-win"
              data-edited={
                sectionEdited(['download_from', 'download_to', 'download_window_bursts'])
                  ? ''
                  : undefined
              }
            >
              Download Window
            </h2>
          </div>
          <div className="group">
            {renderField('download_from', 'Download Window Start', { placeholder: '01:00' })}
            {renderField('download_to', 'Download Window End', { placeholder: '06:00' })}
            {renderToggle('download_window_bursts', 'Frequent Release Checks Inside Window Only')}
          </div>
        </section>

        <section aria-labelledby="set-after">
          <div className="sec">
            <h2
              id="set-after"
              data-edited={
                sectionEdited(['download_only', 'leftovers_days', 'after_download_url'])
                  ? ''
                  : undefined
              }
            >
              After Downloading
            </h2>
          </div>
          <div className="group">
            {renderToggle('download_only', 'Download Only (Skip Sonarr Import)')}
            {renderField('leftovers_days', 'Keep Unimported Downloads (days)', {
              type: 'number',
              min: 0,
              max: 365,
            })}
            {renderField('after_download_url', 'After-Download Webhook', {
              type: 'url',
              placeholder: 'https://',
            })}
            <GoRow to="/settings/notifications" label="Notifications" />
          </div>
        </section>
      </>
    );
  } else if (part === 'availability') {
    const moviesLib = LIBRARIES[0];
    const tvLib = LIBRARIES[1];
    leftCol = moviesLib ? renderLibrarySection(moviesLib) : null;
    rightCol = tvLib ? renderLibrarySection(tvLib) : null;
  } else if (part === 'maintenance') {
    leftCol = (
      <section aria-labelledby="set-hist">
        <div className="sec">
          <h2
            id="set-hist"
            data-edited={sectionEdited(['history_days', 'history_keep', 'debug']) ? '' : undefined}
          >
            History
          </h2>
        </div>
        <div className="group">
          {renderField('history_days', 'History Days', { type: 'number', min: 1, max: 3650 })}
          {renderField('history_keep', 'History Keep', { type: 'number', min: 10, max: 5000 })}
          {renderToggle('debug', 'Debug Mode')}
        </div>
      </section>
    );

    rightCol = (
      <>
        <section aria-labelledby="set-bk">
          <div className="sec">
            <h2 id="set-bk">Backup</h2>
          </div>
          <div className="group">
            <button
              className="cell go"
              type="button"
              data-act="backup"
              onClick={() => {
                setDownloadBackupOpen(true);
              }}
            >
              <span>Download Backup</span>
              <span className="trail">
                <Icon name="chev" className="chev" />
              </span>
            </button>
            <button
              className="cell go"
              type="button"
              data-act="restore"
              onClick={() => {
                setRestoreBackupOpen(true);
              }}
            >
              <span>Restore From Backup</span>
              <span className="trail">
                <Icon name="chev" className="chev" />
              </span>
            </button>
            <GoRow
              to="/settings/backups"
              label="Automatic Backups"
              trail={backupsSummary(config.settings)}
            />
          </div>
        </section>

        <section aria-labelledby="set-about">
          <div className="sec">
            <h2 id="set-about">About</h2>
          </div>
          <div className="group">
            <button
              className="cell go"
              type="button"
              data-act="news"
              onClick={() => {
                void handleOpenWhatsNew();
              }}
            >
              <span>What’s New</span>
              <span className="trail">
                <Icon name="chev" className="chev" />
              </span>
            </button>
          </div>
        </section>
      </>
    );
  } else {
    // part === 'account'
    const apiKey = sessionData?.api_key ?? { set: false, created: null };
    leftCol = (
      <section aria-labelledby="set-acct">
        <div className="sec">
          <h2 id="set-acct">Account</h2>
        </div>
        <div className="group" data-account="" ref={accountGroupRef}>
          <button
            className="cell go"
            type="button"
            data-act="password"
            onClick={() => {
              openerActRef.current = 'password';
              setChangePwOpen(true);
            }}
          >
            <span>Password</span>
            <span className="trail">
              {sessionData?.password_changed ? `Changed ${day(sessionData.password_changed)}` : ''}
              <Icon name="chev" className="chev" />
            </span>
          </button>
          <div className="cell">
            <span>API Key</span>
            <span className="trail">
              {apiKey.set && apiKey.created ? `Created ${day(apiKey.created)}` : 'None'}
            </span>
          </div>
          <button
            className="cell go"
            type="button"
            data-act="key"
            onClick={() => {
              openerActRef.current = 'key';
              setNewApiKeyOpen(true);
            }}
          >
            <span>New API Key</span>
            <span className="trail">
              <Icon name="chev" className="chev" />
            </span>
          </button>
          {apiKey.set ? (
            <button
              className="cell destructive"
              type="button"
              data-act="unkey"
              aria-busy={deletingKey ? 'true' : undefined}
              aria-label={deletingKey ? 'Deleting' : undefined}
              onClick={() => {
                void handleDeleteApiKey();
              }}
            >
              {deletingKey ? <span className="spin" /> : 'Delete API Key'}
            </button>
          ) : null}
          <button
            className="cell destructive"
            type="button"
            data-act="others"
            aria-busy={signingOutOthers ? 'true' : undefined}
            aria-label={signingOutOthers ? 'Signing Out' : undefined}
            onClick={() => {
              void handleSignOutOthers();
            }}
          >
            {signingOutOthers ? <span className="spin" /> : 'Sign Out Other Devices'}
          </button>
          <button
            className="cell destructive"
            type="button"
            data-signout=""
            aria-busy={signingOut ? 'true' : undefined}
            aria-label={signingOut ? 'Signing out' : undefined}
            onClick={() => {
              void handleSignOut();
            }}
          >
            {signingOut ? <span className="spin" /> : 'Sign Out'}
          </button>
        </div>
      </section>
    );

    rightCol = (
      <section aria-labelledby="set-proxy">
        <div className="sec">
          <h2
            id="set-proxy"
            data-edited={
              sectionEdited(['proxy_auth_header', 'proxy_auth_from']) ? '' : undefined
            }
          >
            Reverse Proxy
          </h2>
        </div>
        <div className="group">
          {renderField('proxy_auth_header', 'Reverse-Proxy Auth Header', {
            placeholder: 'Remote-User',
          })}
          {renderField('proxy_auth_from', 'Trusted Proxy CIDRs', {
            placeholder: '127.0.0.1/32',
          })}
        </div>
      </section>
    );
  }

  return (
    <>
      {header}
      <p className="fnote bad" data-err="" role="alert">
        {pageError ? (
          <>
            <Icon name="alert" />
            {pageError}
          </>
        ) : null}
      </p>
      <form
        ref={formRef}
        className="settings"
        noValidate
        onSubmit={(e) => {
          void handleSubmit(e);
        }}
      >
        <div className="two">
          <div>{leftCol}</div>
          <div>{rightCol}</div>
        </div>
        {formError ? (
          <p className="fnote bad" id="settings-err">
            <Icon name="alert" />
            {formError}
          </p>
        ) : null}
        <div className="savebar">
          <button
            className="btn primary lg"
            type="submit"
            disabled={!isDirty && !savingBtn}
            aria-busy={savingBtn ? 'true' : undefined}
            aria-label={savingBtn ? 'Saving' : undefined}
          >
            {savingBtn ? <span className="spin" /> : 'Save'}
          </button>
        </div>
      </form>

      {leaveSheet}

      <WorkerSheet
        open={workerIdx !== null}
        index={workerIdx ?? -1}
        config={config}
        onSaveWorkers={handleSaveWorkers}
        onClose={() => {
          setWorkerIdx(null);
        }}
      />
      <SonarrSheet
        open={sonarrIdx !== null}
        index={sonarrIdx ?? -1}
        config={config}
        onSaveSonarrs={handleSaveSonarrs}
        onClose={() => {
          setSonarrIdx(null);
        }}
      />
      <InstantUpdatesSheet
        open={instantUpdatesOpen}
        config={config}
        onClose={() => {
          setInstantUpdatesOpen(false);
        }}
      />
      <ChangePasswordSheet
        open={changePwOpen}
        onChanged={() => {
          void renewSession();
        }}
        onClose={() => {
          setChangePwOpen(false);
        }}
      />
      <NewApiKeySheet
        open={newApiKeyOpen}
        onCreated={() => {
          void renewSession();
        }}
        onClose={() => {
          setNewApiKeyOpen(false);
        }}
      />
      <DownloadBackupSheet
        open={downloadBackupOpen}
        onClose={() => {
          setDownloadBackupOpen(false);
        }}
      />
      <RestoreBackupSheet
        open={restoreBackupOpen}
        onRestored={async () => {
          await store.dropAllDrafts();
        }}
        onClose={() => {
          setRestoreBackupOpen(false);
        }}
      />
      <WhatsNewSheet
        data={whatsNewData}
        onClose={() => {
          setWhatsNewData(null);
        }}
      />
      <PasswordSheet
        open={proxyConfirmOpen}
        title="Confirm Password"
        action="Save"
        before={
          <p className="quiet">
            Type your password to change signing in through a reverse proxy.
          </p>
        }
        onConfirm={async (pw) => {
          await commitSave({ password: pw });
          clearRefusals();
        }}
        onClose={() => {
          setProxyConfirmOpen(false);
        }}
      />
    </>
  );
}
