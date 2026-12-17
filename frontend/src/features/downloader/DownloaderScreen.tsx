import { Link, useNavigate } from '@tanstack/react-router';
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
  type SyntheticEvent,
} from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState, type AppRuntime } from '../../app/index';
import {
  Banner,
  EmptyState,
  FailedScreen,
  Field,
  Glyph,
  Icon,
  PasswordSheet,
  ProgressBar,
  Sheet,
  Skeleton,
  say,
  size,
  time,
  useConfirm,
  when,
} from '../../ui/index';

export interface DownloaderScreenProps {
  view?: 'yaml';
}

/* ---------- Per-runtime restartNext flag ---------- */

const restartNextMap = new WeakMap<AppRuntime, { pending: boolean }>();

function getRestartFlag(runtime: AppRuntime): { pending: boolean } {
  const existing = restartNextMap.get(runtime);
  if (existing) {
    return existing;
  }
  const created = { pending: false };
  restartNextMap.set(runtime, created);
  runtime.registerResetHook(() => {
    created.pending = false;
  });
  return created;
}

function consumeRestartPending(runtime: AppRuntime): boolean {
  const flag = getRestartFlag(runtime);
  const was = flag.pending;
  flag.pending = false;
  return was;
}

function markRestartPending(runtime: AppRuntime): void {
  getRestartFlag(runtime).pending = true;
}

function toStr(value: unknown, fallback = ''): string {
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'number') {
    return String(value);
  }
  return fallback;
}

/* ---------- Types ---------- */

interface DownloaderJob {
  id: string;
  title: string;
  service: string;
  status: string;
  progress?: number;
}

interface DownloaderTool {
  name: string;
  installed: boolean;
  required?: boolean;
}

interface DownloaderCap {
  name: string;
  ok: boolean;
  why?: string;
}

interface DownloaderStatus {
  ok: boolean;
  error?: string;
  mode?: string;
  version?: string;
  latest?: string;
  address?: string;
  since?: string;
  services?: number;
  jobs?: DownloaderJob[];
  tools?: DownloaderTool[];
  caps?: DownloaderCap[];
  errors?: Record<string, number>;
}

interface DownloaderSettingsPayload {
  exists?: boolean;
  read_only?: boolean;
  base?: string;
  restart?: boolean;
  advanced?: string[];
  settings?: Record<string, unknown>;
  serve?: Record<string, unknown>;
}

interface UpkeepRowState {
  busy: boolean;
  note?: string;
  bad?: boolean;
}

const UPKEEP: ReadonlyArray<readonly [string, string, string]> = [
  ['clear-cache', 'Cache and Sign-Ins', 'Clear'],
  ['clear-temp', 'Temporary Files', 'Clear'],
  ['refresh-services', 'Service List', 'Refresh'],
  ['clear-finished', 'Finished Jobs', 'Clear'],
];

function initialsOf(label: string): string {
  return label
    .split(/\s+/)
    .map((w) => w[0] ?? '')
    .join('')
    .slice(0, 2)
    .toUpperCase();
}

function parseJobTitle(title: string): readonly [string, string] {
  const match = /^(.*?)\s+(S\d+E\d+)$/.exec(title);
  if (match) {
    return [match[1] ?? title, match[2] ?? ''];
  }
  return [title, ''];
}

/* ---------- Downloader Settings Sub-form ---------- */

interface DownloaderSettingsFormProps {
  ds: DownloaderSettingsPayload;
  note: { bad: boolean; text: string } | null;
  onSaved: (next: DownloaderSettingsPayload, note: { bad: boolean; text: string }) => void;
  onError: (note: { bad: boolean; text: string }) => void;
}

