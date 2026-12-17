import { Link } from '@tanstack/react-router';
import { useCallback, useEffect, useRef, useState, type SyntheticEvent } from 'react';
import { HttpError, type ConfigSnapshot } from '../../api/index';
import { useAppRuntime } from '../../app/index';
import {
  Banner,
  FailedScreen,
  Field,
  Glyph,
  Icon,
  Sheet,
  Skeleton,
  language,
  say,
} from '../../ui/index';

interface AudioSettings {
  audio_accept?: string | boolean;
  audio_prefer?: string | boolean;
  subs_accept?: string | boolean;
  upgrade_days?: number | string;
  upgrade_mode?: string;
  add_track_other_source?: string;
  library_sonarr_root?: string;
  library_local_root?: string;
  [key: string]: unknown;
}

interface AudioConfig extends ConfigSnapshot {
  settings: AudioSettings;
}

interface LibraryCheckGuess {
  sonarr_root: string;
  local_root: string;
}

interface LibraryCheckResult {
  ok?: boolean;
  why?: string;
  local_path?: string;
  guess?: LibraryCheckGuess;
}

interface BrowseResult {
  path: string;
  parent: string | null;
  dirs: string[];
}

type RootSide = 'sonarr' | 'local';

const ROOTS: Record<RootSide, readonly ['library_sonarr_root' | 'library_local_root', string, string]> = {
  sonarr: ['library_sonarr_root', 'As Sonarr Sees It', 'Sonarr’s'],
  local: ['library_local_root', 'As DownStream Sees It', 'DownStream’s'],
};

const TRACK_KEYS = ['add_track_other_source', 'library_sonarr_root', 'library_local_root'] as const;

function parseCodes(text: string): string[] {
  return text.split(/[,\s]+/).filter(Boolean);
}

function namedLanguages(text: string, singleOnly = false): string {
  const typed = parseCodes(text);
  const names = typed.map(language);
  if (
    typed.length > 0 &&
    (!singleOnly || typed.length === 1) &&
    names.every((name, idx) => name !== typed[idx])
  ) {
    return names.join(', ');
  }
  return '';
}

function missingHeading(prefer: string): string {
  const label = namedLanguages(prefer, true) || parseCodes(prefer).join(', ') || 'Preferred Audio';
  return `When ${label} Is Missing`;
}

interface AudioFormValues {
  audio_accept: string;
  audio_prefer: string;
  subs_accept: string;
  upgrade_days: string;
  upgrade_mode: string;
  add_track_other_source: string;
  library_sonarr_root: string;
  library_local_root: string;
}

function toStr(value: unknown): string {
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'number') {
    return String(value);
  }
  return '';
}

function formFromSettings(settings: AudioSettings): AudioFormValues {
  return {
    audio_accept: toStr(settings.audio_accept),
    audio_prefer: toStr(settings.audio_prefer),
    subs_accept: toStr(settings.subs_accept),
    upgrade_days: toStr(settings.upgrade_days),
    upgrade_mode: toStr(settings.upgrade_mode) || 'redownload',
    add_track_other_source: toStr(settings.add_track_other_source) || 'ask',
    library_sonarr_root: toStr(settings.library_sonarr_root),
    library_local_root: toStr(settings.library_local_root),
  };
}

/* ---------- Folder Browser Sheet ---------- */

interface BrowseSheetProps {
  side: RootSide | null;
  initialPath: string;
  onChoose: (side: RootSide, path: string) => void;
  onClose: () => void;
}

