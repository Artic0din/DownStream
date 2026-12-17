import { useCallback, useEffect, useRef, useState } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  Banner,
  EmptyState,
  FailedScreen,
  Field,
  Glyph,
  Icon,
  Sheet,
  Skeleton,
  day,
  say,
  useConfirm,
  when,
} from '../../ui/index';

interface DeviceTestResult {
  ok: boolean;
  at: string;
  keys?: number;
  revoked?: boolean;
  error?: string;
}

interface DeviceInfo {
  company?: string;
  model?: string;
  expires?: string;
  reprovisionable?: boolean;
}

interface LocalDevice {
  name: string;
  kind: string;
  type?: string;
  level?: string;
  folder?: string;
  routable?: boolean;
  used_by: string[];
  info?: DeviceInfo | null;
  test?: DeviceTestResult | null;
}

interface RemoteDevice {
  name: string;
  type: string;
  label?: string;
  host?: string;
  device_name?: string;
  has_secret?: boolean;
  editable?: boolean;
  routable?: boolean;
  used_by: string[];
  device_type?: unknown;
  system_id?: unknown;
  security_level?: unknown;
}

interface CdmRouteEntry {
  advanced?: boolean;
  devices?: string[];
  widevine?: string | null;
  playready?: string | null;
  preferred?: string | null;
  no_cdm?: boolean;
}

interface CdmPayload {
  folder?: string | null;
  error?: string;
  read_only?: boolean;
  details_error?: string;
  devices: LocalDevice[];
  remote: RemoteDevice[];
  services: string[];
  routes?: Record<string, CdmRouteEntry | undefined>;
  map?: Record<string, unknown>;
}

interface CdmRoutesPayload {
  routes?: Record<string, CdmRouteEntry | undefined>;
  map?: Record<string, unknown>;
}

const NAME_RE = /^[A-Za-z0-9][\p{L}\p{N}_.@ -]{0,150}$/u;

const REMOTE_KINDS: readonly (readonly [string, string])[] = [
  ['decrypt_labs', 'Decrypt Labs'],
  ['widevine', 'Widevine, pywidevine serve'],
  ['playready', 'PlayReady, remote'],
];

function deviceKey(d: Pick<LocalDevice, 'kind' | 'name'>): string {
  return `${d.kind}:${d.name}`;
}

function findRoute(
  routes: Record<string, CdmRouteEntry | undefined> | undefined,
  tag: string,
): CdmRouteEntry | undefined {
  if (!routes) {
    return undefined;
  }
  const lower = tag.toLowerCase();
  const key = Object.keys(routes).find((k) => k.toLowerCase() === lower);
  return key ? routes[key] : undefined;
}

function omitKey<T>(record: Record<string, T>, key: string): Record<string, T> {
  if (!(key in record)) {
    return record;
  }
  const next: Record<string, T> = {};
  for (const [k, v] of Object.entries(record)) {
    if (k !== key) {
      next[k] = v;
    }
  }
  return next;
}

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === 'string' ? reader.result : '';
      const comma = result.indexOf(',');
      resolve(comma >= 0 ? result.slice(comma + 1) : '');
    };
    reader.onerror = () => {
      reject(new Error('The file could not be read: pick it again'));
    };
    reader.readAsDataURL(file);
  });
}

