import { Link } from '@tanstack/react-router';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import type { ConfigSnapshot } from '../../api/index';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  Banner,
  FailedScreen,
  Field,
  Icon,
  Skeleton,
  say,
} from '../../ui/index';
import {
  CLEAR_META,
  eeLabel,
  eeStateFromOptions,
  explicitEmptySpecs,
  fmtOpts,
  mergeOpts,
  parseOpts,
  type ExplicitEmptyMap,
  type ExplicitEmptyMode,
  type OptionSpec,
} from './explicitEmpty';

interface ServiceDefaultOptions {
  options?: Record<string, unknown>;
  service_options?: Record<string, unknown>;
  [key: string]: unknown;
}

interface OptionsConfig extends ConfigSnapshot {
  defaults?: Record<string, unknown>;
  service_defaults?: Record<string, ServiceDefaultOptions>;
}

interface UiConfigPayload {
  config: OptionsConfig;
  dl_options?: unknown[];
  services?: string[];
  service_names?: Record<string, string>;
}

interface GlobalDraft {
  text: string;
  ee: ExplicitEmptyMap;
}

interface ServiceDraft {
  opt: string;
  ee: ExplicitEmptyMap;
  own: string;
}

interface ServiceHints {
  flags: string[];
  profiles: string[];
}

interface ExplicitEmptyFieldsProps {
  prefix: 'def' | 'svc';
  values: ExplicitEmptyMap;
  specs: readonly OptionSpec[];
  onChangeMode: (flag: string, mode: ExplicitEmptyMode) => void;
  onChangeValue: (flag: string, val: string) => void;
}

function ExplicitEmptyControls({
  prefix,
  values,
  specs,
  onChangeMode,
  onChangeValue,
}: ExplicitEmptyFieldsProps) {
  const inputRefs = useRef<Record<string, HTMLInputElement | null>>({});

  if (specs.length === 0) {
    return null;
  }

  return (
    <>
      {specs.map((spec) => {
        const key = spec.flag.slice(2);
        const id = `ee-${prefix}-${key}`;
        const label = eeLabel(spec.flag);
        const placeholder = CLEAR_META[spec.flag]?.[1] ?? '';
        const cur = values[spec.flag] ?? { mode: 'inherit', val: '' };
        const isCustom = cur.mode === 'custom';

        return (
          <div className="fcell" data-ee={spec.flag} key={spec.flag}>
            <label htmlFor={`${id}-m`}>{label}</label>
            <select
              className="field"
              id={`${id}-m`}
              name={`${prefix}_m_${key}`}
              data-ee-mode={spec.flag}
              value={cur.mode}
              onChange={(e) => {
                const nextMode = e.target.value as ExplicitEmptyMode;
                onChangeMode(spec.flag, nextMode);
                if (nextMode === 'custom') {
                  queueMicrotask(() => {
                    inputRefs.current[spec.flag]?.focus();
                  });
                }
              }}
            >
              <option value="inherit">Inherit default</option>
              <option value="clear">Clear (empty)</option>
              <option value="custom">Custom</option>
            </select>
            <input
              ref={(el) => {
                inputRefs.current[spec.flag] = el;
              }}
              className="field"
              id={`${id}-v`}
              name={`${prefix}_v_${key}`}
              data-ee-val={spec.flag}
              aria-label={`${label} value`}
              value={cur.val}
              placeholder={placeholder}
              hidden={!isCustom}
              disabled={!isCustom}
              onChange={(e) => {
                onChangeValue(spec.flag, e.target.value);
              }}
            />
          </div>
        );
      })}
    </>
  );
}

