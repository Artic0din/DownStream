import { useCallback, useEffect, useRef, useState } from 'react';
import type { ApprovalItem, BusyPayload } from '../../api/index';
import { useAppRuntime, useAppState, useSignInLock } from '../../app/index';
import type {
  ServiceChecksPayload,
  ServiceCookiesPayload,
  ServiceStatusPayload,
  UiConfigPayload,
} from '../../query/index';
import {
  EmptyState,
  FailedScreen,
  Field,
  Glyph,
  GoRow,
  Icon,
  Sheet,
  Skeleton,
  activation,
  copyToClipboard,
  day,
  safeExternalUrl,
  say,
  useConfirm,
  when,
} from '../../ui/index';

export interface ServicesScreenProps {
  signin?: string;
  returnTo?: string;
}

interface CookieFileInfo {
  profile: string;
  unreadable?: boolean;
  expired?: boolean;
  expires?: number | null;
}

interface ServiceCheckStage {
  message?: string;
}

interface ServiceCheckResult {
  ok?: boolean;
  checked?: string;
  failed?: string[];
  stages?: Record<string, ServiceCheckStage | undefined>;
}

interface AuthSetupItem {
  service: string;
  backend?: string;
  state: string;
  prompt?: string;
  failure?: string;
}

interface ServicesSnapshot {
  names: Record<string, string>;
  downloader: { ok: boolean; error?: string; proxy_refused?: string | number | null };
  auth: Record<string, { state?: string; validated_at?: string; needs_user_action?: boolean }>;
  methods: Record<string, string[]>;
  cookies: {
    used: string[];
    files: Record<string, CookieFileInfo[]>;
    error?: string;
  };
  checks: {
    running: boolean;
    services: Record<string, ServiceCheckResult | undefined>;
  };
  busy: {
    authentication_setups: AuthSetupItem[];
    approvals: ApprovalItem[];
  };
}

interface ToldModalState {
  title: string;
  text: string;
  onCloseFocus?: string;
}

interface CookiesModalState {
  serviceKey: string;
  tag: string;
  title: string;
}

interface SignInModalState {
  serviceKey: string;
  tag: string;
  title: string;
  prompt: string;
  message: string;
  promptVersion: number;
}

const STAGES: Record<string, string> = {
  search: 'Search',
  list: 'Listing',
  tracks: 'Tracks',
};

const ENDED = new Set(['authenticated', 'timed_out', 'cancelled', 'error']);

const waitMs = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms));

function splitServiceKey(t: string): readonly [string, string] {
  const i = t.indexOf('@');
  return i < 0 ? [t, ''] : [t.slice(0, i), t.slice(i + 1)];
}

function formatEnding(s: { failure?: string; state?: string }): string {
  const raw = s.failure || s.state || 'Sign-in failed';
  return raw.replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase());
}

function cookieKeptText(f: CookieFileInfo): string {
  if (f.unreadable) {
    return 'Unreadable';
  }
  if (f.expired) {
    return 'Expired';
  }
  if (f.expires) {
    return `Expires ${day(f.expires * 1000)}`;
  }
  return 'Session';
}

function parseAuthSetups(raw: unknown): AuthSetupItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  return raw.filter(
    (item): item is AuthSetupItem =>
      Boolean(item && typeof item === 'object' && typeof (item as Record<string, unknown>)['service'] === 'string'),
  );
}

function CookiesSheetContent({
  modal,
  onClose,
  onSaved,
}: {
  modal: CookiesModalState;
  onClose: () => void;
  onSaved: (serviceKey: string) => void;
}) {
  const runtime = useAppRuntime();
  const [profile, setProfile] = useState('');
  const [text, setText] = useState('');

  return (
    <Sheet
      open
      title={`${modal.title} Cookies`}
      action="Save"
      onClose={onClose}
      onSubmit={async () => {
        await runtime.http.request('/api/cookies', {
          method: 'POST',
          body: {
            service: modal.tag,
            profile: profile.trim(),
            text,
          },
        });
        onSaved(modal.serviceKey);
      }}
    >
      <div className="group">
        <Field
          name="profile"
          label="Profile"
          placeholder="Default"
          autoComplete="off"
          value={profile}
          onChange={(e) => {
            setProfile(e.target.value);
          }}
        />
        <Field
          name="text"
          label="Cookies"
          type="textarea"
          value={text}
          onChange={(e) => {
            setText(e.target.value);
          }}
        />
      </div>
    </Sheet>
  );
}