function BrowseSheetContent({
  side,
  initialPath,
  onChoose,
  onClose,
}: Omit<BrowseSheetProps, 'side'> & { side: RootSide }) {
  const runtime = useAppRuntime();
  const [, title] = ROOTS[side];

  const [currentPath, setCurrentPath] = useState(initialPath);
  const [parentPath, setParentPath] = useState<string | null>(null);
  const [dirs, setDirs] = useState<string[]>([]);
  const [shownPath, setShownPath] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const turnRef = useRef(0);
  const lastGoodPathRef = useRef<string | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const fetchDir = useCallback(
    async (targetPath: string, mine: number) => {
      try {
        const params = new URLSearchParams({ side, path: targetPath });
        const got = await runtime.http.request<BrowseResult>(
          `/api/library/browse?${params.toString()}`,
        );
        if (!mountedRef.current || mine !== turnRef.current) {
          return;
        }
        setShownPath(got.path);
        lastGoodPathRef.current = got.path;
        setCurrentPath(got.path);
        setParentPath(got.parent);
        setDirs(got.dirs);
        setLoading(false);
        listRef.current?.closest('dialog')?.dispatchEvent(new Event('dragreset'));
        queueMicrotask(() => {
          listRef.current
            ?.querySelector<HTMLElement>('.group .cell.go, .pathbar .icon-btn')
            ?.focus();
        });
      } catch (caught: unknown) {
        if (!mountedRef.current || mine !== turnRef.current) {
          return;
        }
        const msg = caught instanceof Error ? caught.message : String(caught);
        setError(msg);
        const last = lastGoodPathRef.current;
        setParentPath((prev) => (last === targetPath ? null : last ?? prev));
        setLoading(false);
        say(msg);
      }
    },
    [runtime, side],
  );

  const navigateDir = useCallback(
    (targetPath: string) => {
      const mine = ++turnRef.current;
      setCurrentPath(targetPath);
      setShownPath(null);
      setLoading(true);
      setError(null);
      void fetchDir(targetPath, mine);
    },
    [fetchDir],
  );

  useEffect(() => {
    const mine = ++turnRef.current;
    void fetchDir(initialPath, mine);
  }, [fetchDir, initialPath]);

  return (
    <Sheet
      open
      title={title}
      action="Choose"
      actionDisabled={!shownPath}
      onClose={onClose}
      onSubmit={() => {
        if (!shownPath) {
          return false;
        }
        onChoose(side, shownPath);
        say(`${title}: ${shownPath}`);
        return undefined;
      }}
    >
      <div ref={listRef}>
        <div className="pathbar">
          {parentPath ? (
            <button
              className="icon-btn"
              type="button"
              data-to={parentPath}
              aria-label="Up a folder"
              onClick={() => {
                navigateDir(parentPath);
              }}
            >
              <Icon name="back" className="b" />
            </button>
          ) : null}
          <span className="mt ell" title={currentPath}>
            {currentPath || '/'}
          </span>
        </div>

        {loading ? (
          <Skeleton rows={4} />
        ) : error ? (
          <div className="group">
            <div className="inline-err">
              <Icon name="alert" />
              <span>{error}</span>
            </div>
            <button
              className="cell go"
              type="button"
              data-to={currentPath}
              onClick={() => {
                navigateDir(currentPath);
              }}
            >
              Try Again
            </button>
          </div>
        ) : (
          <div className="group">
            {dirs.length > 0 ? (
              dirs.map((dir) => {
                const leaf = dir.split(/[\\/]/).pop() || dir;
                return (
                  <button
                    key={dir}
                    className="cell lead go"
                    type="button"
                    data-to={dir}
                    onClick={() => {
                      navigateDir(dir);
                    }}
                  >
                    <Icon name="folder" className="fold" />
                    <span className="ell">{leaf}</span>
                    <Icon name="chev" className="chev" />
                  </button>
                );
              })
            ) : (
              <div className="cell">
                <span className="quiet">No Folders Here</span>
              </div>
            )}
          </div>
        )}
      </div>
    </Sheet>
  );
}

function BrowseSheet({ side, ...rest }: BrowseSheetProps) {
  if (!side) {
    return null;
  }
  return <BrowseSheetContent side={side} {...rest} />;
}

/* ---------- Audio Screen ---------- */

