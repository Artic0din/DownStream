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

type SetupStep =
  | 'code'
  | 'password'
  | 'sonarr'
  | 'downloader'
  | 'timezone'
  | 'complete'
  | 'restore'
  | 'restored';

const WIZARD_STEPS: readonly SetupStep[] = [
  'code',
  'password',
  'sonarr',
  'downloader',
  'timezone',
];

const FALLBACK_TIMEZONES = [
  'America/Chicago',
  'America/Denver',
  'America/Los_Angeles',
  'America/New_York',
  'America/Toronto',
  'Asia/Singapore',
  'Asia/Tokyo',
  'Australia/Adelaide',
  'Australia/Brisbane',
  'Australia/Melbourne',
  'Australia/Perth',
  'Australia/Sydney',
  'Europe/Berlin',
  'Europe/London',
  'Europe/Paris',
  'Pacific/Auckland',
  'UTC',
] as const;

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
  timezone: string;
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
  timezone?: string;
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
  timezone: 'downloader',
  restore: 'code',
};

const STEP_TITLES: Partial<Record<SetupStep, string>> = {
  complete: 'Setup complete',
  restore: 'Restore backup',
  restored: 'Backup restored',
};

const SONARR_FIELDS = new Set<keyof SetupValues>([
  'sonarr_url',
  'sonarr_api_key',
  'sonarr_downloads',
]);

const DOWNLOADER_FIELDS = new Set<keyof SetupValues>([
  'downloader_mode',
  'downloader_url',
  'downloader_api_key',
  'downloader_command',
]);

function badAddress(value: string): boolean {
  return !ADDRESS.test(value.trim());
}

