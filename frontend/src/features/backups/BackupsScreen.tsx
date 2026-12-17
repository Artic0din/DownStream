import { Link } from '@tanstack/react-router';
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import { HttpError, type ConfigSnapshot } from '../../api/index';
import { useAppRuntime } from '../../app/index';
import {
  Banner,
  FailedScreen,
  Field,
  Glyph,
  Icon,
  PasswordSheet,
  Skeleton,
  day,
  say,
  size,
  time,
  when,
} from '../../ui/index';

const STALE =
  'These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again.';

const OFFSITE_FIELDS = [
  'backup_remote_url',
  'backup_remote_user',
  'backup_remote_secret',
  'backup_remote_bucket',
  'backup_remote_region',
  'backup_passphrase',
] as const;

const SECRET_FIELDS = new Set<string>(['backup_remote_secret', 'backup_passphrase']);

interface BackupSettings {
  backup_every_days?: number;
  backup_keep?: number;
  backup_remote?: string;
  backup_remote_url?: string;
  backup_remote_user?: string;
  backup_remote_secret_set?: boolean;
  backup_remote_bucket?: string;
  backup_remote_region?: string;
  backup_passphrase_set?: boolean;
  [key: string]: unknown;
}

interface BackupConfig extends ConfigSnapshot {
  settings: BackupSettings;
}

interface SavedBackupFile {
  name: string;
  at: string;
  size: number;
}

interface OffsiteStatus {
  at?: string;
  ok?: boolean;
  error?: string;
}

interface BackupsPayload {
  error?: string;
  offsite?: OffsiteStatus;
  saved: SavedBackupFile[];
}

