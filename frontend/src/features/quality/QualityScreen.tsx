import { Link, useNavigate } from '@tanstack/react-router';
import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import { isManaged } from '../series/seriesHelpers';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  Banner,
  FailedScreen,
  Field,
  GoRow,
  Icon,
  SafeImage,
  Skeleton,
  say,
  useConfirm,
} from '../../ui/index';
import { ProfileEditor } from './ProfileEditor';
import {
  CODECS,
  RANGES,
  STEP_NUMBERS,
  UPGRADE_NUMBERS,
  UPGRADE_TOGGLES,
  deleteLadderText,
  ladderOf,
  normStep,
  renamedUnits,
  stepLabel,
  toggleOn,
  usedBy,
  type ProfilesScreenProps,
  type QualityConfig,
  type QualityLadder,
  type QualityScreenProps,
  type QualityStep,
  type SeriesItem,
  type TemplatesPayload,
  type UpgradeGroupsPayload,
} from './types';

interface UiConfigResponse {
  config: QualityConfig;
  services?: string[];
  service_names?: Record<string, string>;
}

interface SeasonDraftRow {
  id: number;
  season: string;
  ladder: string;
}

interface QualityFormState {
  numbers: Record<string, string>;
  toggles: Record<string, boolean>;
  quality_ladder: string;
  movie_quality_ladder: string;
  service_ladders: Record<string, string>;
  series_ladders: Record<string, string>;
  series_upgrades: Record<string, boolean>;
  series_seasons: Record<string, SeasonDraftRow[]>;
}

let nextSeasonRowId = 1;

function initQualityForm(
  config: QualityConfig,
  services: readonly string[],
  managedSeries: readonly SeriesItem[],
): QualityFormState {
  const numbers: Record<string, string> = {};
  for (const [key, , , , zero] of UPGRADE_NUMBERS) {
    const raw = Number(config.settings[key] ?? 0);
    numbers[key] = raw || (raw === 0 && !zero) ? String(raw) : '';
  }
  const toggles: Record<string, boolean> = {};
  for (const [key, , defOn] of UPGRADE_TOGGLES) {
    toggles[key] = toggleOn(config, key, defOn);
  }
  const service_ladders: Record<string, string> = {};
  for (const tag of services) {
    service_ladders[tag] = config.service_defaults[tag]?.ladder ?? '';
  }
  const series_ladders: Record<string, string> = {};
  const series_upgrades: Record<string, boolean> = {};
  const series_seasons: Record<string, SeasonDraftRow[]> = {};
  for (const s of managedSeries) {
    const k = String(s.tvdbId);
    const u = config.series[k];
    series_ladders[k] = u?.ladder ?? '';
    series_upgrades[k] = !u?.skip_upgrades;
    series_seasons[k] = Object.entries(u?.season_ladders ?? {}).map(([season, ladder]) => ({
      id: nextSeasonRowId++,
      season,
      ladder,
    }));
  }
  return {
    numbers,
    toggles,
    quality_ladder: config.settings.quality_ladder ?? '',
    movie_quality_ladder: config.settings.movie_quality_ladder ?? '',
    service_ladders,
    series_ladders,
    series_upgrades,
    series_seasons,
  };
}

function computeQualityEdits(
  form: QualityFormState,
  config: QualityConfig,
  services: readonly string[],
  managedSeries: readonly SeriesItem[],
): { units: Record<string, unknown>; duplicateSeasonTvdb: string | null } {
  const units: Record<string, unknown> = {};
  const set: Record<string, unknown> = {};
  const defaults: Record<string, unknown> = {};
  let duplicateSeasonTvdb: string | null = null;

  for (const [key] of UPGRADE_NUMBERS) {
    const val = Number(form.numbers[key] || 0);
    if (val !== Number(config.settings[key] ?? 0)) {
      set[key] = val;
    }
  }
  for (const [key, , defOn] of UPGRADE_TOGGLES) {
    const checked = Boolean(form.toggles[key]);
    if (checked !== toggleOn(config, key, defOn)) {
      set[key] = checked;
    }
  }
  if (form.movie_quality_ladder !== (config.settings.movie_quality_ladder ?? '')) {
    set['movie_quality_ladder'] = form.movie_quality_ladder;
  }
  if (form.quality_ladder !== (config.settings.quality_ladder ?? '')) {
    set['quality_ladder'] = form.quality_ladder;
  }
  if (Object.keys(set).length > 0) {
    units['settings'] = set;
  }

  for (const tag of services) {
    const nextVal = form.service_ladders[tag] ?? '';
    const existing = config.service_defaults[tag];
    if (nextVal !== (existing?.ladder ?? '')) {
      const rest: Record<string, unknown> = { ...(existing ?? {}) };
      delete rest['ladder'];
      defaults[tag] = nextVal ? { ...rest, ladder: nextVal } : rest;
    }
  }
  if (Object.keys(defaults).length > 0) {
    units['service_defaults'] = defaults;
  }

  for (const s of managedSeries) {
    const k = String(s.tvdbId);
    const u = config.series[k];
    if (!u) {
      continue;
    }
    const patch: Record<string, unknown> = {};
    const seasons: Record<string, string> = {};
    for (const row of form.series_seasons[k] ?? []) {
      if (row.ladder) {
        if (row.season in seasons) {
          duplicateSeasonTvdb = k;
        }
        seasons[row.season] = row.ladder;
      }
    }
    if (JSON.stringify(seasons) !== JSON.stringify(u.season_ladders ?? {})) {
      patch['season_ladders'] = seasons;
    }
    const nextLadder = form.series_ladders[k] ?? '';
    const nextUp = Boolean(form.series_upgrades[k]);
    if (nextLadder !== (u.ladder ?? '') || nextUp === Boolean(u.skip_upgrades)) {
      patch['ladder'] = nextLadder;
      patch['skip_upgrades'] = !nextUp;
    }
    if (Object.keys(patch).length > 0) {
      units[`series:${k}`] = patch;
    }
  }

  return { units, duplicateSeasonTvdb };
}