function resolveDefaultTimezone(serverZone: string): string {
  if (serverZone && serverZone !== 'UTC') {
    return serverZone;
  }
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

function buildTimezoneOptions(
  defaultZone: string,
  zoneCountries: Record<string, string> | undefined,
): string[] {
  const zones = new Set<string>();
  const intlWithSupported = Intl as typeof Intl & {
    supportedValuesOf?: (key: string) => string[];
  };
  let supported: string[] = [];
  if (typeof intlWithSupported.supportedValuesOf === 'function') {
    try {
      supported = intlWithSupported.supportedValuesOf('timeZone');
    } catch {
      supported = [];
    }
  }
  for (const z of supported.length > 0 ? supported : FALLBACK_TIMEZONES) {
    zones.add(z);
  }
  if (zoneCountries) {
    for (const z of Object.keys(zoneCountries)) {
      zones.add(z);
    }
  }
  if (defaultZone) {
    zones.add(defaultZone);
  }
  return [...zones].sort((a, b) => a.localeCompare(b));
}

function StepProgress({ index }: { index: number }) {
  return (
    <div
      className="steps26"
      role="img"
      aria-label={`Step ${String(index + 1)} of ${String(WIZARD_STEPS.length)}`}
    >
      {WIZARD_STEPS.map((name, i) => (
        <i key={name} className={i <= index ? 'on' : ''} />
      ))}
    </div>
  );
}

function SummaryLine({
  label,
  value,
  tone = 'default',
  detail,
}: {
  label: string;
  value: string;
  tone?: 'default' | 'ok' | 'bad';
  detail?: string | undefined;
}) {
  return (
    <div className="setup-line">
      <span>
        {label}
        {detail ? <small className="setup-line-detail bad">{detail}</small> : null}
      </span>
      <b className={tone === 'default' ? undefined : `tone-${tone}`}>{value}</b>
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

  const defaultTimezone = useMemo(
    () => resolveDefaultTimezone(start.timezone),
    [start.timezone],
  );

  const timezoneOptions = useMemo(
    () => buildTimezoneOptions(defaultTimezone, start.zone_countries),
    [defaultTimezone, start.zone_countries],
  );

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
    timezone: defaultTimezone,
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
  const alertRef = useRef<HTMLDivElement | null>(null);
  const changesRef = useRef(0);
  const valuesRef = useRef(values);
  useEffect(() => {
    valuesRef.current = values;
  }, [values]);

  useEffect(() => {
    const title = STEP_TITLES[step] ?? 'Set up';
    document.title = `${title} – DownStream`;
  }, [step]);

  const activeErrorMessage = useMemo(() => {
    const first = Object.values(errors).find((msg) => Boolean(msg));
    return first ?? '';
  }, [errors]);

  useEffect(() => {
    if (activeErrorMessage && alertRef.current) {
      if (typeof alertRef.current.scrollIntoView === 'function') {
        alertRef.current.scrollIntoView({ block: 'nearest' });
      }
    }
  }, [activeErrorMessage, focusRequest.tick]);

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
        ? '.setup-main-btn'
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
    if (SONARR_FIELDS.has(name)) {
      setTested((prev) => (prev.sonarr === null ? prev : { ...prev, sonarr: null }));
    }
    if (DOWNLOADER_FIELDS.has(name)) {
      setTested((prev) => (prev.downloader === null ? prev : { ...prev, downloader: null }));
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
    setErrors({});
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
        go('password', { password: 'Use at least 8 characters.' });
        return;
      }
      if (current.confirm !== current.password) {
        go('password', { confirm: 'Passwords don’t match.' });
        return;
      }
      go('sonarr');
      return;
    }

    if (step === 'sonarr') {
      if (!current.sonarr_downloads.trim()) {
        go('sonarr', {
          sonarr_downloads: 'Enter the downloads folder as Sonarr sees it.',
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
      if (tested.downloader) {
        go('timezone');
        return;
      }
      void runTest('downloader').then((ok) => {
        if (ok) {
          go('timezone');
        }
      });
      return;
    }

    if (step === 'timezone') {
      const asked = changesRef.current;
      const chosenTimezone = current.timezone || defaultTimezone;
      const derivedCountry = start.zone_countries?.[chosenTimezone] || start.country;
      setBusyButton('submit');
      setBusyLabel('Finishing setup');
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
            timezone: chosenTimezone,
            country: derivedCountry,
          },
        })
        .then(
          () => {
            setBusyButton(null);
            go('complete');
          },
          (caught: unknown) => {
            setBusyButton(null);
            if (asked !== changesRef.current) {
              return;
            }
            const message = caught instanceof Error ? caught.message : String(caught);
            go('timezone', { form: message });
          },
        );
      return;
    }

    if (step === 'restore') {
      if (current.password.length < 8) {
        go('restore', { password: 'Use at least 8 characters.' });
        return;
      }
      if (!current.backup) {
        go('restore', { backup: 'Choose a backup.' });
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
            const firstBackup = prev.backup || answer.saved[0]?.name || '';
            const needsPass = firstBackup.endsWith('.enc');
            const next: SetupValues = {
              ...prev,
              backup: firstBackup,
              passphrase: needsPass ? (prev.passphrase ?? '') : prev.passphrase,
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
          const encrypted = read.name.toLowerCase().endsWith('.enc');
          const next: SetupValues = {
            ...prev,
            backup: 'file',
            passphrase: encrypted ? (prev.passphrase ?? '') : prev.passphrase,
          };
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

  const renderTestRow = (targetStep: 'sonarr' | 'downloader') => {
    const isTesting = testingStep === targetStep;
    const passed = tested[targetStep];
    const label = targetStep === 'sonarr' ? 'Test Sonarr' : 'Test Downloader';
    return (
      <div className="setup-test">
        <button
          className="setup-btn"
          type="button"
          data-act="test"
          aria-disabled={isTesting ? 'true' : undefined}
          onClick={() => {
            if (!isTesting) {
              void runTest(targetStep);
            }
          }}
        >
          {isTesting ? (
            <>
              <span className="spin" aria-hidden="true" />
              Testing…
            </>
          ) : (
            label
          )}
        </button>
        <span className="setup-test-status" data-tested="">
          {passed ? <b className="tone-ok">{passed}</b> : null}
        </span>
      </div>
    );
  };

  const wizardStepIndex = WIZARD_STEPS.indexOf(step);
  const backStep = BACK_STEP[step];
  const submitBusy = busyButton === 'submit';
  const backupsBusy = busyButton === 'backups';
  const showPassphraseField =
    values.passphrase !== undefined ||
    (values.backup === 'file'
      ? Boolean(file?.name.toLowerCase().endsWith('.enc'))
      : values.backup.toLowerCase().endsWith('.enc'));

  const submitLabel =
    step === 'timezone'
      ? 'Finish setup'
      : step === 'restore'
        ? 'Restore'
        : step === 'complete' || step === 'restored'
          ? 'Open Home'
          : 'Continue';

  return (
    <div className="scroll setup-shell">
      <header className="setup-top">
        <Wordmark className="setup-wordmark" />
      </header>
      <main className="setup-main" id="main">
        <section className="setup-card" key={step}>
          <form ref={formRef} className="setup-form" noValidate onSubmit={handleSubmit}>
            {wizardStepIndex >= 0 ? <StepProgress index={wizardStepIndex} /> : null}

            {step === 'code' ? (
              <>
                <h1 id="view-h" tabIndex={-1}>
                  Set up DownStream
                </h1>
                <Field
                  name="setup_code"
                  label="Setup code"
                  value={values.setup_code}
                  onChange={(event) => {
                    updateField('setup_code', event.target.value);
                  }}
                  autoComplete="off"
                  spellCheck={false}
                  inputProps={{
                    autoCapitalize: 'off',
                    'aria-invalid': errors['setup_code'] ? 'true' : undefined,
                  }}
                />
              </>
            ) : null}

            {step === 'password' ? (
              <>
                <h1 id="view-h" tabIndex={-1}>
                  Create a password
                </h1>
                <Field
                  name="password"
                  label="Password"
                  type="password"
                  value={values.password}
                  onChange={(event) => {
                    updateField('password', event.target.value);
                  }}
                  autoComplete="new-password"
                  inputProps={{ 'aria-invalid': errors['password'] ? 'true' : undefined }}
                />
                <Field
                  name="confirm"
                  label="Confirm password"
                  type="password"
                  value={values.confirm}
                  onChange={(event) => {
                    updateField('confirm', event.target.value);
                  }}
                  autoComplete="new-password"
                  inputProps={{ 'aria-invalid': errors['confirm'] ? 'true' : undefined }}
                />
              </>
            ) : null}

            {step === 'sonarr' ? (
              <>
                <h1 id="view-h" tabIndex={-1}>
                  Sonarr
                </h1>
                <Field
                  name="sonarr_url"
                  label="Sonarr URL"
                  type="url"
                  value={values.sonarr_url}
                  onChange={(event) => {
                    updateField('sonarr_url', event.target.value);
                  }}
                  autoComplete="off"
                  spellCheck={false}
                  inputProps={{ 'aria-invalid': errors['sonarr_url'] ? 'true' : undefined }}
                />
                <Field
                  name="sonarr_api_key"
                  label="API key"
                  type="password"
                  value={values.sonarr_api_key}
                  onChange={(event) => {
                    updateField('sonarr_api_key', event.target.value);
                  }}
                  note={found.sonarr_api_key_set ? 'Detected from environment' : undefined}
                  autoComplete="off"
                  inputProps={{ 'aria-invalid': errors['sonarr_api_key'] ? 'true' : undefined }}
                />
                <Field
                  name="sonarr_downloads"
                  label="Downloads folder"
                  value={values.sonarr_downloads}
                  onChange={(event) => {
                    updateField('sonarr_downloads', event.target.value);
                  }}
                  autoComplete="off"
                  spellCheck={false}
                  inputProps={{
                    'aria-invalid': errors['sonarr_downloads'] ? 'true' : undefined,
                  }}
                />
                {renderTestRow('sonarr')}
              </>
            ) : null}

            {step === 'downloader' ? (
              <>
                <h1 id="view-h" tabIndex={-1}>
                  Downloader
                </h1>
                <div className="fcell">
                  <label htmlFor="setup-downloader-mode">Run downloader</label>
                  <select
                    id="setup-downloader-mode"
                    name="downloader_mode"
                    className="field"
                    value={values.downloader_mode}
                    onChange={(event) => {
                      updateField('downloader_mode', event.target.value);
                    }}
                  >
                    <option value="local">Local</option>
                    <option value="remote">Remote</option>
                  </select>
                </div>

                {values.downloader_mode === 'remote' ? (
                  <>
                    <Field
                      name="downloader_url"
                      label="Downloader URL"
                      type="url"
                      value={values.downloader_url}
                      onChange={(event) => {
                        updateField('downloader_url', event.target.value);
                      }}
                      autoComplete="off"
                      spellCheck={false}
                      inputProps={{
                        'aria-invalid': errors['downloader_url'] ? 'true' : undefined,
                      }}
                    />
                    <Field
                      name="downloader_api_key"
                      label="API key"
                      type="password"
                      value={values.downloader_api_key}
                      onChange={(event) => {
                        updateField('downloader_api_key', event.target.value);
                      }}
                      note={found.downloader_api_key_set ? 'Detected from environment' : undefined}
                      autoComplete="off"
                      inputProps={{
                        'aria-invalid': errors['downloader_api_key'] ? 'true' : undefined,
                      }}
                    />
                  </>
                ) : (
                  <Field
                    name="downloader_command"
                    label="Command"
                    value={values.downloader_command}
                    onChange={(event) => {
                      updateField('downloader_command', event.target.value);
                    }}
                    placeholder="downloader"
                    autoComplete="off"
                    spellCheck={false}
                    inputProps={{
                      'aria-invalid': errors['downloader_command'] ? 'true' : undefined,
                    }}
                  />
                )}
                {renderTestRow('downloader')}
              </>
            ) : null}

            {step === 'timezone' ? (
              <>
                <h1 id="view-h" tabIndex={-1}>
                  Time zone
                </h1>
                <div className="fcell">
                  <label htmlFor="setup-timezone">Time zone</label>
                  <select
                    id="setup-timezone"
                    name="timezone"
                    className="field"
                    value={values.timezone}
                    onChange={(event) => {
                      updateField('timezone', event.target.value);
                    }}
                  >
                    {timezoneOptions.map((tz) => (
                      <option key={tz} value={tz}>
                        {tz}
                      </option>
                    ))}
                  </select>
                </div>
              </>
            ) : null}

            {step === 'complete' ? (
              <>
                <h1 id="view-h" tabIndex={-1}>
                  Setup complete
                </h1>
                <div className="setup-summary">
                  <SummaryLine
                    label="Sonarr"
                    value={tested.sonarr || 'Connected'}
                    tone="ok"
                  />
                  <SummaryLine
                    label="Downloader"
                    value={tested.downloader || 'Connected'}
                    tone="ok"
                  />
                  <SummaryLine label="Time zone" value={values.timezone} />
                </div>
              </>
            ) : null}

            {step === 'restore' ? (
              <>
                <h1 id="view-h" tabIndex={-1}>
                  Restore backup
                </h1>
                <fieldset className="setup-fieldset">
                  <legend>{backups.length > 0 ? 'Saved backups' : 'Backup'}</legend>
                  <div className="group">
                    {file ? (
                      <label className="cell lead">
                        <input
                          className="tick"
                          type="radio"
                          name="backup"
                          value="file"
                          checked={values.backup === 'file'}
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
                      onClick={() => {
                        fileInputRef.current?.click();
                      }}
                    >
                      <span>Choose file</span>
                      <span className="trail">
                        <Icon name="chev" className="chev" />
                      </span>
                    </button>
                  </div>
                </fieldset>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".yaml,.yml,.enc"
                  hidden
                  onChange={handleFileChange}
                />

                <h2 className="setup-subheading">New DownStream password</h2>
                <Field
                  name="password"
                  label="Password"
                  type="password"
                  value={values.password}
                  onChange={(event) => {
                    updateField('password', event.target.value);
                  }}
                  autoComplete="new-password"
                  inputProps={{ 'aria-invalid': errors['password'] ? 'true' : undefined }}
                />
                {showPassphraseField ? (
                  <Field
                    name="passphrase"
                    label="Backup passphrase"
                    type="password"
                    value={values.passphrase ?? ''}
                    onChange={(event) => {
                      updateField('passphrase', event.target.value);
                    }}
                    autoComplete="off"
                    inputProps={{ 'aria-invalid': errors['passphrase'] ? 'true' : undefined }}
                  />
                ) : null}
              </>
            ) : null}

            {step === 'restored' && restored ? (
              <>
                <h1 id="view-h" tabIndex={-1}>
                  Backup restored
                </h1>
                <div className="setup-summary">
                  <SummaryLine label="TV shows" value={String(restored.series)} />
                  <SummaryLine
                    label="Sonarr"
                    value={restored.sonarr.ok ? 'Connected' : 'Not connected'}
                    tone={restored.sonarr.ok ? 'ok' : 'bad'}
                    detail={restored.sonarr.ok ? undefined : restored.sonarr.error}
                  />
                  <SummaryLine
                    label="Downloader"
                    value={restored.downloader.ok ? 'Connected' : 'Not connected'}
                    tone={restored.downloader.ok ? 'ok' : 'bad'}
                    detail={restored.downloader.ok ? undefined : restored.downloader.error}
                  />
                  <SummaryLine
                    label="Time zone"
                    value={restored.timezone || values.timezone}
                  />
                </div>
              </>
            ) : null}

            {activeErrorMessage ? (
              <div ref={alertRef} className="setup-alert" role="alert">
                <Icon name="alert" />
                <span>{activeErrorMessage}</span>
              </div>
            ) : null}

            <div className="setup-buttons">
              {backStep ? (
                <button
                  className="setup-btn"
                  type="button"
                  data-act="back"
                  onClick={() => {
                    go(backStep);
                  }}
                >
                  Back
                </button>
              ) : null}
              <button
                className="setup-btn setup-main-btn"
                type="submit"
                aria-busy={submitBusy ? 'true' : undefined}
                aria-label={submitBusy ? busyLabel : undefined}
                aria-disabled={testingStep !== null ? 'true' : undefined}
              >
                {submitBusy ? <span className="spin" /> : submitLabel}
              </button>
            </div>

            {step === 'code' ? (
              <button
                className="setup-btn setup-sub-btn"
                type="button"
                data-act="backups"
                aria-busy={backupsBusy ? 'true' : undefined}
                aria-label={backupsBusy ? busyLabel : undefined}
                onClick={handleLoadBackups}
              >
                {backupsBusy ? <span className="spin" /> : 'Restore from backup'}
              </button>
            ) : null}
          </form>
        </section>
      </main>
    </div>
  );
}
