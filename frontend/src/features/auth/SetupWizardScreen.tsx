import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type SyntheticEvent,
} from 'react';
import type { SessionSetupInfo } from '../../api/index';
import { useAppRuntime } from '../../app/index';
import {
  Field,
  Glyph,
  Icon,
  Wordmark,
  connectedSummary,
  day,
  readChosenFile,
  say,
  type ChosenFile,
} from '../../ui/index';

export interface SetupWizardScreenProps {
  setup?: SessionSetupInfo | null;
  onComplete: () => void;
}

type SetupStep = 'code' | 'password' | 'sonarr' | 'downloader' | 'restore' | 'restored';

interface SetupValues {
  setup_code: string;
  password: string;
  confirm: string;
  sonarr_url: string;
  sonarr_api_key: string;
  sonarr_downloads: string;
  downloader_mode: string;
  downloader_url: string;
  downloader_api_key: string;
  downloader_command: string;
  backup: string;
  passphrase: string | undefined;
}

interface FoundDefaults {
  sonarr_url?: string;
  sonarr_downloads?: string;
  downloader_url?: string;
  downloader_command?: string;
  sonarr_api_key_set?: boolean;
  downloader_api_key_set?: boolean;
}

interface SavedBackup {
  name: string;
  at: string;
}

interface ConnectionOutcome {
  ok: boolean;
  error?: string;
}

interface RestoredSummary {
  series: number;
  sonarr: ConnectionOutcome;
  downloader: ConnectionOutcome;
}

interface TestAnswer {
  version?: string | null;
  services?: number;
}

const ADDRESS = /^https?:\/\/[^\s/]+(\/\S*)?$/i;

const BACK_STEP: Partial<Record<SetupStep, SetupStep>> = {
  password: 'code',
  sonarr: 'password',
  downloader: 'sonarr',
  restore: 'code',
};

const STEP_TITLES: Partial<Record<SetupStep, string>> = {
  restore: 'Restore',
  restored: 'Restored',
};

function badAddress(value: string): boolean {
  return !ADDRESS.test(value.trim());
}

function StepDots({ index }: { index: number }) {
  return (
    <div className="steps" role="img" aria-label={`Step ${String(index + 1)} of 4`}>
      {[0, 1, 2, 3].map((dot) => (
        <i key={dot} className={dot === index ? 'on' : ''} />
      ))}
    </div>
  );
}

function OutcomeRow({ name, outcome }: { name: string; outcome: ConnectionOutcome }) {
  if (outcome.ok) {
    return (
      <div className="cell">
        <span>{name}</span>
        <span className="trail">
          <span className="status ok">
            <Glyph tone="ok" icon="check" />
            Connected
          </span>
        </span>
      </div>
    );
  }
  return (
    <div className="cell">
      <div>
        <div>{name}</div>
        <div className="s bad">{outcome.error ?? ''}</div>
      </div>
      <div className="trail">
        <span className="status bad">
          <Glyph tone="bad" icon="x" />
          Not Connected
        </span>
      </div>
    </div>
  );
}