export function AudioScreen() {
  const runtime = useAppRuntime();
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [config, setConfig] = useState<AudioConfig | null>(null);
  const [form, setForm] = useState<AudioFormValues | null>(null);
  const [saving, setSaving] = useState(false);
  const [refusal, setRefusal] = useState<{ message: string; isConflict: boolean } | null>(null);
  const [libState, setLibState] = useState<'idle' | 'busy' | LibraryCheckResult>('idle');
  const [browseSide, setBrowseSide] = useState<RootSide | null>(null);

  const mountedRef = useRef(true);
  const checksRef = useRef(0);
  const libsGroupRef = useRef<HTMLDivElement | null>(null);
  const formRef = useRef<HTMLFormElement | null>(null);
  const pendingLibFocusRef = useRef(false);

  useEffect(() => {
    if (libState !== 'busy' && pendingLibFocusRef.current) {
      pendingLibFocusRef.current = false;
      libsGroupRef.current
        ?.querySelector<HTMLElement>('[data-libuse], [data-libcheck]')
        ?.focus();
    }
  }, [libState]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    void runtime.http
      .request<{ config: AudioConfig }>('/api/ui/config')
      .then((answer) => {
        if (cancelled) {
          return;
        }
        const normalizedSettings: AudioSettings = { ...answer.config.settings };
        for (const k of ['audio_accept', 'audio_prefer', 'subs_accept'] as const) {
          if (!normalizedSettings[k]) {
            normalizedSettings[k] = '';
          }
        }
        const nextConfig: AudioConfig = { ...answer.config, settings: normalizedSettings };
        setConfig(nextConfig);
        setForm(formFromSettings(normalizedSettings));
        setLibState('idle');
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
  }, [reloadTick, runtime]);

  const computeEdits = (cur: AudioFormValues): Record<string, string> => {
    if (cur.upgrade_mode === 'add_track') {
      return { ...cur };
    }
    const skip = new Set<string>(TRACK_KEYS);
    return Object.fromEntries(Object.entries(cur).filter(([k]) => !skip.has(k)));
  };

  const isDirty = Boolean(
    config &&
      form &&
      Object.entries(computeEdits(form)).some(
        ([k, v]) => v !== toStr(config.settings[k]),
      ),
  );

  const runCheck = useCallback(
    async (sonarrRoot: string, localRoot: string, restoreFocus: boolean) => {
      const mine = ++checksRef.current;
      setLibState('busy');
      say('Checking the library folders');
      try {
        const params = new URLSearchParams({
          sonarr_root: sonarrRoot,
          local_root: localRoot,
        });
        const result = await runtime.http.request<LibraryCheckResult>(
          `/api/library/check?${params.toString()}`,
        );
        if (!mountedRef.current || mine !== checksRef.current) {
          return;
        }
        pendingLibFocusRef.current = restoreFocus;
        setLibState(result);
        say(result.ok ? 'Found an episode file' : result.why || 'No file there');
      } catch (caught: unknown) {
        if (!mountedRef.current || mine !== checksRef.current) {
          return;
        }
        const msg = caught instanceof Error ? caught.message : String(caught);
        pendingLibFocusRef.current = restoreFocus;
        setLibState({ why: msg });
        say(msg || 'No file there');
      }
    },
    [runtime],
  );

  const updateField = <K extends keyof AudioFormValues>(key: K, value: AudioFormValues[K]) => {
    setRefusal(null);
    if (key === 'library_sonarr_root' || key === 'library_local_root') {
      checksRef.current += 1;
      setLibState('idle');
    }
    setForm((prev) => (prev ? { ...prev, [key]: value } : prev));
  };

  const handleSubmit = async (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!config || !form || !isDirty || saving) {
      return;
    }
    setSaving(true);
    setRefusal(null);
    try {
      const saved = await runtime.saveConfig<AudioConfig>(config, 'settings', computeEdits(form));
      if (!mountedRef.current) {
        return;
      }
      const normalized: AudioSettings = { ...saved.settings };
      for (const k of ['audio_accept', 'audio_prefer', 'subs_accept'] as const) {
        if (!normalized[k]) {
          normalized[k] = '';
        }
      }
      setConfig({ ...saved, settings: normalized });
      say('Settings saved');
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const err = caught instanceof Error ? caught : new Error(String(caught));
      setRefusal({
        message: err.message,
        isConflict: caught instanceof HttpError && caught.status === 409,
      });
      say(err.message);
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
          label="Audio"
          title="Can’t Load Audio"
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
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Audio
        </h1>
        <button
          className="btn primary"
          type="submit"
          form="f-audio"
          disabled={!isDirty || saving}
          aria-busy={saving ? 'true' : undefined}
          aria-label={saving ? 'Saving' : undefined}
        >
          {saving ? <span className="spin" /> : 'Save'}
        </button>
      </div>
    </>
  );

  if (loading || !config || !form) {
    return (
      <>
        {header}
        <Skeleton rows={2} />
        <Skeleton rows={3} />
        <span className="sr" role="status">
          Loading audio settings
        </span>
      </>
    );
  }

  const isAddTrack = form.upgrade_mode === 'add_track';
  const guess = typeof libState === 'object' ? libState.guess : undefined;

  return (
    <>
      {header}
      <div data-refused="">
        {refusal ? (
          <Banner
            tone="bad"
            icon="x"
            title="Not Saved"
            text={refusal.message}
            action={
              refusal.isConflict ? (
                <button
                  className="btn sm"
                  type="button"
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
        ref={formRef}
        className="two"
        id="f-audio"
        noValidate
        onSubmit={(e) => {
          void handleSubmit(e);
        }}
      >
        <div>
          <section aria-labelledby="au-l">
            <div className="sec">
              <h2 id="au-l">Languages</h2>
            </div>
            <div className="group">
              <Field
                name="audio_accept"
                label="Accepted"
                value={form.audio_accept}
                note={namedLanguages(form.audio_accept) || undefined}
                placeholder="en, fr"
                spellCheck={false}
                autoComplete="off"
                inputProps={{ autoCapitalize: 'off' }}
                onChange={(e) => {
                  updateField('audio_accept', e.target.value);
                }}
              />
              <Field
                name="audio_prefer"
                label="Preferred"
                value={form.audio_prefer}
                note={namedLanguages(form.audio_prefer, true) || undefined}
                placeholder="en"
                spellCheck={false}
                autoComplete="off"
                inputProps={{ autoCapitalize: 'off' }}
                onChange={(e) => {
                  updateField('audio_prefer', e.target.value);
                }}
              />
              <Field
                name="subs_accept"
                label="Accepted Subtitles"
                value={form.subs_accept}
                note={namedLanguages(form.subs_accept) || undefined}
                placeholder="en"
                spellCheck={false}
                autoComplete="off"
                inputProps={{ autoCapitalize: 'off' }}
                onChange={(e) => {
                  updateField('subs_accept', e.target.value);
                }}
              />
            </div>
          </section>
        </div>

        <div>
          <section aria-labelledby="au-u">
            <div className="sec">
              <h2 id="au-u">{missingHeading(form.audio_prefer)}</h2>
            </div>
            <div className="group">
              <div className="cell">
                <label htmlFor="au-days">Watch For It</label>
                <span className="numin">
                  <input
                    className="field"
                    id="au-days"
                    name="upgrade_days"
                    type="number"
                    inputMode="numeric"
                    min={1}
                    max={365}
                    value={form.upgrade_days}
                    onChange={(e) => {
                      updateField('upgrade_days', e.target.value);
                    }}
                  />
                  <span className="unit">days</span>
                </span>
              </div>

              <fieldset className="fcell">
                <legend>Once It Comes</legend>
                <div className="seg">
                  {(
                    [
                      ['redownload', 'Download Again'],
                      ['add_track', 'Add the Track'],
                    ] as const
                  ).map(([val, label]) => (
                    <label key={val}>
                      <input
                        type="radio"
                        name="upgrade_mode"
                        value={val}
                        checked={form.upgrade_mode === val}
                        onChange={() => {
                          updateField('upgrade_mode', val);
                        }}
                      />
                      {label}
                    </label>
                  ))}
                </div>
              </fieldset>

              <fieldset className="fcell" data-track="" hidden={!isAddTrack}>
                <legend>File From Another Source</legend>
                <div className="seg">
                  {(
                    [
                      ['ask', 'Ask Me'],
                      ['add', 'Add Anyway'],
                    ] as const
                  ).map(([val, label]) => (
                    <label key={val}>
                      <input
                        type="radio"
                        name="add_track_other_source"
                        value={val}
                        checked={form.add_track_other_source === val}
                        onChange={() => {
                          updateField('add_track_other_source', val);
                        }}
                      />
                      {label}
                    </label>
                  ))}
                </div>
              </fieldset>
            </div>
          </section>

          <section aria-labelledby="au-lib" data-track="" hidden={!isAddTrack}>
            <div className="sec">
              <h2 id="au-lib">Library Folders</h2>
            </div>
            <div className="group" data-libs="" ref={libsGroupRef}>
              {(['sonarr', 'local'] as const).map((side) => {
                const [fieldName, label, whose] = ROOTS[side];
                return (
                  <Field
                    key={side}
                    name={fieldName}
                    label={label}
                    value={form[fieldName]}
                    spellCheck={false}
                    autoComplete="off"
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      updateField(fieldName, e.target.value);
                    }}
                    trail={
                      <button
                        className="btn sm"
                        type="button"
                        data-browse={side}
                        aria-label={`Browse ${whose} folders`}
                        onClick={() => {
                          setBrowseSide(side);
                        }}
                      >
                        Browse
                      </button>
                    }
                  />
                );
              })}

              <div className="cell" data-lib="">
                {libState === 'idle' ? (
                  <span className="quiet">Not Checked</span>
                ) : libState === 'busy' ? (
                  <span className="status">
                    <span className="spin" aria-hidden="true" />
                    Checking
                  </span>
                ) : (
                  <div>
                    <div className={`status ${libState.ok ? 'ok' : 'bad'}`}>
                      {libState.ok ? (
                        <>
                          <Glyph tone="ok" icon="check" />
                          Found an Episode File
                        </>
                      ) : (
                        <>
                          <Glyph tone="bad" icon="x" />
                          {libState.why || 'No File There'}
                        </>
                      )}
                    </div>
                    {libState.local_path ? (
                      <div className="s path">{libState.local_path}</div>
                    ) : null}
                  </div>
                )}
                <span className="trail">
                  <button
                    className="btn sm"
                    type="button"
                    data-libcheck=""
                    disabled={libState === 'busy'}
                    onClick={() => {
                      const hadFocus = Boolean(formRef.current?.contains(document.activeElement));
                      void runCheck(form.library_sonarr_root, form.library_local_root, hadFocus);
                    }}
                  >
                    Check
                  </button>
                </span>
              </div>

              {guess ? (
                <div className="cell" data-lib="">
                  <div>
                    <div className="t">
                      Found It Under <span className="mt">{guess.local_root}</span>
                    </div>
                    <div className="s">
                      Sonarr’s <span className="mt">{guess.sonarr_root}</span> is{' '}
                      <span className="mt">{guess.local_root}</span> here
                    </div>
                  </div>
                  <span className="trail">
                    <button
                      className="btn sm primary"
                      type="button"
                      data-libuse=""
                      onClick={() => {
                        const hadFocus = Boolean(formRef.current?.contains(document.activeElement));
                        updateField('library_sonarr_root', guess.sonarr_root);
                        updateField('library_local_root', guess.local_root);
                        void runCheck(guess.sonarr_root, guess.local_root, hadFocus);
                      }}
                    >
                      Use These
                    </button>
                  </span>
                </div>
              ) : null}
            </div>
          </section>
        </div>
      </form>

      <BrowseSheet
        side={browseSide}
        initialPath={browseSide ? form[ROOTS[browseSide][0]].trim() : ''}
        onChoose={(side, chosenPath) => {
          updateField(ROOTS[side][0], chosenPath);
        }}
        onClose={() => {
          setBrowseSide(null);
        }}
      />
    </>
  );
}