interface OffsiteFormValues {
  backup_remote: string;
  backup_remote_url: string;
  backup_remote_user: string;
  backup_remote_secret: string;
  backup_remote_bucket: string;
  backup_remote_region: string;
  backup_passphrase: string;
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

function offsiteFormForKind(settings: BackupSettings, kind: string): OffsiteFormValues {
  const same = kind === (settings.backup_remote ?? '');
  return {
    backup_remote: kind,
    backup_remote_url: same ? (settings.backup_remote_url ?? '') : '',
    backup_remote_user: same ? (settings.backup_remote_user ?? '') : '',
    backup_remote_secret: '',
    backup_remote_bucket: same ? (settings.backup_remote_bucket ?? '') : '',
    backup_remote_region: same ? (settings.backup_remote_region ?? '') : '',
    backup_passphrase: '',
  };
}

type BackupPasswordPrompt =
  | {
      kind: 'offsite';
      title: string;
      action: string;
      settings: Record<string, string>;
    }
  | {
      kind: 'download';
      filename: string;
    };

export function BackupsScreen() {
  const runtime = useAppRuntime();

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [config, setConfig] = useState<BackupConfig | null>(null);
  const [backups, setBackups] = useState<BackupsPayload | null>(null);
  const [refusal, setRefusal] = useState<string | null>(null);

  // Automatic form uses uncontrolled inputs with saved-baseline refs so browser
  // :invalid / badInput (e.g. typing "-" or "3.5") works identically to native HTML.
  const [autoBaseline, setAutoBaseline] = useState<{ every: string; keep: string }>({
    every: '',
    keep: '',
  });
  const [autoDirty, setAutoDirty] = useState(false);
  const [savingAuto, setSavingAuto] = useState(false);
  const [autoFormKey, setAutoFormKey] = useState(0);

  const [offForm, setOffForm] = useState<OffsiteFormValues>({
    backup_remote: '',
    backup_remote_url: '',
    backup_remote_user: '',
    backup_remote_secret: '',
    backup_remote_bucket: '',
    backup_remote_region: '',
    backup_passphrase: '',
  });

  const [pwPrompt, setPwPrompt] = useState<BackupPasswordPrompt | null>(null);

  const mountedRef = useRef(true);
  const autoFormRef = useRef<HTMLFormElement | null>(null);
  const everyInputRef = useRef<HTMLInputElement | null>(null);
  const keepInputRef = useRef<HTMLInputElement | null>(null);
  const refusedRef = useRef<HTMLDivElement | null>(null);
  const pendingFocusRefusalRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const showRefusal = useCallback((msg: string | null) => {
    setRefusal(msg);
    if (!msg) {
      pendingFocusRefusalRef.current = false;
      return;
    }
    say(msg);
    const hasOpenDialog = Boolean(document.querySelector('dialog[open]'));
    if (hasOpenDialog) {
      pendingFocusRefusalRef.current = true;
    } else {
      queueMicrotask(() => {
        refusedRef.current?.querySelector<HTMLElement>('.callout')?.focus();
      });
    }
  }, []);

  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    void runtime.http
      .request<{
        config: BackupConfig;
        backups: BackupsPayload;
      }>('/api/ui/config')
      .then((answer) => {
        if (cancelled) {
          return;
        }
        if (answer.backups.error) {
          setLoading(false);
          setLoadError(answer.backups.error);
          return;
        }
        const s = answer.config.settings;
        const everyVal = s.backup_every_days ? String(s.backup_every_days) : '';
        const keepVal = s.backup_keep != null ? String(s.backup_keep) : '';
        setConfig(answer.config);
        setBackups(answer.backups);
        setAutoBaseline({ every: everyVal, keep: keepVal });
        setAutoDirty(false);
        setAutoFormKey((n) => n + 1);
        setOffForm(offsiteFormForKind(s, s.backup_remote ?? ''));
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

  const checkAutoDirty = useCallback(
    (baseline = autoBaseline) => {
      const everyEl = everyInputRef.current;
      const keepEl = keepInputRef.current;
      if (!everyEl || !keepEl) {
        return false;
      }
      const everyChanged =
        everyEl.value !== baseline.every || everyEl.validity.badInput;
      const keepChanged =
        keepEl.value !== baseline.keep || keepEl.validity.badInput;
      return everyChanged || keepChanged;
    },
    [autoBaseline],
  );

  const isOffDirty = Boolean(
    config &&
      (offForm.backup_remote !== (config.settings.backup_remote ?? '') ||
        OFFSITE_FIELDS.some((k) => {
          const baseVal = SECRET_FIELDS.has(k) ? '' : toStr(config.settings[k]);
          return offForm[k] !== baseVal;
        })),
  );

  const handleAutoSubmit = async (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!config || savingAuto) {
      return;
    }
    const form = autoFormRef.current;
    const wrong = form?.querySelector<HTMLInputElement>(':invalid') ?? null;
    if (wrong) {
      const labelText = wrong.labels?.[0]?.textContent ?? wrong.name;
      showRefusal(`${labelText} takes a whole number from ${wrong.min} to ${wrong.max}.`);
      return;
    }
    const everyStr = everyInputRef.current?.value ?? '';
    const keepStr = keepInputRef.current?.value ?? '';
    setSavingAuto(true);
    try {
      const saved = await runtime.saveConfig<BackupConfig>(config, 'settings', {
        backup_every_days: Number(everyStr),
        backup_keep: Number(keepStr),
      });
      if (!mountedRef.current) {
        return;
      }
      setConfig(saved);
      const nextBaseline = { every: everyStr, keep: keepStr };
      setAutoBaseline(nextBaseline);
      showRefusal(null);
      say('Saved');
      setAutoDirty(checkAutoDirty(nextBaseline));
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const msg = caught instanceof Error ? caught.message : String(caught);
      showRefusal(msg);
    } finally {
      if (mountedRef.current) {
        setSavingAuto(false);
      }
    }
  };

  const handleOffsiteSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!isOffDirty) {
      return;
    }
    const payload: Record<string, string> = {
      backup_remote: offForm.backup_remote,
      backup_remote_url: offForm.backup_remote_url,
      backup_remote_user: offForm.backup_remote_user,
      backup_remote_secret: offForm.backup_remote_secret,
      backup_remote_bucket: offForm.backup_remote_bucket,
      backup_remote_region: offForm.backup_remote_region,
      backup_passphrase: offForm.backup_passphrase,
    };
    setPwPrompt({
      kind: 'offsite',
      title: offForm.backup_remote ? 'Save and Send a Backup' : 'Save Offsite',
      action: offForm.backup_remote ? 'Save and Send' : 'Save',
      settings: payload,
    });
  };