function DownloaderSettingsForm({ ds, note, onSaved, onError }: DownloaderSettingsFormProps) {
  const runtime = useAppRuntime();
  const s = ds.settings ?? {};
  const sv = ds.serve ?? {};
  const adv = new Set(ds.advanced ?? []);

  const [tag, setTag] = useState(toStr(s['tag']));
  const [tagGroupName, setTagGroupName] = useState(Boolean(s['tag_group_name']));
  const [tagImdbTmdb, setTagImdbTmdb] = useState(Boolean(s['tag_imdb_tmdb']));
  const [decryption, setDecryption] = useState(toStr(s['decryption'], 'shaka'));
  const [existingFilePolicy, setExistingFilePolicy] = useState(
    toStr(s['existing_file_policy'], 'replace'),
  );
  const [tvdbOrder, setTvdbOrder] = useState(toStr(s['tvdb_order']));
  const [decryptSegments, setDecryptSegments] = useState(Boolean(s['decrypt_segments']));
  const [mergeSegments, setMergeSegments] = useState(Boolean(s['merge_segments']));
  const [verifyKeys, setVerifyKeys] = useState(Boolean(s['verify_keys_before_download']));
  const [continueDl, setContinueDl] = useState(Boolean(s['continue_downloads']));
  const [titleCacheEnabled, setTitleCacheEnabled] = useState(Boolean(s['title_cache_enabled']));
  const [titleCacheTime, setTitleCacheTime] = useState(toStr(s['title_cache_time'], '1800'));
  const [maxConcurrent, setMaxConcurrent] = useState(
    toStr(sv['max_concurrent_downloads'], '1'),
  );
  const [jobRetention, setJobRetention] = useState(toStr(sv['job_retention_hours'], '24'));
  const [historyLimit, setHistoryLimit] = useState(toStr(sv['history_limit'], '100'));
  const [updateChecks, setUpdateChecks] = useState(Boolean(s['update_checks']));
  const [debug, setDebug] = useState(Boolean(s['debug']));
  const [debugKeys, setDebugKeys] = useState(Boolean(s['debug_keys']));
  const [debugRequests, setDebugRequests] = useState(Boolean(s['debug_requests']));
  const [saving, setSaving] = useState(false);

  const handleSubmit = async (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (saving) {
      return;
    }
    const nextSettings: Record<string, unknown> = {
      tag,
      tag_group_name: tagGroupName,
      tag_imdb_tmdb: tagImdbTmdb,
      ...(!adv.has('decryption') ? { decryption } : {}),
      existing_file_policy: existingFilePolicy,
      tvdb_order: tvdbOrder,
      decrypt_segments: decryptSegments,
      merge_segments: mergeSegments,
      verify_keys_before_download: verifyKeys,
      continue_downloads: continueDl,
      title_cache_enabled: titleCacheEnabled,
      title_cache_time: Number(titleCacheTime),
      update_checks: updateChecks,
      debug,
      debug_keys: debugKeys,
      debug_requests: debugRequests,
    };
    const nextServe: Record<string, number> = {
      max_concurrent_downloads: Number(maxConcurrent),
      job_retention_hours: Number(jobRetention),
      history_limit: Number(historyLimit),
    };

    const settingsDiff: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(nextSettings)) {
      if (v !== s[k]) {
        settingsDiff[k] = v;
      }
    }
    const serveDiff: Record<string, number> = {};
    for (const [k, v] of Object.entries(nextServe)) {
      if (v !== Number(sv[k])) {
        serveDiff[k] = v;
      }
    }

    setSaving(true);
    try {
      const res = await runtime.http.request<DownloaderSettingsPayload>(
        '/api/downloader/settings',
        {
          method: 'PUT',
          body: {
            settings: settingsDiff,
            serve: serveDiff,
            ...(ds.base ? { base: ds.base } : {}),
          },
        },
      );
      setSaving(false);
      onSaved(res, {
        bad: false,
        text: res.restart
          ? 'Saved. Restart Downloader to apply serve changes.'
          : 'Saved and applied.',
      });
      say('Downloader settings saved');
    } catch (caught: unknown) {
      setSaving(false);
      const msg = caught instanceof Error ? caught.message : String(caught);
      onError({ bad: true, text: msg });
      say(msg);
    }
  };

  return (
    <section aria-labelledby="un-s">
      <div className="sec">
        <h2 id="un-s">Downloader Settings</h2>
      </div>
      <form
        id="f-dlset"
        className="group"
        noValidate
        onSubmit={(e) => {
          void handleSubmit(e);
        }}
      >
        <Field
          name="tag"
          label="Group Tag"
          value={tag}
          autoComplete="off"
          spellCheck={false}
          onChange={(e) => {
            setTag(e.target.value);
          }}
        />
        <label className="cell">
          <span>Include Group Tag in Name</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="tag_group_name"
            checked={tagGroupName}
            onChange={(e) => {
              setTagGroupName(e.target.checked);
            }}
          />
        </label>
        <label className="cell">
          <span>Tag IMDb / TMDB IDs</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="tag_imdb_tmdb"
            checked={tagImdbTmdb}
            onChange={(e) => {
              setTagImdbTmdb(e.target.checked);
            }}
          />
        </label>
        {adv.has('decryption') ? (
          <Link className="cell go" to="/settings/downloader/yaml">
            <div>
              <div className="t">Decryption</div>
              <div className="s">Per-service map in downstream.yaml</div>
            </div>
            <span className="trail">
              Edit YAML
              <Icon name="chev" className="chev" />
            </span>
          </Link>
        ) : (
          <div className="fcell">
            <label htmlFor="ds-decryption">Decryption</label>
            <select
              className="field"
              id="ds-decryption"
              name="decryption"
              value={decryption}
              onChange={(e) => {
                setDecryption(e.target.value);
              }}
            >
              <option value="shaka">Shaka Packager</option>
              <option value="mp4decrypt">mp4decrypt</option>
            </select>
          </div>
        )}
        <div className="fcell">
          <label htmlFor="ds-existing_file_policy">Existing File Policy</label>
          <select
            className="field"
            id="ds-existing_file_policy"
            name="existing_file_policy"
            value={existingFilePolicy}
            onChange={(e) => {
              setExistingFilePolicy(e.target.value);
            }}
          >
            <option value="replace">Replace</option>
            <option value="skip">Skip</option>
            <option value="keep_both">Keep Both</option>
          </select>
        </div>
        <div className="fcell">
          <label htmlFor="ds-tvdb_order">Default TVDB Order</label>
          <select
            className="field"
            id="ds-tvdb_order"
            name="tvdb_order"
            value={tvdbOrder}
            onChange={(e) => {
              setTvdbOrder(e.target.value);
            }}
          >
            <option value="">Default</option>
            <option value="official">Official</option>
            <option value="dvd">DVD</option>
            <option value="absolute">Absolute</option>
            <option value="alternate">Alternate</option>
            <option value="regional">Regional</option>
          </select>
        </div>
        <label className="cell">
          <span>Decrypt Segments</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="decrypt_segments"
            checked={decryptSegments}
            onChange={(e) => {
              setDecryptSegments(e.target.checked);
            }}
          />
        </label>
        <label className="cell">
          <span>Merge Segments</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="merge_segments"
            checked={mergeSegments}
            onChange={(e) => {
              setMergeSegments(e.target.checked);
            }}
          />
        </label>
        <label className="cell">
          <span>Verify Keys Before Download</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="verify_keys_before_download"
            checked={verifyKeys}
            onChange={(e) => {
              setVerifyKeys(e.target.checked);
            }}
          />
        </label>
        <label className="cell">
          <span>Continue Interrupted Downloads</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="continue_downloads"
            checked={continueDl}
            onChange={(e) => {
              setContinueDl(e.target.checked);
            }}
          />
        </label>
        <label className="cell">
          <span>Title Cache Enabled</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="title_cache_enabled"
            checked={titleCacheEnabled}
            onChange={(e) => {
              setTitleCacheEnabled(e.target.checked);
            }}
          />
        </label>
        <Field
          name="title_cache_time"
          label="Title Cache TTL (seconds)"
          type="number"
          min={0}
          max={604800}
          value={titleCacheTime}
          onChange={(e) => {
            setTitleCacheTime(e.target.value);
          }}
        />
        <Field
          name="serve_max_concurrent_downloads"
          label="Max Concurrent Downloads"
          type="number"
          min={1}
          max={16}
          value={maxConcurrent}
          onChange={(e) => {
            setMaxConcurrent(e.target.value);
          }}
        />
        <Field
          name="serve_job_retention_hours"
          label="Job Retention (hours)"
          type="number"
          min={1}
          max={720}
          value={jobRetention}
          onChange={(e) => {
            setJobRetention(e.target.value);
          }}
        />
        <Field
          name="serve_history_limit"
          label="Serve History Limit"
          type="number"
          min={10}
          max={5000}
          value={historyLimit}
          onChange={(e) => {
            setHistoryLimit(e.target.value);
          }}
        />
        <label className="cell">
          <span>Update Checks</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="update_checks"
            checked={updateChecks}
            onChange={(e) => {
              setUpdateChecks(e.target.checked);
            }}
          />
        </label>
        <label className="cell">
          <span>Downloader Debug</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="debug"
            checked={debug}
            onChange={(e) => {
              setDebug(e.target.checked);
            }}
          />
        </label>
        <label className="cell">
          <span>Debug Keys</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="debug_keys"
            checked={debugKeys}
            onChange={(e) => {
              setDebugKeys(e.target.checked);
            }}
          />
        </label>
        <label className="cell">
          <span>Debug Requests</span>
          <input
            className="switch"
            type="checkbox"
            role="switch"
            name="debug_requests"
            checked={debugRequests}
            onChange={(e) => {
              setDebugRequests(e.target.checked);
            }}
          />
        </label>
        <div className="cell">
          <span />
          <button
            className="btn primary sm"
            type="submit"
            aria-busy={saving ? 'true' : undefined}
            aria-label={saving ? 'Saving' : undefined}
          >
            {saving ? <span className="spin" /> : 'Save Settings'}
          </button>
        </div>
      </form>
      {note ? (
        <p className={`fnote${note.bad ? ' bad' : ''}`} role={note.bad ? 'alert' : 'status'}>
          {note.bad ? <Icon name="alert" /> : null}
          {note.text}
        </p>
      ) : null}
    </section>
  );
}