export function SetupWizardScreen({ setup, onComplete }: SetupWizardScreenProps) {
  const runtime = useAppRuntime();
  const start: SessionSetupInfo = useMemo(
    () =>
      setup ?? {
        country: '',
        timezone: 'UTC',
        downloader_mode: 'local',
      },
    [setup],
  );

  const place = useMemo(() => {
    const timezone =
      start.timezone !== 'UTC'
        ? start.timezone
        : Intl.DateTimeFormat().resolvedOptions().timeZone;
    return {
      timezone,
      country: start.zone_countries?.[timezone] || start.country,
    };
  }, [start]);

  const [step, setStep] = useState<SetupStep>('code');
  const [values, setValues] = useState<SetupValues>(() => ({
    setup_code: '',
    password: '',
    confirm: '',
    sonarr_url: '',
    sonarr_api_key: '',
    sonarr_downloads: '',
    downloader_mode: start.downloader_mode || 'local',
    downloader_url: '',
    downloader_api_key: '',
    downloader_command: '',
    backup: '',
    passphrase: undefined,
  }));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [found, setFound] = useState<FoundDefaults>({});
  const [tested, setTested] = useState<{ sonarr: string | null; downloader: string | null }>({
    sonarr: null,
    downloader: null,
  });
  const [testingStep, setTestingStep] = useState<'sonarr' | 'downloader' | null>(null);
  const [busyButton, setBusyButton] = useState<'submit' | 'backups' | null>(null);
  const [busyLabel, setBusyLabel] = useState('');
  const [backups, setBackups] = useState<SavedBackup[]>([]);
  const [file, setFile] = useState<ChosenFile | null>(null);
  const [restored, setRestored] = useState<RestoredSummary | null>(null);

  const [focusRequest, setFocusRequest] = useState<{
    tick: number;
    selector: string;
    changed: boolean;
  }>({ tick: 0, selector: '', changed: false });

  const formRef = useRef<HTMLFormElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const changesRef = useRef(0);
  const valuesRef = useRef(values);
  useEffect(() => {
    valuesRef.current = values;
  }, [values]);

  useEffect(() => {
    const title = STEP_TITLES[step] ?? 'Set Up';
    document.title = `${title} – DownStream`;
  }, [step]);

  useEffect(() => {
    if (focusRequest.tick === 0) {
      return;
    }
    const form = formRef.current;
    if (!form) {
      return;
    }
    const invalid = form.querySelector<HTMLElement>('[aria-invalid="true"]');
    const explicit = focusRequest.selector
      ? form.querySelector<HTMLElement>(focusRequest.selector)
      : null;
    const heading = focusRequest.changed ? form.querySelector<HTMLElement>('h1') : null;
    const target = invalid ?? explicit ?? heading;
    if (!target) {
      return;
    }
    if (target.matches('h1')) {
      target.tabIndex = -1;
    }
    target.focus({ preventScroll: true });
    if (invalid instanceof HTMLInputElement && invalid.type === 'password') {
      invalid.select();
    }
  }, [focusRequest, step, errors]);

  const go = (to: SetupStep, nextErrors: Record<string, string> = {}, at = '') => {
    changesRef.current += 1;
    setStep(to);
    setErrors(nextErrors);
    setTestingStep(null);
    const control = nextErrors['backup']
      ? '[name="backup"]:checked, [data-act="file"]'
      : nextErrors['form']
        ? '.primary'
        : '';
    setFocusRequest((prev) => ({
      tick: prev.tick + 1,
      selector: at || control,
      changed: true,
    }));
  };

  const updateField = <K extends keyof SetupValues>(name: K, value: SetupValues[K]) => {
    changesRef.current += 1;
    setValues((prev) => {
      const next = { ...prev, [name]: value };
      valuesRef.current = next;
      return next;
    });
    setErrors((prev) => {
      if (!(name in prev) && !('form' in prev)) {
        return prev;
      }
      const next: Record<string, string> = {};
      for (const [k, v] of Object.entries(prev)) {
        if (k !== name && k !== 'form') {
          next[k] = v;
        }
      }
      return next;
    });
    if (step === 'sonarr' || step === 'downloader') {
      setTested((prev) => (prev[step] === null ? prev : { ...prev, [step]: null }));
    }
  };

  const pickPayload = (names: readonly (keyof SetupValues)[]): Record<string, string> => {
    const current = valuesRef.current;
    const result: Record<string, string> = {};
    for (const name of names) {
      result[name] = current[name] ?? '';
    }
    return result;
  };

  const keyFieldFor = (targetStep: 'sonarr' | 'downloader'): string =>
    targetStep === 'sonarr'
      ? 'sonarr_api_key'
      : valuesRef.current.downloader_mode === 'local'
        ? 'downloader_command'
        : 'downloader_api_key';

  const runTest = async (targetStep: 'sonarr' | 'downloader'): Promise<boolean> => {
    const current = valuesRef.current;
    const urlField = targetStep === 'sonarr' ? 'sonarr_url' : 'downloader_url';
    if (
      (targetStep === 'sonarr' || current.downloader_mode === 'remote') &&
      badAddress(current[urlField])
    ) {
      go(targetStep, {
        [urlField]: 'Enter an address that starts with http:// or https://',
      });
      return false;
    }

    setTestingStep(targetStep);
    const asked = changesRef.current;
    const body = {
      setup_code: current.setup_code,
      ...pickPayload(
        targetStep === 'sonarr'
          ? ['sonarr_url', 'sonarr_api_key', 'sonarr_downloads']
          : ['downloader_mode', 'downloader_url', 'downloader_api_key', 'downloader_command'],
      ),
    };

    try {
      const answer = await runtime.http.request<TestAnswer>(`/api/${targetStep}/test`, {
        method: 'POST',
        body,
      });
      if (asked !== changesRef.current) {
        setTestingStep((prev) => (prev === targetStep ? null : prev));
        return false;
      }
      const summary = connectedSummary(answer);
      setTested((prev) => ({ ...prev, [targetStep]: summary }));
      setTestingStep(null);
      say(summary);
      return true;
    } catch (caught: unknown) {
      if (asked !== changesRef.current) {
        setTestingStep((prev) => (prev === targetStep ? null : prev));
        return false;
      }
      const message = caught instanceof Error ? caught.message : String(caught);
      go(targetStep, { [keyFieldFor(targetStep)]: message });
      return false;
    }
  };

  const handleSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (busyButton !== null || testingStep !== null) {
      return;
    }
    const current = valuesRef.current;

    if (step === 'code') {
      const asked = changesRef.current;
      setBusyButton('submit');
      setBusyLabel('Checking');
      void runtime.http
        .request<FoundDefaults>('/api/setup/found', {
          method: 'POST',
          body: { setup_code: current.setup_code },
        })
        .then(
          (answer) => {
            setBusyButton(null);
            if (asked !== changesRef.current) {
              return;
            }
            setFound(answer);
            setValues((prev) => {
              const next: SetupValues = {
                ...prev,
                sonarr_url: prev.sonarr_url || answer.sonarr_url || '',
                sonarr_downloads: prev.sonarr_downloads || answer.sonarr_downloads || '',
                downloader_url: prev.downloader_url || answer.downloader_url || '',
                downloader_command: prev.downloader_command || answer.downloader_command || '',
              };
              valuesRef.current = next;
              return next;
            });
            go('password');
          },
          (caught: unknown) => {
            setBusyButton(null);
            if (asked !== changesRef.current) {
              return;
            }
            const message = caught instanceof Error ? caught.message : String(caught);
            go('code', { setup_code: message });
          },
        );
      return;
    }

    if (step === 'password') {
      if (current.password.length < 8) {
        go('password', { password: 'Use at least 8 characters' });
        return;
      }
      if (current.confirm !== current.password) {
        go('password', { confirm: 'Doesn’t match the password' });
        return;
      }
      go('sonarr');
      return;
    }

    if (step === 'sonarr') {
      if (!current.sonarr_downloads.trim()) {
        go('sonarr', {
          sonarr_downloads: 'Enter the downloads folder as Sonarr sees it',
        });
        return;
      }
      if (tested.sonarr) {
        go('downloader');
        return;
      }
      void runTest('sonarr').then((ok) => {
        if (ok) {
          go('downloader');
        }
      });
      return;
    }

    if (step === 'downloader') {
      if (current.downloader_mode === 'remote' && badAddress(current.downloader_url)) {
        go('downloader', {
          downloader_url: 'Enter an address that starts with http:// or https://',
        });
        return;
      }
      const asked = changesRef.current;
      setBusyButton('submit');
      setBusyLabel('Finishing Setup');
      void runtime.http
        .request('/api/setup', {
          method: 'POST',
          body: {
            setup_code: current.setup_code,
            password: current.password,
            ...pickPayload(['sonarr_url', 'sonarr_api_key', 'sonarr_downloads']),
            ...pickPayload([
              'downloader_mode',
              'downloader_url',
              'downloader_api_key',
              'downloader_command',
            ]),
            ...place,
          },
        })
        .then(
          () => {
            setBusyButton(null);
            onComplete();
          },
          (caught: unknown) => {
            setBusyButton(null);
            if (asked !== changesRef.current) {
              return;
            }
            const message = caught instanceof Error ? caught.message : String(caught);
            go('downloader', { form: message });
          },
        );
      return;
    }

    if (step === 'restore') {
      if (current.password.length < 8) {
        go('restore', { password: 'Use at least 8 characters' });
        return;
      }
      if (!current.backup) {
        go('restore', { backup: 'Choose a backup' });
        return;
      }
      const from =
        current.backup === 'file' ? { text: file?.text ?? '' } : { name: current.backup };
      const asked = changesRef.current;
      setBusyButton('submit');
      setBusyLabel('Restoring');
      void runtime.http
        .request<RestoredSummary>('/api/setup/restore', {
          method: 'POST',
          body: {
            setup_code: current.setup_code,
            password: current.password,
            passphrase: current.passphrase ?? '',
            ...from,
          },
        })
        .then(
          (answer) => {
            setBusyButton(null);
            setRestored(answer);
            go('restored');
          },
          (caught: unknown) => {
            setBusyButton(null);
            if (asked !== changesRef.current) {
              return;
            }
            const message = caught instanceof Error ? caught.message : String(caught);
            const askedPassphrase = /passphrase/i.test(message);
            if (askedPassphrase) {
              setValues((prev) => {
                const next = { ...prev, passphrase: prev.passphrase ?? '' };
                valuesRef.current = next;
                return next;
              });
            }
            go('restore', askedPassphrase ? { passphrase: message } : { backup: message });
          },
        );
      return;
    }

    onComplete();
  };

  const handleLoadBackups = () => {
    if (busyButton !== null) {
      return;
    }
    const asked = changesRef.current;
    setBusyButton('backups');
    setBusyLabel('Checking');
    void runtime.http
      .request<{ saved: SavedBackup[] }>('/api/setup/backups', {
        method: 'POST',
        body: { setup_code: valuesRef.current.setup_code },
      })
      .then(
        (answer) => {
          setBusyButton(null);
          if (asked !== changesRef.current) {
            return;
          }
          setBackups(answer.saved);
          setValues((prev) => {
            const next = {
              ...prev,
              backup: prev.backup || answer.saved[0]?.name || '',
            };
            valuesRef.current = next;
            return next;
          });
          go('restore');
        },
        (caught: unknown) => {
          setBusyButton(null);
          if (asked !== changesRef.current) {
            return;
          }
          const message = caught instanceof Error ? caught.message : String(caught);
          go('code', { setup_code: message });
        },
      );
  };

  const handleFileChange = (event: ChangeEvent<HTMLInputElement>) => {
    const chosenFile = event.target.files?.[0];
    void readChosenFile(chosenFile).then(
      (read) => {
        if (!read) {
          return;
        }
        setFile(read);
        setValues((prev) => {
          const next = { ...prev, backup: 'file' };
          valuesRef.current = next;
          return next;
        });
        go('restore', {}, '[value="file"]');
      },
      (caught: unknown) => {
        const message = caught instanceof Error ? caught.message : String(caught);
        go('restore', { backup: message });
      },
    );
  };

  const renderBack = () => {
    const prevStep = BACK_STEP[step];
    if (!prevStep) {
      return null;
    }
    return (
      <button
        className="back"
        type="button"
        data-act="back"
        onClick={() => {
          go(prevStep);
        }}
      >
        <Icon name="back" />
        Back
      </button>
    );
  };

  const renderTestRow = (targetStep: 'sonarr' | 'downloader') => {
    const isTesting = testingStep === targetStep;
    const passed = tested[targetStep];
    return (
      <div className="frow">
        <span data-tested="">
          {isTesting ? (
            <span className="status">
              <span className="spin" aria-hidden="true" />
              Testing
            </span>
          ) : passed ? (
            <span className="ok-line">
              <Glyph tone="ok" icon="check" />
              {passed}
            </span>
          ) : null}
        </span>
        <button
          className="btn sm"
          type="button"
          data-act="test"
          aria-disabled={isTesting ? 'true' : undefined}
          onClick={() => {
            if (!isTesting) {
              void runTest(targetStep);
            }
          }}
        >
          Test
        </button>
      </div>
    );
  };

  const submitBusy = busyButton === 'submit';
  const backupsBusy = busyButton === 'backups';

  return (
    <div className="scroll">
      <main className="auth" id="main">
        <form ref={formRef} className="col" noValidate onSubmit={handleSubmit}>
          {step === 'code' ? (
            <>
              <StepDots index={0} />
              <h1 id="view-h" tabIndex={-1}>
                Set Up DownStream
              </h1>
              <Field
                name="setup_code"
                label="Setup Code"
                value={values.setup_code}
                onChange={(event) => {
                  updateField('setup_code', event.target.value);
                }}
                error={errors['setup_code']}
                autoComplete="off"
                spellCheck={false}
                inputProps={{ autoCapitalize: 'off' }}
              />
              <div className="stack">
                <button
                  className="btn primary block lg"
                  type="submit"
                  aria-busy={submitBusy ? 'true' : undefined}
                  aria-label={submitBusy ? busyLabel : undefined}
                >
                  {submitBusy ? <span className="spin" /> : 'Continue'}
                </button>
                <button
                  className="btn block lg"
                  type="button"
                  data-act="backups"
                  aria-busy={backupsBusy ? 'true' : undefined}
                  aria-label={backupsBusy ? busyLabel : undefined}
                  onClick={handleLoadBackups}
                >
                  {backupsBusy ? <span className="spin" /> : 'Restore From Backup'}
                </button>
              </div>
            </>
          ) : null}

          {step === 'password' ? (
            <>
              {renderBack()}
              <StepDots index={1} />
              <h1 id="view-h" tabIndex={-1}>
                Password
              </h1>
              <Field
                name="password"
                label="Password"
                type="password"
                value={values.password}
                onChange={(event) => {
                  updateField('password', event.target.value);
                }}
                error={errors['password']}
                autoComplete="new-password"
              />
              <Field
                name="confirm"
                label="Confirm"
                type="password"
                value={values.confirm}
                onChange={(event) => {
                  updateField('confirm', event.target.value);
                }}
                error={errors['confirm']}
                autoComplete="new-password"
              />
              <button className="btn primary block lg" type="submit">
                Continue
              </button>
            </>
          ) : null}

          {step === 'sonarr' ? (
            <>
              {renderBack()}
              <StepDots index={2} />
              <h1 id="view-h" tabIndex={-1}>
                Sonarr
              </h1>
              <Field
                name="sonarr_url"
                label="URL"
                type="url"
                value={values.sonarr_url}
                onChange={(event) => {
                  updateField('sonarr_url', event.target.value);
                }}
                error={errors['sonarr_url']}
                autoComplete="off"
                spellCheck={false}
              />
              <Field
                name="sonarr_api_key"
                label="API Key"
                type="password"
                value={values.sonarr_api_key}
                onChange={(event) => {
                  updateField('sonarr_api_key', event.target.value);
                }}
                error={errors['sonarr_api_key']}
                note={found.sonarr_api_key_set ? 'Found in the environment' : undefined}
                autoComplete="off"
              />
              <Field
                name="sonarr_downloads"
                label="Downloads Folder"
                value={values.sonarr_downloads}
                onChange={(event) => {
                  updateField('sonarr_downloads', event.target.value);
                }}
                error={errors['sonarr_downloads']}
                autoComplete="off"
                spellCheck={false}
              />
              {renderTestRow('sonarr')}
              <button
                className="btn primary block lg"
                type="submit"
                aria-disabled={testingStep === 'sonarr' ? 'true' : undefined}
              >
                Continue
              </button>
            </>
          ) : null}

          {step === 'downloader' ? (
            <>
              {renderBack()}
              <StepDots index={3} />
              <h1 id="view-h" tabIndex={-1}>
                Downloader
              </h1>
              <fieldset className="fcell">
                <legend>Runs</legend>
                <div className="seg">
                  {(['Remote', 'Local'] as const).map((label) => {
                    const modeValue = label.toLowerCase();
                    return (
                      <label key={modeValue}>
                        <input
                          type="radio"
                          name="downloader_mode"
                          value={modeValue}
                          checked={values.downloader_mode === modeValue}
                          onChange={() => {
                            updateField('downloader_mode', modeValue);
                          }}
                        />
                        {label}
                      </label>
                    );
                  })}
                </div>
              </fieldset>
              <div className="stack" data-mode="remote" hidden={values.downloader_mode !== 'remote'}>
                <Field
                  name="downloader_url"
                  label="URL"
                  type="url"
                  value={values.downloader_url}
                  onChange={(event) => {
                    updateField('downloader_url', event.target.value);
                  }}
                  error={errors['downloader_url']}
                  autoComplete="off"
                  spellCheck={false}
                />
                <Field
                  name="downloader_api_key"
                  label="API Key"
                  type="password"
                  value={values.downloader_api_key}
                  onChange={(event) => {
                    updateField('downloader_api_key', event.target.value);
                  }}
                  error={errors['downloader_api_key']}
                  note={found.downloader_api_key_set ? 'Found in the environment' : undefined}
                  autoComplete="off"
                />
              </div>
              <div data-mode="local" hidden={values.downloader_mode !== 'local'}>
                <Field
                  name="downloader_command"
                  label="Command"
                  value={values.downloader_command}
                  onChange={(event) => {
                    updateField('downloader_command', event.target.value);
                  }}
                  error={errors['downloader_command']}
                  placeholder="downloader"
                  autoComplete="off"
                  spellCheck={false}
                />
              </div>
              {renderTestRow('downloader')}
              {errors['form'] ? (
                <p className="fnote bad" id="form-err">
                  <Icon name="alert" />
                  {errors['form']}
                </p>
              ) : null}
              <button
                className="btn primary block lg"
                type="submit"
                aria-describedby={errors['form'] ? 'form-err' : undefined}
                aria-busy={submitBusy ? 'true' : undefined}
                aria-label={submitBusy ? busyLabel : undefined}
                aria-disabled={testingStep === 'downloader' ? 'true' : undefined}
              >
                {submitBusy ? <span className="spin" /> : 'Finish Setup'}
              </button>
            </>
          ) : null}

          {step === 'restore' ? (
            <>
              {renderBack()}
              <h1 id="view-h" tabIndex={-1}>
                Restore
              </h1>
              <fieldset>
                <legend className="sec">
                  <h2>{backups.length > 0 ? 'Saved Backups' : 'Backup'}</h2>
                </legend>
                <div className="group">
                  {file ? (
                    <label className="cell lead">
                      <input
                        className="tick"
                        type="radio"
                        name="backup"
                        value="file"
                        checked={values.backup === 'file'}
                        aria-describedby={errors['backup'] ? 'backup-err' : undefined}
                        onChange={() => {
                          updateField('backup', 'file');
                        }}
                      />
                      <div>
                        <div className="t">{file.name}</div>
                        <div className="s">{`${String(Math.ceil(file.size / 1024))} KB`}</div>
                      </div>
                      <span />
                    </label>
                  ) : null}
                  {backups.map((item) => (
                    <label className="cell lead" key={item.name}>
                      <input
                        className="tick"
                        type="radio"
                        name="backup"
                        value={item.name}
                        checked={values.backup === item.name}
                        aria-describedby={errors['backup'] ? 'backup-err' : undefined}
                        onChange={() => {
                          updateField('backup', item.name);
                        }}
                      />
                      <div>
                        <div className="t">{day(item.at)}</div>
                        <div className="s">{item.name}</div>
                      </div>
                      <span />
                    </label>
                  ))}
                  <button
                    className="cell go"
                    type="button"
                    data-act="file"
                    aria-describedby={errors['backup'] ? 'backup-err' : undefined}
                    onClick={() => {
                      fileInputRef.current?.click();
                    }}
                  >
                    <span>Choose File</span>
                    <span className="trail">
                      <Icon name="chev" className="chev" />
                    </span>
                  </button>
                </div>
                {errors['backup'] ? (
                  <p className="fnote bad" id="backup-err">
                    <Icon name="alert" />
                    {errors['backup']}
                  </p>
                ) : null}
              </fieldset>
              <input
                ref={fileInputRef}
                type="file"
                accept=".yaml,.yml,.enc"
                hidden
                onChange={handleFileChange}
              />
              <Field
                name="password"
                label="Password"
                type="password"
                value={values.password}
                onChange={(event) => {
                  updateField('password', event.target.value);
                }}
                error={errors['password']}
                note="The new password for DownStream"
                autoComplete="new-password"
              />
              {values.passphrase !== undefined ? (
                <Field
                  name="passphrase"
                  label="Passphrase"
                  type="password"
                  value={values.passphrase}
                  onChange={(event) => {
                    updateField('passphrase', event.target.value);
                  }}
                  error={errors['passphrase']}
                  autoComplete="off"
                />
              ) : null}
              <button
                className="btn primary block lg"
                type="submit"
                aria-busy={submitBusy ? 'true' : undefined}
                aria-label={submitBusy ? busyLabel : undefined}
              >
                {submitBusy ? <span className="spin" /> : 'Restore'}
              </button>
            </>
          ) : null}

          {step === 'restored' && restored ? (
            <>
              <Wordmark />
              <h1 id="view-h" tabIndex={-1}>
                Restored
              </h1>
              <div className="group">
                <div className="cell">
                  <span>Series</span>
                  <span className="trail num">{restored.series}</span>
                </div>
                <OutcomeRow name="Sonarr" outcome={restored.sonarr} />
                <OutcomeRow name="Downloader" outcome={restored.downloader} />
              </div>
              <button className="btn primary block lg" type="submit">
                Continue
              </button>
            </>
          ) : null}
        </form>
      </main>
    </div>
  );
}
