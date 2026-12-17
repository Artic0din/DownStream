import { useEffect, useId, useRef, useState } from 'react';
import { useAppRuntime } from '../../app/index';
import {
  Field,
  Glyph,
  Icon,
  Sheet,
  copyToClipboard,
  readChosenFile,
  say,
  useConfirm,
  type ChosenFile,
} from '../../ui/index';
import {
  MASK,
  type ServiceDefaultEntry,
  type SettingsConfig,
  type SonarrInstance,
  type WorkerEntry,
} from './types';

/* ---------- Worker Sheet ---------- */

export interface WorkerSheetProps {
  open: boolean;
  index: number;
  config: SettingsConfig;
  onSaveWorkers: (
    units: Record<string, unknown>,
    announcement: string,
    wasName?: string,
    nowName?: string,
  ) => Promise<void>;
  onClose: () => void;
}

interface WorkerTestResult {
  status: 'idle' | 'testing' | 'ok' | 'bad';
  message?: string;
}

function WorkerSheetContent({
  index,
  config,
  onSaveWorkers,
  onClose,
}: Omit<WorkerSheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const confirm = useConfirm();
  const list = config.settings.workers ?? [];
  const cur: Partial<WorkerEntry> = index >= 0 ? (list[index] ?? {}) : {};

  const [name, setName] = useState(cur.name ?? '');
  const [url, setUrl] = useState(cur.url ?? '');
  const [apiKey, setApiKey] = useState('');
  const [downloads, setDownloads] = useState(cur.downloads ?? '');
  const [maxConcurrent, setMaxConcurrent] = useState(String(cur.max_concurrent ?? 0));
  const [enabled, setEnabled] = useState(cur.enabled !== false);
  const [testState, setTestState] = useState<WorkerTestResult>({ status: 'idle' });
  const [removing, setRemoving] = useState(false);
  const [removeError, setRemoveError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const testSeqRef = useRef(0);
  const valuesRef = useRef({ name, url, apiKey, downloads });

  useEffect(() => {
    valuesRef.current = { name, url, apiKey, downloads };
  }, [name, url, apiKey, downloads]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const resetTest = () => {
    testSeqRef.current += 1;
    setTestState({ status: 'idle' });
  };

  const handleTest = async () => {
    if (testState.status === 'testing') {
      return;
    }
    const seq = ++testSeqRef.current;
    const snap = { name, url, apiKey, downloads };
    setTestState({ status: 'testing' });
    try {
      const ans = await runtime.http.request<{
        ok?: boolean;
        errors?: string[];
        services?: unknown[];
        storage_identity?: string;
      }>('/api/workers/test', {
        method: 'POST',
        body: {
          name: snap.name.trim(),
          url: snap.url.trim(),
          api_key: snap.apiKey.trim(),
          downloads: snap.downloads.trim(),
        },
      });
      if (!mountedRef.current || seq !== testSeqRef.current) {
        return;
      }
      const curVals = valuesRef.current;
      if (
        curVals.name !== snap.name ||
        curVals.url !== snap.url ||
        curVals.apiKey !== snap.apiKey ||
        curVals.downloads !== snap.downloads
      ) {
        return;
      }
      if (!ans.ok) {
        const msg = (ans.errors ?? []).join('; ') || 'Worker check failed';
        setTestState({ status: 'bad', message: msg });
        say(msg);
        return;
      }
      const n = ans.services?.length;
      const info =
        (n != null ? ` · ${String(n)} service${n === 1 ? '' : 's'}` : '') +
        (ans.storage_identity === 'unsupported' ? ' · shared storage not checked' : '');
      const full = `Connected${info}`;
      setTestState({ status: 'ok', message: full });
      say(full);
    } catch (caught: unknown) {
      if (!mountedRef.current || seq !== testSeqRef.current) {
        return;
      }
      const msg = caught instanceof Error ? caught.message : String(caught);
      setTestState({ status: 'bad', message: msg });
      say(msg);
    }
  };

  const handleSubmit = async () => {
    const trimmedKey = apiKey.trim();
    const maxC = maxConcurrent.trim() === '' ? 0 : Number(maxConcurrent);
    const item: WorkerEntry = {
      name: name.trim(),
      url: url.trim(),
      downloads: downloads.trim(),
      max_concurrent: maxC,
      enabled,
      ...(trimmedKey ? { api_key: trimmedKey } : {}),
    };
    const next =
      index >= 0
        ? list.map((entry, idx) => (idx === index ? { ...entry, ...item } : entry))
        : [...list, item];
    const units: Record<string, unknown> = { settings: { workers: next } };
    const sd: Record<string, ServiceDefaultEntry> = {};
    const was = index >= 0 && cur.name !== item.name ? (cur.name ?? '') : '';
    if (was) {
      for (const [tag, entry] of Object.entries(config.service_defaults ?? {})) {
        if (entry.worker === was) {
          sd[tag] = { ...entry, worker: item.name };
        }
      }
    }
    if (Object.keys(sd).length > 0) {
      units['service_defaults'] = sd;
    }
    await onSaveWorkers(units, 'Worker saved', was, item.name);
  };

  const handleRemove = async () => {
    if (removing) {
      return;
    }
    const used = Object.values(config.service_defaults ?? {}).some(
      (entry) => entry.worker === cur.name,
    );
    const note = used ? 'Services using it will switch back to Built-in.' : undefined;
    const ok = await confirm({
      title: `Remove ${cur.name || 'this worker'}?`,
      action: 'Remove',
      text: note,
    });
    if (!ok || !mountedRef.current) {
      return;
    }
    setRemoving(true);
    setRemoveError(null);
    try {
      const sd: Record<string, ServiceDefaultEntry> = {};
      const units: Record<string, unknown> = {
        settings: { workers: list.filter((_, idx) => idx !== index) },
      };
      for (const [tag, entry] of Object.entries(config.service_defaults ?? {})) {
        if (entry.worker === cur.name) {
          const rest: ServiceDefaultEntry = { ...entry };
          delete rest.worker;
          sd[tag] = { options: {}, service_options: {}, ...rest };
        }
      }
      if (Object.keys(sd).length > 0) {
        units['service_defaults'] = sd;
      }
      await onSaveWorkers(units, 'Worker removed', cur.name ?? '', '');
      onClose();
    } catch (caught: unknown) {
      const msg = caught instanceof Error ? caught.message : String(caught);
      setRemoving(false);
      setRemoveError(msg);
      say(msg);
    }
  };

  return (
    <Sheet
      open
      title={index >= 0 ? `Worker: ${cur.name ?? ''}` : 'Add Worker'}
      action="Save"
      onClose={onClose}
      onSubmit={handleSubmit}
    >
      <div className="group">
        <Field
          name="name"
          label="Name"
          value={name}
          placeholder="eu-worker"
          autoComplete="off"
          spellCheck={false}
          required
          onChange={(e) => {
            setName(e.target.value);
            resetTest();
          }}
        />
        <Field
          name="url"
          label="URL"
          type="url"
          value={url}
          placeholder="http://worker:8788"
          autoComplete="off"
          spellCheck={false}
          required
          onChange={(e) => {
            setUrl(e.target.value);
            resetTest();
          }}
        />
        <Field
          name="api_key"
          label="API Key"
          type="password"
          value={apiKey}
          autoComplete="off"
          {...(cur.api_key_set ? { placeholder: MASK } : {})}
          onChange={(e) => {
            setApiKey(e.target.value);
            resetTest();
          }}
        />
        <Field
          name="downloads"
          label="Downloads Folder"
          value={downloads}
          autoComplete="off"
          spellCheck={false}
          placeholder={config.settings.downloads ?? ''}
          onChange={(e) => {
            setDownloads(e.target.value);
            resetTest();
          }}
        />
        <Field
          name="max_concurrent"
          label="Max Concurrent"
          type="number"
          min={0}
          max={16}
          value={maxConcurrent}
          onChange={(e) => {
            setMaxConcurrent(e.target.value);
            resetTest();
          }}
        />
        <label className="cell">
          <span>Enabled</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="enabled"
            checked={enabled}
            onChange={(e) => {
              setEnabled(e.target.checked);
              resetTest();
            }}
          />
        </label>
        <div className="cell">
          <div data-wk-tested="">
            {testState.status === 'testing' ? (
              <span className="status">
                <span className="spin" aria-hidden="true" />
                Testing
              </span>
            ) : testState.status === 'bad' ? (
              <div className="s bad">{testState.message}</div>
            ) : testState.status === 'ok' ? (
              <span className="status ok">
                <Glyph tone="ok" icon="check" />
                {testState.message}
              </span>
            ) : (
              <span className="quiet">Connection</span>
            )}
          </div>
          <div className="trail">
            <button
              className="btn sm"
              type="button"
              data-wk-test=""
              aria-disabled={testState.status === 'testing' ? 'true' : undefined}
              onClick={() => {
                void handleTest();
              }}
            >
              Test
            </button>
          </div>
        </div>
      </div>
      {index >= 0 ? (
        <div className="stack">
          <button
            className="btn danger block"
            type="button"
            data-worker-del=""
            aria-busy={removing ? 'true' : undefined}
            aria-label={removing ? 'Removing' : undefined}
            onClick={() => {
              void handleRemove();
            }}
          >
            {removing ? <span className="spin" /> : 'Remove Worker'}
          </button>
          {removeError ? (
            <p className="fnote bad" id="wk-del-err">
              <Icon name="alert" />
              {removeError}
            </p>
          ) : null}
        </div>
      ) : null}
    </Sheet>
  );
}

export function WorkerSheet({ open, ...rest }: WorkerSheetProps) {
  if (!open) {
    return null;
  }
  return <WorkerSheetContent {...rest} />;
}

/* ---------- Sonarr Instance Sheet ---------- */

export interface SonarrSheetProps {
  open: boolean;
  index: number;
  config: SettingsConfig;
  onSaveSonarrs: (sonarrs: SonarrInstance[], announcement: string) => Promise<void>;
  onClose: () => void;
}

function SonarrSheetContent({
  index,
  config,
  onSaveSonarrs,
  onClose,
}: Omit<SonarrSheetProps, 'open'>) {
  const confirm = useConfirm();
  const list = config.settings.sonarrs ?? [];
  const cur: Partial<SonarrInstance> = index >= 0 ? (list[index] ?? {}) : {};
  const ladderId = useId();

  const [name, setName] = useState(cur.name ?? '');
  const [url, setUrl] = useState(cur.url ?? '');
  const [apiKey, setApiKey] = useState('');
  const [downloads, setDownloads] = useState(cur.downloads ?? '');
  const [qualityLadder, setQualityLadder] = useState(cur.quality_ladder ?? '');
  const [libSonarr, setLibSonarr] = useState(cur.library_sonarr_root ?? '');
  const [libLocal, setLibLocal] = useState(cur.library_local_root ?? '');
  const [removing, setRemoving] = useState(false);
  const [removeError, setRemoveError] = useState<string | null>(null);

  const ladders: Array<readonly [string, string]> = [
    ['', 'Not Chosen (Paused)'],
    ['off', 'Off'],
    ['series', 'Same as Each Series'],
    ...(config.quality_ladders ?? []).map((l): readonly [string, string] => [l.name, l.name]),
  ];

  const handleSubmit = async () => {
    const trimmedKey = apiKey.trim();
    const item: SonarrInstance = {
      name: name.trim(),
      url: url.trim(),
      downloads: downloads.trim(),
      quality_ladder: qualityLadder,
      library_sonarr_root: libSonarr.trim(),
      library_local_root: libLocal.trim(),
      ...(trimmedKey ? { api_key: trimmedKey } : {}),
    };
    const next =
      index >= 0
        ? list.map((entry, idx) => (idx === index ? { ...entry, ...item } : entry))
        : [...list, item];
    await onSaveSonarrs(next, 'Sonarr saved');
  };

  const handleRemove = async () => {
    if (removing) {
      return;
    }
    const ok = await confirm({
      title: `Remove ${cur.name || 'this Sonarr instance'}?`,
      action: 'Remove',
    });
    if (!ok) {
      return;
    }
    setRemoving(true);
    setRemoveError(null);
    try {
      await onSaveSonarrs(
        list.filter((_, idx) => idx !== index),
        'Sonarr removed',
      );
      onClose();
    } catch (caught: unknown) {
      const msg = caught instanceof Error ? caught.message : String(caught);
      setRemoving(false);
      setRemoveError(msg);
      say(msg);
    }
  };

  return (
    <Sheet
      open
      title={index >= 0 ? `Sonarr: ${cur.name ?? ''}` : 'Add Sonarr Instance'}
      action="Save"
      onClose={onClose}
      onSubmit={handleSubmit}
    >
      <div className="group">
        <Field
          name="name"
          label="Name"
          value={name}
          placeholder="sonarr-4k"
          autoComplete="off"
          onChange={(e) => {
            setName(e.target.value);
          }}
        />
        <Field
          name="url"
          label="URL"
          type="url"
          value={url}
          placeholder="http://sonarr:8989"
          onChange={(e) => {
            setUrl(e.target.value);
          }}
        />
        <Field
          name="api_key"
          label="API Key"
          type="password"
          value={apiKey}
          {...(cur.api_key_set ? { placeholder: MASK } : {})}
          onChange={(e) => {
            setApiKey(e.target.value);
          }}
        />
        <Field
          name="downloads"
          label="Downloads Folder"
          value={downloads}
          onChange={(e) => {
            setDownloads(e.target.value);
          }}
        />
        <div className="fcell">
          <label htmlFor={ladderId}>Quality Priority</label>
          <select
            className="field"
            id={ladderId}
            name="quality_ladder"
            value={qualityLadder}
            onChange={(e) => {
              setQualityLadder(e.target.value);
            }}
          >
            {ladders.map(([val, label]) => (
              <option key={val} value={val}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <Field
          name="library_sonarr_root"
          label="Library Folder (Sonarr)"
          value={libSonarr}
          onChange={(e) => {
            setLibSonarr(e.target.value);
          }}
        />
        <Field
          name="library_local_root"
          label="Library Folder (DownStream)"
          value={libLocal}
          onChange={(e) => {
            setLibLocal(e.target.value);
          }}
        />
      </div>
      {index >= 0 ? (
        <div className="stack">
          <button
            className="btn danger block"
            type="button"
            data-sonarr-del=""
            aria-busy={removing ? 'true' : undefined}
            aria-label={removing ? 'Removing' : undefined}
            onClick={() => {
              void handleRemove();
            }}
          >
            {removing ? <span className="spin" /> : 'Remove Instance'}
          </button>
          {removeError ? (
            <p className="fnote bad" id="sn-del-err">
              <Icon name="alert" />
              {removeError}
            </p>
          ) : null}
        </div>
      ) : null}
    </Sheet>
  );
}

export function SonarrSheet({ open, ...rest }: SonarrSheetProps) {
  if (!open) {
    return null;
  }
  return <SonarrSheetContent {...rest} />;
}

/* ---------- Instant Updates Sheet ---------- */

export interface InstantUpdatesSheetProps {
  open: boolean;
  config: SettingsConfig;
  onClose: () => void;
}

function InstantUpdatesSheetContent({
  config,
  onClose,
}: Omit<InstantUpdatesSheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const [sonarr, setSonarr] = useState('');
  const [url, setUrl] = useState(() =>
    typeof location !== 'undefined' ? location.origin : '',
  );

  const handleSubmit = async () => {
    await runtime.http.request('/api/sonarr/connect', {
      method: 'POST',
      body: { sonarr, url: url.trim() },
    });
    say('Instant updates connected');
  };

  return (
    <Sheet
      open
      title="Instant Updates"
      action="Connect"
      onClose={onClose}
      onSubmit={handleSubmit}
    >
      <div className="group">
        <label className="cell">
          Sonarr
          <select
            name="sonarr"
            value={sonarr}
            onChange={(e) => {
              setSonarr(e.target.value);
            }}
          >
            <option value="">{config.settings.sonarr_name || 'Main'}</option>
            {(config.settings.sonarrs ?? []).map((inst) => (
              <option key={inst.name} value={inst.name}>
                {inst.name}
              </option>
            ))}
          </select>
        </label>
        <Field
          name="url"
          label="DownStream Address"
          type="url"
          value={url}
          required
          onChange={(e) => {
            setUrl(e.target.value);
          }}
        />
      </div>
    </Sheet>
  );
}

export function InstantUpdatesSheet({ open, ...rest }: InstantUpdatesSheetProps) {
  if (!open) {
    return null;
  }
  return <InstantUpdatesSheetContent {...rest} />;
}

/* ---------- Change Password Sheet ---------- */

export interface ChangePasswordSheetProps {
  open: boolean;
  onChanged: () => void;
  onClose: () => void;
}

function ChangePasswordSheetContent({
  onChanged,
  onClose,
}: Omit<ChangePasswordSheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');

  const handleSubmit = async () => {
    await runtime.http.request('/api/password', {
      method: 'POST',
      body: { current, new: next },
    });
    say('Password changed');
    onChanged();
  };

  return (
    <Sheet
      open
      title="Change Password"
      action="Save"
      actionDisabled={!current || !next}
      onClose={onClose}
      onSubmit={handleSubmit}
    >
      <div className="group">
        <Field
          name="password"
          label="Current Password"
          type="password"
          value={current}
          autoComplete="current-password"
          onChange={(e) => {
            setCurrent(e.target.value);
          }}
        />
        <Field
          name="new"
          label="New Password"
          type="password"
          value={next}
          autoComplete="new-password"
          onChange={(e) => {
            setNext(e.target.value);
          }}
        />
      </div>
    </Sheet>
  );
}

export function ChangePasswordSheet({ open, ...rest }: ChangePasswordSheetProps) {
  if (!open) {
    return null;
  }
  return <ChangePasswordSheetContent {...rest} />;
}

/* ---------- New API Key Sheet ---------- */

export interface NewApiKeySheetProps {
  open: boolean;
  onCreated: () => void;
  onClose: () => void;
}

function NewApiKeySheetContent({
  onCreated,
  onClose,
}: Omit<NewApiKeySheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const [password, setPassword] = useState('');
  const [createdKey, setCreatedKey] = useState<string | null>(null);
  const keyInputRef = useRef<HTMLInputElement | null>(null);

  if (createdKey !== null) {
    return (
      <Sheet
        open
        title="New API Key"
        action="Done"
        cancel=""
        onClose={() => {
          onCreated();
          onClose();
        }}
        onSubmit={() => {
          onCreated();
        }}
      >
        <div className="group">
          <Field
            name="key"
            label="API Key"
            value={createdKey}
            readOnly
            inputRef={keyInputRef}
            trail={
              <button
                className="btn sm"
                type="button"
                aria-label="Copy API Key"
                onClick={() => {
                  void copyToClipboard(createdKey).catch(() => {
                    keyInputRef.current?.select();
                  });
                }}
              >
                <Icon name="copy" />
                Copy
              </button>
            }
          />
        </div>
      </Sheet>
    );
  }

  return (
    <Sheet
      open
      title="New API Key"
      action="Create"
      actionDisabled={!password}
      onClose={onClose}
      onSubmit={async () => {
        const res = await runtime.http.request<{ key: string }>('/api/api-key/new', {
          method: 'POST',
          body: { password },
        });
        setPassword('');
        setCreatedKey(res.key);
        return false;
      }}
    >
      <div className="group">
        <Field
          name="password"
          label="Password"
          type="password"
          value={password}
          autoComplete="current-password"
          onChange={(e) => {
            setPassword(e.target.value);
          }}
        />
      </div>
    </Sheet>
  );
}

export function NewApiKeySheet({ open, ...rest }: NewApiKeySheetProps) {
  if (!open) {
    return null;
  }
  return <NewApiKeySheetContent {...rest} />;
}

/* ---------- Download Backup Sheet ---------- */

export interface DownloadBackupSheetProps {
  open: boolean;
  onClose: () => void;
}

function DownloadBackupSheetContent({ onClose }: Omit<DownloadBackupSheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);

  const handleSubmit = async () => {
    if (!password || busy) {
      return false;
    }
    setBusy(true);
    try {
      const { name, text } = await runtime.http.request<{ name: string; text: string }>(
        '/api/backup',
        {
          method: 'POST',
          body: { password },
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
      setBusy(false);
      return undefined;
    } catch (caught: unknown) {
      setBusy(false);
      throw caught;
    }
  };

  return (
    <Sheet
      open
      title="Download Backup"
      busy={busy}
      onClose={onClose}
      onSubmit={handleSubmit}
    >
      <div className="group">
        <Field
          name="password"
          label="Password"
          type="password"
          value={password}
          autoComplete="current-password"
          onChange={(e) => {
            setPassword(e.target.value);
          }}
        />
      </div>
      <div className="stack">
        <button
          className="btn primary block lg"
          type="submit"
          aria-disabled={!password && !busy ? 'true' : undefined}
          aria-busy={busy ? 'true' : undefined}
          aria-label={busy ? 'Download' : undefined}
        >
          {busy ? <span className="spin" /> : 'Download'}
        </button>
      </div>
    </Sheet>
  );
}

export function DownloadBackupSheet({ open, ...rest }: DownloadBackupSheetProps) {
  if (!open) {
    return null;
  }
  return <DownloadBackupSheetContent {...rest} />;
}

/* ---------- Restore Backup Sheet ---------- */

export interface RestoreBackupSheetProps {
  open: boolean;
  onRestored: () => Promise<void> | void;
  onClose: () => void;
}

function RestoreBackupSheetContent({
  onRestored,
  onClose,
}: Omit<RestoreBackupSheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const picksRef = useRef(0);
  const mountedRef = useRef(true);

  const [pickedName, setPickedName] = useState<string | null>(null);
  const [chosenFile, setChosenFile] = useState<ChosenFile | null>(null);
  const [readError, setReadError] = useState<string | null>(null);
  const [password, setPassword] = useState('');
  const [needsPassphrase, setNeedsPassphrase] = useState(false);
  const [passphrase, setPassphrase] = useState('');
  const [submitError, setSubmitError] = useState<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const handleFileChange = async () => {
    const input = fileInputRef.current;
    if (!input) {
      return;
    }
    const picked = input.files?.[0];
    if (!picked) {
      return;
    }
    const mine = ++picksRef.current;
    const reading = readChosenFile(picked).catch((caught: unknown) =>
      caught instanceof Error ? caught : new Error(String(caught)),
    );
    input.value = '';
    const result = await reading;
    if (!mountedRef.current || !result || mine !== picksRef.current) {
      return;
    }
    setSubmitError(null);
    setNeedsPassphrase(false);
    setPassphrase('');
    setPickedName(picked.name);
    if (result instanceof Error) {
      setChosenFile(null);
      setReadError(result.message);
      say(result.message);
    } else {
      setChosenFile(result);
      setReadError(null);
    }
  };

  const canSubmit = Boolean(chosenFile && password && (!needsPassphrase || passphrase));

  const handleSubmit = async () => {
    if (!chosenFile || !canSubmit) {
      return false;
    }
    setSubmitError(null);
    try {
      await runtime.http.request('/api/restore', {
        method: 'POST',
        body: {
          password,
          ...(needsPassphrase ? { passphrase } : {}),
          text: chosenFile.text,
        },
      });
    } catch (caught: unknown) {
      const msg = caught instanceof Error ? caught.message : String(caught);
      if (/passphrase/i.test(msg) && !needsPassphrase) {
        setNeedsPassphrase(true);
      }
      setSubmitError(msg);
      return false;
    }
    say('Backup restored');
    await onRestored();
    return undefined;
  };

  return (
    <Sheet
      open
      title="Restore From Backup"
      action="Restore"
      actionDisabled={!canSubmit}
      error={submitError}
      onClose={onClose}
      onSubmit={handleSubmit}
    >
      <input
        ref={fileInputRef}
        type="file"
        accept=".yaml,.yml,.enc"
        hidden
        onChange={() => {
          void handleFileChange();
        }}
      />
      <div className="group">
        <div className="cell">
          <div data-file="">
            {pickedName ? (
              <>
                <div>{pickedName}</div>
                {chosenFile ? (
                  <div className="s">{String(Math.ceil(chosenFile.size / 1024))} KB</div>
                ) : readError ? (
                  <div className="s bad">{readError}</div>
                ) : null}
              </>
            ) : (
              'Backup'
            )}
          </div>
          <div className="trail">
            <button
              className="btn sm"
              type="button"
              data-choose=""
              onClick={() => {
                fileInputRef.current?.click();
              }}
            >
              Choose File
            </button>
          </div>
        </div>
      </div>
      <div className="group" data-secrets="">
        <Field
          name="password"
          label="Password"
          type="password"
          value={password}
          autoComplete="current-password"
          onChange={(e) => {
            setPassword(e.target.value);
            if (submitError !== null) {
              setSubmitError(null);
            }
          }}
        />
        {needsPassphrase ? (
          <Field
            name="passphrase"
            label="Passphrase"
            type="password"
            value={passphrase}
            autoComplete="off"
            onChange={(e) => {
              setPassphrase(e.target.value);
              if (submitError !== null) {
                setSubmitError(null);
              }
            }}
          />
        ) : null}
      </div>
    </Sheet>
  );
}

export function RestoreBackupSheet({ open, ...rest }: RestoreBackupSheetProps) {
  if (!open) {
    return null;
  }
  return <RestoreBackupSheetContent {...rest} />;
}

/* ---------- What's New Sheet ---------- */

export interface ChangelogRelease {
  version: string;
  date?: string;
  changes?: Array<string | { text: string }>;
}

export interface ChangelogData {
  installed?: string;
  releases?: ChangelogRelease[];
}

export interface WhatsNewSheetProps {
  data: ChangelogData | null;
  onClose: () => void;
}

export function WhatsNewSheet({ data, onClose }: WhatsNewSheetProps) {
  if (!data) {
    return null;
  }
  const releases = (data.releases ?? []).slice(0, 8);
  return (
    <Sheet
      open
      title={`What’s New · v${data.installed ?? ''}`}
      cancel=""
      action="Done"
      onClose={onClose}
      onSubmit={() => undefined}
    >
      {releases.length > 0 ? (
        releases.map((release) => (
          <div className="group" key={release.version}>
            <div className="cell">
              <div>
                <div className="t">v{release.version}</div>
                <div className="s">{release.date ?? ''}</div>
              </div>
            </div>
            {(release.changes ?? []).slice(0, 6).map((item, idx) => (
              <div className="cell" key={idx}>
                <div className="s">{typeof item === 'string' ? item : item.text}</div>
              </div>
            ))}
          </div>
        ))
      ) : (
        <div className="group">
          <div className="cell">
            <span className="quiet">No release notes found.</span>
          </div>
        </div>
      )}
    </Sheet>
  );
}