/* ---------- Tools View ---------- */

function DownloaderToolsView() {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const svcRef = useRef(svc);
  useEffect(() => {
    svcRef.current = svc;
  }, [svc]);
  const confirm = useConfirm();

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [dl, setDl] = useState<DownloaderStatus | null>(null);
  const [ds, setDs] = useState<DownloaderSettingsPayload | null>(null);
  const [dsNote, setDsNote] = useState<{ bad: boolean; text: string } | null>(null);
  const [logText, setLogText] = useState('');
  const [logError, setLogError] = useState('');
  const [reloadingLog, setReloadingLog] = useState(false);
  const [usedServices, setUsedServices] = useState<string[]>([]);
  const [restarting, setRestarting] = useState(false);
  const [restartError, setRestartError] = useState('');
  const [retryingReach, setRetryingReach] = useState(false);

  const [upkeepStates, setUpkeepStates] = useState<Record<string, UpkeepRowState>>({});
  const [cacheStates, setCacheStates] = useState<Record<string, UpkeepRowState>>({});
  const [cancellingJob, setCancellingJob] = useState<Record<string, boolean>>({});
  const [jobErrors, setJobErrors] = useState<Record<string, string>>({});

  const mountedRef = useRef(true);
  const restartBannerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    if (restartError) {
      restartBannerRef.current?.querySelector<HTMLElement>('.callout')?.focus();
    }
  }, [restartError]);

  const triggerRestart = useCallback(async () => {
    const ok = await confirm({
      title: 'Restart Downloader?',
      action: 'Restart',
      text: 'Downloads running in Downloader stop.',
    });
    if (!ok || !mountedRef.current) {
      return;
    }
    setRestarting(true);
    setRestartError('');
    try {
      await runtime.http.request('/api/downloader/restart', { method: 'POST', body: {} });
      setRestarting(false);
      say('Downloader restarted');
      // Reload fresh status after restart
      setReloadTick((n) => n + 1);
    } catch (caught: unknown) {
      setRestarting(false);
      setRestartError(caught instanceof Error ? caught.message : String(caught));
    }
  }, [confirm, runtime]);

  const load = useCallback(async () => {
    const askRestart = consumeRestartPending(runtime);
    try {
      const [status, logs, cookies, dlset] = await Promise.all([
        runtime.http.request<{ downloader: DownloaderStatus }>('/api/status?full=1'),
        runtime.http
          .request<{ log: string }>('/api/downloader/log')
          .catch((e: unknown) => (e instanceof Error ? e : new Error(String(e)))),
        runtime.http
          .request<{ used?: string[] }>('/api/cookies')
          .catch(() => ({ used: [] as string[] })),
        runtime.http
          .request<DownloaderSettingsPayload>('/api/downloader/settings')
          .catch(() => null),
      ]);
      if (!mountedRef.current) {
        return;
      }
      const nextDl = status.downloader;
      setDl(nextDl);
      setDs(dlset);
      if (logs instanceof Error) {
        setLogText('');
        setLogError(logs.message);
      } else {
        setLogText(logs.log);
        setLogError('');
      }
      const sortedUsed = [...(cookies.used ?? [])].sort((a, b) =>
        svcRef.current(a).localeCompare(svcRef.current(b)),
      );
      setUsedServices(sortedUsed);
      setLoadError(null);
      setLoading(false);

      if (askRestart && nextDl.mode === 'local' && nextDl.ok) {
        void triggerRestart();
      }
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      setLoading(false);
      setLoadError(caught instanceof Error ? caught.message : String(caught));
    }
  }, [runtime, triggerRestart]);

  useEffect(() => {
    let cancelled = false;
    void Promise.resolve().then(() => {
      if (!cancelled) {
        void load();
      }
    });
    return () => {
      cancelled = true;
    };
  }, [load, reloadTick]);

  const runUpkeep = async (
    key: string,
    path: string,
    doneWord: string,
    isCache: boolean,
  ) => {
    if (key === 'clear-cache' && !isCache) {
      const ok = await confirm({
        title: 'Clear Downloader’s Cache?',
        action: 'Clear Cache',
        text: 'Services sign in and fetch their keys again on the next download.',
      });
      if (!ok || !mountedRef.current) {
        return;
      }
    }
    const setMap = isCache ? setCacheStates : setUpkeepStates;
    setMap((prev) => ({ ...prev, [key]: { ...(prev[key] ?? {}), busy: true } }));
    try {
      const ans = await runtime.http.request<{ freed_bytes?: number }>(path, {
        method: 'POST',
        body: {},
      });
      if (!mountedRef.current) {
        return;
      }
      const text = ans.freed_bytes ? `Freed ${size(ans.freed_bytes)}` : doneWord;
      setMap((prev) => ({ ...prev, [key]: { busy: false, note: text, bad: false } }));
      say(text);
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const msg = caught instanceof Error ? caught.message : String(caught);
      setMap((prev) => ({ ...prev, [key]: { busy: false, note: msg, bad: true } }));
      say(msg);
    }
  };

  const handleReloadLog = async () => {
    if (reloadingLog) {
      return;
    }
    setReloadingLog(true);
    try {
      const ans = await runtime.http.request<{ log: string }>('/api/downloader/log');
      if (!mountedRef.current) {
        return;
      }
      setLogText(ans.log);
      setLogError('');
      say('Log reloaded');
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      setLogText('');
      setLogError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      if (mountedRef.current) {
        setReloadingLog(false);
      }
    }
  };

  const handleCancelJob = async (jobId: string) => {
    if (cancellingJob[jobId]) {
      return;
    }
    setCancellingJob((prev) => ({ ...prev, [jobId]: true }));
    try {
      await runtime.http.request(`/api/downloader/jobs/${encodeURIComponent(jobId)}/cancel`, {
        method: 'POST',
        body: {},
      });
      if (!mountedRef.current) {
        return;
      }
      say('Cancelled');
      await load();
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const msg = caught instanceof Error ? caught.message : String(caught);
      setJobErrors((prev) => ({ ...prev, [jobId]: msg }));
      say(msg);
    } finally {
      if (mountedRef.current) {
        setCancellingJob((prev) => ({ ...prev, [jobId]: false }));
      }
    }
  };

  const backNav = (
    <div className="navrow">
      <Link className="back" to="/settings/connections">
        <Icon name="back" />
        Connections
      </Link>
    </div>
  );

  if (loadError !== null) {
    return (
      <FailedScreen
        label="Downloader"
        title="Can’t Load Downloader"
        message={loadError}
        onRetry={() => {
          setLoading(true);
          setLoadError(null);
          void load();
        }}
      />
    );
  }

  if (loading || !dl) {
    return (
      <>
        {backNav}
        <div className="titlebar pg">
          <h1 className="large" id="view-h" tabIndex={-1}>
            Downloader
          </h1>
        </div>
        <div className="two flush">
          <div>
            <Skeleton rows={4} />
            <div className="sec">
              <h2>Jobs</h2>
            </div>
            <Skeleton rows={2} />
          </div>
          <div>
            <div className="sec">
              <h2>Log</h2>
            </div>
            <div className="group sk ulog-sk" aria-hidden="true" />
          </div>
        </div>
        <span className="sr" role="status">
          Checking Downloader
        </span>
      </>
    );
  }

  const isLocal = dl.mode === 'local';
  const topHeader = (
    <>
      {backNav}
      <div className="titlebar pg">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Downloader
        </h1>
        {isLocal ? (
          <div className="tb-acts">
            <button
              type="button"
              className="btn"
              data-restart=""
              disabled={restarting}
              onClick={() => {
                void triggerRestart();
              }}
            >
              {restarting ? (
                <>
                  <span className="spin" aria-hidden="true" />
                  Restarting
                </>
              ) : (
                <>
                  <Icon name="retry" />
                  Restart
                </>
              )}
            </button>
          </div>
        ) : null}
      </div>
      <div ref={restartBannerRef}>
        {restartError ? (
          <Banner tone="bad" icon="x" title="Not Restarted" text={restartError} />
        ) : null}
      </div>
    </>
  );

  if (!dl.ok || dl.error) {
    return (
      <>
        {topHeader}
        <EmptyState
          icon="alert"
          title="Can’t Reach Downloader"
          text={dl.error ?? ''}
          bad
          action={
            <button
              type="button"
              className="btn primary"
              data-again=""
              aria-busy={retryingReach ? 'true' : undefined}
              aria-label={retryingReach ? 'Trying Again' : undefined}
              onClick={() => {
                if (retryingReach) {
                  return;
                }
                setRetryingReach(true);
                void load().finally(() => {
                  if (mountedRef.current) {
                    setRetryingReach(false);
                  }
                });
              }}
            >
              {retryingReach ? <span className="spin" /> : 'Try Again'}
            </button>
          }
        />
      </>
    );
  }

  const jobs = dl.jobs ?? [];
  const toolsList = dl.tools ?? [];
  const capsList = dl.caps ?? [];
  const dlErrors = dl.errors ?? {};

  return (
    <>
      {topHeader}
      <div className="two flush">
        <div>
          <div className="group">
            {restarting ? (
              <div className="cell">
                <span className="status">
                  <span className="spin" aria-hidden="true" />
                  Restarting Downloader
                </span>
              </div>
            ) : null}
            <div className="cell">
              <span>Version</span>
              <span className="trail">
                <span className="num">{dl.version ?? ''}</span>
                {dl.latest ? <span className="status warn">{dl.latest} Available</span> : null}
              </span>
            </div>
            <div className="cell">
              <span>Runs</span>
              <span className="trail ell">
                {isLocal
                  ? 'Local'
                  : `Remote · ${(dl.address ?? '').replace(/^https?:\/\//, '')}`}
              </span>
            </div>
            {isLocal && dl.since ? (
              <div className="cell">
                <span>Running Since</span>
                <span className="trail num">{when(dl.since)}</span>
              </div>
            ) : null}
            <div className="cell">
              <span>Services</span>
              <span className="trail num">{dl.services ?? 0}</span>
            </div>
            <Link className="cell go" to="/settings/downloader/yaml">
              <span>downstream.yaml</span>
              <span className="trail">
                <Icon name="chev" className="chev" />
              </span>
            </Link>
          </div>

          {ds && ds.exists && !ds.read_only ? (
            <DownloaderSettingsForm
              key={ds.base ?? 'ds'}
              ds={ds}
              note={dsNote}
              onSaved={(next, nextNote) => {
                setDs(next);
                setDsNote(nextNote);
              }}
              onError={(nextNote) => {
                setDsNote(nextNote);
              }}
            />
          ) : null}

          <section aria-labelledby="un-j">
            <div className="sec">
              <h2 id="un-j">
                Jobs <span className="n num">{jobs.length}</span>
              </h2>
            </div>
            <div className="group">
              {jobs.length > 0 ? (
                jobs.map((job) => {
                  const [name, code] = parseJobTitle(job.title);
                  const downloading = job.status === 'downloading';
                  const prog = Math.max(0, Math.min(100, Number(job.progress) || 0));
                  const progInt = Math.floor(prog);
                  const isCancelling = Boolean(cancellingJob[job.id]);
                  const jobErr = jobErrors[job.id];
                  return (
                    <div className="cell lead ujob" key={job.id}>
                      <span className="mono sm" aria-hidden="true">
                        {initialsOf(svc(job.service))}
                      </span>
                      <div>
                        <div className="t clamp2">{name}</div>
                        {downloading ? (
                          <ProgressBar value={progInt} max={100} label={job.title} />
                        ) : null}
                        <div className="s">
                          {code ? (
                            <>
                              <span className="num">{code}</span> ·{' '}
                            </>
                          ) : null}
                          {svc(job.service)} ·{' '}
                          {downloading ? <span className="num">{progInt}%</span> : 'Queued'}
                        </div>
                        {jobErr ? <div className="s bad">{jobErr}</div> : null}
                      </div>
                      <button
                        type="button"
                        className="icon-btn"
                        data-cancel={job.id}
                        aria-label={isCancelling ? 'Cancelling' : `Cancel ${job.title}`}
                        aria-busy={isCancelling ? 'true' : undefined}
                        onClick={() => {
                          void handleCancelJob(job.id);
                        }}
                      >
                        {isCancelling ? <span className="spin" /> : <Icon name="x" />}
                      </button>
                    </div>
                  );
                })
              ) : (
                <div className="cell">
                  <span className="quiet">No Jobs</span>
                </div>
              )}
            </div>
          </section>

          <section aria-labelledby="un-m">
            <div className="sec">
              <h2 id="un-m">Maintenance</h2>
            </div>
            <div className="group">
              {UPKEEP.map(([key, label, verb]) => {
                const st = upkeepStates[key];
                const isBusy = Boolean(st?.busy);
                const busyWord = key === 'refresh-services' ? 'Refreshing' : 'Clearing';
                const doneWord = key === 'refresh-services' ? 'Reloaded' : 'Cleared';
                return (
                  <div className="cell" key={key}>
                    <div>
                      <div>{label}</div>
                      <div
                        className={st?.note ? `s ${st.bad ? 'bad' : 'ok-t'}` : 's'}
                        data-note=""
                        hidden={!st?.note}
                      >
                        {st?.note ?? ''}
                      </div>
                    </div>
                    <span className="trail">
                      <button
                        type="button"
                        className="btn sm"
                        data-upkeep={key}
                        aria-label={isBusy ? busyWord : `${verb} ${label}`}
                        aria-busy={isBusy ? 'true' : undefined}
                        aria-disabled={isBusy ? 'true' : undefined}
                        onClick={() => {
                          void runUpkeep(
                            key,
                            `/api/downloader/maintenance/${key}`,
                            doneWord,
                            false,
                          );
                        }}
                      >
                        {isBusy ? (
                          <>
                            <span className="spin" aria-hidden="true" />
                            {busyWord}
                          </>
                        ) : (
                          verb
                        )}
                      </button>
                    </span>
                  </div>
                );
              })}
            </div>
          </section>

          {usedServices.length > 0 ? (
            <section aria-labelledby="un-c">
              <div className="sec">
                <h2 id="un-c">Service Cache</h2>
              </div>
              <div className="group">
                {usedServices.map((tag) => {
                  const st = cacheStates[tag];
                  const isBusy = Boolean(st?.busy);
                  const errCount = dlErrors[tag] ?? 0;
                  const defaultNote =
                    errCount > 0
                      ? `${String(errCount)} ${errCount === 1 ? 'error' : 'errors'} since serve started`
                      : '';
                  const shownNote = st?.note ?? defaultNote;
                  const noteClass = st?.note ? `s ${st.bad ? 'bad' : 'ok-t'}` : 's';
                  return (
                    <div className="cell" key={tag}>
                      <div>
                        <div>{svc(tag)}</div>
                        <div className={noteClass} data-note="" hidden={!shownNote}>
                          {shownNote}
                        </div>
                      </div>
                      <span className="trail">
                        <button
                          type="button"
                          className="btn sm"
                          data-cache={tag}
                          aria-label={isBusy ? 'Clearing' : `Clear the ${svc(tag)} cache`}
                          aria-busy={isBusy ? 'true' : undefined}
                          aria-disabled={isBusy ? 'true' : undefined}
                          onClick={() => {
                            void runUpkeep(
                              tag,
                              `/api/downloader/cache/${encodeURIComponent(tag)}/clear`,
                              'Cleared',
                              true,
                            );
                          }}
                        >
                          {isBusy ? (
                            <>
                              <span className="spin" aria-hidden="true" />
                              Clearing
                            </>
                          ) : (
                            'Clear'
                          )}
                        </button>
                      </span>
                    </div>
                  );
                })}
              </div>
            </section>
          ) : null}
        </div>

        <div>
          <section aria-labelledby="un-l">
            <div className="sec">
              <h2 id="un-l">Log</h2>
              {!logError ? (
                <button
                  type="button"
                  className="btn sm"
                  data-log=""
                  aria-busy={reloadingLog ? 'true' : undefined}
                  aria-label={reloadingLog ? 'Reloading the log' : undefined}
                  onClick={() => {
                    void handleReloadLog();
                  }}
                >
                  {reloadingLog ? <span className="spin" /> : 'Reload'}
                </button>
              ) : null}
            </div>
            {logError ? (
              <div className="group">
                <div className="inline-err">
                  <Icon name="alert" />
                  <span>{logError}</span>
                </div>
                <Link className="cell go" to="/settings/downloader/yaml">
                  <span>Open downstream.yaml</span>
                  <span className="trail">
                    <Icon name="chev" className="chev" />
                  </span>
                </Link>
              </div>
            ) : (
              <div className="group">
                <pre className="log ulog" role="log" aria-label="Downloader log" tabIndex={0}>
                  {logText}
                </pre>
              </div>
            )}
          </section>

          <section aria-labelledby="un-t">
            <div className="sec">
              <h2 id="un-t">Tools</h2>
            </div>
            <div className="group">
              {toolsList.map((tool) => (
                <div className="cell" key={tool.name}>
                  <span>{tool.name}</span>
                  <span className="trail">
                    {tool.installed ? (
                      <span className="status ok">
                        <Glyph tone="ok" icon="check" />
                        Installed
                      </span>
                    ) : tool.required ? (
                      <span className="status bad">
                        <Glyph tone="bad" icon="x" />
                        Missing
                      </span>
                    ) : (
                      <span className="status">Not Installed</span>
                    )}
                  </span>
                </div>
              ))}
            </div>
          </section>

          <section aria-labelledby="un-f">
            <div className="sec">
              <h2 id="un-f">Features</h2>
            </div>
            <div className="group">
              {capsList.map((cap) => (
                <div className="cell" key={cap.name}>
                  <div>
                    <div>{cap.name}</div>
                    {!cap.ok && cap.why ? <div className="s">{cap.why}</div> : null}
                  </div>
                  <span className="trail">
                    {cap.ok ? (
                      <span className="status ok">
                        <Glyph tone="ok" icon="check" />
                        <span className="sr">Available</span>
                      </span>
                    ) : (
                      <span className="status">
                        <Glyph tone="neutral" icon="x" />
                        <span className="sr">Unavailable</span>
                      </span>
                    )}
                  </span>
                </div>
              ))}
            </div>
          </section>
        </div>
      </div>
    </>
  );
}