  const handleSendNow = () => {
    if (!config) {
      return;
    }
    const s = config.settings;
    const payload: Record<string, string> = {
      backup_remote: s.backup_remote ?? '',
    };
    for (const k of OFFSITE_FIELDS) {
      payload[k] = SECRET_FIELDS.has(k) ? '' : toStr(s[k]);
    }
    setPwPrompt({
      kind: 'offsite',
      title: 'Send a Backup',
      action: 'Send',
      settings: payload,
    });
  };

  const handlePasswordConfirm = async (password: string) => {
    if (!pwPrompt) {
      return;
    }
    if (pwPrompt.kind === 'download') {
      const { name, text } = await runtime.http.request<{ name: string; text: string }>(
        '/api/backups/download',
        {
          method: 'POST',
          body: { password, name: pwPrompt.filename },
        },
      );
      const url = URL.createObjectURL(new Blob([text], { type: 'application/yaml' }));
      const link = document.createElement('a');
      link.href = url;
      link.download = name;
      link.click();
      globalThis.setTimeout(() => {
        URL.revokeObjectURL(url);
      }, 1000);
      return;
    }

    // Offsite save / send
    try {
      const answer = await runtime.http.request<{
        settings: BackupSettings;
        sent: OffsiteStatus;
      }>('/api/backup/offsite', {
        method: 'POST',
        body: { password, settings: pwPrompt.settings },
      });
      if (!mountedRef.current) {
        return;
      }
      const fresh = await runtime.http
        .request<{ config: BackupConfig; backups: BackupsPayload }>('/api/ui/config')
        .catch(() => null);
      if (fresh && !fresh.backups.error) {
        setConfig(fresh.config);
        setBackups(fresh.backups);
        setOffForm(
          offsiteFormForKind(fresh.config.settings, fresh.config.settings.backup_remote ?? ''),
        );
      } else if (config && backups) {
        const nextCfg: BackupConfig = { ...config, settings: answer.settings };
        setConfig(nextCfg);
        setBackups({ ...backups, offsite: answer.sent });
        setOffForm(offsiteFormForKind(answer.settings, answer.settings.backup_remote ?? ''));
      }
      showRefusal(null);
      say(
        !pwPrompt.settings['backup_remote']
          ? 'Saved'
          : answer.sent.ok
            ? 'Saved and sent'
            : answer.sent.error ?? 'Failed',
      );
    } catch (caught: unknown) {
      if (caught instanceof HttpError && caught.status === 400 && mountedRef.current) {
        showRefusal(caught.message);
        return;
      }
      throw caught;
    }
  };

  const handlePasswordClose = () => {
    setPwPrompt(null);
    if (pendingFocusRefusalRef.current) {
      pendingFocusRefusalRef.current = false;
      queueMicrotask(() => {
        refusedRef.current?.querySelector<HTMLElement>('.callout')?.focus();
      });
    }
  };

  const backNav = (
    <div className="navrow">
      <Link className="back" to="/settings/maintenance">
        <Icon name="back" />
        Maintenance
      </Link>
    </div>
  );

  if (loadError !== null) {
    return (
      <FailedScreen
        label="Backups"
        title="Can’t Load Backups"
        message={loadError}
        onRetry={() => {
          setLoading(true);
          setLoadError(null);
          setReloadTick((n) => n + 1);
        }}
      />
    );
  }

  const header = (
    <>
      {backNav}
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Backups
        </h1>
      </div>
    </>
  );

  if (loading || !config || !backups) {
    return (
      <>
        {header}
        <div className="two">
          <div>
            <div className="sec">
              <h2>Automatic</h2>
            </div>
            <Skeleton rows={2} />
            <div className="sec">
              <h2>Offsite</h2>
            </div>
            <Skeleton rows={3} />
          </div>
          <div>
            <div className="sec">
              <h2>Saved</h2>
            </div>
            <Skeleton rows={3} />
          </div>
        </div>
        <span className="sr" role="status">
          Loading backups
        </span>
      </>
    );
  }

  const s = config.settings;
  const savedKind = s.backup_remote ?? '';
  const off = backups.offsite ?? {};
  const sameKind = offForm.backup_remote === savedKind;
  const savedList = backups.saved;