function SignInSheetContent({
  modal,
  onSendResponse,
  onCancel,
}: {
  modal: SignInModalState;
  onSendResponse: (response: string) => Promise<void>;
  onCancel: () => void;
}) {
  const [response, setResponse] = useState('');
  const [sending, setSending] = useState(false);
  const codeRef = useRef<HTMLDivElement | null>(null);

  const parsed = modal.message ? activation(modal.message) : null;
  const safeUrl = safeExternalUrl(parsed?.url);

  return (
    <Sheet
      open
      title={modal.title}
      busy={sending}
      onClose={onCancel}
      onSubmit={async () => {
        if (!modal.prompt) {
          return false;
        }
        setSending(true);
        try {
          await onSendResponse(response);
        } finally {
          setSending(false);
        }
        return false;
      }}
    >
      {modal.prompt ? (
        <>
          <div className="group signin">
            <Field
              name="response"
              label={modal.prompt}
              autoComplete="one-time-code"
              value={response}
              onChange={(e) => {
                setResponse(e.target.value);
              }}
            />
          </div>
          <div className="stack">
            <button
              className="btn primary block lg"
              type="submit"
              aria-busy={sending ? 'true' : undefined}
              aria-label={sending ? 'Send' : undefined}
            >
              {sending ? <span className="spin" /> : 'Send'}
            </button>
          </div>
        </>
      ) : (
        <div className="group">
          {parsed?.text ? <p className="msg">{parsed.text}</p> : null}
          {safeUrl || parsed?.code ? (
            <div className="cell act-code">
              {safeUrl ? (
                <a className="link" href={safeUrl} target="_blank" rel="noreferrer">
                  {safeUrl.replace(/^https?:\/\//, '')}
                </a>
              ) : null}
              {parsed?.code ? (
                <>
                  <div ref={codeRef} className="code">
                    {parsed.code}
                  </div>
                  <div>
                    <button
                      className="btn sm"
                      type="button"
                      data-copy=""
                      onClick={() => {
                        const code = parsed.code;
                        if (!code) {
                          return;
                        }
                        void copyToClipboard(code).catch(() => {
                          if (codeRef.current) {
                            window.getSelection()?.selectAllChildren(codeRef.current);
                          }
                        });
                      }}
                    >
                      <Icon name="copy" />
                      Copy Code
                    </button>
                  </div>
                </>
              ) : null}
            </div>
          ) : null}
          <div className="cell">
            <span className="status">
              <span className="spin" aria-hidden="true" />
              {modal.message ? 'Waiting for approval' : 'Signing in'}
            </span>
          </div>
        </div>
      )}
    </Sheet>
  );
}

export function ServicesScreen({ signin, returnTo }: ServicesScreenProps) {
  const runtime = useAppRuntime();
  const confirm = useConfirm();
  const signInLock = useSignInLock();
  const { state: appState, updateSignIns } = useAppState();

  const [snapshot, setSnapshot] = useState<ServicesSnapshot | null>(null);
  const [loadError, setLoadError] = useState<{ title: string; message: string } | null>(null);
  const [errText, setErrText] = useState('');
  const [signingKey, setSigningKey] = useState('');
  const [busyBtn, setBusyBtn] = useState<string | null>(null);
  const [toldModal, setToldModal] = useState<ToldModalState | null>(null);
  const [cookiesModal, setCookiesModal] = useState<CookiesModalState | null>(null);
  const [signInModal, setSignInModal] = useState<SignInModalState | null>(null);
  const [pendingFocus, setPendingFocus] = useState<{ sel: string; seq: number } | null>(null);

  const mountedRef = useRef(true);
  const isMounted = useCallback(() => mountedRef.current, []);
  const followingRef = useRef(false);
  const focusSeqRef = useRef(0);
  const signingRef = useRef('');
  const snapshotRef = useRef<ServicesSnapshot | null>(null);
  const namesPromiseRef = useRef<Promise<Record<string, string>> | null>(null);
  const startSigninRef = useRef<string>(signin ?? '');
  const backTargetRef = useRef<{ service: string; returnHash: string } | null>(
    signin && returnTo && /^#\/[\w/-]*$/.test(returnTo)
      ? { service: signin, returnHash: returnTo }
      : null,
  );
  const activeSignInControlRef = useRef<{
    cancel: () => void;
    submitInput: (response: string) => Promise<void>;
  } | null>(null);

  useEffect(() => {
    snapshotRef.current = snapshot;
  }, [snapshot]);

  // Strip query parameters from hash immediately so a reload does not re-trigger sign-in.
  useEffect(() => {
    if (signin || returnTo || window.location.hash.includes('?')) {
      window.history.replaceState(window.history.state, '', '#/services');
    }
  }, [signin, returnTo]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activeSignInControlRef.current?.cancel();
    };
  }, []);

  const focusSelector = useCallback((selector: string) => {
    if (!selector) {
      return;
    }
    focusSeqRef.current += 1;
    setPendingFocus({ sel: selector, seq: focusSeqRef.current });
  }, []);

  useEffect(() => {
    if (!pendingFocus) {
      return;
    }
    const main = document.getElementById('main');
    const target = main?.querySelector<HTMLElement>(pendingFocus.sel);
    if (target) {
      if (target.matches('h1') && !target.hasAttribute('tabindex')) {
        target.tabIndex = -1;
      }
      target.focus();
    }
  }, [pendingFocus]);

  const getName = useCallback((snap: ServicesSnapshot, t: string): string => {
    const [tag, b] = splitServiceKey(t);
    const base = snap.names[tag] || tag;
    return b ? `${base} (${b})` : base;
  }, []);

  const getReturnHash = useCallback((t: string): string => {
    const back = backTargetRef.current;
    if (!back) {
      return '';
    }
    const [tag] = splitServiceKey(t);
    return back.service === t || back.service === tag ? back.returnHash : '';
  }, []);

  const followChecksRef = useRef<() => Promise<void>>(async () => {});
  const loadRef = useRef<(at?: string) => Promise<void>>(async () => {});
  const startSignInRef = useRef<(t: string, snap: ServicesSnapshot) => Promise<void>>(
    async () => {},
  );

  const openCookiesSheet = useCallback(
    (t: string, snap: ServicesSnapshot) => {
      const title = getName(snap, t);
      if (snap.cookies.error) {
        setToldModal({ title: `${title} Cookies`, text: snap.cookies.error });
        return;
      }
      const [tag] = splitServiceKey(t);
      setCookiesModal({ serviceKey: t, tag, title });
    },
    [getName],
  );

  const load = useCallback(
    async (at = '') => {
      if (!isMounted()) {
        return;
      }
      if (!namesPromiseRef.current) {
        const initialNames = appState?.service_names;
        namesPromiseRef.current = initialNames
          ? Promise.resolve(initialNames)
          : runtime.http
              .request<UiConfigPayload>('/api/ui/config')
              .then((c) => c.service_names ?? {}, () => ({}));
      }

      let status: ServiceStatusPayload;
      let cookies: ServiceCookiesPayload;
      let checks: ServiceChecksPayload;
      let busyNow: BusyPayload;
      let names: Record<string, string>;

      try {
        [status, cookies, checks, busyNow, names] = await Promise.all([
          runtime.http.request<ServiceStatusPayload>('/api/status?auth=1'),
          runtime.http.request<ServiceCookiesPayload>('/api/cookies'),
          runtime.http.request<ServiceChecksPayload>('/api/service-checks'),
          runtime.http.request<BusyPayload>('/api/busy'),
          namesPromiseRef.current,
        ]);
      } catch (caught: unknown) {
        if (isMounted()) {
          setLoadError({
            title: 'Can’t Load Services',
            message: caught instanceof Error ? caught.message : String(caught),
          });
        }
        return;
      }

      if (!isMounted()) {
        return;
      }

      if (!status.downloader?.ok) {
        setLoadError({
          title: 'Can’t Reach Downloader',
          message: status.downloader?.error || 'Downloader unreachable',
        });
        return;
      }

      const authMap = (status.authentication ?? {}) as ServicesSnapshot['auth'];
      const nextSnap: ServicesSnapshot = {
        names,
        downloader: {
          ok: true,
          ...(status.downloader.error !== undefined ? { error: status.downloader.error } : {}),
          ...(status.downloader.proxy_refused !== undefined
            ? { proxy_refused: status.downloader.proxy_refused }
            : {}),
        },
        auth: authMap,
        methods: status.authentication_methods ?? {},
        cookies: {
          used: Array.isArray(cookies.used) ? cookies.used : [],
          files: cookies.files as Record<string, CookieFileInfo[]>,
          ...(cookies.error !== undefined ? { error: cookies.error } : {}),
        },
        checks: {
          running: checks.running,
          services: checks.services as Record<string, ServiceCheckResult | undefined>,
        },
        busy: {
          authentication_setups: parseAuthSetups(busyNow.authentication_setups),
          approvals: Array.isArray(busyNow.approvals) ? busyNow.approvals : [],
        },
      };

      const previous = snapshotRef.current;
      const hadFocusInMain =
        previous !== null &&
        document.activeElement instanceof HTMLElement &&
        Boolean(document.getElementById('main')?.contains(document.activeElement));

      snapshotRef.current = nextSnap;
      setSnapshot(nextSnap);
      setLoadError(null);
      updateSignIns(status.authentication ?? {});

      if (at) {
        focusSelector(at);
      } else if (hadFocusInMain && JSON.stringify(previous) !== JSON.stringify(nextSnap)) {
        focusSelector('#view-h');
      }

      if (nextSnap.checks.running) {
        void followChecksRef.current();
      }

      const requested = startSigninRef.current;
      if (requested) {
        startSigninRef.current = '';
        const keys = Object.keys(nextSnap.methods)
          .filter((k) => k === requested || k.startsWith(`${requested}@`))
          .sort((a, b) => Number(b === requested) - Number(a === requested));
        const target =
          keys.find((k) => Boolean(nextSnap.auth[k]?.needs_user_action)) ??
          keys[0] ??
          requested;
        const [, backend] = splitServiceKey(target);
        const methods = nextSnap.methods[target] ?? [];
        if (backend || methods.some((m) => m !== 'cookies')) {
          void startSignInRef.current(target, nextSnap);
        } else if (methods.includes('cookies')) {
          openCookiesSheet(target, nextSnap);
        } else if (target) {
          const title = getName(nextSnap, target);
          setToldModal({ title, text: `${title} has no sign-in here.` });
        }
      }
    },
    [appState, focusSelector, getName, isMounted, openCookiesSheet, runtime.http, updateSignIns],
  );

  useEffect(() => {
    loadRef.current = load;
  }, [load]);

  const followChecks = useCallback(async () => {
    if (followingRef.current) {
      return;
    }
    followingRef.current = true;
    try {
      let running = Boolean(snapshotRef.current?.checks.running);
      while (isMounted() && running) {
        await waitMs(2000);
        if (!isMounted()) {
          return;
        }
        const nextChecks = await runtime.http
          .request<ServiceChecksPayload>('/api/service-checks')
          .catch(() => null);
        if (!isMounted() || !nextChecks) {
          continue;
        }
        running = nextChecks.running;
      }
    } finally {
      followingRef.current = false;
    }
    if (!isMounted()) {
      return;
    }
    const checkAllFocused =
      document.activeElement instanceof HTMLElement &&
      document.activeElement.matches('[data-checkall]');
    await loadRef.current(checkAllFocused ? '[data-checkall]' : '');
    if (isMounted()) {
      say('Check finished');
    }
  }, [isMounted, runtime.http]);

  useEffect(() => {
    followChecksRef.current = followChecks;
  }, [followChecks]);

  const startSignIn = useCallback(
    async (t: string, snap: ServicesSnapshot) => {
      if (signingRef.current) {
        return;
      }
      const [tag, backend] = splitServiceKey(t);
      const title = getName(snap, t);
      if (backend) {
        setToldModal({
          title,
          text: `Sign in to ${snap.names[tag] || tag} on the ${backend} worker. This server signs in only its own downloader.`,
        });
        return;
      }

      const url = `/api/downloader/authentication/${encodeURIComponent(tag)}`;
      const focusTarget = `[data-service="${CSS.escape(t)}"] [data-signin]`;

      signingRef.current = t;
      setSigningKey(t);
      setErrText('');
      const releaseSignIn = signInLock.begin(t);

      try {
        await runtime.http.request(url, { method: 'POST', body: {} });
      } catch (caught: unknown) {
        releaseSignIn();
        signingRef.current = '';
        if (mountedRef.current) {
          setSigningKey('');
          setErrText(caught instanceof Error ? caught.message : String(caught));
          focusSelector(focusTarget);
        }
        return;
      }

      let quit = false;
      const isQuit = () => quit;
      let shown: string | null = '';
      let sent = 0;
      let promptVersion = 0;
      let sheetShown = false;
      let end: AuthSetupItem | Record<string, never> | null = null;
      let wake: () => void = () => {};
      let moved: () => void = () => {};

      activeSignInControlRef.current = {
        cancel() {
          quit = true;
          setSignInModal(null);
          wake();
        },
        async submitInput(response: string) {
          await runtime.http.request(
            `/api/downloader/authentication/${encodeURIComponent(tag)}/input`,
            { method: 'POST', body: { response } },
          );
          shown = null;
          sent += 1;
          await new Promise<void>((resolve) => {
            moved = resolve;
          });
        },
      };

      try {
        while (!end && isMounted() && !isQuit()) {
          const n = sent;
          const now = await runtime.http.request<BusyPayload>('/api/busy').catch(() => null);
          if (!isMounted() || isQuit()) {
            break;
          }
          if (now) {
            const setups = parseAuthSetups(now.authentication_setups);
            const setup = setups.find(
              (s) => s.service === tag && (s.backend || '') === backend,
            );
            const approval = now.approvals.find((a) => a.service === tag && !a.run);
            const asked = setup?.prompt || approval?.message || '';
            if (!setup || ENDED.has(setup.state)) {
              end = setup ?? {};
            } else if (n === sent && asked !== shown && (asked || sheetShown)) {
              shown = asked;
              sheetShown = true;
              promptVersion += 1;
              setSignInModal({
                serviceKey: t,
                tag,
                title,
                prompt: setup.prompt ?? '',
                message: approval?.message ?? '',
                promptVersion,
              });
            }
            if (end || n === sent) {
              moved();
            }
          }
          if (!end) {
            await new Promise<void>((resolve) => {
              wake = resolve;
              window.setTimeout(resolve, 1000);
            });
          }
        }
      } finally {
        releaseSignIn();
        moved();
        activeSignInControlRef.current = null;
        signingRef.current = '';
        if (isMounted()) {
          setSigningKey('');
        }
      }

      if (!isMounted()) {
        void runtime.http.request(url, { method: 'DELETE', body: {} }).catch(() => {});
        return;
      }

      if (isQuit()) {
        setSignInModal(null);
        const refused = await runtime.http
          .request(url, { method: 'DELETE', body: {} })
          .then(
            () => null,
            (e: unknown) => (e instanceof Error ? e : new Error(String(e))),
          );
        await loadRef.current(focusTarget);
        if (refused && isMounted()) {
          setErrText(refused.message);
        }
        return;
      }

      setSignInModal(null);

      const endState = end && 'state' in end ? end.state : undefined;
      if (endState && endState !== 'authenticated') {
        setToldModal({
          title,
          text: formatEnding(end as AuthSetupItem),
          onCloseFocus: focusTarget,
        });
        return;
      }

      if (endState) {
        say('Signed in');
      }

      const to = getReturnHash(t);
      if (to) {
        backTargetRef.current = null;
        window.location.hash = to;
        return;
      }
      await loadRef.current(focusTarget);
    },
    [focusSelector, getName, getReturnHash, isMounted, runtime.http, signInLock],
  );

  useEffect(() => {
    startSignInRef.current = startSignIn;
  }, [startSignIn]);

  useEffect(() => {
    void loadRef.current();
  }, []);

  const handleCheckAll = async () => {
    if (!snapshot || snapshot.cookies.used.length === 0 || busyBtn !== null) {
      return;
    }
    const wasFocused =
      document.activeElement instanceof HTMLElement &&
      document.activeElement.matches('[data-checkall]');
    setBusyBtn('checkall');
    try {
      const checks = await runtime.http.request<ServiceChecksPayload>('/api/service-checks', {
        method: 'POST',
        body: {},
      });
      if (!isMounted()) {
        return;
      }
      setErrText('');
      const updated: ServicesSnapshot = {
        ...snapshot,
        checks: {
          running: checks.running,
          services: checks.services as Record<string, ServiceCheckResult | undefined>,
        },
      };
      snapshotRef.current = updated;
      setSnapshot(updated);
      if (wasFocused) {
        focusSelector('[data-checkall]');
      }
      void followChecks();
    } catch (caught: unknown) {
      if (isMounted()) {
        setErrText(caught instanceof Error ? caught.message : String(caught));
      }
    } finally {
      if (isMounted()) {
        setBusyBtn(null);
      }
    }
  };

  const handleAllowProxies = async () => {
    if (busyBtn !== null) {
      return;
    }
    setBusyBtn('allow');
    try {
      await runtime.http.request('/api/downloader/allow-proxies', {
        method: 'POST',
        body: {},
      });
      if (!isMounted()) {
        return;
      }
      setErrText('');
      await load('#view-h');
      if (isMounted()) {
        say('Proxies allowed');
      }
    } catch (caught: unknown) {
      if (isMounted()) {
        setErrText(caught instanceof Error ? caught.message : String(caught));
      }
    } finally {
      if (isMounted()) {
        setBusyBtn(null);
      }
    }
  };

  const handleDeleteCookies = async (t: string, profile: string) => {
    if (!snapshot || busyBtn !== null) {
      return;
    }
    const title = getName(snapshot, t);
    const yes = await confirm({ title: `Delete ${title} cookies?`, action: 'Delete' });
    if (!yes || !isMounted()) {
      return;
    }
    const key = `del:${t}:${profile}`;
    setBusyBtn(key);
    try {
      const [tag] = splitServiceKey(t);
      await runtime.http.request('/api/cookies/delete', {
        method: 'POST',
        body: { service: tag, profile },
      });
      if (!isMounted()) {
        return;
      }
      setErrText('');
      await load('#view-h');
      if (isMounted()) {
        say('Cookies deleted');
      }
    } catch (caught: unknown) {
      if (isMounted()) {
        setErrText(caught instanceof Error ? caught.message : String(caught));
      }
    } finally {
      if (isMounted()) {
        setBusyBtn(null);
      }
    }
  };

  const moreNav = (
    <nav className="group ways narrow-only" aria-label="More services">
      <GoRow to="/services/devices" label="Devices" />
    </nav>
  );

  if (loadError) {
    return (
      <>
        <FailedScreen
          label="Services"
          title={loadError.title}
          message={loadError.message}
          onRetry={() => {
            setLoadError(null);
            void load();
          }}
        />
        {moreNav}
      </>
    );
  }

  if (!snapshot) {
    return (
      <>
        <div className="titlebar">
          <h1 className="large" id="view-h">
            Services
          </h1>
          <button className="btn" type="button" data-checkall="" aria-disabled="true">
            Check All
          </button>
        </div>
        <div className="svc-grid">
          <Skeleton rows={3} />
          <Skeleton rows={3} />
          <Skeleton rows={2} />
        </div>
        {moreNav}
        <span className="sr" role="status">
          Loading services
        </span>
      </>
    );
  }

  const isConnected = (t: string): boolean => {
    const [tag] = splitServiceKey(t);
    return (
      snapshot.cookies.used.includes(tag) ||
      Boolean(snapshot.cookies.files[tag]?.length) ||
      snapshot.auth[t]?.state === 'validated'
    );
  };

  const allServices = [
    ...new Set([
      ...snapshot.cookies.used,
      ...Object.keys(snapshot.methods),
      ...Object.keys(snapshot.auth),
      ...Object.keys(snapshot.cookies.files),
    ]),
  ].sort((a, b) => getName(snapshot, a).localeCompare(getName(snapshot, b)));

  const renderStatus = (t: string) => {
    const [tag] = splitServiceKey(t);
    const a = snapshot.auth[t] ?? {};
    const check = snapshot.checks.services[tag];
    const used = snapshot.cookies.used.includes(tag);
    const signed =
      a.state === 'validated' && a.validated_at
        ? `Signed in ${day(a.validated_at)}`
        : a.state === 'anonymous'
          ? 'No sign-in needed'
          : '';

    if (!isConnected(t)) {
      if (a.needs_user_action) {
        return (
          <div className="status warn">
            <Glyph tone="warn" icon="bang" />
            Needs Sign-In
          </div>
        );
      }
      return signed ? <div className="s">{signed}</div> : null;
    }

    if (check?.ok === false) {
      const stage = check.failed?.[0] ?? '';
      const stageLabel = STAGES[stage] ?? stage;
      const stageMsg = check.stages?.[stage]?.message;
      return (
        <>
          <div className="status bad">
            <Glyph tone="bad" icon="x" />
            {stageLabel} Failed · {check.checked ? when(check.checked) : ''}
          </div>
          {stageMsg ? <div className="s">{stageMsg}</div> : null}
        </>
      );
    }

    if (a.needs_user_action) {
      return (
        <div className="status warn">
          <Glyph tone="warn" icon="bang" />
          Needs Sign-In
        </div>
      );
    }

    if (check?.ok) {
      return (
        <>
          <div className="status ok">
            <Glyph tone="ok" icon="check" />
            Passed · {check.checked ? when(check.checked) : ''}
          </div>
          {signed ? <div className="s">{signed}</div> : null}
        </>
      );
    }

    if (!used) {
      return (
        <>
          <div className="status ok">
            <Glyph tone="ok" icon="check" />
            Connected
          </div>
          {signed ? <div className="s">{signed}</div> : null}
        </>
      );
    }

    return (
      <>
        <div className="status">Not Checked</div>
        {signed ? <div className="s">{signed}</div> : null}
      </>
    );
  };

  const renderCard = (t: string) => {
    const [tag, backend] = splitServiceKey(t);
    const n = getName(snapshot, t);
    const methods = snapshot.methods[t] ?? [];
    const waits =
      snapshot.busy.authentication_setups.some(
        (s) => s.service === tag && (s.backend || '') === backend && !ENDED.has(s.state),
      ) || snapshot.busy.approvals.some((a) => a.service === tag && !a.run);
    const hot = snapshot.auth[t]?.needs_user_action || waits ? ' primary' : '';
    const files = snapshot.cookies.files[tag] ?? [];
    const hasCookiesMethod = methods.includes('cookies');
    const hasOtherMethod = methods.some((m) => m !== 'cookies');
    const initials = n
      .split(/\s+/)
      .map((w) => w[0] ?? '')
      .join('')
      .slice(0, 2)
      .toUpperCase();

    return (
      <section className="svc" aria-labelledby={`svc-${t}`} data-service={t} key={t}>
        <div className="svc-h">
          <span className="mono" aria-hidden="true">
            {initials}
          </span>
          <div>
            <h3 id={`svc-${t}`}>{n}</h3>
            {renderStatus(t)}
          </div>
        </div>

        {files.map((f, idx) => {
          const delKey = `del:${t}:${f.profile}`;
          const deleting = busyBtn === delKey;
          return (
            <div className="ck" key={`${f.profile}-${String(idx)}`}>
              <div>
                <div>Cookies{f.profile ? ` · ${f.profile}` : ''}</div>
                <div className={`s${f.unreadable || f.expired ? ' bad' : ''}`}>
                  {cookieKeptText(f)}
                </div>
              </div>
              <button
                className="icon-btn"
                type="button"
                data-delete={f.profile}
                aria-busy={deleting ? 'true' : undefined}
                aria-label={
                  deleting
                    ? 'Deleting'
                    : `Delete Cookies${f.profile ? ` (${f.profile})` : ''} for ${n}`
                }
                onClick={() => {
                  void handleDeleteCookies(t, f.profile);
                }}
              >
                {deleting ? <span className="spin" /> : <Icon name="trash" />}
              </button>
            </div>
          );
        })}

        {waits ? (
          <div className="ck">
            <div className="status warn">
              <Glyph tone="warn" icon="clock" />
              Sign-in waiting for you
            </div>
          </div>
        ) : null}

        {hasCookiesMethod || hasOtherMethod ? (
          <div className="acts">
            {hasCookiesMethod ? (
              <button
                className={`btn sm${hot}`}
                type="button"
                data-cookies=""
                aria-label={`Add Cookies for ${n}`}
                onClick={() => {
                  openCookiesSheet(t, snapshot);
                }}
              >
                Add Cookies
              </button>
            ) : null}
            {hasOtherMethod ? (
              <button
                className={`btn sm${hot}`}
                type="button"
                data-signin=""
                aria-label={`Sign In to ${n}`}
                aria-busy={signingKey === t ? 'true' : undefined}
                aria-disabled={signingKey && signingKey !== t ? 'true' : undefined}
                onClick={() => {
                  if (!signingKey) {
                    void startSignIn(t, snapshot);
                  }
                }}
              >
                {signingKey === t ? <span className="spin" /> : 'Sign In'}
              </button>
            ) : null}
          </div>
        ) : null}
      </section>
    );
  };

  if (allServices.length === 0) {
    return (
      <>
        <div className="titlebar">
          <h1 className="large" id="view-h">
            Services
          </h1>
        </div>
        <EmptyState icon="key" title="No Services" />
        {moreNav}
      </>
    );
  }

  const connectedList = allServices.filter(isConnected);
  const availableList = allServices.filter((t) => !isConnected(t));
  const checkRunning = snapshot.checks.running || busyBtn === 'checkall';
  const checkOff = !checkRunning && snapshot.cookies.used.length === 0;
  const refused = snapshot.downloader.proxy_refused;

  return (
    <>
      <div className="titlebar">
        <h1 className="large" id="view-h">
          Services
        </h1>
        {checkRunning ? (
          <button className="btn" type="button" data-checkall="" aria-busy="true">
            <span className="spin" aria-hidden="true" />
            Checking
          </button>
        ) : (
          <button
            className="btn"
            type="button"
            data-checkall=""
            aria-disabled={checkOff ? 'true' : undefined}
            onClick={() => {
              void handleCheckAll();
            }}
          >
            Check All
          </button>
        )}
      </div>

      <p className="fnote bad" data-err="" role="alert">
        {errText ? (
          <>
            <Icon name="alert" />
            {errText}
          </>
        ) : null}
      </p>

      {refused ? (
        <div className="group proxies">
          <div className="banner">
            <Glyph tone="warn" large icon="shield" />
            <div>
              <div className="t">Downloader Refused Its Proxies</div>
              <div className="s">{when(refused)}</div>
            </div>
            <button
              className="btn sm"
              type="button"
              data-allow=""
              aria-busy={busyBtn === 'allow' ? 'true' : undefined}
              aria-label={busyBtn === 'allow' ? 'Allowing' : undefined}
              onClick={() => {
                void handleAllowProxies();
              }}
            >
              {busyBtn === 'allow' ? <span className="spin" /> : 'Allow'}
            </button>
          </div>
        </div>
      ) : null}

      {connectedList.length > 0 ? (
        <section aria-labelledby="connected">
          <div className="sec">
            <h2 id="connected">Connected</h2>
          </div>
          <div className="svc-grid">{connectedList.map(renderCard)}</div>
        </section>
      ) : null}

      {availableList.length > 0 ? (
        <section aria-labelledby="available">
          <div className="sec">
            <h2 id="available">Available Services</h2>
          </div>
          <div className="svc-grid">{availableList.map(renderCard)}</div>
        </section>
      ) : null}

      {moreNav}

      {cookiesModal ? (
        <CookiesSheetContent
          modal={cookiesModal}
          onClose={() => {
            setCookiesModal(null);
          }}
          onSaved={(serviceKey) => {
            say('Cookies saved');
            const to = getReturnHash(serviceKey);
            if (to) {
              backTargetRef.current = null;
              window.location.hash = to;
              return;
            }
            void load(`[data-service="${CSS.escape(serviceKey)}"] [data-cookies]`);
          }}
        />
      ) : null}

      {signInModal ? (
        <SignInSheetContent
          key={signInModal.promptVersion}
          modal={signInModal}
          onSendResponse={async (response) => {
            await activeSignInControlRef.current?.submitInput(response);
          }}
          onCancel={() => {
            activeSignInControlRef.current?.cancel();
          }}
        />
      ) : null}

      {toldModal ? (
        <Sheet
          open
          title={toldModal.title}
          cancel=""
          action="Done"
          onClose={() => {
            const focusBack = toldModal.onCloseFocus;
            setToldModal(null);
            if (focusBack) {
              void load(focusBack);
            }
          }}
          onSubmit={() => {
            // Closing via Done button.
          }}
        >
          <p className="fnote bad" role="alert">
            <Icon name="alert" />
            {toldModal.text}
          </p>
        </Sheet>
      ) : null}
    </>
  );
}