/* ---------- YAML Diff Helper ---------- */

const DIFF_MAX = 6;

function YamlDiff({ before, after }: { before: string; after: string }) {
  const a = before.split('\n');
  const b = after.split('\n');
  let start = 0;
  let end = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) {
    start += 1;
  }
  while (
    end < a.length - start &&
    end < b.length - start &&
    a[a.length - 1 - end] === b[b.length - 1 - end]
  ) {
    end += 1;
  }
  const was = a.slice(start, a.length - end);
  const now = b.slice(start, b.length - end);

  if (was.length === 0 && now.length === 0) {
    return (
      <>
        <h3 className="subh">Changes</h3>
        <div className="group">
          <div className="cell">
            <span className="quiet">Same as the saved file</span>
          </div>
        </div>
      </>
    );
  }

  const count = Math.max(was.length, now.length);
  const more = (n: number) => `${String(n)} more ${n === 1 ? 'line' : 'lines'}`;
  const renderBlock = (label: string, lines: string[]) => (
    <div className="cell">
      <div>
        <div className="s">{label}</div>
        <div className="mt diffl">
          {lines.length > 0 ? (
            lines.slice(0, DIFF_MAX).join('\n')
          ) : (
            <span className="quiet">Nothing</span>
          )}
        </div>
        {lines.length > DIFF_MAX ? <div className="s">and {more(lines.length - DIFF_MAX)}</div> : null}
      </div>
    </div>
  );

  return (
    <>
      <h3 className="subh">
        Changes ·{' '}
        {count > 1
          ? `Lines ${String(start + 1)}–${String(start + count)}`
          : `Line ${String(start + 1)}`}
      </h3>
      <div className="group">
        {renderBlock('Was', was)}
        {renderBlock('Now', now)}
      </div>
    </>
  );
}

