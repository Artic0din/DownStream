import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import { createPortal } from 'react-dom';
import { useRouter } from '@tanstack/react-router';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import { queryKeys, type StatePayload } from '../../query/index';
import {
  Icon,
  attachSheetDrag,
  say,
  seat,
  unseatFrom,
  type FieldProps,
} from '../../ui/index';
import {
  CLEAR_META,
  asAppState,
  eeLabel,
  eeStateFromOptions,
  explicitEmptySpecs,
  fmtKV,
  fmtOpts,
  mergeOpts,
  parseKV,
  type ExplicitEmptyState,
} from './seriesHelpers';
import type {
  AppConfigSnapshot,
  AppStateData,
  ExplicitEmptySpec,
  SeriesConfigEntry,
  SeriesItem,
} from './types';

const DAY_NAMES = [
  'monday',
  'tuesday',
  'wednesday',
  'thursday',
  'friday',
  'saturday',
  'sunday',
] as const;

// Local Field wrapper matching Field.tsx with role="alert" on validation errors so screen readers and tests announce them.
function Field({
  name,
  label,
  id,
  type = 'text',
  value,
  defaultValue,
  onChange,
  error,
  note,
  trail,
  placeholder,
  autoComplete,
  readOnly,
  disabled,
  required,
  rows,
  min,
  max,
  step,
  inputMode,
  spellCheck,
  className,
  inputRef,
  textareaRef,
  inputProps,
  textareaProps,
}: FieldProps) {
  const generatedId = useId();
  const fieldId = id ?? generatedId;
  const noteId = `${fieldId}-n`;
  const hasNote = Boolean(error || note);
  const inputClass = className ? `field ${className}` : 'field';

  const control =
    type === 'textarea' ? (
      <textarea
        ref={textareaRef}
        id={fieldId}
        name={name}
        className={inputClass}
        value={value}
        defaultValue={defaultValue}
        onChange={onChange}
        placeholder={placeholder}
        autoComplete={autoComplete}
        readOnly={readOnly}
        disabled={disabled}
        required={required}
        rows={rows}
        spellCheck={spellCheck ?? false}
        aria-invalid={error ? 'true' : undefined}
        aria-describedby={hasNote ? noteId : undefined}
        {...textareaProps}
      />
    ) : (
      <input
        ref={inputRef}
        id={fieldId}
        name={name}
        type={type}
        className={inputClass}
        value={value}
        defaultValue={defaultValue}
        onChange={onChange}
        placeholder={placeholder}
        autoComplete={autoComplete}
        readOnly={readOnly}
        disabled={disabled}
        required={required}
        min={min}
        max={max}
        step={step}
        inputMode={inputMode}
        spellCheck={spellCheck}
        aria-invalid={error ? 'true' : undefined}
        aria-describedby={hasNote ? noteId : undefined}
        {...inputProps}
      />
    );

  return (
    <div className="fcell">
      <label htmlFor={fieldId}>{label}</label>
      {trail ? (
        <div className="frow">
          {control}
          {trail}
        </div>
      ) : (
        control
      )}
      {error ? (
        <p className="fnote bad" id={noteId} role="alert">
          <Icon name="alert" />
          {error}
        </p>
      ) : note ? (
        <p className="fnote" id={noteId}>
          {note}
        </p>
      ) : null}
    </div>
  );
}

interface ReleaseSuggestion {
  time: string;
  day?: number;
}

interface ReleaseApiResponse {
  suggestion?: ReleaseSuggestion | null;
  seen?: number;
}

interface ProfilesApiResponse {
  profiles?: string[];
}

interface ServiceFlagSpec {
  flag: string;
}

interface SettingsFormState {
  hide_schedule: boolean;
  since: string;
  ladder: string;
  skip_upgrades: boolean;
  service_priority: string;
  excluded_services: string;
  upgrade_by_service_priority: string;
  download_only: string;
  audio_accept: string;
  audio_prefer: string;
  subs_accept: string;
  release_time: string;
  release_zone: string;
  release_day: string;
  release_gap: string;
  bc_start: string;
  bc_from: string;
  bc_time: string;
  bc_every: string;
  bc_days: string;
  bc_per: string;
  bc_gap: string;
  season_offset: string;
  season_offset_from: string;
  episode_offset: string;
  season_map: string;
  episode_map: string;
  parts: string;
  join_parts: boolean;
  programmes: boolean;
  programme_map: string;
  season_pages: string;
  episode_name: string;
  file_name: string;
  options: string;
  service_options: string;
  fallback_profiles: string;
  fb_service: string;
  fb_title: string;
  main_off: boolean;
  ser_sonarrs: string;
  ee: Record<string, ExplicitEmptyState>;
}

function buildInitialForm(
  state: AppStateData,
  series: SeriesItem,
  u: SeriesConfigEntry,
  eeSpecs: readonly ExplicitEmptySpec[],
): SettingsFormState {
  const eeSkip = new Set(eeSpecs.map((o) => o.flag));
  const bc = u.broadcast ?? {};
  const fb = u.fallback ?? {};
  const hidden = (state.config.hidden_series ?? []).includes(series.tvdbId);
  const bcDaysVal = Array.isArray(bc.days)
    ? bc.days
        .map((x) => {
          if (typeof x === 'number') {
            return DAY_NAMES[x]?.slice(0, 3) ?? String(x);
          }
          return x;
        })
        .join(', ')
    : '';

  return {
    hide_schedule: hidden,
    since: (u.since ?? '').slice(0, 10),
    ladder: u.ladder ?? '',
    skip_upgrades: Boolean(u.skip_upgrades),
    service_priority: u.service_priority?.join(',') ?? '*',
    excluded_services: (u.excluded_services ?? []).join(','),
    upgrade_by_service_priority:
      u.upgrade_by_service_priority === true
        ? 'true'
        : u.upgrade_by_service_priority === false
          ? 'false'
          : '',
    download_only:
      u.download_only === true ? 'true' : u.download_only === false ? 'false' : '',
    audio_accept: u.audio_accept ?? '',
    audio_prefer: u.audio_prefer ?? '',
    subs_accept: u.subs_accept ?? '',
    release_time: u.release_time ?? '',
    release_zone: u.release_zone ?? '',
    release_day: String(u.release_day ?? 0),
    release_gap: String(u.release_gap ?? 0),
    bc_start: bc.start ?? '',
    bc_from: bc.from ?? '',
    bc_time: bc.time ?? '',
    bc_every: bc.every || 'weekly',
    bc_days: bcDaysVal,
    bc_per: bc.per_evening ? String(bc.per_evening) : '',
    bc_gap: bc.gap ? String(bc.gap) : '',
    season_offset: String(u.season_offset ?? 0),
    season_offset_from: String(u.season_offset_from ?? 1),
    episode_offset: String(u.episode_offset ?? 0),
    season_map: fmtKV(u.season_map),
    episode_map: fmtKV(u.episode_map),
    parts: u.parts ? String(u.parts) : '',
    join_parts: u.join_parts !== false,
    programmes: Boolean(u.programmes),
    programme_map: fmtKV(u.programme_map),
    season_pages: Object.entries(u.season_pages ?? {})
      .map(([k, v]) => `${k}: ${v.service ? `${v.service}|` : ''}${v.url ?? ''}`)
      .join('\n'),
    episode_name: u.episode_name || 'joined',
    file_name: u.file_name ?? '',
    options: fmtOpts(u.options, eeSkip),
    service_options: fmtOpts(u.service_options),
    fallback_profiles: u.fallback_profiles ?? '',
    fb_service: fb.service ?? '',
    fb_title: fb.title ?? '',
    main_off: Boolean(u.main_off),
    ser_sonarrs: u.sonarrs ? JSON.stringify(u.sonarrs, null, 2) : '',
    ee: eeStateFromOptions(u.options, eeSpecs),
  };
}