/* ---------- Legacy Ladder Editor ---------- */

interface LadderEditorProps {
  config: QualityConfig;
  index: number;
  templates: TemplatesPayload | null;
  svc: (tag: string) => string;
  onConvertOrPreset: (presetName?: string) => void;
  onSaveUnits: (
    units: Record<string, unknown>,
    extra: Record<string, unknown>,
    nextPath: string,
    announcement: string,
  ) => Promise<void>;
}

function LadderEditor({
  config,
  index,
  templates,
  svc,
  onConvertOrPreset,
  onSaveUnits,
}: LadderEditorProps) {
  const confirm = useConfirm();
  const fresh = index < 0;
  const was: QualityLadder = fresh
    ? { name: '', steps: [{ codec: '', range: '', min: 0, max: 0 }] }
    : (config.quality_ladders[index] ?? { name: '', steps: [{ codec: '', range: '', min: 0, max: 0 }] });

  const [name, setName] = useState(was.name);
  const [steps, setSteps] = useState<QualityStep[]>(() => was.steps.map(normStep));
  const [originalSteps] = useState(() => JSON.stringify(was.steps.map(normStep)));
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [refusal, setRefusal] = useState<{ message: string; isConflict: boolean } | null>(null);

  const stepsListRef = useRef<HTMLOListElement | null>(null);
  const addBtnRef = useRef<HTMLButtonElement | null>(null);
  const refusedRef = useRef<HTMLDivElement | null>(null);
  const baseId = useId();

  const trimmedName = name.trim();
  const isDirty =
    Boolean(trimmedName) &&
    (fresh || trimmedName !== was.name || JSON.stringify(steps.map(normStep)) !== originalSteps);

  const used = fresh ? [] : usedBy(config, was.name, svc);

  const focusStepSelector = (selector: string) => {
    queueMicrotask(() => {
      stepsListRef.current?.querySelector<HTMLElement>(selector)?.focus();
    });
  };

  const handleMoveStep = (idx: number, delta: -1 | 1) => {
    const target = idx + delta;
    if (target < 0 || target >= steps.length) {
      return;
    }
    setRefusal(null);
    setSteps((prev) => {
      const next = [...prev];
      const cur = next[idx];
      const swap = next[target];
      if (!cur || !swap) {
        return prev;
      }
      next[idx] = swap;
      next[target] = cur;
      return next;
    });
    focusStepSelector(
      `[data-mv="${String(delta)}"][data-i="${String(target)}"]:not(:disabled), [data-mv][data-i="${String(target)}"]:not(:disabled)`,
    );
    say(`Step ${String(idx + 1)} is now step ${String(target + 1)}`);
  };

  const handleRemoveStep = (idx: number) => {
    if (steps.length <= 1) {
      return;
    }
    setRefusal(null);
    setSteps((prev) => prev.filter((_, j) => j !== idx));
    queueMicrotask(() => {
      addBtnRef.current?.focus();
    });
    say(`Step ${String(idx + 1)} removed`);
  };

  const handleAddStep = () => {
    const nextIdx = steps.length;
    setRefusal(null);
    setSteps((prev) => [...prev, { codec: '', range: '', min: 0, max: 0 }]);
    focusStepSelector(`[data-i="${String(nextIdx)}"] select`);
    say(`Step ${String(nextIdx + 1)} added`);
  };

  const handleDelete = async () => {
    if (deleting || fresh) {
      return;
    }
    const ok = await confirm({
      title: `Delete ${was.name}?`,
      action: 'Delete',
      text: deleteLadderText(config, was.name, svc) || undefined,
    });
    if (!ok) {
      return;
    }
    setDeleting(true);
    setRefusal(null);
    try {
      await onSaveUnits(
        {
          ...renamedUnits(config, was.name, ''),
          quality_ladders: config.quality_ladders.filter((_, k) => k !== index),
        },
        { rename_ladder: [was.name, ''] },
        '/settings/quality',
        `${was.name} deleted`,
      );
    } catch (caught: unknown) {
      const err = caught instanceof Error ? caught : new Error(String(caught));
      setDeleting(false);
      setRefusal({
        message: err.message,
        isConflict: caught instanceof HttpError && caught.status === 409,
      });
      queueMicrotask(() => {
        refusedRef.current?.querySelector<HTMLElement>('.callout')?.focus();
      });
    }
  };

  const handleSubmit = async (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!isDirty || saving) {
      return;
    }
    setSaving(true);
    setRefusal(null);
    const mine: QualityLadder = {
      ...was,
      name: trimmedName,
      steps: steps.map(normStep),
    };
    const nextLadders = fresh
      ? [...config.quality_ladders, mine]
      : config.quality_ladders.map((l, k) => (k === index ? mine : l));
    const renamed = !fresh && mine.name !== was.name;
    try {
      await onSaveUnits(
        {
          ...(renamed ? renamedUnits(config, was.name, mine.name) : {}),
          quality_ladders: nextLadders,
        },
        renamed ? { rename_ladder: [was.name, mine.name] } : {},
        '/settings/quality',
        `${mine.name} saved`,
      );
    } catch (caught: unknown) {
      const err = caught instanceof Error ? caught : new Error(String(caught));
      setSaving(false);
      setRefusal({
        message: err.message,
        isConflict: caught instanceof HttpError && caught.status === 409,
      });
      queueMicrotask(() => {
        refusedRef.current?.querySelector<HTMLElement>('.callout')?.focus();
      });
    }
  };

  const mainSection = (
    <>
      <div className="group">
        {fresh && templates ? (
          <label className="cell">
            Start from
            <select
              className="field inline"
              aria-label="Start from"
              data-preset=""
              value=""
              onChange={(e) => {
                if (e.target.value) {
                  onConvertOrPreset(e.target.value);
                }
              }}
            >
              <option value="">Empty Ladder</option>
              {templates.quality_ladders.map((l) => (
                <option key={l.name} value={l.name}>
                  {l.name}
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <Field
          name="name"
          label="Name"
          value={name}
          autoComplete="off"
          spellCheck={false}
          inputProps={{ maxLength: 40 }}
          onChange={(e) => {
            setName(e.target.value);
            setRefusal(null);
          }}
        />
        {!fresh ? (
          <button
            type="button"
            className="cell"
            data-convert=""
            onClick={() => {
              onConvertOrPreset();
            }}
          >
            Convert to Download Profile
          </button>
        ) : null}
      </div>

      <section aria-labelledby="st-h">
        <div className="sec">
          <h2 id="st-h">
            Steps <span className="n num" data-n="">{steps.length}</span>
          </h2>
          <button
            ref={addBtnRef}
            type="button"
            className="btn sm"
            data-add=""
            onClick={handleAddStep}
          >
            <Icon name="plus" />
            Add Step
          </button>
        </div>
        <ol className="lsteps" ref={stepsListRef}>
          {steps.map((st, idx) => {
            const no = idx + 1;
            const codecId = `${baseId}-c-${String(idx)}`;
            const rangeId = `${baseId}-r-${String(idx)}`;
            return (
              <li
                className="step"
                data-i={String(idx)}
                aria-labelledby={`st-${String(no)}`}
                key={idx}
              >
                <div className="step-h">
                  <span className="rn num" aria-hidden="true">
                    {no}
                  </span>
                  <div className="step-t">
                    <h3 id={`st-${String(no)}`}>Step {no}</h3>
                    <div className="s">{stepLabel(normStep(st))}</div>
                  </div>
                  <div className="step-a">
                    <button
                      type="button"
                      className="icon-btn"
                      data-mv="-1"
                      data-i={String(idx)}
                      aria-label={`Move Step ${String(no)} Up`}
                      disabled={idx === 0}
                      onClick={() => {
                        handleMoveStep(idx, -1);
                      }}
                    >
                      <Icon name="up" className="b" />
                    </button>
                    <button
                      type="button"
                      className="icon-btn"
                      data-mv="1"
                      data-i={String(idx)}
                      aria-label={`Move Step ${String(no)} Down`}
                      disabled={idx === steps.length - 1}
                      onClick={() => {
                        handleMoveStep(idx, 1);
                      }}
                    >
                      <Icon name="up" className="b flip" />
                    </button>
                    <button
                      type="button"
                      className="icon-btn"
                      data-rm={String(idx)}
                      aria-label={`Remove Step ${String(no)}`}
                      disabled={steps.length <= 1}
                      onClick={() => {
                        handleRemoveStep(idx);
                      }}
                    >
                      <Icon name="trash" />
                    </button>
                  </div>
                </div>
                <div className="step-f">
                  <div className="cell">
                    <label htmlFor={codecId}>
                      Codec<span className="sr">, Step {no}</span>
                    </label>
                    <select
                      className="field inline"
                      id={codecId}
                      name="codec"
                      value={st.codec ?? ''}
                      onChange={(e) => {
                        const val = e.target.value;
                        setRefusal(null);
                        setSteps((prev) =>
                          prev.map((item, j) => (j === idx ? { ...item, codec: val } : item)),
                        );
                      }}
                    >
                      {CODECS.map(([val, lbl]) => (
                        <option key={val} value={val}>
                          {lbl}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="cell">
                    <label htmlFor={rangeId}>
                      Range<span className="sr">, Step {no}</span>
                    </label>
                    <select
                      className="field inline"
                      id={rangeId}
                      name="range"
                      value={st.range ?? ''}
                      onChange={(e) => {
                        const val = e.target.value;
                        setRefusal(null);
                        setSteps((prev) =>
                          prev.map((item, j) => (j === idx ? { ...item, range: val } : item)),
                        );
                      }}
                    >
                      {RANGES.map(([val, lbl]) => (
                        <option key={val} value={val}>
                          {lbl}
                        </option>
                      ))}
                    </select>
                  </div>
                  {STEP_NUMBERS.map(([key, label, unit, max]) => {
                    const numId = `${baseId}-${key}-${String(idx)}`;
                    const curNum = st[key] ?? 0;
                    return (
                      <div className="cell" key={key}>
                        <label htmlFor={numId}>
                          {label}
                          <span className="sr">, Step {no}</span>
                        </label>
                        <span className="numin">
                          <input
                            className="field"
                            id={numId}
                            name={key}
                            type="number"
                            inputMode="numeric"
                            min={0}
                            max={max}
                            placeholder="Any"
                            value={curNum > 0 ? String(curNum) : ''}
                            onChange={(e) => {
                              const nextNum = Number(e.target.value) || 0;
                              setRefusal(null);
                              setSteps((prev) =>
                                prev.map((item, j) =>
                                  j === idx ? { ...item, [key]: nextNum } : item,
                                ),
                              );
                            }}
                          />
                          <span className="unit">{unit}</span>
                        </span>
                      </div>
                    );
                  })}
                </div>
              </li>
            );
          })}
        </ol>
      </section>
    </>
  );

  return (
    <>
      <div className="navrow">
        <Link className="back" to="/settings/quality">
          <Icon name="back" />
          Quality
        </Link>
      </div>
      <div className="titlebar pg sub">
        <h1 className="large" id="view-h" tabIndex={-1}>
          {fresh ? 'New Quality Priority' : was.name}
        </h1>
        <div className="tb-acts">
          <button
            className="btn primary"
            type="submit"
            form="f-ladder"
            disabled={!isDirty || saving}
            aria-busy={saving ? 'true' : undefined}
            aria-label={saving ? 'Saving' : undefined}
          >
            {saving ? <span className="spin" /> : fresh ? 'Create' : 'Save'}
          </button>
        </div>
      </div>

      <div data-refused="" ref={refusedRef}>
        {refusal ? (
          <Banner
            tone="bad"
            icon="x"
            title="Not Saved"
            text={refusal.message}
            action={
              refusal.isConflict ? (
                <button
                  type="button"
                  className="btn sm"
                  data-reload=""
                  onClick={() => {
                    window.location.reload();
                  }}
                >
                  Reload
                </button>
              ) : undefined
            }
          />
        ) : null}
      </div>

      <form
        id="f-ladder"
        noValidate
        onSubmit={(e) => {
          void handleSubmit(e);
        }}
      >
        {fresh ? (
          <div className="onecol">{mainSection}</div>
        ) : (
          <div className="cols flush">
            <div>{mainSection}</div>
            <div>
              <section aria-labelledby="ub-h">
                <div className="sec">
                  <h2 id="ub-h">Used By</h2>
                </div>
                <div className="group">
                  {used.length > 0 ? (
                    used.map((entry, idx) => (
                      <div className="cell" key={idx}>
                        <span>{entry}</span>
                      </div>
                    ))
                  ) : (
                    <div className="cell">
                      <span className="quiet">Not Used</span>
                    </div>
                  )}
                </div>
              </section>
              <div className="group del">
                <button
                  type="button"
                  className="cell destructive"
                  data-del=""
                  aria-busy={deleting ? 'true' : undefined}
                  aria-label={deleting ? 'Deleting' : undefined}
                  onClick={() => {
                    void handleDelete();
                  }}
                >
                  {deleting ? <span className="spin" /> : 'Delete Quality Priority'}
                </button>
              </div>
            </div>
          </div>
        )}
      </form>
    </>
  );
}

/* ---------- Main View (shared by QualityScreen & ProfilesScreen) ---------- */

interface QualityAndProfilesViewProps {
  ladder?: string | undefined;
  profiles: boolean;
  preset?: string | undefined;
}

function QualityAndProfilesView({ ladder, profiles, preset }: QualityAndProfilesViewProps) {
  const runtime = useAppRuntime();
  const navigate = useNavigate();
  const { state: appState } = useAppState();
  const appStateRef = useRef(appState);
  useEffect(() => {
    appStateRef.current = appState;
  }, [appState]);
  const baseId = useId();

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [config, setConfig] = useState<QualityConfig | null>(null);
  const [servicesList, setServicesList] = useState<string[]>([]);
  const [serviceNames, setServiceNames] = useState<Record<string, string>>({});
  const [seriesList, setSeriesList] = useState<SeriesItem[]>([]);
  const [sonarrsOf, setSonarrsOf] = useState<Record<string, Array<{ id: number; name: string }>>>(
    {},
  );
  const [groups, setGroups] = useState<UpgradeGroupsPayload>({ groups: [], none: [] });
  const [templates, setTemplates] = useState<TemplatesPayload | null>(null);
  const routeKey = `${profiles ? 'p' : 'q'}:${ladder ?? ''}:${preset ?? ''}`;
  const [convertedState, setConvertedState] = useState<{
    routeKey: string;
    active: boolean;
    preset?: string;
  }>({
    routeKey,
    active: false,
  });
  const convertedPreset =
    convertedState.routeKey === routeKey
      ? convertedState
      : { routeKey, active: false };

  // Quality overview form state
  const [qForm, setQForm] = useState<QualityFormState | null>(null);
  const [qSaving, setQSaving] = useState(false);
  const [qRefusal, setQRefusal] = useState<{ message: string; isConflict: boolean } | null>(null);
  const qRefusedRef = useRef<HTMLDivElement | null>(null);
  const seasonListRefs = useRef<Record<string, HTMLDivElement | null>>({});
  const mountedRef = useRef(true);

  const listPath = profiles ? '/settings/profiles' : '/settings/quality';
  const screenTitle = profiles ? 'Download Profiles' : 'Quality';
  const backTo = ladder || preset ? listPath : profiles ? '/settings' : '/settings/downloads';
  const backLabel = ladder || preset ? screenTitle : profiles ? 'Settings' : 'Downloads';

  const svc = useCallback(
    (tag: string) => serviceNames[tag] ?? appState?.service_names?.[tag] ?? tag,
    [appState?.service_names, serviceNames],
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    void Promise.all([
      runtime.http.request<UiConfigResponse>('/api/ui/config'),
      appStateRef.current
        ? Promise.resolve(appStateRef.current)
        : runtime.http
            .request<{
              config?: QualityConfig;
              series?: SeriesItem[];
              services?: string[];
              service_names?: Record<string, string>;
              sonarrs_of?: Record<string, Array<{ id: number; name: string }>>;
            }>('/api/state')
            .catch(() => null),
      profiles || Boolean(ladder) || Boolean(preset)
        ? runtime.http.request<TemplatesPayload>('/api/profiles/preview', {
            method: 'POST',
            body: { templates: true },
          })
        : runtime.http.request<UpgradeGroupsPayload>('/api/upgrades/groups'),
    ])
      .then(([cfgRes, stateRes, extraRes]) => {
        if (cancelled) {
          return;
        }
        const loadedConfig = cfgRes.config;
        const names = cfgRes.service_names ?? stateRes?.service_names ?? {};
        const stateServices = (stateRes as { services?: string[] } | null)?.services ?? [];
        const rawServices = cfgRes.services ?? stateServices;
        const labelOf = (tag: string) => names[tag] ?? tag;
        const sortedServices = [...new Set(rawServices)].sort((a, b) =>
          labelOf(a).localeCompare(labelOf(b)),
        );
        const rawSeries = ((stateRes?.series ?? []) as SeriesItem[]).filter(Boolean);
        const rawSonarrsOf =
          (stateRes as { sonarrs_of?: Record<string, Array<{ id: number; name: string }>> } | null)
            ?.sonarrs_of ?? {};

        setConfig(loadedConfig);
        setServiceNames(names);
        setServicesList(sortedServices);
        setSeriesList(rawSeries);
        setSonarrsOf(rawSonarrsOf);

        if (profiles || ladder || preset) {
          setTemplates(extraRes as TemplatesPayload);
        } else {
          setGroups(extraRes as UpgradeGroupsPayload);
          const managed = rawSeries.filter((s) =>
            isManaged(loadedConfig.series[String(s.tvdbId)]),
          );
          setQForm(initQualityForm(loadedConfig, sortedServices, managed));
        }
        setLoading(false);
      })
      .catch((caught: unknown) => {
        if (cancelled) {
          return;
        }
        setLoading(false);
        setLoadError(caught instanceof Error ? caught.message : String(caught));
      });
    return () => {
      cancelled = true;
    };
  }, [ladder, preset, profiles, reloadTick, runtime]);

  // Shared save handler for LadderEditor and ProfileEditor
  const handleSaveEditorUnits = useCallback(
    async (
      units: Record<string, unknown>,
      extra: Record<string, unknown>,
      nextPath: string,
      announcement: string,
    ) => {
      if (!config) {
        return;
      }
      const saved = await runtime.saveConfig<QualityConfig>(config, units, undefined, extra);
      if (!mountedRef.current) {
        return;
      }
      setConfig(saved);
      say(announcement);
      await navigate({ to: nextPath });
    },
    [config, navigate, runtime],
  );

  // Determine editor mode when ladder or preset is present
  const editorIndex = preset || ladder === 'new' ? -1 : ladder !== undefined ? Number(ladder) : null;
  const existingLadder =
    config && editorIndex !== null && editorIndex >= 0
      ? config.quality_ladders[editorIndex]
      : undefined;
  const chosenPreset =
    preset && templates
      ? templates.quality_ladders.find(
          (l) => l.name === preset || encodeURIComponent(l.name) === preset,
        )
      : undefined;

  // Redirect if invalid ladder/preset
  const shouldRedirect =
    !loading &&
    config !== null &&
    editorIndex !== null &&
    ((editorIndex >= 0 && !existingLadder) ||
      (profiles && !existingLadder?.profile && !chosenPreset));

  useEffect(() => {
    if (shouldRedirect) {
      void navigate({ to: listPath, replace: true });
    }
  }, [listPath, navigate, shouldRedirect]);

  const managedSeries = useMemo(() => {
    if (!config) {
      return [];
    }
    return seriesList.filter((s) => isManaged(config.series[String(s.tvdbId)]));
  }, [config, seriesList]);

  const qEditsResult = useMemo(() => {
    if (!qForm || !config) {
      return { units: {}, duplicateSeasonTvdb: null };
    }
    return computeQualityEdits(qForm, config, servicesList, managedSeries);
  }, [config, managedSeries, qForm, servicesList]);

  const qDirty = Object.keys(qEditsResult.units).length > 0;

  if (loadError !== null) {
    return (
      <>
        <div className="navrow">
          <Link className="back" to={backTo}>
            <Icon name="back" />
            {backLabel}
          </Link>
        </div>
        <FailedScreen
          label={screenTitle}
          title={`Can’t Load ${screenTitle}`}
          message={loadError}
          onRetry={() => {
            setLoading(true);
            setLoadError(null);
            setReloadTick((n) => n + 1);
          }}
        />
      </>
    );
  }

  if (loading || !config || shouldRedirect) {
    return (
      <>
        <div className="navrow">
          <Link className="back" to={backTo}>
            <Icon name="back" />
            {backLabel}
          </Link>
        </div>
        <div className="titlebar pg sub">
          <h1 className="large" id="view-h" tabIndex={-1}>
            {ladder === 'new' ? 'New Quality Priority' : screenTitle}
          </h1>
          <div className="tb-acts" />
        </div>
        <Skeleton rows={4} />
        <span className="sr" role="status">
          Loading {screenTitle}
        </span>
      </>
    );
  }

  // Editor view (ladder or preset route)
  if (editorIndex !== null) {
    const showProfileEditor =
      Boolean(existingLadder?.profile) || Boolean(chosenPreset) || convertedPreset.active;

    if (showProfileEditor && templates) {
      return (
        <ProfileEditor
          key={`${String(editorIndex)}-${chosenPreset?.name ?? convertedPreset.preset ?? existingLadder?.name ?? 'new'}`}
          config={config}
          index={editorIndex}
          initialPreset={chosenPreset?.name ?? convertedPreset.preset}
          templates={templates}
          seriesList={seriesList}
          sonarrsOf={sonarrsOf}
          svc={svc}
          backTo={backTo}
          backLabel={backLabel}
          listPath={listPath}
          onSaveUnits={handleSaveEditorUnits}
        />
      );
    }

    return (
      <LadderEditor
        key={`${String(editorIndex)}-${existingLadder?.name ?? 'new'}`}
        config={config}
        index={editorIndex}
        templates={templates}
        svc={svc}
        onConvertOrPreset={(presetName) => {
          if (!templates) {
            void runtime.http
              .request<TemplatesPayload>('/api/profiles/preview', {
                method: 'POST',
                body: { templates: true },
              })
              .then((res) => {
                if (mountedRef.current) {
                  setTemplates(res);
                  setConvertedState({
                    routeKey,
                    active: true,
                    ...(presetName !== undefined ? { preset: presetName } : {}),
                  });
                }
              });
          } else {
            setConvertedState({
              routeKey,
              active: true,
              ...(presetName !== undefined ? { preset: presetName } : {}),
            });
          }
        }}
        onSaveUnits={handleSaveEditorUnits}
      />
    );
  }

  // Download Profiles List (`/settings/profiles`)
  if (profiles) {
    const savedProfileRows = config.quality_ladders
      .map((l, idx) => ({ ladder: l, idx }))
      .filter(({ ladder: l }) => Boolean(l.profile));
    const presetLadders = templates?.quality_ladders ?? [];

    return (
      <>
        <div className="navrow">
          <Link className="back" to="/settings">
            <Icon name="back" />
            Settings
          </Link>
        </div>
        <div className="titlebar pg sub">
          <h1 className="large" id="view-h" tabIndex={-1}>
            Download Profiles
          </h1>
          <div className="tb-acts">
            <Link className="btn" to="/settings/quality">
              Quality Assignments
            </Link>
          </div>
        </div>
        <div className="two">
          <section aria-labelledby="presets">
            <div className="sec">
              <h2 id="presets">Presets</h2>
            </div>
            <div className="group">
              {presetLadders.map((l) => (
                <GoRow
                  key={l.name}
                  to={`/settings/profiles/new/${encodeURIComponent(l.name)}`}
                  label={l.name}
                />
              ))}
            </div>
          </section>
          <section aria-labelledby="saved">
            <div className="sec">
              <h2 id="saved">Saved Profiles</h2>
            </div>
            <div className="group">
              {savedProfileRows.length > 0 ? (
                savedProfileRows.map(({ ladder: l, idx }) => (
                  <GoRow
                    key={`${l.name}-${String(idx)}`}
                    to={`/settings/profiles/${String(idx)}`}
                    label={l.name}
                  />
                ))
              ) : (
                <div className="cell">
                  <span className="none-row">No Saved Profiles</span>
                </div>
              )}
            </div>
          </section>
        </div>
      </>
    );
  }

  // Quality Overview Screen (`/settings/quality`)
  const form = qForm ?? initQualityForm(config, servicesList, managedSeries);
  const ladderNames: Array<readonly [string, string]> = config.quality_ladders.map((l) => [
    l.name,
    l.name,
  ]);
  const choicesWith = (inheritLabel: string): Array<readonly [string, string]> => [
    ['', inheritLabel],
    ['off', 'Off'],
    ...ladderNames,
  ];
  const titlesById = new Map<number, string>(seriesList.map((s) => [s.tvdbId, s.title]));
  const titleOf = (id: number) => titlesById.get(id) ?? String(id);

  const handleQualitySubmit = async (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!qDirty || qSaving) {
      return;
    }
    if (qEditsResult.duplicateSeasonTvdb !== null) {
      const container = seasonListRefs.current[qEditsResult.duplicateSeasonTvdb];
      const inputs = [...(container?.querySelectorAll<HTMLInputElement>('input[type="number"]') ?? [])];
      const seen = new Set<string>();
      for (const inp of inputs) {
        const row = inp.closest('.cell');
        const sel = row?.querySelector<HTMLSelectElement>('select');
        if (sel?.value && seen.has(inp.value)) {
          inp.setCustomValidity('Choose each season once');
          inp.reportValidity();
          return;
        }
        inp.setCustomValidity('');
        if (sel?.value) {
          seen.add(inp.value);
        }
      }
      return;
    }

    setQSaving(true);
    setQRefusal(null);
    try {
      const saved = await runtime.saveConfig<QualityConfig>(config, qEditsResult.units);
      if (!mountedRef.current) {
        return;
      }
      setConfig(saved);
      const nextManaged = seriesList.filter((s) => isManaged(saved.series[String(s.tvdbId)]));
      setQForm(initQualityForm(saved, servicesList, nextManaged));
      say('Saved');
      queueMicrotask(() => {
        const headingEl = document.getElementById('view-h');
        headingEl?.focus();
      });
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const err = caught instanceof Error ? caught : new Error(String(caught));
      setQRefusal({
        message: err.message,
        isConflict: caught instanceof HttpError && caught.status === 409,
      });
      queueMicrotask(() => {
        qRefusedRef.current?.querySelector<HTMLElement>('.callout')?.focus();
      });
    } finally {
      if (mountedRef.current) {
        setQSaving(false);
      }
    }
  };

  return (
    <>
      <div className="navrow">
        <Link className="back" to="/settings/downloads">
          <Icon name="back" />
          Downloads
        </Link>
      </div>
      <div className="titlebar pg sub">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Quality
        </h1>
        <div className="tb-acts">
          <Link className="btn" to="/settings/quality/new">
            <Icon name="plus" />
            New Quality Priority
          </Link>
          <button
            className="btn primary"
            type="submit"
            form="f-quality"
            disabled={!qDirty || qSaving}
            aria-busy={qSaving ? 'true' : undefined}
            aria-label={qSaving ? 'Saving' : undefined}
          >
            {qSaving ? <span className="spin" /> : 'Save'}
          </button>
        </div>
      </div>

      <div data-refused="" ref={qRefusedRef}>
        {qRefusal ? (
          <Banner
            tone="bad"
            icon="x"
            title="Not Saved"
            text={qRefusal.message}
            action={
              qRefusal.isConflict ? (
                <button
                  type="button"
                  className="btn sm"
                  data-reload=""
                  onClick={() => {
                    window.location.reload();
                  }}
                >
                  Reload
                </button>
              ) : undefined
            }
          />
        ) : null}
      </div>

      <form
        id="f-quality"
        noValidate
        inert={qSaving}
        onSubmit={(e) => {
          void handleQualitySubmit(e);
        }}
      >
        <div className="two">
          <div>
            <section aria-labelledby="q-l">
              <div className="sec">
                <h2 id="q-l">
                  Quality Priorities <span className="n num">{ladderNames.length}</span>
                </h2>
              </div>
              {config.quality_ladders.length > 0 ? (
                <div className="ladders">
                  {config.quality_ladders.map((l, idx) => {
                    const u = usedBy(config, l.name, svc);
                    return (
                      <Link
                        className="lad"
                        key={`${l.name}-${String(idx)}`}
                        to="/settings/quality/$ladder"
                        params={{ ladder: String(idx) }}
                      >
                        <div className="lad-h">
                          <h3>{l.name}</h3>
                          <Icon name="chev" className="chev" />
                        </div>
                        <ol className="rungs">
                          {l.steps.map((st, sIdx) => (
                            <li key={sIdx}>
                              <span className="rn num" aria-hidden="true">
                                {st.tier ?? sIdx + 1}
                              </span>
                              <span>{stepLabel(st)}</span>
                            </li>
                          ))}
                        </ol>
                        <div className={`lad-u${u.length > 0 ? '' : ' none'}`}>
                          {u.length > 0 ? u.join(' · ') : 'Not Used'}
                        </div>
                      </Link>
                    );
                  })}
                </div>
              ) : (
                <div className="group">
                  <div className="cell">
                    <span className="none-row">No Quality Priorities</span>
                  </div>
                </div>
              )}
            </section>

            <section aria-labelledby="q-u">
              <div className="sec">
                <h2 id="q-u">Upgrades</h2>
              </div>
              <div className="group">
                {UPGRADE_NUMBERS.map(([key, label, unit, max, zero]) => {
                  const id = `${baseId}-${key}`;
                  return (
                    <div className="cell" key={key}>
                      <label htmlFor={id}>{label}</label>
                      <span className="numin">
                        <input
                          className="field"
                          id={id}
                          name={key}
                          type="number"
                          inputMode="numeric"
                          min={0}
                          max={max}
                          value={form.numbers[key] ?? ''}
                          placeholder={zero || undefined}
                          onChange={(e) => {
                            const val = e.target.value;
                            setQRefusal(null);
                            setQForm((prev) => ({
                              ...(prev ?? form),
                              numbers: { ...(prev ?? form).numbers, [key]: val },
                            }));
                          }}
                        />
                        <span className="unit">{unit}</span>
                      </span>
                    </div>
                  );
                })}
                {UPGRADE_TOGGLES.map(([key, label]) => (
                  <label className="cell tog" key={key}>
                    <span>{label}</span>
                    <input
                      className="switch"
                      type="checkbox"
                      role="switch"
                      name={key}
                      checked={Boolean(form.toggles[key])}
                      onChange={(e) => {
                        const checked = e.target.checked;
                        setQRefusal(null);
                        setQForm((prev) => ({
                          ...(prev ?? form),
                          toggles: { ...(prev ?? form).toggles, [key]: checked },
                        }));
                      }}
                    />
                  </label>
                ))}
              </div>
            </section>
          </div>

          <div>
            <section aria-labelledby="q-d">
              <div className="sec">
                <h2 id="q-d">Used By</h2>
              </div>
              <div className="group">
                <div className="fcell">
                  <label htmlFor="q-def">Default</label>
                  <select
                    className="field"
                    id="q-def"
                    name="quality_ladder"
                    value={form.quality_ladder}
                    onChange={(e) => {
                      const val = e.target.value;
                      setQRefusal(null);
                      setQForm((prev) => ({ ...(prev ?? form), quality_ladder: val }));
                    }}
                  >
                    <option value="">None</option>
                    {ladderNames.map(([val, lbl]) => (
                      <option key={val} value={val}>
                        {lbl}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="fcell">
                  <label htmlFor="q-film">Movies</label>
                  <select
                    className="field"
                    id="q-film"
                    name="movie_quality_ladder"
                    value={form.movie_quality_ladder}
                    onChange={(e) => {
                      const val = e.target.value;
                      setQRefusal(null);
                      setQForm((prev) => ({ ...(prev ?? form), movie_quality_ladder: val }));
                    }}
                  >
                    {choicesWith('Same as TV Default').map(([val, lbl]) => (
                      <option key={val} value={val}>
                        {lbl}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              {servicesList.length > 0 ? (
                <>
                  <h3 className="subh" id="q-sv">
                    Services
                  </h3>
                  <div className="group" role="group" aria-labelledby="q-sv">
                    {servicesList.map((tag) => (
                      <div className="cell" key={tag}>
                        <span>{svc(tag)}</span>
                        <select
                          className="field inline"
                          aria-label={`Quality Priority for ${svc(tag)}`}
                          data-svc={tag}
                          value={form.service_ladders[tag] ?? ''}
                          onChange={(e) => {
                            const val = e.target.value;
                            setQRefusal(null);
                            setQForm((prev) => ({
                              ...(prev ?? form),
                              service_ladders: { ...(prev ?? form).service_ladders, [tag]: val },
                            }));
                          }}
                        >
                          {choicesWith('Same as Default').map(([val, lbl]) => (
                            <option key={val} value={val}>
                              {lbl}
                            </option>
                          ))}
                        </select>
                      </div>
                    ))}
                  </div>
                </>
              ) : null}

              {managedSeries.length > 0 ? (
                <>
                  <h3 className="subh" id="q-se">
                    Series
                  </h3>
                  <div className="group" role="group" aria-labelledby="q-se">
                    {managedSeries.map((s) => {
                      const k = String(s.tvdbId);
                      const u = config.series[k] ?? {};
                      const eff = ladderOf(config, u);
                      const inheritLabel =
                        (!u.service || (u.sources?.length ?? 0) > 1)
                          ? 'Same as Service / Default'
                          : `Same as ${svc(u.service ?? '')}`;
                      const seasonRows = form.series_seasons[k] ?? [];

                      return (
                        <div className="cell lead serrow" key={k}>
                          <span
                            className={`thumb mini${s.poster ? '' : ' none'}`}
                            aria-hidden={s.poster ? undefined : 'true'}
                          >
                            {s.poster ? <SafeImage src={s.poster} alt="" /> : <Icon name="series" />}
                          </span>
                          <div>
                            <div className="t ell">{s.title}</div>
                            {!u.ladder ? <div className="s ell">{eff || 'Off'}</div> : null}
                            <div className="ser-ctl">
                              <select
                                className="field inline"
                                aria-label={`Quality Priority for ${s.title}`}
                                data-ser={k}
                                value={form.series_ladders[k] ?? ''}
                                onChange={(e) => {
                                  const val = e.target.value;
                                  setQRefusal(null);
                                  setQForm((prev) => ({
                                    ...(prev ?? form),
                                    series_ladders: { ...(prev ?? form).series_ladders, [k]: val },
                                  }));
                                }}
                              >
                                {choicesWith(inheritLabel).map(([val, lbl]) => (
                                  <option key={val} value={val}>
                                    {lbl}
                                  </option>
                                ))}
                              </select>
                              <label className="chk">
                                <input
                                  className="tick sm"
                                  type="checkbox"
                                  data-up={k}
                                  checked={Boolean(form.series_upgrades[k])}
                                  onChange={(e) => {
                                    const checked = e.target.checked;
                                    setQRefusal(null);
                                    setQForm((prev) => ({
                                      ...(prev ?? form),
                                      series_upgrades: {
                                        ...(prev ?? form).series_upgrades,
                                        [k]: checked,
                                      },
                                    }));
                                  }}
                                />
                                <span>
                                  Upgrades<span className="sr"> for {s.title}</span>
                                </span>
                              </label>
                            </div>
                            <details>
                              <summary>Season overrides</summary>
                              <div
                                data-seasons={k}
                                ref={(el) => {
                                  seasonListRefs.current[k] = el;
                                }}
                              >
                                {seasonRows.map((row) => (
                                  <div className="cell" key={row.id}>
                                    <input
                                      type="number"
                                      min={0}
                                      max={99999}
                                      aria-label="Season number"
                                      className="field inline"
                                      value={row.season}
                                      onChange={(e) => {
                                        e.target.setCustomValidity('');
                                        const nextSeason = e.target.value;
                                        setQRefusal(null);
                                        setQForm((prev) => ({
                                          ...(prev ?? form),
                                          series_seasons: {
                                            ...(prev ?? form).series_seasons,
                                            [k]: ((prev ?? form).series_seasons[k] ?? []).map((r) =>
                                              r.id === row.id ? { ...r, season: nextSeason } : r,
                                            ),
                                          },
                                        }));
                                      }}
                                    />
                                    <select
                                      className="field inline"
                                      aria-label="Season profile"
                                      value={row.ladder}
                                      onChange={(e) => {
                                        const nextLadder = e.target.value;
                                        setQRefusal(null);
                                        setQForm((prev) => ({
                                          ...(prev ?? form),
                                          series_seasons: {
                                            ...(prev ?? form).series_seasons,
                                            [k]: ((prev ?? form).series_seasons[k] ?? []).map((r) =>
                                              r.id === row.id ? { ...r, ladder: nextLadder } : r,
                                            ),
                                          },
                                        }));
                                      }}
                                    >
                                      {choicesWith('Same as Series').map(([val, lbl]) => (
                                        <option key={val} value={val}>
                                          {lbl}
                                        </option>
                                      ))}
                                    </select>
                                  </div>
                                ))}
                              </div>
                              <button
                                className="btn sm"
                                type="button"
                                data-season={k}
                                onClick={() => {
                                  const newRow: SeasonDraftRow = {
                                    id: nextSeasonRowId++,
                                    season: '',
                                    ladder: '',
                                  };
                                  setQForm((prev) => ({
                                    ...(prev ?? form),
                                    series_seasons: {
                                      ...(prev ?? form).series_seasons,
                                      [k]: [...((prev ?? form).series_seasons[k] ?? []), newRow],
                                    },
                                  }));
                                  queueMicrotask(() => {
                                    const container = seasonListRefs.current[k];
                                    const inputs = container?.querySelectorAll<HTMLInputElement>(
                                      'input[type="number"]',
                                    );
                                    inputs?.item(inputs.length - 1).focus();
                                  });
                                }}
                              >
                                Add Season
                              </button>
                            </details>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </>
              ) : null}
            </section>

            {groups.groups.length > 0 || groups.none.length > 0 ? (
              <section aria-labelledby="q-g">
                <div className="sec">
                  <h2 id="q-g">Release Groups</h2>
                </div>
                <div className="group">
                  {groups.groups.map((g) => (
                    <div className="cell" key={`${g.group}-${g.where ?? ''}`}>
                      <div>
                        <div className="t mt">{g.group}</div>
                        {g.where ? <div className="s">{g.where}</div> : null}
                        <div className="s clamp2">{g.series.map(titleOf).join(', ')}</div>
                      </div>
                      <span className="trail num">{g.series.length}</span>
                    </div>
                  ))}
                  {groups.none.length > 0 ? (
                    <div className="cell">
                      <div>
                        <div className="t">No Group</div>
                        <div className="s clamp2">{groups.none.map(titleOf).join(', ')}</div>
                      </div>
                      <span className="trail num">{groups.none.length}</span>
                    </div>
                  ) : null}
                </div>
              </section>
            ) : null}
          </div>
        </div>
      </form>
    </>
  );
}

export function QualityScreen({ ladder }: QualityScreenProps) {
  return <QualityAndProfilesView ladder={ladder} profiles={false} />;
}

export function ProfilesScreen({ ladder, preset }: ProfilesScreenProps) {
  return <QualityAndProfilesView ladder={ladder} profiles preset={preset} />;
}