export function OptionsScreen() {
  const runtime = useAppRuntime();
  const { state: appState } = useAppState();

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [config, setConfig] = useState<OptionsConfig | null>(null);
  const [dlOpts, setDlOpts] = useState<unknown[]>([]);
  const [extraServices, setExtraServices] = useState<string[]>([]);
  const [serviceNames, setServiceNames] = useState<Record<string, string>>({});

  const [tag, setTag] = useState('');
  const [hints, setHints] = useState<ServiceHints>({ flags: [], profiles: [] });
  const [draftDef, setDraftDef] = useState<GlobalDraft | null>(null);
  const [draftSvc, setDraftSvc] = useState<Record<string, ServiceDraft>>({});
  const [dirtySvc, setDirtySvc] = useState<Set<string>>(() => new Set());
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const defRevRef = useRef(0);
  const svcRevRef = useRef<Record<string, number>>({});
  const tagSeqRef = useRef(0);
  const configRef = useRef(config);
  const draftDefRef = useRef(draftDef);
  const draftSvcRef = useRef(draftSvc);
  const dirtySvcRef = useRef(dirtySvc);

  useEffect(() => {
    configRef.current = config;
  }, [config]);
  useEffect(() => {
    draftDefRef.current = draftDef;
  }, [draftDef]);
  useEffect(() => {
    draftSvcRef.current = draftSvc;
  }, [draftSvc]);
  useEffect(() => {
    dirtySvcRef.current = dirtySvc;
  }, [dirtySvc]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const svc = useCallback(
    (t: string) => serviceNames[t] ?? appState?.service_names?.[t] ?? t,
    [appState?.service_names, serviceNames],
  );

  const eeSpecs = useMemo(() => {
    const raw =
      dlOpts.length > 0
        ? dlOpts
        : (appState as { dl_options?: unknown[] } | undefined)?.dl_options;
    return explicitEmptySpecs(raw);
  }, [appState, dlOpts]);

  const skipFlags = useMemo(() => new Set(eeSpecs.map((s) => s.flag)), [eeSpecs]);

  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    void Promise.all([
      runtime.http.request<UiConfigPayload>('/api/ui/config'),
      appState
        ? Promise.resolve(appState)
        : runtime.http
            .request<{
              services?: string[];
              service_names?: Record<string, string>;
              dl_options?: unknown[];
            }>('/api/state')
            .catch(() => null),
    ])
      .then(([ans, st]) => {
        if (cancelled) {
          return;
        }
        setConfig(ans.config);
        configRef.current = ans.config;
        if (Array.isArray(ans.dl_options)) {
          setDlOpts(ans.dl_options);
        } else if (Array.isArray((st as { dl_options?: unknown[] } | null)?.dl_options)) {
          setDlOpts((st as { dl_options?: unknown[] }).dl_options ?? []);
        }
        const stServices = (st as { services?: string[] } | null)?.services ?? [];
        setExtraServices(ans.services ?? stServices);
        setServiceNames(ans.service_names ?? st?.service_names ?? {});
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
  }, [appState, reloadTick, runtime]);

  const services = useMemo(() => {
    const fromState = (appState as { services?: string[] } | undefined)?.services ?? [];
    const fromConfig = Object.keys(config?.service_defaults ?? {});
    return [...new Set([...fromState, ...extraServices, ...fromConfig])].sort((a, b) =>
      svc(a).localeCompare(svc(b)),
    );
  }, [appState, config?.service_defaults, extraServices, svc]);

  // Derived current displayed values (reading from draft if edited, otherwise from saved config)
  const currentDefText = draftDef ? draftDef.text : fmtOpts(config?.defaults, skipFlags);
  const currentDefEe = useMemo(
    () => (draftDef ? draftDef.ee : eeStateFromOptions(config?.defaults, eeSpecs)),
    [config?.defaults, draftDef, eeSpecs],
  );

  const curSvcConfig = (tag && config?.service_defaults?.[tag]) || {
    options: {},
    service_options: {},
  };
  const activeSvcDraft = tag ? draftSvc[tag] : undefined;
  const currentSvcOpt = activeSvcDraft
    ? activeSvcDraft.opt
    : fmtOpts(curSvcConfig.options, skipFlags);
  const currentSvcEe = useMemo(
    () =>
      activeSvcDraft
        ? activeSvcDraft.ee
        : eeStateFromOptions(curSvcConfig.options, eeSpecs),
    [activeSvcDraft, curSvcConfig.options, eeSpecs],
  );
  const currentSvcOwn = activeSvcDraft
    ? activeSvcDraft.own
    : fmtOpts(curSvcConfig.service_options);

  const handleSelectService = (nextTag: string) => {
    const seq = ++tagSeqRef.current;
    setTag(nextTag);
    setHints({ flags: [], profiles: [] });
    if (!nextTag) {
      return;
    }
    void Promise.all([
      runtime.http
        .request<Array<{ flag: string }>>(`/api/services/${encodeURIComponent(nextTag)}`)
        .catch(() => []),
      runtime.http
        .request<{ profiles?: string[] }>(`/api/profiles/${encodeURIComponent(nextTag)}`)
        .catch(() => ({ profiles: [] })),
    ]).then(([sp, pr]) => {
      if (!mountedRef.current || seq !== tagSeqRef.current) {
        return;
      }
      const flags = (Array.isArray(sp) ? sp : []).slice(0, 10).map((o) => o.flag);
      const profiles = pr.profiles ?? [];
      setHints({ flags, profiles });
    });
  };

  const updateDef = (updater: (prev: GlobalDraft) => GlobalDraft) => {
    defRevRef.current += 1;
    setDirty(true);
    setSaveError(null);
    setDraftDef((prev) => {
      const base: GlobalDraft = prev ?? {
        text: fmtOpts(configRef.current?.defaults, skipFlags),
        ee: eeStateFromOptions(configRef.current?.defaults, eeSpecs),
      };
      const next = updater(base);
      draftDefRef.current = next;
      return next;
    });
  };

  const updateSvc = (targetTag: string, updater: (prev: ServiceDraft) => ServiceDraft) => {
    svcRevRef.current[targetTag] = (svcRevRef.current[targetTag] ?? 0) + 1;
    setDirty(true);
    setSaveError(null);
    setDirtySvc((prev) => {
      const next = new Set(prev);
      next.add(targetTag);
      dirtySvcRef.current = next;
      return next;
    });
    setDraftSvc((prev) => {
      const savedEntry = configRef.current?.service_defaults?.[targetTag];
      const base: ServiceDraft = prev[targetTag] ?? {
        opt: fmtOpts(savedEntry?.options, skipFlags),
        ee: eeStateFromOptions(savedEntry?.options, eeSpecs),
        own: fmtOpts(savedEntry?.service_options),
      };
      const next = { ...prev, [targetTag]: updater(base) };
      draftSvcRef.current = next;
      return next;
    });
  };

  const handleSubmit = async (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    const curConfig = configRef.current;
    if (!curConfig || !dirty || saving) {
      return;
    }

    const defSent = defRevRef.current;
    const svcSent = { ...svcRevRef.current };
    const snapDef: GlobalDraft = draftDefRef.current ?? {
      text: fmtOpts(curConfig.defaults, skipFlags),
      ee: eeStateFromOptions(curConfig.defaults, eeSpecs),
    };
    const snapDirtyTags = [...dirtySvcRef.current];
    const snapDraftSvc = { ...draftSvcRef.current };

    let units: Record<string, unknown>;
    try {
      const defaultsMerged = mergeOpts(snapDef.text, snapDef.ee, eeSpecs);
      units = { defaults: defaultsMerged };
      if (snapDirtyTags.length > 0) {
        const nextMap: Record<string, ServiceDefaultOptions> = {};
        for (const t of snapDirtyTags) {
          const d = snapDraftSvc[t];
          const prev = curConfig.service_defaults?.[t] ?? {};
          if (d) {
            nextMap[t] = {
              ...prev,
              options: mergeOpts(d.opt, d.ee, eeSpecs),
              service_options: parseOpts(d.own),
            };
          }
        }
        if (Object.keys(nextMap).length > 0) {
          units['service_defaults'] = nextMap;
        }
      }
    } catch (caught: unknown) {
      const msg = caught instanceof Error ? caught.message : String(caught);
      setSaveError(msg);
      say(msg);
      return;
    }

    setSaving(true);
    setSaveError(null);
    try {
      const saved = await runtime.saveConfig<OptionsConfig>(curConfig, units);
      if (!mountedRef.current) {
        return;
      }
      setConfig(saved);
      configRef.current = saved;

      // Clear only drafts that were NOT modified again while save was in-flight
      if (defRevRef.current === defSent) {
        setDraftDef(null);
        draftDefRef.current = null;
      }
      const nextDirtySvc = new Set(dirtySvcRef.current);
      const removedTags = new Set<string>();
      for (const t of snapDirtyTags) {
        if ((svcRevRef.current[t] ?? 0) === (svcSent[t] ?? 0)) {
          nextDirtySvc.delete(t);
          removedTags.add(t);
        }
      }
      const nextDraftSvc: Record<string, ServiceDraft> = Object.fromEntries(
        Object.entries(draftSvcRef.current).filter(([k]) => !removedTags.has(k)),
      );
      setDirtySvc(nextDirtySvc);
      dirtySvcRef.current = nextDirtySvc;
      setDraftSvc(nextDraftSvc);
      draftSvcRef.current = nextDraftSvc;

      const stillDirty = defRevRef.current !== defSent || nextDirtySvc.size > 0;
      setDirty(stillDirty);
      say('Saved');
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const msg = caught instanceof Error ? caught.message : String(caught);
      setSaveError(msg);
      say(msg);
    } finally {
      if (mountedRef.current) {
        setSaving(false);
      }
    }
  };

  const backNav = (
    <div className="navrow">
      <Link className="back" to="/settings/downloads">
        <Icon name="back" />
        Downloads
      </Link>
    </div>
  );

  if (loadError !== null) {
    return (
      <>
        {backNav}
        <FailedScreen
          label="Download Options"
          title="Can’t Load Options"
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

  const header = (
    <>
      {backNav}
      <div className="titlebar pg">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Download Options
        </h1>
        <button
          className="btn primary"
          type="submit"
          form="f-opts"
          disabled={!dirty || saving}
          aria-busy={saving ? 'true' : undefined}
          aria-label={saving ? 'Saving' : undefined}
        >
          {saving ? <span className="spin" /> : 'Save'}
        </button>
      </div>
    </>
  );

  if (loading || !config) {
    return (
      <>
        {header}
        <Skeleton rows={3} />
        <span className="sr" role="status">
          Loading download options
        </span>
      </>
    );
  }

  const hasHints = hints.flags.length > 0 || hints.profiles.length > 0;

  return (
    <>
      {header}
      {saveError ? <Banner tone="bad" icon="x" title="Not Saved" text={saveError} /> : null}
      <form
        id="f-opts"
        className="two"
        noValidate
        onSubmit={(e) => {
          void handleSubmit(e);
        }}
      >
        <div>
          <section aria-labelledby="opt-g">
            <div className="sec">
              <h2 id="opt-g">Global Defaults</h2>
            </div>
            <div className="group">
              <Field
                name="defaults"
                label="Download Options (--flag value, one per line)"
                type="textarea"
                value={currentDefText}
                placeholder={'--quality 1080\n--best-available'}
                onChange={(e) => {
                  const val = e.target.value;
                  updateDef((prev) => ({ ...prev, text: val }));
                }}
              />
              <ExplicitEmptyControls
                prefix="def"
                values={currentDefEe}
                specs={eeSpecs}
                onChangeMode={(flag, mode) => {
                  updateDef((prev) => ({
                    ...prev,
                    ee: {
                      ...prev.ee,
                      [flag]: { mode, val: prev.ee[flag]?.val ?? '' },
                    },
                  }));
                }}
                onChangeValue={(flag, val) => {
                  updateDef((prev) => ({
                    ...prev,
                    ee: {
                      ...prev.ee,
                      [flag]: { mode: prev.ee[flag]?.mode ?? 'custom', val },
                    },
                  }));
                }}
              />
            </div>
          </section>
        </div>

        <div>
          <section aria-labelledby="opt-s">
            <div className="sec">
              <h2 id="opt-s">Per-Service Options</h2>
            </div>
            <div className="group">
              <div className="fcell">
                <label htmlFor="opt-svc">Service</label>
                <select
                  className="field"
                  id="opt-svc"
                  name="service"
                  value={tag}
                  onChange={(e) => {
                    handleSelectService(e.target.value);
                  }}
                >
                  <option value="">Choose a service</option>
                  {services.map((t) => (
                    <option key={t} value={t}>
                      {svc(t)}
                    </option>
                  ))}
                </select>
              </div>
              {tag ? (
                <>
                  <Field
                    name="svc_options"
                    label={`${svc(tag)} Download Options`}
                    type="textarea"
                    value={currentSvcOpt}
                    onChange={(e) => {
                      const val = e.target.value;
                      updateSvc(tag, (prev) => ({ ...prev, opt: val }));
                    }}
                  />
                  <ExplicitEmptyControls
                    prefix="svc"
                    values={currentSvcEe}
                    specs={eeSpecs}
                    onChangeMode={(flag, mode) => {
                      updateSvc(tag, (prev) => ({
                        ...prev,
                        ee: {
                          ...prev.ee,
                          [flag]: { mode, val: prev.ee[flag]?.val ?? '' },
                        },
                      }));
                    }}
                    onChangeValue={(flag, val) => {
                      updateSvc(tag, (prev) => ({
                        ...prev,
                        ee: {
                          ...prev.ee,
                          [flag]: { mode: prev.ee[flag]?.mode ?? 'custom', val },
                        },
                      }));
                    }}
                  />
                  <Field
                    name="svc_own"
                    label={`${svc(tag)} Service Options`}
                    type="textarea"
                    value={currentSvcOwn}
                    onChange={(e) => {
                      const val = e.target.value;
                      updateSvc(tag, (prev) => ({ ...prev, own: val }));
                    }}
                  />
                  <div className="opt-hints" hidden={!hasHints}>
                    {hints.flags.length > 0 ? (
                      <>
                        Service flags:{' '}
                        {hints.flags.map((f, idx) => (
                          <span key={f}>
                            {idx > 0 ? ', ' : null}
                            <code>{f}</code>
                          </span>
                        ))}
                      </>
                    ) : null}
                    {hints.flags.length > 0 && hints.profiles.length > 0 ? <br /> : null}
                    {hints.profiles.length > 0 ? (
                      <>
                        Profiles:{' '}
                        {hints.profiles.map((p, idx) => (
                          <span key={p}>
                            {idx > 0 ? ', ' : null}
                            <code>{p}</code>
                          </span>
                        ))}
                      </>
                    ) : null}
                  </div>
                </>
              ) : (
                <div className="cell">
                  <span className="quiet">Pick a service to override its flags</span>
                </div>
              )}
            </div>
          </section>
        </div>
      </form>
    </>
  );
}