function serializeFormValues(form: SettingsFormState): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(form)) {
    if (k === 'ee') {
      const ee = v as Record<string, ExplicitEmptyState>;
      for (const [flag, st] of Object.entries(ee)) {
        const key = flag.slice(2);
        out[`ser_m_${key}`] = st.mode;
        if (st.mode === 'custom') {
          out[`ser_v_${key}`] = st.val;
        }
      }
    } else if (typeof v === 'boolean') {
      out[k] = v ? '1' : '';
    } else {
      out[k] = String(v);
    }
  }
  return out;
}

function navEntryIndex(): number | null {
  const nav = (window as { navigation?: { currentEntry?: { index?: number } } }).navigation;
  const idx = nav?.currentEntry?.index;
  if (typeof idx === 'number') {
    return idx;
  }
  const stateIdx = (window.history.state as { index?: unknown } | null)?.index;
  return typeof stateIdx === 'number' ? stateIdx : null;
}

export interface SeriesSettingsSheetProps {
  open: boolean;
  series: SeriesItem;
  config: SeriesConfigEntry;
  available?: string[];
  onClose: () => void;
  onSaved: () => void;
}

function SeriesSettingsSheetContent({
  series,
  config: u,
  available = [],
  onClose,
  onSaved,
}: Omit<SeriesSettingsSheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const router = useRouter();
  const { state: rawState, svc } = useAppState();
  const state = asAppState(rawState);

  const eeSpecs = useMemo(() => explicitEmptySpecs(state?.dl_options), [state?.dl_options]);
  const initialForm = useMemo(
    () => (state ? buildInitialForm(state, series, u, eeSpecs) : null),
    // Snapshot once on open for dirty tracking.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [],
  );

  const [formState, setFormState] = useState<SettingsFormState>(() => {
    if (initialForm) {
      return initialForm;
    }
    return buildInitialForm(
      {
        config: { versions: {} },
        series: [],
        service_names: {},
        health: {},
        sonarrs_of: {},
        network_services: {},
      },
      series,
      u,
      eeSpecs,
    );
  });

  const [savedSnapshot, setSavedSnapshot] = useState<Record<string, string>>(() =>
    serializeFormValues(formState),
  );
  const initialSnapshotRef = useRef<Record<string, string>>(savedSnapshot);
  const didSaveRef = useRef(false);

  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [sheetError, setSheetError] = useState('');
  const [saving, setSaving] = useState(false);
  const [panelInert, setPanelInert] = useState(false);
  const [promptOpen, setPromptOpen] = useState(false);
  const [relData, setRelData] = useState<ReleaseApiResponse | null>(null);
  const [profNote, setProfNote] = useState('');
  const [svcOptNote, setSvcOptNote] = useState('');
  const [updatingLang, setUpdatingLang] = useState(false);

  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const promptRef = useRef<HTMLDialogElement | null>(null);
  const grabRef = useRef<HTMLDivElement | null>(null);
  const formElRef = useRef<HTMLFormElement | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const saveBtnRef = useRef<HTMLButtonElement | null>(null);
  const lastFieldRef = useRef<HTMLElement | null>(null);
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const appliesRef = useRef(0);
  const promptResolverRef = useRef<((choice: string) => void) | null>(null);
  const decisionRef = useRef<Promise<boolean> | null>(null);
  const savingChangesRef = useRef(false);
  const fromHashRef = useRef('');
  const entryIndexRef = useRef<number | null>(null);
  const restoringHistoryRef = useRef(false);

  const onCloseRef = useRef(onClose);
  const onSavedRef = useRef(onSaved);
  const stateRef = useRef(state);
  const formStateRef = useRef(formState);
  const savedSnapshotRef = useRef(savedSnapshot);
  useEffect(() => {
    onCloseRef.current = onClose;
    onSavedRef.current = onSaved;
    stateRef.current = state;
    formStateRef.current = formState;
    savedSnapshotRef.current = savedSnapshot;
  }, [onClose, onSaved, state, formState, savedSnapshot]);

  const currentSnapshot = useMemo(() => serializeFormValues(formState), [formState]);
  const hiddenNowOnServer = Boolean(state?.config.hidden_series?.includes(series.tvdbId));

  const changedFieldsList = useCallback(
    (cur: Record<string, string>, base: Record<string, string>) =>
      Object.keys({ ...base, ...cur }).filter(
        (name) => name !== 'hide_schedule' && base[name] !== cur[name],
      ),
    [],
  );

  const isDirty =
    formState.hide_schedule !== hiddenNowOnServer ||
    changedFieldsList(currentSnapshot, savedSnapshot).length > 0;

  const isDirtyRef = useRef(isDirty);
  const savingRef = useRef(saving);
  useEffect(() => {
    isDirtyRef.current = isDirty;
    savingRef.current = saving;
  }, [isDirty, saving]);

  useEffect(() => {
    let alive = true;
    void Promise.all([
      runtime.http
        .request<ReleaseApiResponse>(`/api/series/${String(series.tvdbId)}/release`)
        .catch(() => null),
      u.service
        ? runtime.http
            .request<ProfilesApiResponse>(`/api/profiles/${encodeURIComponent(u.service)}`)
            .catch(() => ({ profiles: [] }))
        : Promise.resolve({ profiles: [] as string[] }),
      u.service
        ? runtime.http
            .request<ServiceFlagSpec[]>(`/api/services/${encodeURIComponent(u.service)}`)
            .catch(() => [] as ServiceFlagSpec[])
        : Promise.resolve([] as ServiceFlagSpec[]),
    ]).then(([rel, profs, svcOpts]) => {
      if (!alive) {
        return;
      }
      setRelData(rel);
      if (profs.profiles?.length) {
        setProfNote(`Known: ${profs.profiles.join(', ')}`);
      }
      if (Array.isArray(svcOpts) && svcOpts.length) {
        setSvcOptNote(`Flags: ${svcOpts.slice(0, 6).map((o) => o.flag).join(', ')}`);
      }
    });
    return () => {
      alive = false;
    };
  }, [runtime, series.tvdbId, u.service]);

  // Warn before page unload only when changed or saving changes.
  useEffect(() => {
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      if (savingChangesRef.current || isDirtyRef.current) {
        event.preventDefault();
      }
    };
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => {
      window.removeEventListener('beforeunload', onBeforeUnload);
    };
  }, []);

  const openSavePrompt = useCallback((): Promise<string> => {
    return new Promise<string>((resolve) => {
      promptResolverRef.current = resolve;
      setPromptOpen(true);
    });
  }, []);

  const settlePrompt = useCallback((choice: string) => {
    const resolve = promptResolverRef.current;
    promptResolverRef.current = null;
    setPromptOpen(false);
    resolve?.(choice);
  }, []);

  useLayoutEffect(() => {
    const pDialog = promptRef.current;
    if (!pDialog) {
      return;
    }
    if (promptOpen) {
      if (!pDialog.open) {
        if (typeof pDialog.showModal === 'function') {
          pDialog.showModal();
        } else {
          pDialog.setAttribute('open', '');
        }
      }
      const cancelBtn = pDialog.querySelector<HTMLButtonElement>('[data-keep-editing]');
      cancelBtn?.focus({ preventScroll: true });
      const handleCancel = (event: Event) => {
        event.preventDefault();
        settlePrompt('');
      };
      pDialog.addEventListener('cancel', handleCancel);
      return () => {
        pDialog.removeEventListener('cancel', handleCancel);
        if (pDialog.open) {
          if (typeof pDialog.close === 'function') {
            pDialog.close();
          } else {
            pDialog.removeAttribute('open');
          }
        }
      };
    }
    return undefined;
  }, [promptOpen, settlePrompt]);

  const revealInvalidFields = useCallback((errorNames: readonly string[]) => {
    if (panelRef.current) {
      panelRef.current.inert = false;
    }
    window.requestAnimationFrame(() => {
      const formEl = formElRef.current;
      if (!formEl) {
        return;
      }
      if (panelRef.current) {
        panelRef.current.inert = false;
      }
      const errorSet = new Set(errorNames);
      let firstEl: HTMLElement | null = null;
      for (const el of Array.from(formEl.elements)) {
        if (
          (el instanceof HTMLInputElement ||
            el instanceof HTMLSelectElement ||
            el instanceof HTMLTextAreaElement) &&
          errorSet.has(el.name)
        ) {
          const group = el.closest('details');
          if (group) {
            group.open = true;
          }
          if (!firstEl) {
            firstEl = el;
          }
        }
      }
      if (firstEl) {
        firstEl.focus({ preventScroll: true });
        firstEl.closest('.fcell')?.scrollIntoView({ block: 'center' });
      }
    });
  }, []);

  const performSave = useCallback(async (): Promise<boolean> => {
    const curState = stateRef.current;
    const curForm = formStateRef.current;
    const baseSavedSnapshot = savedSnapshotRef.current;
    const formEl = formElRef.current;
    if (!curState || !formEl) {
      return false;
    }

    const submittedSnapshot = serializeFormValues(curForm);
    const curHiddenOnServer = Boolean(curState.config.hidden_series?.includes(series.tvdbId));

    setFieldErrors({});
    setSheetError('');

    const nextErrors: Record<string, string> = {};
    const markInvalid = (name: string, message: string) => {
      if (!nextErrors[name]) {
        nextErrors[name] = message;
      }
    };

    for (const el of formEl.querySelectorAll<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>(':invalid')) {
      if (el.name) {
        markInvalid(el.name, el.validationMessage);
      }
    }

    const options = mergeOpts(
      curForm.options,
      curForm.ee,
      eeSpecs,
      (message, flag) => {
        markInvalid(flag ? `ser_v_${flag.slice(2)}` : 'options', message);
      },
    );

    const season_pages: Record<string, { service?: string; url: string; season?: number }> = {};
    for (const [k, raw] of Object.entries(parseKV(curForm.season_pages))) {
      const parts = raw.split('|').map((x) => x.trim());
      const p1 = parts[0] ?? '';
      const p2 = parts[1];
      const prevSp = u.season_pages?.[k];
      season_pages[k] = {
        ...(prevSp?.season ? { season: prevSp.season } : {}),
        ...(p2 ? { service: p1, url: p2 } : { url: p1 }),
      };
    }

    const changed = changedFieldsList(submittedSnapshot, baseSavedSnapshot);
    const bc = u.broadcast ?? {};
    const fb = u.fallback ?? {};

    const bcStart = curForm.bc_start.trim();
    const bcTime = curForm.bc_time.trim();
    const daysRaw = curForm.bc_days.trim().toLowerCase();
    const bcDays = daysRaw
      .split(/[,\s]+/)
      .filter(Boolean)
      .map((token) =>
        /^[0-6]$/.test(token)
          ? Number(token)
          : DAY_NAMES.findIndex((d) => d === token || d.slice(0, 3) === token),
      );
    const scheduling =
      Boolean(bcStart) ||
      Boolean(bcTime) ||
      Boolean(daysRaw) ||
      changed.some((name) => name.startsWith('bc_') && (submittedSnapshot[name] ?? '').trim() !== '');
    const broadcast = scheduling
      ? {
          ...bc,
          start: bcStart,
          from: curForm.bc_from.trim() || bc.from || 'S01E01',
          time: bcTime,
          every: curForm.bc_every || 'weekly',
          days: bcDays,
          per_evening: Number(curForm.bc_per || 1),
          gap: Number(curForm.bc_gap || 0),
        }
      : null;

    if (broadcast && !bcStart) {
      markInvalid('bc_start', 'Enter the first episode date.');
    }
    if (broadcast && !bcTime) {
      markInvalid('bc_time', 'Enter the broadcast time.');
    }
    if (daysRaw && (!bcDays.length || bcDays.includes(-1))) {
      markInvalid('bc_days', 'Enter days such as mon, thu or numbers from 0 to 6.');
    }

    const fallback =
      curForm.fb_service || curForm.fb_title.trim()
        ? {
            ...fb,
            service: curForm.fb_service,
            title: curForm.fb_title.trim(),
            options: fb.options ?? {},
            service_options: fb.service_options ?? {},
          }
        : null;
    if (fallback && !fallback.service) {
      markInvalid('fb_service', 'Choose a fallback service.');
    }
    if (fallback && !fallback.title) {
      markInvalid('fb_title', 'Enter the fallback title or URL.');
    }

    let sonarrs: Record<string, Record<string, unknown>> | null = null;
    if (curForm.ser_sonarrs.trim()) {
      try {
        const parsed: unknown = JSON.parse(curForm.ser_sonarrs);
        const isMap = (v: unknown): v is Record<string, unknown> =>
          Boolean(v) && typeof v === 'object' && !Array.isArray(v);
        if (!isMap(parsed) || !Object.values(parsed).every(isMap)) {
          markInvalid('ser_sonarrs', 'Use a JSON object with settings for each Sonarr.');
        } else {
          sonarrs = parsed as Record<string, Record<string, unknown>>;
        }
      } catch {
        markInvalid('ser_sonarrs', 'Per-Sonarr Overrides must be valid JSON');
      }
    }

    const origSince = (u.since ?? '').slice(0, 10);
    const sinceIn = curForm.since.trim();

    const edits: Record<string, unknown> = {
      since: sinceIn === origSince ? u.since : sinceIn,
      release_time: curForm.release_time.trim(),
      release_zone: curForm.release_zone.trim(),
      release_day: Number(curForm.release_day || 0),
      release_gap: Number(curForm.release_gap || 0),
      broadcast,
      ladder: curForm.ladder,
      skip_upgrades: curForm.skip_upgrades,
      service_priority: curForm.service_priority === '*' ? null : curForm.service_priority.split(',').filter(Boolean),
      excluded_services: curForm.excluded_services.split(',').filter(Boolean),
      upgrade_by_service_priority:
        curForm.upgrade_by_service_priority === 'true'
          ? true
          : curForm.upgrade_by_service_priority === 'false'
            ? false
            : null,
      download_only:
        curForm.download_only === 'true'
          ? true
          : curForm.download_only === 'false'
            ? false
            : null,
      audio_accept: curForm.audio_accept.trim(),
      audio_prefer: curForm.audio_prefer.trim(),
      subs_accept: curForm.subs_accept.trim(),
      season_offset: Number(curForm.season_offset || 0),
      season_offset_from: Number(curForm.season_offset_from || 1),
      episode_offset: Number(curForm.episode_offset || 0),
      season_map: parseKV(curForm.season_map),
      episode_map: parseKV(curForm.episode_map),
      parts: Number(curForm.parts || 0) || null,
      join_parts: curForm.join_parts,
      episode_name: curForm.episode_name || 'joined',
      file_name: curForm.file_name.trim(),
      programmes: curForm.programmes,
      programme_map: parseKV(curForm.programme_map),
      season_pages,
      options,
      service_options: {},
      fallback_profiles: curForm.fallback_profiles.trim(),
      fallback,
      main_off: curForm.main_off,
      sonarrs,
    };

    const changes: Record<string, unknown> = {};
    for (const name of changed) {
      const key = name.startsWith('bc_')
        ? 'broadcast'
        : name.startsWith('fb_')
          ? 'fallback'
          : name === 'ser_sonarrs'
            ? 'sonarrs'
            : name.startsWith('ser_')
              ? 'options'
              : name;
      changes[key] = edits[key];
    }
    if ('release_zone' in changes || 'release_time' in changes) {
      changes['release_time'] = edits['release_time'];
      changes['release_zone'] = edits['release_zone'];
    }

    for (const spec of eeSpecs) {
      const key = spec.flag.slice(2);
      const st = curForm.ee[spec.flag];
      if (st?.mode === 'custom' && initialSnapshotRef.current[`ser_v_${key}`] === st.val) {
        options[spec.flag] = u.options?.[spec.flag];
      }
    }

    for (const name of Object.keys(changes)) {
      if (name === 'options' || name === 'service_options') {
        const targetMap = changes[name] as Record<string, unknown>;
        const existingMap = (name === 'options' ? u.options : u.service_options) ?? {};
        for (const [flag, val] of Object.entries(existingMap)) {
          if (val === '' && !Object.prototype.hasOwnProperty.call(targetMap, flag)) {
            targetMap[flag] = val;
          }
        }
        const initialLines = new Set((initialSnapshotRef.current[name] ?? '').split('\n'));
        const seenFlags = new Set<string>();
        const currentText = submittedSnapshot[name] ?? '';
        for (const line of currentText.split('\n')) {
          if (!line.trim()) {
            continue;
          }
          const match = /^(-\S+)(?:\s+(.*))?$/.exec(line.trim());
          const flag = match?.[1];
          const val = match?.[2];
          if (!flag || seenFlags.has(flag)) {
            markInvalid(name, 'Use one distinct flag per line, starting with a dash.');
            break;
          }
          seenFlags.add(flag);
          targetMap[flag] = initialLines.has(line) ? existingMap[flag] : val ?? true;
        }
      } else if (name.endsWith('_map') || name === 'season_pages') {
        const lines = (submittedSnapshot[name] ?? '')
          .split('\n')
          .filter((l) => l.trim().length > 0);
        const mapVal = changes[name] as Record<string, unknown>;
        if (Object.keys(mapVal).length !== lines.length) {
          markInvalid(
            name,
            'Use one key and value per line, separated by a colon or equals sign.',
          );
        }
      }
    }

    const errorNames = Object.keys(nextErrors);
    if (errorNames.length > 0) {
      setFieldErrors(nextErrors);
      revealInvalidFields(errorNames);
      return false;
    }

    setSaving(true);
    setPanelInert(true);
    saveBtnRef.current?.focus({ preventScroll: true });

    try {
      await runtime.saveConfig<AppConfigSnapshot>(
        curState.config,
        `series:${String(series.tvdbId)}`,
        changes,
      );
    } catch (caught: unknown) {
      if (panelRef.current) {
        panelRef.current.inert = false;
      }
      setSaving(false);
      setPanelInert(false);
      const message = caught instanceof Error ? caught.message : String(caught);
      if (caught instanceof HttpError && caught.status === 400) {
        const fields = changed
          .map((name) => formEl.elements.namedItem(name))
          .filter(
            (el): el is HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement =>
              el instanceof HTMLElement &&
              'disabled' in el &&
              !(el as HTMLInputElement).disabled &&
              (el as HTMLInputElement).type !== 'checkbox',
          );
        const subject = message
          .toLowerCase()
          .replace(/^the /, '')
          .split(' of ')[0] ?? '';
        const aliases: Record<string, string> = {
          'audio upgrade language': 'audio_prefer',
          'required subtitle languages': 'subs_accept',
          'start date': 'since',
          'episode table': 'episode_map',
          'season numbers': 'season_map',
          'programme urls': 'programme_map',
          'fallback url': 'fb_title',
        };
        if (subject === 'broadcast schedule') {
          const reason = message.split(': ')[1] ?? '';
          if (reason.startsWith('its time')) {
            aliases[subject] = 'bc_time';
          } else if (reason.startsWith('pick the day')) {
            aliases[subject] = 'bc_start';
          } else if (reason.startsWith('its first episode')) {
            aliases[subject] = 'bc_from';
          }
        }
        const named = fields.find(
          (el) =>
            el.name === aliases[subject] ||
            el.labels?.[0]?.textContent.toLowerCase() === subject,
        );
        const typed = fields.filter((el) => el.localName !== 'select');
        const target =
          named ??
          (fields.length === 1 ? fields[0] : typed.length === 1 ? typed[0] : undefined);
        if (target) {
          setFieldErrors({ [target.name]: message });
          revealInvalidFields([target.name]);
          return false;
        }
        for (const input of fields) {
          const group = input.closest('details');
          if (group) {
            group.open = true;
          }
        }
      }
      setSheetError(message);
      window.requestAnimationFrame(() => {
        saveBtnRef.current?.focus({ preventScroll: true });
        saveBtnRef.current?.scrollIntoView({ block: 'center' });
      });
      return false;
    }

    didSaveRef.current = true;
    savedSnapshotRef.current = submittedSnapshot;
    setSavedSnapshot(submittedSnapshot);

    let nextHiddenOnServer = curHiddenOnServer;
    if (curForm.hide_schedule !== curHiddenOnServer) {
      try {
        const nextHidden = await runtime.http.request<number[]>('/api/hidden', {
          method: 'POST',
          body: { tvdbId: series.tvdbId, hidden: curForm.hide_schedule },
        });
        nextHiddenOnServer = nextHidden.includes(series.tvdbId);
        runtime.queryClient.setQueryData<StatePayload | undefined>(queryKeys.state, (prev) =>
          prev?.config ? { ...prev, config: { ...prev.config, hidden_series: nextHidden } } : prev,
        );
      } catch (caught: unknown) {
        if (panelRef.current) {
          panelRef.current.inert = false;
        }
        setSaving(false);
        setPanelInert(false);
        const msg = caught instanceof Error ? caught.message : String(caught);
        setSheetError(`Series settings saved, but Hide from Schedule failed: ${msg}`);
        window.requestAnimationFrame(() => {
          if (panelRef.current) {
            panelRef.current.inert = false;
          }
          const hideInput = formEl.elements.namedItem('hide_schedule');
          if (hideInput instanceof HTMLElement) {
            hideInput.focus({ preventScroll: true });
          }
        });
        return false;
      }
    }

    // If edits arrived while save was pending (e.g. learned release time), keep the sheet open.
    const latestForm = formStateRef.current;
    const latestSnap = serializeFormValues(latestForm);
    const stillDirty =
      latestForm.hide_schedule !== nextHiddenOnServer ||
      changedFieldsList(latestSnap, submittedSnapshot).length > 0;
    if (stillDirty) {
      setSaving(false);
      setPanelInert(false);
      return false;
    }

    setSaving(false);
    setPanelInert(false);
    say('Saved');
    onCloseRef.current();
    onSavedRef.current();
    return true;
  }, [eeSpecs, u, changedFieldsList, revealInvalidFields, runtime, series.tvdbId]);

  const dismiss = useCallback(
    (explicitChoice = ''): Promise<boolean> => {
      if (decisionRef.current) {
        return decisionRef.current;
      }
      const run = async (): Promise<boolean> => {
        let choice = explicitChoice;
        if (!choice && isDirtyRef.current) {
          choice = await openSavePrompt();
          if (!choice) {
            window.setTimeout(() => {
              lastFieldRef.current?.focus();
            }, 0);
            return false;
          }
        }
        if (choice === 'save') {
          savingChangesRef.current = isDirtyRef.current;
          return performSave();
        }
        onCloseRef.current();
        if (didSaveRef.current) {
          onSavedRef.current();
        }
        return true;
      };
      const promise = run().finally(() => {
        decisionRef.current = null;
        savingChangesRef.current = false;
      });
      decisionRef.current = promise;
      return promise;
    },
    [openSavePrompt, performSave],
  );

  const dismissRef = useRef(dismiss);
  useEffect(() => {
    dismissRef.current = dismiss;
  }, [dismiss]);

  // Guard route changes (back/forward/hash/nav) while the sheet is open & dirty or saving.
  // Uses router.history.block directly so hash entries lacking __TSR_index never cause
  // @tanstack/history to call history.go(-NaN) (which Chromium treats as history.go(0) page reload).
  useEffect(() => {
    interface HistoryBlockerArg {
      currentLocation: { state?: unknown };
      nextLocation: { state?: unknown };
      action: string;
    }
    interface HistoryLike {
      block(blocker: {
        enableBeforeUnload?: boolean;
        blockerFn: (arg: HistoryBlockerArg) => Promise<boolean> | boolean;
      }): () => void;
    }
    const history = router.history as unknown as HistoryLike;
    const unblock = history.block({
      enableBeforeUnload: false,
      blockerFn: async ({ currentLocation, nextLocation, action }: HistoryBlockerArg) => {
        if (restoringHistoryRef.current) {
          return false;
        }
        if (!(isDirtyRef.current || savingRef.current || decisionRef.current)) {
          return false;
        }
        const closed = await dismissRef.current();
        if (closed) {
          return false;
        }
        if (action === 'PUSH' || action === 'REPLACE') {
          return true;
        }
        const curIdx = (currentLocation.state as Record<string, unknown> | undefined)?.[
          '__TSR_index'
        ];
        const nextIdx = (nextLocation.state as Record<string, unknown> | undefined)?.[
          '__TSR_index'
        ];
        if (typeof curIdx === 'number' && typeof nextIdx === 'number' && nextIdx !== curIdx) {
          return true;
        }
        // Restore hash/history safely without letting @tanstack/history run history.go(NaN).
        const navCur = navEntryIndex();
        const steps =
          entryIndexRef.current !== null && navCur !== null
            ? entryIndexRef.current - navCur
            : 0;
        if (steps !== 0) {
          restoringHistoryRef.current = true;
          await new Promise<void>((resolve) => {
            let done = false;
            const finish = () => {
              if (done) {
                return;
              }
              done = true;
              window.removeEventListener('popstate', finish);
              window.clearTimeout(timer);
              resolve();
            };
            const timer = window.setTimeout(finish, 150);
            window.addEventListener('popstate', finish);
            window.history.go(steps);
          });
          restoringHistoryRef.current = false;
        } else if (window.location.hash !== fromHashRef.current) {
          window.history.replaceState(window.history.state, '', fromHashRef.current);
        }
        return false;
      },
    });
    return unblock;
  }, [router]);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    fromHashRef.current = window.location.hash;
    entryIndexRef.current = navEntryIndex();
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    returnFocusRef.current = previousFocus;

    if (!dialog.open) {
      if (typeof dialog.showModal === 'function') {
        dialog.showModal();
      } else {
        dialog.setAttribute('open', '');
      }
    }
    seat();
    const detachDrag = grabRef.current ? attachSheetDrag(dialog, grabRef.current) : null;
    headingRef.current?.focus({ preventScroll: true });

    const onCancel = (event: Event) => {
      event.preventDefault();
      void dismissRef.current();
    };
    dialog.addEventListener('cancel', onCancel);

    return () => {
      detachDrag?.();
      dialog.removeEventListener('cancel', onCancel);
      unseatFrom(dialog);
      if (dialog.open) {
        if (typeof dialog.close === 'function') {
          dialog.close();
        } else {
          dialog.removeAttribute('open');
        }
      }
      seat();
      const backTo = returnFocusRef.current;
      if (backTo?.isConnected) {
        backTo.focus({ preventScroll: true });
      }
    };
  }, []);

  const excluded = formState.excluded_services.split(',').filter(Boolean);
  const priority = formState.service_priority === '*' ? state?.config.settings?.service_priority ?? [] : formState.service_priority.split(',').filter(Boolean);
  const tags = [...new Set([...priority, ...available, ...excluded, ...(u.sources ?? []).map(s => s.service), u.service ?? ''].filter(Boolean))];
  const setField = <K extends keyof SettingsFormState>(
    name: K,
    value: SettingsFormState[K],
  ) => {
    setFormState((prev) => ({ ...prev, [name]: value }));
    setFieldErrors((prev) => {
      if (!(name in prev)) {
        return prev;
      }
      const next: Record<string, string> = {};
      for (const [k, v] of Object.entries(prev)) {
        if (k !== name) {
          next[k] = v;
        }
      }
      return next;
    });
    if (sheetError) {
      setSheetError('');
    }
  };

  const handleSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    void dismiss('save');
  };

  const handleApplyLearnedRelease = () => {
    const zone = formState.release_zone.trim();
    const mySeq = ++appliesRef.current;
    const savedZone = u.release_zone ?? '';
    const askUrl = `/api/series/${String(series.tvdbId)}/release?zone=${encodeURIComponent(zone)}`;
    const promise =
      zone === savedZone
        ? Promise.resolve(relData?.suggestion ?? null)
        : runtime.http
            .request<ReleaseApiResponse>(askUrl)
            .then((res) => res.suggestion ?? null)
            .catch((caught: unknown) => {
              say(caught instanceof Error ? caught.message : String(caught));
              return null;
            });

    void promise.then((got) => {
      if (!got || mySeq !== appliesRef.current) {
        return;
      }
      setFormState((prev) => {
        if (prev.release_zone.trim() !== zone) {
          return prev;
        }
        return {
          ...prev,
          release_time: got.time,
          release_day: String(got.day ?? 0),
        };
      });
      say('Applied learned release time');
    });
  };

  const handleUseLocalTitles = () => {
    if (updatingLang) {
      return;
    }
    setUpdatingLang(true);
    void runtime.http
      .request<{ language: string }>(`/api/series/${String(series.tvdbId)}/language`, {
        method: 'POST',
        body: {},
      })
      .then(
        (res) => {
          setUpdatingLang(false);
          say(`Sonarr language set to ${res.language}`);
        },
        (caught: unknown) => {
          setUpdatingLang(false);
          say(caught instanceof Error ? caught.message : String(caught));
        },
      );
  };

  const ladders: Array<[string, string]> = [
    ['', 'Same as Service / Default'],
    ['off', 'Off'],
    ...(state?.config.quality_ladders ?? []).map((l): [string, string] => [l.name, l.name]),
  ];

  const svcs: Array<[string, string]> = [
    ['', 'None'],
    ...[...(state?.services ?? [])]
      .sort((a, b) => svc(a).localeCompare(svc(b)))
      .map((t): [string, string] => [t, svc(t)]),
  ];

  const renderSelect = (
    name: keyof SettingsFormState,
    label: string,
    choices: ReadonlyArray<[string, string]>,
  ) => {
    const id = `ss-${name}`;
    const err = fieldErrors[name];
    const rawVal = formState[name];
    const strVal = typeof rawVal === 'string' ? rawVal : '';
    return (
      <div className="fcell">
        <label htmlFor={id}>{label}</label>
        <select
          className="field"
          id={id}
          name={name}
          value={strVal}
          aria-invalid={err ? 'true' : undefined}
          aria-describedby={err ? `${id}-error` : undefined}
          onChange={(event) => {
            setField(name, event.target.value as never);
          }}
        >
          {choices.map(([v, l]) => (
            <option key={v} value={v}>
              {l}
            </option>
          ))}
        </select>
        {err ? (
          <p className="fnote bad" role="alert" id={`${id}-error`}>
            <Icon name="alert" />
            {err}
          </p>
        ) : null}
      </div>
    );
  };

  const renderToggle = (name: keyof SettingsFormState, label: string) => (
    <label className="cell">
      <span>{label}</span>
      <input
        className="switch"
        type="checkbox"
        role="switch"
        name={name}
        checked={Boolean(formState[name])}
        onChange={(event) => {
          setField(name, event.target.checked as never);
        }}
      />
    </label>
  );

  const dialogNode = (
    <>
      <dialog ref={dialogRef} className="sheet" aria-label={`${series.title} Settings`}>
        <div ref={grabRef} className="grab" />
        <form
          ref={formElRef}
          noValidate
          onSubmit={handleSubmit}
          onFocusCapture={(event) => {
            const target = event.target as unknown;
            if (
              target instanceof HTMLElement &&
              (((target instanceof HTMLInputElement ||
                target instanceof HTMLSelectElement ||
                target instanceof HTMLTextAreaElement) &&
                Boolean(target.name)) ||
                target.matches('summary'))
            ) {
              lastFieldRef.current = target;
            }
          }}
        >
          <div className="bar-h">
            <span>
              <button
                className="btn sm"
                type="button"
                data-close=""
                disabled={saving}
                onClick={() => {
                  void dismiss();
                }}
              >
                Cancel
              </button>
            </span>
            <h2 ref={headingRef} tabIndex={-1}>
              {`${series.title} Settings`}
            </h2>
            <span>
              <button
                ref={saveBtnRef}
                className="btn sm primary"
                type="submit"
                aria-busy={saving ? 'true' : undefined}
                aria-label={saving ? 'Save' : undefined}
              >
                {saving ? <span className="spin" /> : 'Save'}
              </button>
            </span>
          </div>

          {sheetError ? (
            <p className="fnote bad" id="sheet-err" role="alert">
              <Icon name="alert" />
              {sheetError}
            </p>
          ) : null}

          <div ref={panelRef} className="series-settings" inert={panelInert}>
          {tags.length > 0 && <section className="group" aria-label="Service priority">
            <div className="cell">
              <strong>Service priority</strong>
              <button type="button" className="btn sm" disabled={formState.service_priority === '*'}
                onClick={() => { setField('service_priority', '*'); }}>Use global order</button>
              <button type="button" className="btn sm" disabled={!formState.service_priority}
                onClick={() => { setField('service_priority', ''); }}>Equal priority</button>
            </div>
            {tags.map((tag, index) => <div key={tag} className="cell">
              <label>
                <input type="checkbox" checked={!excluded.includes(tag)} aria-label={'Include ' + svc(tag)}
                  onChange={event => { setField('excluded_services',
                    (event.target.checked ? excluded.filter(t => t !== tag) : [...excluded, tag]).join(',')); }} />
                {svc(tag)}
              </label>
              {[-1, 1].map(delta => {
                const target = index + delta;
                const direction = delta < 0 ? 'up' : 'down';
                return <button type="button" className="btn sm" key={delta}
                  disabled={target < 0 || target >= tags.length}
                  aria-label={'Move ' + svc(tag) + ' ' + direction}
                  onClick={() => {
                    const order = tags.filter(t => t !== tag);
                    order.splice(target, 0, tag);
                    setField('service_priority', order.join(','));
                  }}>{delta < 0 ? 'Up' : 'Down'}</button>;
              })}
            </div>)}
          </section>}
          <div className="group">
            {renderToggle('hide_schedule', 'Hide from Schedule')}
            <Field
              name="since"
              label="Download Since"
              value={formState.since}
              placeholder="YYYY-MM-DD"
              error={fieldErrors['since']}
              onChange={(event) => {
                setField('since', event.target.value);
              }}
            />
            {renderSelect('ladder', 'Quality Priority', ladders)}
            {renderToggle('skip_upgrades', 'Skip Quality Upgrades')}
            {renderSelect('upgrade_by_service_priority', 'Upgrade for Higher-Priority Service', [
              ['', 'Inherit Global'],
              ['true', 'On'],
              ['false', 'Off'],
            ])}
            {renderSelect('download_only', 'Download Only', [
              ['', 'Inherit Global'],
              ['true', 'Download Only'],
              ['false', 'Import to Sonarr'],
            ])}
          </div>

          <details className="group">
            <summary className="cell go">
              Audio &amp; Subtitles
              <Icon name="chev" className="chev" />
            </summary>
            <Field
              name="audio_accept"
              label="Accepted Audio Languages"
              value={formState.audio_accept}
              placeholder="en, fr"
              error={fieldErrors['audio_accept']}
              onChange={(event) => {
                setField('audio_accept', event.target.value);
              }}
            />
            <Field
              name="audio_prefer"
              label="Preferred Audio Language"
              value={formState.audio_prefer}
              placeholder="en"
              error={fieldErrors['audio_prefer']}
              onChange={(event) => {
                setField('audio_prefer', event.target.value);
              }}
            />
            <Field
              name="subs_accept"
              label="Accepted Subtitles"
              value={formState.subs_accept}
              placeholder="en"
              error={fieldErrors['subs_accept']}
              onChange={(event) => {
                setField('subs_accept', event.target.value);
              }}
            />
          </details>

          <details className="group">
            <summary className="cell go">
              Release Schedule
              <Icon name="chev" className="chev" />
            </summary>
            <Field
              name="release_time"
              label="Release Time"
              value={formState.release_time}
              placeholder="23:30"
              error={fieldErrors['release_time']}
              onChange={(event) => {
                setField('release_time', event.target.value);
              }}
            />
            <Field
              name="release_zone"
              label="Release Time Zone"
              value={formState.release_zone}
              placeholder="Local"
              spellCheck={false}
              inputProps={{ autoCapitalize: 'off' }}
              error={fieldErrors['release_zone']}
              onChange={(event) => {
                setField('release_zone', event.target.value);
              }}
            />
            <Field
              name="release_day"
              label="Release Day Offset"
              type="number"
              min={-14}
              max={1}
              value={formState.release_day}
              error={fieldErrors['release_day']}
              onChange={(event) => {
                setField('release_day', event.target.value);
              }}
            />
            <Field
              name="release_gap"
              label="Gap Between Episodes (min)"
              type="number"
              min={0}
              max={600}
              value={formState.release_gap}
              error={fieldErrors['release_gap']}
              onChange={(event) => {
                setField('release_gap', event.target.value);
              }}
            />
            {relData?.suggestion ? (
              <div className="cell">
                <div>
                  <div className="t">Learned Release Time</div>
                  <div className="s">
                    {`${relData.suggestion.time} (day ${String(relData.suggestion.day ?? 0)}, ${String(relData.seen ?? 0)} seen)`}
                  </div>
                </div>
                <button
                  className="btn sm"
                  type="button"
                  data-apply-rel=""
                  onClick={handleApplyLearnedRelease}
                >
                  Apply
                </button>
              </div>
            ) : null}
          </details>

          <details className="group">
            <summary className="cell go">
              Broadcast Schedule
              <Icon name="chev" className="chev" />
            </summary>
            <Field
              name="bc_start"
              label="First Episode Date"
              value={formState.bc_start}
              placeholder="YYYY-MM-DD"
              error={fieldErrors['bc_start']}
              onChange={(event) => {
                setField('bc_start', event.target.value);
              }}
            />
            <Field
              name="bc_from"
              label="First Episode Code"
              value={formState.bc_from}
              placeholder="S01E01"
              error={fieldErrors['bc_from']}
              onChange={(event) => {
                setField('bc_from', event.target.value);
              }}
            />
            <Field
              name="bc_time"
              label="Broadcast Time"
              value={formState.bc_time}
              placeholder="20:00"
              error={fieldErrors['bc_time']}
              onChange={(event) => {
                setField('bc_time', event.target.value);
              }}
            />
            {renderSelect('bc_every', 'Cadence', [
              ['weekly', 'Weekly'],
              ['daily', 'Daily'],
            ])}
            <Field
              name="bc_days"
              label="Days (mon, tue...)"
              value={formState.bc_days}
              placeholder="mon, thu"
              error={fieldErrors['bc_days']}
              onChange={(event) => {
                setField('bc_days', event.target.value);
              }}
            />
            <Field
              name="bc_per"
              label="Episodes per Evening"
              type="number"
              min={1}
              max={9}
              value={formState.bc_per}
              error={fieldErrors['bc_per']}
              onChange={(event) => {
                setField('bc_per', event.target.value);
              }}
            />
            <Field
              name="bc_gap"
              label="Minutes Between Episodes"
              type="number"
              min={0}
              max={600}
              value={formState.bc_gap}
              error={fieldErrors['bc_gap']}
              onChange={(event) => {
                setField('bc_gap', event.target.value);
              }}
            />
          </details>

          <details className="group">
            <summary className="cell go">
              Episode Numbering
              <Icon name="chev" className="chev" />
            </summary>
            <Field
              name="season_offset"
              label="Season Offset"
              type="number"
              value={formState.season_offset}
              error={fieldErrors['season_offset']}
              onChange={(event) => {
                setField('season_offset', event.target.value);
              }}
            />
            <Field
              name="season_offset_from"
              label="Season Offset From"
              type="number"
              min={1}
              value={formState.season_offset_from}
              error={fieldErrors['season_offset_from']}
              onChange={(event) => {
                setField('season_offset_from', event.target.value);
              }}
            />
            <Field
              name="episode_offset"
              label="Episode Offset"
              type="number"
              value={formState.episode_offset}
              error={fieldErrors['episode_offset']}
              onChange={(event) => {
                setField('episode_offset', event.target.value);
              }}
            />
            <Field
              name="season_map"
              label="Season Map (sonarr: service)"
              type="textarea"
              value={formState.season_map}
              error={fieldErrors['season_map']}
              onChange={(event) => {
                setField('season_map', event.target.value);
              }}
            />
            <Field
              name="episode_map"
              label="Episode Map (S01E01: S01E02)"
              type="textarea"
              value={formState.episode_map}
              error={fieldErrors['episode_map']}
              onChange={(event) => {
                setField('episode_map', event.target.value);
              }}
            />
            <Field
              name="parts"
              label="Parts per Episode"
              type="number"
              min={0}
              max={4}
              value={formState.parts}
              error={fieldErrors['parts']}
              onChange={(event) => {
                setField('parts', event.target.value);
              }}
            />
            {renderToggle('join_parts', 'Join Multi-Part Episodes')}
            {renderToggle('programmes', 'Each Episode Is Own Programme')}
            <Field
              name="programme_map"
              label="Programme Map (S01E01: url)"
              type="textarea"
              value={formState.programme_map}
              error={fieldErrors['programme_map']}
              onChange={(event) => {
                setField('programme_map', event.target.value);
              }}
            />
            <Field
              name="season_pages"
              label="Season Pages (season: service|url)"
              type="textarea"
              value={formState.season_pages}
              error={fieldErrors['season_pages']}
              onChange={(event) => {
                setField('season_pages', event.target.value);
              }}
            />
          </details>

          <details className="group">
            <summary className="cell go">
              Naming
              <Icon name="chev" className="chev" />
            </summary>
            {renderSelect('episode_name', 'Episode Title Mode', [
              ['joined', 'Joined Parts'],
              ['keep', 'Keep Service Title'],
              ['always', 'Always Service Title'],
            ])}
            <Field
              name="file_name"
              label="File Name Pattern"
              value={formState.file_name}
              error={fieldErrors['file_name']}
              onChange={(event) => {
                setField('file_name', event.target.value);
              }}
            />
            <div className="cell">
              <div>
                <div className="t">Sonarr Episode Titles</div>
                <div className="s">Switch titles to your country language</div>
              </div>
              <button
                className="btn sm"
                type="button"
                data-local-lang=""
                aria-busy={updatingLang ? 'true' : undefined}
                aria-label={updatingLang ? 'Updating' : undefined}
                onClick={handleUseLocalTitles}
              >
                {updatingLang ? <span className="spin" /> : 'Use Local Titles'}
              </button>
            </div>
          </details>

          <details className="group">
            <summary className="cell go">
              Download Options
              <Icon name="chev" className="chev" />
            </summary>
            <Field
              name="options"
              label="Download Options (--flag value)"
              type="textarea"
              value={formState.options}
              error={fieldErrors['options']}
              onChange={(event) => {
                setField('options', event.target.value);
              }}
            />
            {eeSpecs.map((spec) => {
              const key = spec.flag.slice(2);
              const id = `ee-ser-${key}`;
              const label = eeLabel(spec.flag);
              const ph = CLEAR_META[spec.flag]?.[1] ?? '';
              const cur = formState.ee[spec.flag] ?? { mode: 'inherit', val: '' };
              const custom = cur.mode === 'custom';
              const valName = `ser_v_${key}`;
              const err = fieldErrors[valName];
              return (
                <div className="fcell" data-ee={spec.flag} key={spec.flag}>
                  <label htmlFor={`${id}-m`}>{label}</label>
                  <select
                    className="field"
                    id={`${id}-m`}
                    name={`ser_m_${key}`}
                    data-ee-mode={spec.flag}
                    value={cur.mode}
                    onChange={(event) => {
                      const nextMode = event.target.value as ExplicitEmptyState['mode'];
                      setFormState((prev) => ({
                        ...prev,
                        ee: {
                          ...prev.ee,
                          [spec.flag]: { mode: nextMode, val: prev.ee[spec.flag]?.val ?? '' },
                        },
                      }));
                      if (nextMode !== 'custom') {
                        setFieldErrors((prev) => {
                          if (!(valName in prev)) {
                            return prev;
                          }
                          const next: Record<string, string> = {};
                          for (const [k, v] of Object.entries(prev)) {
                            if (k !== valName) {
                              next[k] = v;
                            }
                          }
                          return next;
                        });
                      } else {
                        window.setTimeout(() => {
                          document.getElementById(`${id}-v`)?.focus();
                        }, 0);
                      }
                    }}
                  >
                    <option value="inherit">Inherit default</option>
                    <option value="clear">Clear (empty)</option>
                    <option value="custom">Custom</option>
                  </select>
                  <input
                    className="field"
                    id={`${id}-v`}
                    name={valName}
                    data-ee-val={spec.flag}
                    aria-label={`${label} value`}
                    value={cur.val}
                    placeholder={ph}
                    hidden={!custom}
                    disabled={!custom}
                    aria-invalid={err ? 'true' : undefined}
                    aria-describedby={err ? `${id}-v-error` : undefined}
                    onChange={(event) => {
                      const nextVal = event.target.value;
                      setFormState((prev) => ({
                        ...prev,
                        ee: {
                          ...prev.ee,
                          [spec.flag]: {
                            mode: prev.ee[spec.flag]?.mode ?? 'custom',
                            val: nextVal,
                          },
                        },
                      }));
                      setFieldErrors((prev) => {
                        if (!(valName in prev)) {
                          return prev;
                        }
                        const next: Record<string, string> = {};
                        for (const [k, v] of Object.entries(prev)) {
                          if (k !== valName) {
                            next[k] = v;
                          }
                        }
                        return next;
                      });
                    }}
                  />
                  {err ? (
                    <p className="fnote bad" role="alert" id={`${id}-v-error`}>
                      <Icon name="alert" />
                      {err}
                    </p>
                  ) : null}
                </div>
              );
            })}
          </details>

          <details className="group">
            <summary className="cell go">
              Service Overrides
              <Icon name="chev" className="chev" />
            </summary>
            <Field
              name="service_options"
              label="Service Options (--flag value)"
              type="textarea"
              value={formState.service_options}
              note={svcOptNote || undefined}
              error={fieldErrors['service_options']}
              onChange={(event) => {
                setField('service_options', event.target.value);
              }}
            />
            <Field
              name="fallback_profiles"
              label="Fallback Profiles"
              value={formState.fallback_profiles}
              note={profNote || undefined}
              error={fieldErrors['fallback_profiles']}
              onChange={(event) => {
                setField('fallback_profiles', event.target.value);
              }}
            />
            {renderSelect('fb_service', 'Fallback Service', svcs)}
            <Field
              name="fb_title"
              label="Fallback Title / URL"
              value={formState.fb_title}
              error={fieldErrors['fb_title']}
              onChange={(event) => {
                setField('fb_title', event.target.value);
              }}
            />
          </details>

          <details className="group">
            <summary className="cell go">
              Sonarr Overrides
              <Icon name="chev" className="chev" />
            </summary>
            {renderToggle('main_off', 'Skip Main Sonarr (Extra Sonarrs Only)')}
            <Field
              name="ser_sonarrs"
              label="Per-Sonarr Overrides (JSON)"
              type="textarea"
              value={formState.ser_sonarrs}
              error={fieldErrors['ser_sonarrs']}
              onChange={(event) => {
                setField('ser_sonarrs', event.target.value);
              }}
            />
          </details>
          </div>
        </form>
      </dialog>

      {promptOpen ? (
        <dialog ref={promptRef} className="sheet" aria-labelledby="changes-t">
          <div className="bar-h">
            <span />
            <h2 id="changes-t">Save Changes to Series Settings?</h2>
          </div>
          <form
            method="dialog"
            className="stack"
            onSubmit={(event) => {
              event.preventDefault();
            }}
          >
            <button
              className="btn primary block lg"
              type="button"
              value="save"
              onClick={() => {
                settlePrompt('save');
              }}
            >
              Save Changes
            </button>
            <button
              className="btn danger block lg"
              type="button"
              value="discard"
              onClick={() => {
                settlePrompt('discard');
              }}
            >
              Discard Changes
            </button>
            <button
              className="btn block lg"
              type="button"
              data-keep-editing=""
              autoFocus
              onClick={() => {
                settlePrompt('');
              }}
            >
              Continue Editing
            </button>
          </form>
        </dialog>
      ) : null}
    </>
  );

  const portalTarget = typeof document !== 'undefined' ? document.getElementById('app') : null;
  return portalTarget ? createPortal(dialogNode, portalTarget) : dialogNode;
}

export function SeriesSettingsSheet({ open, ...rest }: SeriesSettingsSheetProps) {
  if (!open) {
    return null;
  }
  return <SeriesSettingsSheetContent {...rest} />;
}