function RemoteDeviceSheet({
  remote,
  onClose,
  onSaved,
}: {
  remote: RemoteDevice | null;
  onClose: () => void;
  onSaved: (answer: CdmPayload, savedName: string) => void;
}) {
  const runtime = useAppRuntime();
  const [name, setName] = useState(remote?.name ?? '');
  const [type, setType] = useState(remote?.type ?? 'decrypt_labs');
  const [host, setHost] = useState(remote?.host ?? '');
  const [secret, setSecret] = useState('');
  const [deviceName, setDeviceName] = useState(remote?.device_name ?? '');

  const saveDisabled = !name.trim() || (!host.trim() && type !== 'decrypt_labs');

  return (
    <Sheet
      open
      title={remote ? remote.name : 'Remote Device'}
      action="Save"
      actionDisabled={saveDisabled}
      onClose={onClose}
      onSubmit={async () => {
        const sameKind = Boolean(remote && type === remote.type);
        const kept: Record<string, unknown> = {};
        if (sameKind && remote) {
          if (remote.device_type !== undefined) {
            kept['device_type'] = remote.device_type;
          }
          if (remote.system_id !== undefined) {
            kept['system_id'] = remote.system_id;
          }
          if (remote.security_level !== undefined) {
            kept['security_level'] = remote.security_level;
          }
        }
        const answer = await runtime.http.request<CdmPayload>('/api/cdm/remote-save', {
          method: 'POST',
          body: {
            form: {
              ...kept,
              name,
              type,
              host,
              secret,
              device_name: deviceName,
            },
            was: remote?.name ?? null,
          },
        });
        onSaved(answer, name);
      }}
    >
      <div className="group">
        <Field
          name="name"
          label="Name"
          value={name}
          autoComplete="off"
          spellCheck={false}
          required
          onChange={(e) => {
            setName(e.target.value);
          }}
        />
        <div className="fcell">
          <label htmlFor="rm-kind">Kind</label>
          <select
            className="field"
            id="rm-kind"
            name="type"
            value={type}
            onChange={(e) => {
              setType(e.target.value);
            }}
          >
            {REMOTE_KINDS.map(([v, label]) => (
              <option value={v} key={v}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <Field
          name="host"
          label="Host"
          type="url"
          value={host}
          autoComplete="off"
          spellCheck={false}
          placeholder="https://"
          onChange={(e) => {
            setHost(e.target.value);
          }}
        />
        <Field
          name="secret"
          label="Secret"
          type="password"
          value={secret}
          autoComplete="off"
          placeholder={remote?.has_secret ? '••••••••••' : ''}
          onChange={(e) => {
            setSecret(e.target.value);
          }}
        />
        <Field
          name="device_name"
          label="Device Name"
          value={deviceName}
          autoComplete="off"
          spellCheck={false}
          placeholder="L1"
          onChange={(e) => {
            setDeviceName(e.target.value);
          }}
        />
      </div>
    </Sheet>
  );
}

export function DevicesScreen() {
  const runtime = useAppRuntime();
  const confirm = useConfirm();
  const { svc } = useAppState();

  const [data, setData] = useState<CdmPayload | null>(null);
  const [routesOverlay, setRoutesOverlay] = useState<CdmRoutesPayload | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [tab, setTab] = useState<'devices' | 'use'>('devices');
  const [query, setQuery] = useState('');
  const [busyDevice, setBusyDevice] = useState<Record<string, string>>({});
  const [busyRoute, setBusyRoute] = useState<Record<string, boolean>>({});
  const [deviceErrs, setDeviceErrs] = useState<Record<string, string>>({});
  const [addErr, setAddErr] = useState('');
  const [refused, setRefused] = useState('');
  const [testingAll, setTestingAll] = useState(false);
  const [retryingLoad, setRetryingLoad] = useState(false);
  const [remoteModal, setRemoteModal] = useState<{ open: boolean; target: RemoteDevice | null }>({
    open: false,
    target: null,
  });

  const mountedRef = useRef(true);
  const isMounted = useCallback(() => mountedRef.current, []);
  const askedRef = useRef(0);
  const tookRef = useRef(0);
  const dataRef = useRef<CdmPayload | null>(null);

  useEffect(() => {
    dataRef.current = data;
  }, [data]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const takeData = useCallback((answer: CdmPayload, mine: number) => {
    if (mine > tookRef.current) {
      tookRef.current = mine;
      dataRef.current = answer;
      setData(answer);
    }
  }, []);

  const fetchCdm = useCallback(async () => {
    const [answer, routeAns] = await Promise.all([
      runtime.http
        .request<CdmPayload>('/api/cdm')
        .catch((e: unknown) => (e instanceof Error ? e : new Error(String(e)))),
      runtime.http.request<CdmRoutesPayload>('/api/cdm/routes').catch(() => null),
    ]);
    if (!isMounted()) {
      return;
    }
    if (answer instanceof Error) {
      setLoadError(answer.message);
      return;
    }
    dataRef.current = answer;
    setData(answer);
    setRoutesOverlay(routeAns);
  }, [isMounted, runtime.http]);

  const load = useCallback(async () => {
    setLoadError(null);
    await fetchCdm();
  }, [fetchCdm]);

  useEffect(() => {
    let active = true;
    void Promise.all([
      runtime.http
        .request<CdmPayload>('/api/cdm')
        .catch((e: unknown) => (e instanceof Error ? e : new Error(String(e)))),
      runtime.http.request<CdmRoutesPayload>('/api/cdm/routes').catch(() => null),
    ]).then(([answer, routeAns]) => {
      if (!active || !isMounted()) {
        return;
      }
      if (answer instanceof Error) {
        setLoadError(answer.message);
        return;
      }
      dataRef.current = answer;
      setData(answer);
      setRoutesOverlay(routeAns);
    });
    return () => {
      active = false;
    };
  }, [isMounted, runtime.http]);

  const named = useCallback(
    (tag: string): string => {
      if (tag === 'default') {
        return 'Default';
      }
      const lower = tag.toLowerCase();
      const matched = data?.services.find((t) => t.toLowerCase() === lower);
      return svc(matched ?? tag);
    },
    [data?.services, svc],
  );

  const usersText = (used: readonly string[]): string =>
    used.length > 0 ? used.map(named).join(', ') : 'Nothing';

  const applyChange = useCallback(
    async (
      path: string,
      body: Record<string, unknown>,
      opts: { ok: string; onBad: (msg: string) => void },
    ) => {
      const mine = ++askedRef.current;
      try {
        const answer = await runtime.http.request<CdmPayload & CdmRoutesPayload>(path, {
          method: 'POST',
          body,
        });
        if (!isMounted()) {
          return;
        }
        if (path === '/api/cdm/route') {
          if (mine > tookRef.current) {
            setRoutesOverlay(answer);
          }
          const fresh = await runtime.http.request<CdmPayload>('/api/cdm').catch(() => null);
          if (!isMounted()) {
            return;
          }
          if (fresh) {
            takeData(fresh, mine);
          } else if (mine > tookRef.current && answer.routes && dataRef.current) {
            takeData(
              {
                ...dataRef.current,
                routes: answer.routes,
                ...(answer.map !== undefined ? { map: answer.map } : {}),
              },
              mine,
            );
          }
        } else {
          if (mine > tookRef.current) {
            setRoutesOverlay(null);
          }
          takeData(answer, mine);
        }
        say(opts.ok);
      } catch (caught: unknown) {
        if (!mountedRef.current) {
          return;
        }
        const message = caught instanceof Error ? caught.message : String(caught);
        opts.onBad(message);
        say(message);
      }
    },
    [isMounted, runtime.http, takeData],
  );

  const handleAddFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const input = e.currentTarget;
    const file = input.files?.[0];
    if (!file) {
      return;
    }
    input.value = '';
    setAddErr('');
    setRefused('');
    try {
      const b64 = await readFileAsBase64(file);
      await applyChange(
        '/api/cdm/add',
        { filename: file.name, data: b64 },
        {
          ok: `${file.name} added`,
          onBad: (msg) => {
            setAddErr(msg);
          },
        },
      );
    } catch (caught: unknown) {
      if (mountedRef.current) {
        setAddErr(caught instanceof Error ? caught.message : String(caught));
      }
    }
  };

  const runDeviceOp = useCallback(
    async (
      d: LocalDevice,
      word: string,
      path: string,
      body: Record<string, unknown>,
      onSuccess: (answer: unknown, mine: number) => void,
    ) => {
      const k = deviceKey(d);
      setBusyDevice((prev) => ({ ...prev, [k]: word }));
      setDeviceErrs((prev) => omitKey(prev, k));
      say(`${word} ${d.name}`);
      const mine = ++askedRef.current;
      try {
        const answer = await runtime.http.request(path, { method: 'POST', body });
        if (!isMounted()) {
          return;
        }
        onSuccess(answer, mine);
      } catch (caught: unknown) {
        if (!isMounted()) {
          return;
        }
        const message = caught instanceof Error ? caught.message : String(caught);
        setDeviceErrs((prev) => ({ ...prev, [k]: message }));
        say(message);
      } finally {
        if (isMounted()) {
          setBusyDevice((prev) => omitKey(prev, k));
        }
      }
    },
    [isMounted, runtime.http],
  );

  const handleTestDevice = useCallback(
    (d: LocalDevice, announceResult = true) =>
      runDeviceOp(
        d,
        'Testing',
        '/api/cdm/test',
        { kind: d.kind, name: d.name },
        (raw) => {
          const result = raw as DeviceTestResult;
          const k = deviceKey(d);
          setData((prev) => {
            if (!prev) {
              return prev;
            }
            const next = {
              ...prev,
              devices: prev.devices.map((item) =>
                deviceKey(item) === k ? { ...item, test: result } : item,
              ),
            };
            dataRef.current = next;
            return next;
          });
          if (announceResult) {
            say(
              result.ok
                ? `${d.name} passed`
                : `${d.name}: ${result.revoked ? 'revoked' : 'failed'}`,
            );
          }
        },
      ),
    [runDeviceOp],
  );

  const handleTestAll = async () => {
    if (!data || testingAll) {
      return;
    }
    setTestingAll(true);
    for (const dev of [...data.devices]) {
      if (!isMounted()) {
        break;
      }
      await handleTestDevice(dev, false);
    }
    if (isMounted()) {
      setTestingAll(false);
      say('All devices tested');
    }
  };

  const handleReprovision = async (d: LocalDevice) => {
    const yes = await confirm({
      title: `Reprovision ${d.name}?`,
      action: 'Reprovision',
      text: 'DownStream keeps a copy of the current file first.',
      danger: false,
    });
    if (!yes || !isMounted()) {
      return;
    }
    await runDeviceOp(
      d,
      'Reprovisioning',
      '/api/cdm/reprovision',
      { name: d.name },
      (raw, mine) => {
        const answer = raw as { state: CdmPayload };
        takeData(answer.state, mine);
        say(`${d.name} reprovisioned; the old file is kept`);
      },
    );
  };

  const handleDeleteLocal = async (d: LocalDevice) => {
    const yes = await confirm({ title: `Delete ${d.name}?`, action: 'Delete' });
    if (!yes || !isMounted()) {
      return;
    }
    const k = deviceKey(d);
    setRefused('');
    setAddErr('');
    setDeviceErrs((prev) => omitKey(prev, k));
    await applyChange(
      '/api/cdm/delete',
      { name: d.name, kind: d.kind, folder: d.folder },
      {
        ok: `${d.name} deleted`,
        onBad: (msg) => {
          setDeviceErrs((prev) => ({ ...prev, [k]: msg }));
        },
      },
    );
  };

  const handleDeleteRemote = async (r: RemoteDevice) => {
    const yes = await confirm({ title: `Delete ${r.name}?`, action: 'Delete' });
    if (!yes || !isMounted()) {
      return;
    }
    setRefused('');
    setAddErr('');
    await applyChange(
      '/api/cdm/remote-delete',
      { name: r.name },
      {
        ok: `${r.name} deleted`,
        onBad: (msg) => {
          setRefused(msg);
        },
      },
    );
  };

  const handleRouteUpdate = async (
    tag: string,
    next: { wv: string; pr: string; pref: string; noCdm: boolean },
  ) => {
    setRefused('');
    setAddErr('');
    setBusyRoute((prev) => ({ ...prev, [tag]: true }));
    try {
      const wvVal = next.wv || null;
      const prVal = next.pr || null;
      if (!next.noCdm && !wvVal && !prVal) {
        await applyChange(
          '/api/cdm/choose',
          { service: tag, device: null },
          {
            ok: `${named(tag)}: Default`,
            onBad: (msg) => {
              setRefused(msg);
            },
          },
        );
      } else {
        const body = next.noCdm
          ? { service: tag, no_cdm: true }
          : {
              service: tag,
              widevine: wvVal,
              playready: prVal,
              preferred: wvVal && prVal ? next.pref : wvVal ? 'widevine' : 'playready',
              no_cdm: false,
            };
        await applyChange('/api/cdm/route', body, {
          ok: `${named(tag)} updated`,
          onBad: (msg) => {
            setRefused(msg);
          },
        });
      }
    } finally {
      if (isMounted()) {
        setBusyRoute((prev) => omitKey(prev, tag));
      }
    }
  };

  const backNav = (
    <div className="navrow narrow-only">
      <a className="back" href="#/services">
        <Icon name="back" />
        Services
      </a>
    </div>
  );

  if (loadError) {
    return (
      <FailedScreen
        label="Devices"
        title="Can’t Load Devices"
        message={loadError}
        onRetry={() => {
          void load();
        }}
      />
    );
  }

  const renderHead = (acts?: React.ReactNode) => (
    <>
      {backNav}
      <div className="titlebar pg">
        <h1 className="large" id="view-h">
          Devices
        </h1>
        {acts ? <div className="tb-acts">{acts}</div> : null}
      </div>
    </>
  );

  if (!data) {
    return (
      <>
        {renderHead()}
        <Skeleton rows={3} />
        <Skeleton rows={2} />
        <span className="sr" role="status">
          Loading devices
        </span>
      </>
    );
  }

  if (!data.folder) {
    return (
      <>
        {renderHead()}
        <EmptyState
          icon="alert"
          title="Can’t Read the Devices"
          text={data.error}
          bad
          action={
            <button
              type="button"
              className="btn primary"
              data-again=""
              aria-busy={retryingLoad ? 'true' : undefined}
              aria-label={retryingLoad ? 'Trying Again' : undefined}
              onClick={() => {
                if (retryingLoad) {
                  return;
                }
                setRetryingLoad(true);
                void load().finally(() => {
                  if (mountedRef.current) {
                    setRetryingLoad(false);
                  }
                });
              }}
            >
              {retryingLoad ? <span className="spin" /> : 'Try Again'}
            </button>
          }
        />
      </>
    );
  }

  const ro = Boolean(data.read_only);
  const totalCount = data.devices.length + data.remote.length;
  const searchKey = query.trim().toLowerCase();

  const matchesSearch = (item: LocalDevice | RemoteDevice): boolean => {
    if (!searchKey) {
      return true;
    }
    const fields: Array<string | undefined> = [
      item.name,
      'kind' in item ? item.kind : undefined,
      item.type,
      'level' in item ? item.level : undefined,
      'host' in item ? item.host : undefined,
      ...item.used_by.map(named),
    ];
    return fields.some((v) => Boolean(v && v.toLowerCase().includes(searchKey)));
  };

  const localDevices = data.devices
    .map((d, i) => [d, i] as const)
    .filter(([d]) => matchesSearch(d));
  const remoteDevices = data.remote
    .map((r, i) => [r, i] as const)
    .filter(([r]) => matchesSearch(r));

  const headerActions = (
    <>
      {data.devices.length > 0 ? (
        <button
          type="button"
          className="btn"
          data-test-all=""
          disabled={testingAll}
          onClick={() => {
            void handleTestAll();
          }}
        >
          {testingAll ? 'Testing…' : 'Test All'}
        </button>
      ) : null}
      <label className={`btn${ro ? ' off' : ''}`}>
        <Icon name="plus" />
        Add Device
        <input
          type="file"
          className="sr"
          accept=".wvd,.prd"
          data-add=""
          disabled={ro}
          onChange={(e) => {
            void handleAddFile(e);
          }}
        />
      </label>
      <button
        type="button"
        className="btn"
        data-remote=""
        disabled={ro}
        onClick={() => {
          setRemoteModal({ open: true, target: null });
        }}
      >
        Add Remote
      </button>
    </>
  );

  const notes = (
    <>
      {addErr ? <Banner tone="bad" icon="x" title="Not Added" text={addErr} /> : null}
      {refused ? <Banner tone="bad" icon="x" title="Not Saved" text={refused} /> : null}
    </>
  );

  if (totalCount === 0) {
    return (
      <>
        {renderHead(headerActions)}
        {notes}
        <EmptyState
          icon="chip"
          title="No Decryption Devices"
          text="Add a Widevine .wvd or PlayReady .prd file, or a remote device."
        />
        {remoteModal.open ? (
          <RemoteDeviceSheet
            remote={remoteModal.target}
            onClose={() => {
              setRemoteModal({ open: false, target: null });
            }}
            onSaved={(answer, savedName) => {
              const mine = ++askedRef.current;
              takeData(answer, mine);
              setRoutesOverlay(null);
              setRefused('');
              setAddErr('');
              say(`${savedName} saved`);
            }}
          />
        ) : null}
      </>
    );
  }

  // Dual-DRM routing pools.
  const routable = [...data.devices, ...data.remote].filter(
    (d) => d.routable !== false && NAME_RE.test(d.name) && d.name !== 'none',
  );
  const byKind = (kind: string) => [
    ...new Set(
      routable
        .filter((d) =>
          (('kind' in d ? d.kind : '') || d.type || '')
            .toLowerCase()
            .includes(kind),
        )
        .map((d) => d.name),
    ),
  ];
  const wvNames = byKind('widevine');
  const prNames = byKind('playready');
  const otherNames = [
    ...new Set(
      routable
        .map((d) => d.name)
        .filter((n) => !wvNames.includes(n) && !prNames.includes(n)),
    ),
  ];
  const wvPool = [...wvNames, ...otherNames];
  const prPool = [...prNames, ...otherNames];
  const activeRoutes = routesOverlay?.routes ?? data.routes;
  const routeTags = ['default', ...[...data.services].sort((a, b) => svc(a).localeCompare(svc(b)))];

  const renderTestStatus = (d: LocalDevice, busyNow: string | undefined) => {
    if (busyNow) {
      return (
        <span className="status">
          <span className="spin" aria-hidden="true" />
          {busyNow}
        </span>
      );
    }
    const t = d.test;
    if (!t) {
      return <div className="status">Not Tested</div>;
    }
    if (t.ok) {
      const kCount = t.keys ?? 0;
      return (
        <div className="status ok">
          <Glyph tone="ok" icon="check" />
          Passed · {when(t.at)} · {kCount} {kCount === 1 ? 'key' : 'keys'}
        </div>
      );
    }
    return (
      <>
        <div className="status bad">
          <Glyph tone="bad" icon="x" />
          {t.revoked ? 'Revoked' : 'Failed'} · {when(t.at)}
        </div>
        {t.error ? <div className="s">{t.error}</div> : null}
      </>
    );
  };

  return (
    <>
      {renderHead(headerActions)}
      {ro ? (
        <Banner
          tone="warn"
          icon="bang"
          title="Read Only"
          text="DownStream can’t change the devices in downstream.yaml safely: change them there by hand."
          action={
            <a className="btn sm" href="#/settings/downloader/yaml">
              Open
            </a>
          }
        />
      ) : null}
      {data.details_error ? (
        <Banner
          tone="warn"
          icon="bang"
          title="Not Described or Tested"
          text={data.details_error}
        />
      ) : null}
      {notes}

      <fieldset className="dv-seg">
        <legend className="sr">Show</legend>
        <div className="seg">
          <label>
            <input
              type="radio"
              name="dvtab"
              value="devices"
              data-tab=""
              checked={tab === 'devices'}
              onChange={() => {
                setTab('devices');
              }}
            />
            <span>
              Devices <span className="n num">{totalCount}</span>
            </span>
          </label>
          <label>
            <input
              type="radio"
              name="dvtab"
              value="use"
              data-tab=""
              checked={tab === 'use'}
              onChange={() => {
                setTab('use');
              }}
            />
            <span>In Use</span>
          </label>
        </div>
      </fieldset>

      <div className="devcols">
        <div className="dv-list">
          <div className="dv-find">
            <input
              className="field"
              type="search"
              data-dev-search=""
              aria-label="Filter devices"
              placeholder="Filter devices"
              value={query}
              autoComplete="off"
              spellCheck={false}
              onChange={(e) => {
                setQuery(e.target.value);
              }}
            />
          </div>

          <section aria-labelledby="dv-l">
            <div className="sec">
              <h2 id="dv-l">
                On This Server <span className="n num">{localDevices.length}</span>
              </h2>
            </div>
            <div className="svc-grid one">
              {localDevices.length > 0 ? (
                localDevices.map(([d, i]) => {
                  const info = d.info ?? {};
                  const k = deviceKey(d);
                  const on = busyDevice[k];
                  const off = Boolean(on || ro);
                  const what = [d.kind, d.type, d.level].filter(Boolean).join(' · ');
                  const model = [info.company, info.model].filter(Boolean).join(' ');
                  const errMsg = deviceErrs[k];
                  return (
                    <section className="svc dev" aria-labelledby={`dv-${String(i)}`} key={k}>
                      <div className="svc-h">
                        <span className="mono" aria-hidden="true">
                          {d.kind === 'PlayReady' ? 'PR' : 'WV'}
                        </span>
                        <div>
                          <h2 id={`dv-${String(i)}`} className="mt">
                            {d.name}
                          </h2>
                          <div className="s">
                            {what}
                            {model ? ` · ${model}` : ''}
                          </div>
                          {renderTestStatus(d, on)}
                        </div>
                      </div>
                      <div className="ck">
                        <div>
                          <div>Used By</div>
                          <div className="s">{usersText(d.used_by)}</div>
                        </div>
                      </div>
                      {info.expires ? (
                        <div className="ck">
                          <div>
                            <div>Certificate</div>
                            <div className="s">Expires {day(info.expires)}</div>
                          </div>
                        </div>
                      ) : null}
                      {errMsg ? (
                        <p className="fnote bad" role="alert">
                          <Icon name="alert" />
                          {errMsg}
                        </p>
                      ) : null}
                      <div className="acts">
                        <button
                          type="button"
                          className="btn sm"
                          data-test={String(i)}
                          aria-label={`Test ${d.name}`}
                          disabled={off}
                          onClick={() => {
                            void handleTestDevice(d);
                          }}
                        >
                          Test
                        </button>
                        {info.reprovisionable ? (
                          <button
                            type="button"
                            className="btn sm"
                            data-reprov={String(i)}
                            aria-label={`Reprovision ${d.name}`}
                            disabled={off}
                            onClick={() => {
                              void handleReprovision(d);
                            }}
                          >
                            Reprovision
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className="icon-btn trash"
                          data-del={String(i)}
                          aria-label={`Delete ${d.name}`}
                          disabled={off}
                          onClick={() => {
                            void handleDeleteLocal(d);
                          }}
                        >
                          <Icon name="trash" />
                        </button>
                      </div>
                    </section>
                  );
                })
              ) : (
                <div className="group">
                  <div className="cell">
                    <span className="quiet">No matching devices</span>
                  </div>
                </div>
              )}
            </div>
          </section>

          {data.remote.length > 0 ? (
            <section aria-labelledby="dv-r">
              <div className="sec">
                <h2 id="dv-r">
                  Remote <span className="n num">{remoteDevices.length}</span>
                </h2>
              </div>
              <div className="svc-grid one">
                {remoteDevices.length > 0 ? (
                  remoteDevices.map(([r, i]) => (
                    <section
                      className="svc dev"
                      aria-labelledby={`rm-${String(i)}`}
                      key={r.name}
                    >
                      <div className="svc-h">
                        <span className="mono" aria-hidden="true">
                          <Icon name="cloud" />
                        </span>
                        <div>
                          <h2 id={`rm-${String(i)}`} className="mt">
                            {r.name}
                          </h2>
                          <div className="s">
                            {r.label || r.type}
                            {r.device_name ? ` · ${r.device_name}` : ''}
                          </div>
                          {r.host ? (
                            <div className="s mt">{r.host.replace(/^https?:\/\//, '')}</div>
                          ) : null}
                        </div>
                      </div>
                      <div className="ck">
                        <div>
                          <div>Used By</div>
                          <div className="s">{usersText(r.used_by)}</div>
                        </div>
                        <div className="trail">
                          {r.has_secret ? 'Secret Saved' : 'No Secret'}
                        </div>
                      </div>
                      <div className="acts">
                        <button
                          type="button"
                          className="btn sm"
                          data-remote={String(i)}
                          aria-label={`Edit ${r.name}`}
                          disabled={ro || !r.editable}
                          onClick={() => {
                            setRemoteModal({ open: true, target: r });
                          }}
                        >
                          Edit
                        </button>
                        <button
                          type="button"
                          className="icon-btn trash"
                          data-remdel={String(i)}
                          aria-label={`Delete ${r.name}`}
                          disabled={ro}
                          onClick={() => {
                            void handleDeleteRemote(r);
                          }}
                        >
                          <Icon name="trash" />
                        </button>
                      </div>
                    </section>
                  ))
                ) : (
                  <div className="group">
                    <div className="cell">
                      <span className="quiet">No matching remote devices</span>
                    </div>
                  </div>
                )}
              </div>
            </section>
          ) : null}
        </div>

        <div className="dv-use">
          <section aria-labelledby="dv-u">
            <div className="sec">
              <h2 id="dv-u">In Use</h2>
            </div>
            <div className="group">
              {routeTags.map((tag) => {
                const r = findRoute(activeRoutes, tag);
                const nm = named(tag);
                if (r?.advanced) {
                  return (
                    <a
                      className="cell go"
                      href="#/settings/downloader/yaml"
                      key={tag}
                    >
                      <div>
                        <div>{nm}</div>
                        <div className="s">{(r.devices ?? []).join(' or ')}</div>
                      </div>
                      <span className="trail">
                        In downstream.yaml
                        <Icon name="chev" className="chev" />
                      </span>
                    </a>
                  );
                }

                const wv = r?.widevine ?? '';
                const pr = r?.playready ?? '';
                const pref =
                  r?.preferred || (wv ? 'widevine' : pr ? 'playready' : 'widevine');
                const noCdm = Boolean(r?.no_cdm);
                const rowBusy = Boolean(busyRoute[tag]);
                const dis = ro || noCdm || rowBusy;
                const blank = tag === 'default' ? 'Not Set' : 'Default';
                const id = tag.toLowerCase().replace(/[^a-z0-9_-]/g, '_');

                const buildOptions = (pool: string[], cur: string) => {
                  const list: Array<readonly [string, string]> = [
                    ['', blank],
                    ...pool.map((n) => [n, n] as const),
                  ];
                  if (cur && !list.some(([v]) => v === cur)) {
                    list.push([cur, cur]);
                  }
                  return list;
                };

                return (
                  <div className="rrow" data-rrow={tag} key={tag}>
                    <div className="rrow-h">
                      <span className="t">{nm}</span>
                      {tag !== 'default' ? (
                        <label className="rrow-nocdm">
                          <input
                            className="tick"
                            type="checkbox"
                            data-r-nocdm={tag}
                            aria-label={`No CDM for ${nm}`}
                            checked={noCdm}
                            disabled={ro || rowBusy}
                            onChange={(e) => {
                              void handleRouteUpdate(tag, {
                                wv,
                                pr,
                                pref,
                                noCdm: e.target.checked,
                              });
                            }}
                          />
                          <span>No CDM</span>
                        </label>
                      ) : null}
                    </div>

                    <div className="rrow-grid">
                      <div className="rrow-f">
                        <label htmlFor={`rw-${id}`}>Widevine</label>
                        <select
                          className="field inline"
                          id={`rw-${id}`}
                          data-r-wv={tag}
                          aria-label={`Widevine for ${nm}`}
                          disabled={dis}
                          value={wv}
                          onChange={(e) => {
                            void handleRouteUpdate(tag, {
                              wv: e.target.value,
                              pr,
                              pref,
                              noCdm,
                            });
                          }}
                        >
                          {buildOptions(wvPool, wv).map(([v, label]) => (
                            <option value={v} key={v}>
                              {label}
                            </option>
                          ))}
                        </select>
                      </div>

                      <div className="rrow-f">
                        <label htmlFor={`rp-${id}`}>PlayReady</label>
                        <select
                          className="field inline"
                          id={`rp-${id}`}
                          data-r-pr={tag}
                          aria-label={`PlayReady for ${nm}`}
                          disabled={dis}
                          value={pr}
                          onChange={(e) => {
                            void handleRouteUpdate(tag, {
                              wv,
                              pr: e.target.value,
                              pref,
                              noCdm,
                            });
                          }}
                        >
                          {buildOptions(prPool, pr).map(([v, label]) => (
                            <option value={v} key={v}>
                              {label}
                            </option>
                          ))}
                        </select>
                      </div>

                      <div className="rrow-f">
                        <label htmlFor={`ro-${id}`}>Preferred</label>
                        <select
                          className="field inline"
                          id={`ro-${id}`}
                          data-r-pref={tag}
                          aria-label={`Preferred DRM for ${nm}`}
                          disabled={dis}
                          value={pref}
                          onChange={(e) => {
                            void handleRouteUpdate(tag, {
                              wv,
                              pr,
                              pref: e.target.value,
                              noCdm,
                            });
                          }}
                        >
                          <option value="widevine">Widevine</option>
                          <option value="playready">PlayReady</option>
                        </select>
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </section>
        </div>
      </div>

      {remoteModal.open ? (
        <RemoteDeviceSheet
          remote={remoteModal.target}
          onClose={() => {
            setRemoteModal({ open: false, target: null });
          }}
          onSaved={(answer, savedName) => {
            const mine = ++askedRef.current;
            takeData(answer, mine);
            setRoutesOverlay(null);
            setRefused('');
            setAddErr('');
            say(`${savedName} saved`);
          }}
        />
      ) : null}
    </>
  );
}