  return (
    <>
      {header}
      <div data-refused="" ref={refusedRef}>
        {refusal ? (
          <Banner
            tone="bad"
            icon="x"
            title="Not Saved"
            text={refusal}
            action={
              refusal === STALE ? (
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

      <div className="two">
        <div>
          <form
            key={autoFormKey}
            ref={autoFormRef}
            data-auto=""
            aria-labelledby="bk-a"
            noValidate
            onSubmit={(e) => {
              void handleAutoSubmit(e);
            }}
          >
            <div className="sec">
              <h2 id="bk-a">Automatic</h2>
            </div>
            <div className="group">
              <div className="cell">
                <label htmlFor="bk-backup_every_days">Every</label>
                <span className="numin">
                  <input
                    ref={everyInputRef}
                    className="field"
                    id="bk-backup_every_days"
                    name="backup_every_days"
                    type="number"
                    inputMode="numeric"
                    min={0}
                    max={30}
                    defaultValue={autoBaseline.every}
                    placeholder="Never"
                    onInput={() => {
                      setAutoDirty(checkAutoDirty());
                    }}
                  />
                  <span className="unit">days</span>
                </span>
              </div>
              <div className="cell">
                <label htmlFor="bk-backup_keep">Keep</label>
                <span className="numin">
                  <input
                    ref={keepInputRef}
                    className="field"
                    id="bk-backup_keep"
                    name="backup_keep"
                    type="number"
                    inputMode="numeric"
                    min={1}
                    max={365}
                    defaultValue={autoBaseline.keep}
                    onInput={() => {
                      setAutoDirty(checkAutoDirty());
                    }}
                  />
                  <span className="unit">backups</span>
                </span>
              </div>
            </div>
            <div className="formfoot">
              <button
                className="btn primary"
                type="submit"
                disabled={!autoDirty || savingAuto}
                aria-busy={savingAuto ? 'true' : undefined}
                aria-label={savingAuto ? 'Saving' : undefined}
              >
                {savingAuto ? <span className="spin" /> : 'Save'}
              </button>
            </div>
          </form>

          <form
            data-offsite=""
            aria-labelledby="bk-o"
            noValidate
            onSubmit={handleOffsiteSubmit}
          >
            <div className="sec">
              <h2 id="bk-o">Offsite</h2>
              {savedKind ? (
                !off.at ? (
                  <span className="status">Nothing Sent Yet</span>
                ) : off.ok ? (
                  <span className="status ok">
                    <Glyph tone="ok" icon="check" />
                    Sent {when(off.at)}
                  </span>
                ) : (
                  <span className="status bad">
                    <Glyph tone="bad" icon="x" />
                    Failed {when(off.at)}
                  </span>
                )
              ) : null}
            </div>

            {savedKind && off.at && !off.ok ? (
              <div className="group callout">
                <div className="inline-err">
                  <Icon name="alert" />
                  <span>{off.error ?? ''}</span>
                </div>
                <button
                  type="button"
                  className="cell go"
                  data-send=""
                  onClick={handleSendNow}
                >
                  <span>Send a Backup Now</span>
                  <span className="trail">
                    <Icon name="chev" className="chev" />
                  </span>
                </button>
              </div>
            ) : null}

            <div className="group">
              <fieldset className="fcell">
                <legend>Send To</legend>
                <div className="seg three">
                  {(
                    [
                      ['', 'Off'],
                      ['webdav', 'WebDAV'],
                      ['s3', 'S3'],
                    ] as const
                  ).map(([val, label]) => (
                    <label key={val || 'off'}>
                      <input
                        type="radio"
                        name="backup_remote"
                        value={val}
                        checked={offForm.backup_remote === val}
                        onChange={() => {
                          setOffForm(offsiteFormForKind(s, val));
                        }}
                      />
                      {label}
                    </label>
                  ))}
                </div>
              </fieldset>

              {offForm.backup_remote === 's3' ? (
                <>
                  <Field
                    name="backup_remote_url"
                    label="Endpoint"
                    type="url"
                    value={offForm.backup_remote_url}
                    placeholder="https://"
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      setOffForm((prev) => ({ ...prev, backup_remote_url: e.target.value }));
                    }}
                  />
                  <Field
                    name="backup_remote_bucket"
                    label="Bucket"
                    value={offForm.backup_remote_bucket}
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      setOffForm((prev) => ({ ...prev, backup_remote_bucket: e.target.value }));
                    }}
                  />
                  <Field
                    name="backup_remote_region"
                    label="Region"
                    value={offForm.backup_remote_region}
                    placeholder="us-east-1"
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      setOffForm((prev) => ({ ...prev, backup_remote_region: e.target.value }));
                    }}
                  />
                  <Field
                    name="backup_remote_user"
                    label="Access Key"
                    value={offForm.backup_remote_user}
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      setOffForm((prev) => ({ ...prev, backup_remote_user: e.target.value }));
                    }}
                  />
                  <Field
                    name="backup_remote_secret"
                    label="Secret Key"
                    type="password"
                    value={offForm.backup_remote_secret}
                    {...(sameKind && s.backup_remote_secret_set ? { placeholder: '••••••••••' } : {})}
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      setOffForm((prev) => ({ ...prev, backup_remote_secret: e.target.value }));
                    }}
                  />
                </>
              ) : offForm.backup_remote ? (
                <>
                  <Field
                    name="backup_remote_url"
                    label="Folder URL"
                    type="url"
                    value={offForm.backup_remote_url}
                    placeholder="https://"
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      setOffForm((prev) => ({ ...prev, backup_remote_url: e.target.value }));
                    }}
                  />
                  <Field
                    name="backup_remote_user"
                    label="User"
                    value={offForm.backup_remote_user}
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      setOffForm((prev) => ({ ...prev, backup_remote_user: e.target.value }));
                    }}
                  />
                  <Field
                    name="backup_remote_secret"
                    label="Password"
                    type="password"
                    value={offForm.backup_remote_secret}
                    {...(sameKind && s.backup_remote_secret_set ? { placeholder: '••••••••••' } : {})}
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{ autoCapitalize: 'off' }}
                    onChange={(e) => {
                      setOffForm((prev) => ({ ...prev, backup_remote_secret: e.target.value }));
                    }}
                  />
                </>
              ) : null}

              {offForm.backup_remote ? (
                <Field
                  name="backup_passphrase"
                  label="Passphrase"
                  type="password"
                  value={offForm.backup_passphrase}
                  {...(s.backup_passphrase_set ? { placeholder: '••••••••••' } : {})}
                  autoComplete="off"
                  onChange={(e) => {
                    setOffForm((prev) => ({ ...prev, backup_passphrase: e.target.value }));
                  }}
                />
              ) : null}
            </div>
            <div className="formfoot">
              <button className="btn primary" type="submit" disabled={!isOffDirty}>
                {offForm.backup_remote ? 'Save and Send' : 'Save'}
              </button>
            </div>
          </form>
        </div>

        <div>
          <section aria-labelledby="bk-s">
            <div className="sec">
              <h2 id="bk-s">
                Saved <span className="n num">{savedList.length}</span>
              </h2>
            </div>
            <div className="group">
              {savedList.length > 0 ? (
                savedList.map((b) => (
                  <div className="cell" key={b.name}>
                    <div>
                      <div className="t num">
                        {day(b.at)} · {time(b.at)}
                      </div>
                      <div className="s mt bkname">{b.name}</div>
                    </div>
                    <span className="trail">
                      <span className="num quiet">{size(b.size)}</span>
                      <button
                        type="button"
                        className="btn sm"
                        data-download={b.name}
                        aria-label={`Download the backup of ${day(b.at)} ${time(b.at)}`}
                        onClick={() => {
                          setPwPrompt({ kind: 'download', filename: b.name });
                        }}
                      >
                        Download
                      </button>
                    </span>
                  </div>
                ))
              ) : (
                <div className="cell">
                  <span className="quiet">No Backups Yet</span>
                </div>
              )}
            </div>
          </section>
        </div>
      </div>

      <PasswordSheet
        open={pwPrompt !== null}
        title={pwPrompt?.kind === 'download' ? 'Download Backup' : (pwPrompt?.title ?? '')}
        action={pwPrompt?.kind === 'download' ? 'Download' : (pwPrompt?.action ?? 'Save')}
        onConfirm={handlePasswordConfirm}
        onClose={handlePasswordClose}
      />
    </>
  );
}