/* ---------- YAML Editor View ---------- */

interface YamlVersion {
  id: string;
  at: string;
  size: number;
}

interface YamlFileState {
  path: string;
  text: string;
  base: string;
  versions: YamlVersion[];
}

interface YamlNote {
  state?: 'invalid' | 'conflict' | 'gone' | 'large' | 'saved';
  msg?: string;
  at?: number;
  restart?: boolean;
}

type YamlPrompt =
  | { kind: 'open' }
  | { kind: 'save'; typed: string }
  | { kind: 'version'; version: YamlVersion };

function DownloaderYamlView() {
  const runtime = useAppRuntime();
  const navigate = useNavigate();
  const { state: appState } = useAppState();

  const [file, setFile] = useState<YamlFileState | null>(null);
  const [missingMsg, setMissingMsg] = useState<string | null>(null);
  const [shownVersion, setShownVersion] = useState<(YamlVersion & { text: string }) | null>(null);
  const [text, setText] = useState('');
  const [note, setNote] = useState<YamlNote>({});
  const [caretText, setCaretText] = useState('Line 1, Column 1');
  const [prompt, setPrompt] = useState<YamlPrompt | null>({ kind: 'open' });
  const [mobileVersionsOpen, setMobileVersionsOpen] = useState(false);

  const mountedRef = useRef(true);
  const editorRef = useRef<HTMLTextAreaElement | null>(null);
  const bannerHostRef = useRef<HTMLDivElement | null>(null);
  const openerElRef = useRef<HTMLElement | null>(null);
  const promptAcceptedRef = useRef(false);
  const pendingFocusRef = useRef<{ accepted: boolean; nextNote: YamlNote } | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (prompt !== null || !pendingFocusRef.current) {
      return;
    }
    const pending = pendingFocusRef.current;
    pendingFocusRef.current = null;
    if (pending.accepted) {
      if (pending.nextNote.state && pending.nextNote.state !== 'saved') {
        bannerHostRef.current?.querySelector<HTMLElement>('.callout')?.focus();
      } else {
        editorRef.current?.focus();
      }
    } else {
      openerElRef.current?.focus();
    }
  }, [prompt]);

  const updateCaret = (ed: HTMLTextAreaElement) => {
    const before = ed.value.slice(0, ed.selectionStart).split('\n');
    const col = (before.at(-1)?.length ?? 0) + 1;
    setCaretText(`Line ${String(before.length)}, Column ${String(col)}`);
  };

  const goLine = (lineNum: number) => {
    const ed = editorRef.current;
    if (!ed) {
      return;
    }
    const lines = ed.value.split('\n');
    const at = lines.slice(0, lineNum - 1).join('\n').length + (lineNum > 1 ? 1 : 0);
    ed.focus();
    ed.setSelectionRange(at, at);
    const lineHeight = Number.parseFloat(getComputedStyle(ed).lineHeight) || 20;
    ed.scrollTop = (lineNum - 1) * lineHeight - ed.clientHeight / 3;
    updateCaret(ed);
  };

  const openPrompt = (next: YamlPrompt) => {
    openerElRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    promptAcceptedRef.current = false;
    pendingFocusRef.current = null;
    setPrompt(next);
  };

  const focusAfterPrompt = (accepted: boolean, nextNote: YamlNote) => {
    pendingFocusRef.current = { accepted, nextNote };
  };

  const handlePromptConfirm = async (password: string) => {
    if (!prompt) {
      return;
    }
    if (prompt.kind === 'open') {
      try {
        const opened = await runtime.http.request<YamlFileState>(
          '/api/downloader/config-file/open',
          {
            method: 'POST',
            body: { password },
          },
        );
        if (!mountedRef.current) {
          return;
        }
        promptAcceptedRef.current = true;
        setMissingMsg(null);
        setFile(opened);
        setText(opened.text);
        setShownVersion(null);
        setNote({});
        setCaretText('Line 1, Column 1');
        focusAfterPrompt(true, {});
      } catch (caught: unknown) {
        if (caught instanceof HttpError && caught.status === 404 && mountedRef.current) {
          promptAcceptedRef.current = true;
          setFile(null);
          setMissingMsg(caught.message);
          return;
        }
        throw caught;
      }
      return;
    }

    if (prompt.kind === 'version') {
      try {
        const ans = await runtime.http.request<{ text: string }>(
          '/api/downloader/config-file/version',
          {
            method: 'POST',
            body: { password, id: prompt.version.id },
          },
        );
        if (!mountedRef.current) {
          return;
        }
        promptAcceptedRef.current = true;
        setShownVersion({ ...prompt.version, text: ans.text });
        setText(ans.text);
        setNote({});
        setCaretText('Line 1, Column 1');
        focusAfterPrompt(true, {});
      } catch (caught: unknown) {
        if (caught instanceof HttpError && caught.status === 404 && mountedRef.current) {
          promptAcceptedRef.current = true;
          const nextNote: YamlNote = { state: 'gone', msg: caught.message };
          setShownVersion(null);
          setNote(nextNote);
          focusAfterPrompt(true, nextNote);
          return;
        }
        throw caught;
      }
      return;
    }

    // prompt.kind === 'save'
    if (!file) {
      return;
    }
    try {
      const ans = await runtime.http.request<{
        base: string;
        versions: YamlVersion[];
        restart?: boolean;
      }>('/api/downloader/config-file/save', {
        method: 'POST',
        body: { password, text: prompt.typed, base: file.base },
      });
      if (!mountedRef.current) {
        return;
      }
      promptAcceptedRef.current = true;
      setFile({
        ...file,
        text: prompt.typed,
        base: ans.base,
        versions: ans.versions,
      });
      setText(prompt.typed);
      setShownVersion(null);
      const nextNote: YamlNote = {
        state: 'saved',
        at: Date.now(),
        ...(ans.restart !== undefined ? { restart: ans.restart } : {}),
      };
      setNote(nextNote);
      say('downstream.yaml saved');
      focusAfterPrompt(true, nextNote);
    } catch (caught: unknown) {
      if (
        caught instanceof HttpError &&
        (caught.status === 400 || caught.status === 409) &&
        mountedRef.current
      ) {
        promptAcceptedRef.current = true;
        const nextNote: YamlNote = {
          state:
            caught.status === 409
              ? 'conflict'
              : /too large/.test(caught.message)
                ? 'large'
                : 'invalid',
          msg: caught.message,
        };
        setText(prompt.typed);
        setNote(nextNote);
        focusAfterPrompt(true, nextNote);
        return;
      }
      throw caught;
    }
  };

  const handlePromptClose = () => {
    if (!mountedRef.current) {
      return;
    }
    const wasOpen = prompt?.kind === 'open';
    const accepted = promptAcceptedRef.current;
    setPrompt(null);
    if (wasOpen && !accepted && !file && missingMsg === null) {
      void navigate({ to: '/settings/downloader' });
      return;
    }
    if (!accepted) {
      focusAfterPrompt(false, note);
    }
  };

  const backNav = (
    <div className="navrow">
      <Link className="back" to="/settings/downloader">
        <Icon name="back" />
        Downloader
      </Link>
    </div>
  );

  if (missingMsg !== null) {
    return (
      <>
        {backNav}
        <div className="titlebar pg">
          <h1 className="large" id="view-h" tabIndex={-1}>
            downstream.yaml
          </h1>
        </div>
        <EmptyState icon="file" title="No downstream.yaml" text={missingMsg} />
      </>
    );
  }

  const locked = !file;
  const dirty = !locked && (text !== file.text || Boolean(shownVersion));
  const isLocal = appState?.config?.settings?.['downloader_mode'] === 'local';

  let bannerNode: ReactNode = null;
  if (note.state === 'invalid') {
    const lineMatch = /line (\d+)/.exec(note.msg ?? '');
    const lineNum = lineMatch?.[1] ? Number(lineMatch[1]) : null;
    bannerNode = (
      <Banner
        tone="bad"
        icon="x"
        title="Not Saved"
        text={note.msg ?? ''}
        action={
          lineNum ? (
            <button
              type="button"
              className="btn sm"
              data-line={String(lineNum)}
              onClick={() => {
                goLine(lineNum);
              }}
            >
              Go to Line {lineNum}
            </button>
          ) : undefined
        }
      />
    );
  } else if (note.state === 'conflict' || note.state === 'gone') {
    bannerNode = (
      <Banner
        tone="warn"
        icon="bang"
        title={
          note.state === 'conflict'
            ? 'Changed Since You Opened It'
            : 'Version Not Available'
        }
        text={note.msg ?? ''}
        action={
          <button
            type="button"
            className="btn sm"
            data-open=""
            onClick={() => {
              openPrompt({ kind: 'open' });
            }}
          >
            Reopen
          </button>
        }
      />
    );
  } else if (note.state === 'large') {
    bannerNode = <Banner tone="bad" icon="x" title="Not Saved" text={note.msg ?? ''} />;
  } else if (note.state === 'saved' && note.at !== undefined) {
    bannerNode = (
      <Banner
        tone="ok"
        icon="check"
        title={`Saved ${time(note.at)}`}
        text={
          note.restart && !isLocal
            ? 'Restart Downloader where it runs to use the new serve: settings.'
            : undefined
        }
        action={
          note.restart && isLocal ? (
            <button
              type="button"
              className="btn sm"
              data-restart=""
              onClick={() => {
                markRestartPending(runtime);
                void navigate({ to: '/settings/downloader' });
              }}
            >
              Restart
            </button>
          ) : undefined
        }
      />
    );
  } else if (shownVersion) {
    bannerNode = (
      <Banner
        tone="neutral"
        icon="clock"
        title={`Version of ${when(shownVersion.at)}`}
        text="Save to put it back."
        action={
          <button
            type="button"
            className="btn sm"
            data-open=""
            onClick={() => {
              openPrompt({ kind: 'open' });
            }}
          >
            Current
          </button>
        }
      />
    );
  }

  const renderVersionsList = () => {
    if (!file) {
      return <Skeleton rows={3} />;
    }
    return (
      <div className="group" role="group" aria-label="Earlier versions">
        {file.versions.map((v) => {
          const isCurrent = shownVersion?.id === v.id;
          return (
            <button
              type="button"
              key={v.id}
              className={`cell lead vrow${isCurrent ? ' on' : ''}`}
              data-version={v.id}
              aria-current={isCurrent ? 'true' : undefined}
              onClick={() => {
                setMobileVersionsOpen(false);
                openPrompt({ kind: 'version', version: v });
              }}
            >
              <Icon name="clock" />
              <div>
                <div className="t num">{when(v.at)}</div>
                <div className="s">{size(v.size)}</div>
              </div>
            </button>
          );
        })}
      </div>
    );
  };

  return (
    <>
      {backNav}
      <div className="titlebar pg">
        <h1 className="large" id="view-h" tabIndex={-1}>
          downstream.yaml
        </h1>
        <div className="tb-acts">
          <button
            type="button"
            className="btn yv-btn"
            data-versions=""
            disabled={locked}
            onClick={() => {
              setMobileVersionsOpen(true);
            }}
          >
            Versions
          </button>
          <button
            type="button"
            className="btn primary"
            data-save=""
            disabled={!dirty}
            onClick={() => {
              openPrompt({ kind: 'save', typed: text });
            }}
          >
            Save
          </button>
        </div>
      </div>

      <div ref={bannerHostRef}>{bannerNode}</div>

      <div className="yaml">
        <div>
          {locked ? (
            <div className="group sk editor-sk" aria-hidden="true" />
          ) : (
            <div className="group edwrap">
              <textarea
                ref={editorRef}
                className="field mt editor"
                id="yaml-ed"
                spellCheck={false}
                autoCapitalize="off"
                autoCorrect="off"
                autoComplete="off"
                wrap="off"
                aria-label="downstream.yaml"
                aria-invalid={note.state === 'invalid' ? 'true' : undefined}
                value={text}
                onChange={(e) => {
                  setText(e.target.value);
                  updateCaret(e.target);
                }}
                onKeyUp={(e) => {
                  updateCaret(e.currentTarget);
                }}
                onClick={(e) => {
                  updateCaret(e.currentTarget);
                }}
              />
              <div className="edbar">
                <span className="mt ell">{file.path}</span>
                <span className="num" data-caret="">
                  {caretText}
                </span>
                <span className="edited" hidden={text === file.text}>
                  Edited
                </span>
              </div>
            </div>
          )}
        </div>
        <aside className="yv-side" aria-labelledby="yv-h">
          <div className="sec">
            <h2 id="yv-h">Versions</h2>
          </div>
          {renderVersionsList()}
        </aside>
      </div>

      <Sheet
        open={mobileVersionsOpen}
        title="Versions"
        onClose={() => {
          setMobileVersionsOpen(false);
        }}
      >
        {renderVersionsList()}
      </Sheet>

      <PasswordSheet
        open={prompt !== null}
        title={
          prompt?.kind === 'save'
            ? 'Save downstream.yaml'
            : prompt?.kind === 'version'
              ? 'Open This Version'
              : 'downstream.yaml'
        }
        action={prompt?.kind === 'save' ? 'Save' : 'Open'}
        before={
          prompt?.kind === 'save' && file ? (
            <YamlDiff before={file.text} after={prompt.typed} />
          ) : undefined
        }
        onConfirm={handlePromptConfirm}
        onClose={handlePromptClose}
      />
    </>
  );
}

/* ---------- Exported Screen ---------- */

export function DownloaderScreen({ view }: DownloaderScreenProps) {
  return view === 'yaml' ? <DownloaderYamlView /> : <DownloaderToolsView />;
}
