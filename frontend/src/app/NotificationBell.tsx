import { useRouter } from '@tanstack/react-router';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
} from 'react';
import { formatNextSyncLabel } from '../features/schedule/scheduleHelpers';
import { queryKeys, type InboxPayload } from '../query/index';
import {
  Glyph,
  Icon,
  ServiceLogo,
  say,
  when,
  type GlyphTone,
  type IconName,
} from '../ui/index';
import { useAppRuntime, useAppState, useCounts, useSync } from './AppRuntimeContext';
import { useNavigation } from './NavigationContext';

interface InboxAction {
  kind?: string;
  run?: string;
  done?: boolean;
  expires_at?: number;
}

interface InboxItem {
  id?: string;
  at: string;
  level?: string;
  title: string;
  message?: string;
  service?: string;
  action?: InboxAction | null;
}

interface TypedInboxPayload {
  lastSync?: string | null;
  nextSync?: string;
  read_at?: string;
  unread?: number;
  items: InboxItem[];
}

interface HealthEntry {
  ok?: boolean;
  version?: string | null;
  error?: string;
  services?: number;
}

interface StatusPayload {
  sonarr?: HealthEntry;
  radarr?: HealthEntry;
  downloader?: HealthEntry;
  [key: string]: unknown;
}

const LEVEL_MAP: Record<string, [GlyphTone, IconName]> = {
  success: ['ok', 'check'],
  warning: ['warn', 'alert'],
  error: ['bad', 'x'],
};

function isPending(item: InboxItem): boolean {
  const action = item.action;
  if (!action || action.done) {
    return false;
  }
  if (action.expires_at && action.expires_at * 1000 < Date.now()) {
    return false;
  }
  return true;
}

function itemActionMeta(item: InboxItem): { to: string; label: string } | null {
  if (item.action?.kind === 'confirm-audio') {
    return { to: '/downloads/languages', label: 'Choose' };
  }
  if (item.action?.kind === 'input') {
    if (!item.action.run) {
      return { to: '/services', label: 'Sign in' };
    }
    if (isPending(item)) {
      return { to: '/downloads', label: 'Review' };
    }
    return {
      to: `/downloads/log/${encodeURIComponent(item.action.run)}`,
      label: 'View',
    };
  }
  if (item.service) {
    return { to: '/services', label: isPending(item) ? 'Sign in' : 'View' };
  }
  return null;
}

function asTypedInbox(raw: InboxPayload | undefined): TypedInboxPayload | null {
  if (!raw || !Array.isArray(raw.items)) {
    return null;
  }
  return {
    ...raw,
    items: raw.items as unknown as InboxItem[],
  };
}

function openDialog(dialog: HTMLDialogElement): void {
  if (dialog.open) {
    return;
  }
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function closeDialog(dialog: HTMLDialogElement): void {
  if (!dialog.open) {
    return;
  }
  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}

export function NotificationBell() {
  const router = useRouter();
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const { askCounts } = useCounts();
  const { state: syncState, triggerSync } = useSync();
  const {
    overlay,
    closeBell,
    setBellTab,
    setBellSubview,
    nextSyncLabel,
    staleUpdateMessage,
    updateBannerCollapsed,
    dismissUpdateForLater,
    reviewUpdate,
    reloadApp,
  } = useNavigation();

  const isOpen = overlay.kind === 'bell';
  const activeTab = isOpen ? overlay.tab : 'requests';
  const subview = isOpen ? overlay.subview : 'main';

  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const userPickedTabRef = useRef(false);
  const mountedRef = useRef(true);
  const inboxRequest = useRef(0);

  const cachedInbox = asTypedInbox(
    runtime.queryClient.getQueryData<InboxPayload>(queryKeys.inbox),
  );
  const [receivedAt, setReceivedAt] = useState(Date.now);
  const [box, setBox] = useState<TypedInboxPayload | null>(cachedInbox);
  const [loadError, setLoadError] = useState('');
  const [actionError, setActionError] = useState('');
  const [busyAct, setBusyAct] = useState<'read' | 'clear' | null>(null);
  const [statusData, setStatusData] = useState<StatusPayload | null>(null);
  const [statusError, setStatusError] = useState('');
  const [statusLoading, setStatusLoading] = useState(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const loadInbox = useCallback(() => {
    const request = ++inboxRequest.current;
    return runtime.http.request<InboxPayload>('/api/inbox').then(
      (raw) => {
        if (!mountedRef.current || request !== inboxRequest.current) {
          return;
        }
        runtime.queryClient.setQueryData(queryKeys.inbox, raw);
        const typed = asTypedInbox(raw);
        if (typed) {
          setReceivedAt(Date.now());
          setBox(typed);
          setLoadError('');
        }
      },
      (caught: unknown) => {
        if (!mountedRef.current || request !== inboxRequest.current) {
          return;
        }
        setLoadError(caught instanceof Error ? caught.message : String(caught));
      },
    );
  }, [runtime]);

  const loadStatus = useCallback(
    (showSpinner = false) => {
      if (showSpinner) {
        setStatusLoading(true);
        setStatusError('');
      }
      return runtime.http.request<StatusPayload>('/api/status').then(
        (raw) => {
          if (!mountedRef.current) {
            return;
          }
          runtime.queryClient.setQueryData(queryKeys.services.status('default'), raw);
          setStatusData(raw);
          setStatusError('');
          setStatusLoading(false);
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setStatusError(caught instanceof Error ? caught.message : String(caught));
          setStatusLoading(false);
        },
      );
    },
    [runtime],
  );

  // Open/close native modal dialog and trap Escape/backdrop close.
  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    if (!isOpen) {
      userPickedTabRef.current = false;
      closeDialog(dialog);
      return;
    }
    openDialog(dialog);
    closeBtnRef.current?.focus({ preventScroll: true });

    const onCancel = (event: Event) => {
      event.preventDefault();
      closeBell();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      closeDialog(dialog);
    };
  }, [isOpen, closeBell]);

  // Fetch /api/inbox on open, live SSE updates, and 15s refresh while open.
  useEffect(() => {
    if (!isOpen) {
      return;
    }
    const initialTimer = window.setTimeout(() => {
      void loadInbox();
    }, 0);
    let prevSig: string | null = null;
    const unsubLive = runtime.live.subscribe((cards, queue) => {
      const nextSig = `${queue}|${cards
        .map((c) => `${c.id}:${c.prompt?.id ?? ''}`)
        .sort()
        .join(',')}`;
      if (prevSig !== null && nextSig !== prevSig) {
        void loadInbox();
      }
      prevSig = nextSig;
    });
    const timer = window.setInterval(() => {
      void loadInbox();
    }, 15_000);
    return () => {
      window.clearTimeout(initialTimer);
      unsubLive();
      window.clearInterval(timer);
    };
  }, [isOpen, loadInbox, runtime]);

  // Fetch /api/status whenever viewing the Sync log subview.
  useEffect(() => {
    if (!isOpen || activeTab !== 'activity' || subview !== 'log') {
      return;
    }
    const timer = window.setTimeout(() => {
      void loadStatus(false);
    }, 0);
    return () => {
      window.clearTimeout(timer);
    };
  }, [isOpen, activeTab, subview, loadStatus]);

  const { waiting, rest, unreadCount, readAt } = useMemo(() => {
    const items = box?.items ?? [];
    const rAt = box?.read_at ?? '';
    const req = items.filter(isPending);
    const upd = items.filter((i) => !isPending(i));
    const computedUnread =
      box?.unread ?? items.filter((item) => item.at > rAt).length;
    return {
      waiting: req,
      rest: upd,
      unreadCount: computedUnread,
      readAt: rAt,
    };
  }, [box]);

  // Auto-select Updates tab when opened with zero pending requests and at least one update.
  useEffect(() => {
    if (!isOpen || userPickedTabRef.current || activeTab !== 'requests' || !box) {
      return;
    }
    if (waiting.length === 0 && rest.length > 0) {
      setBellTab('updates');
    }
  }, [isOpen, activeTab, box, waiting.length, rest.length, setBellTab]);

  if (!isOpen) {
    return null;
  }

  const runInboxAction = (kind: 'read' | 'clear', path: string, doneMessage: string) => {
    if (busyAct !== null) {
      return;
    }
    setBusyAct(kind);
    setActionError('');
    void runtime.http
      .request<InboxPayload>(path, { method: 'POST', body: {} })
      .then(
        (raw) => {
          if (!mountedRef.current) {
            return;
          }
          setBusyAct(null);
          inboxRequest.current++;
          runtime.queryClient.setQueryData(queryKeys.inbox, raw);
          const typed = asTypedInbox(raw);
          if (typed) {
            setReceivedAt(Date.now());
            setLoadError('');
            setBox(typed);
          }
          void askCounts();
          say(doneMessage);
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setBusyAct(null);
          setActionError(caught instanceof Error ? caught.message : String(caught));
        },
      );
  };

  const navigateFromBell = (event: MouseEvent<HTMLAnchorElement>, to: string) => {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    ) {
      return;
    }
    event.preventDefault();
    closeBell({ restoreFocus: false, restoreScroll: false });
    void router.navigate({ to, viewTransition: true });
  };

  const defaultNotifTab = waiting.length > 0 ? 'requests' : rest.length > 0 ? 'updates' : 'requests';

  const headerTitle =
    activeTab === 'activity'
      ? subview === 'log'
        ? 'Sync log'
        : 'Sync and app updates'
      : 'Notifications';

  const last = box?.lastSync ? Date.parse(box.lastSync) : NaN;
  const minutes = Math.floor((receivedAt - last) / 60_000);
  const lastLabel = Number.isFinite(last)
    ? minutes < 1 ? 'Last sync just now' : minutes < 60
      ? `Last sync ${String(minutes)} min ago` : `Last sync ${when(last)}`
    : null;
  const nextLabel = formatNextSyncLabel(box?.nextSync, receivedAt) ?? nextSyncLabel;
  const syncSummaryText = syncState.syncing
    ? 'Syncing…'
    : syncState.err
      ? 'Sync error'
      : syncState.synced
        ? 'Synced just now'
        : lastLabel;

  const renderRow = (item: InboxItem, idx: number) => {
    const unread = item.at > readAt;
    const [tone, icon]: [GlyphTone, IconName] =
      (item.level ? LEVEL_MAP[item.level] : undefined) ?? ['neutral', 'bang'];
    const act = itemActionMeta(item);
    const key = item.id || `${item.at}-${String(idx)}`;

    return (
      <div className={`bell-row${unread ? ' unread' : ''}`} role="listitem" key={key}>
        <span className="bell-dot" aria-hidden="true" data-unread={unread ? 'true' : 'false'} />
        <div className="bell-ico">
          {item.service ? (
            <ServiceLogo tag={item.service} resolveServiceName={svc} />
          ) : (
            <Glyph tone={tone} icon={icon} />
          )}
        </div>
        <div className="bell-copy">
          <div className="t">
            {unread ? <span className="sr">Unread: </span> : null}
            {item.title}
          </div>
          {item.message ? <div className="s">{item.message}</div> : null}
          <time className="bell-time num" dateTime={item.at}>
            {when(item.at)}
          </time>
        </div>
        {act ? (
          <a
            className="btn sm bell-act"
            href={`#${act.to}`}
            onClick={(event) => {
              navigateFromBell(event, act.to);
            }}
          >
            {act.label}
          </a>
        ) : null}
      </div>
    );
  };

  const healthRows: Array<{ key: string; label: string; entry: HealthEntry | undefined }> = [
    { key: 'sonarr', label: 'Sonarr', entry: statusData?.sonarr },
    { key: 'radarr', label: 'Radarr', entry: statusData?.radarr },
    { key: 'downloader', label: 'Downloader', entry: statusData?.downloader },
  ];

  return (
    <dialog
      ref={dialogRef}
      className="bell-panel"
      aria-labelledby="bell-h"
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          closeBell();
        }
      }}
    >
      <div className="bell-head">
        {activeTab === 'activity' ? (
          <button
            type="button"
            className="btn sm bell-back"
            onClick={() => {
              if (subview === 'log') {
                setBellSubview('main');
              } else {
                userPickedTabRef.current = true;
                setBellTab(defaultNotifTab);
              }
            }}
          >
            <Icon name="back" />
            <span>Back</span>
          </button>
        ) : null}
        <h2 id="bell-h">{headerTitle}</h2>
        <button
          ref={closeBtnRef}
          type="button"
          className="btn sm bell-close"
          onClick={() => {
            closeBell();
          }}
        >
          Close
        </button>
      </div>

      {activeTab !== 'activity' ? (
        <>
          <div className="bell-toolbar">
            <a
              className="link bell-delivery"
              href="#/settings/notifications"
              onClick={(event) => {
                navigateFromBell(event, '/settings/notifications');
              }}
            >
              Delivery settings
            </a>
            {unreadCount > 0 ? (
              <button
                type="button"
                className="btn sm"
                data-read=""
                aria-busy={busyAct === 'read' ? 'true' : undefined}
                aria-label={busyAct === 'read' ? 'Marking all read' : undefined}
                onClick={() => {
                  runInboxAction('read', '/api/inbox/read', 'All marked read');
                }}
              >
                {busyAct === 'read' ? <span className="spin" /> : 'Mark all read'}
              </button>
            ) : null}
          </div>

          <div className="bell-tabs" role="group" aria-label="Notification categories">
            <button
              type="button"
              className="bell-tab"
              aria-pressed={activeTab === 'requests'}
              onClick={() => {
                userPickedTabRef.current = true;
                setBellTab('requests');
              }}
            >
              <span>Requests</span>
              <span className="num">{waiting.length}</span>
            </button>
            <button
              type="button"
              className="bell-tab"
              aria-pressed={activeTab === 'updates'}
              onClick={() => {
                userPickedTabRef.current = true;
                setBellTab('updates');
              }}
            >
              <span>Updates</span>
              <span className="num">{rest.length}</span>
            </button>
          </div>
        </>
      ) : null}

      <div className="bell-body">
        {actionError ? (
          <p className="fnote bad bell-err" role="alert">
            <Icon name="alert" />
            {actionError}
          </p>
        ) : null}
        {loadError && !box ? (
          <div className="bell-empty">
            <p className="s">{loadError}</p>
            <button
              type="button"
              className="btn sm"
              onClick={() => {
                void loadInbox();
              }}
            >
              Retry
            </button>
          </div>
        ) : activeTab === 'activity' ? (
          subview === 'log' ? (
            <div className="bell-activity">
              {statusLoading && !statusData ? (
                <p className="quiet">Checking connections…</p>
              ) : statusError ? (
                <p className="fnote bad" role="alert">
                  <Icon name="alert" />
                  {statusError}
                </p>
              ) : (
                <div className="group">
                  {healthRows.map(({ key, label, entry }) => {
                    const ok = entry?.ok;
                    const tone = ok ? 'ok' : ok === false ? 'bad' : '';
                    const detail =
                      entry && ok
                        ? entry.version
                          ? `Connected · ${entry.version}`
                          : 'Connected'
                        : entry && ok === false
                          ? entry.error || 'Not connected'
                          : 'Not configured';
                    return (
                      <div className="cell" key={key}>
                        <div>
                          <div className="t">{label}</div>
                          <div className={`s${ok === false ? ' bad' : ''}`}>{detail}</div>
                        </div>
                        <span className={`status ${tone}`}>
                          {ok ? 'OK' : ok === false ? 'Error' : 'Idle'}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
              <div className="acts bell-log-acts">
                <button
                  type="button"
                  className="btn sm"
                  onClick={() => {
                    void loadStatus(true);
                  }}
                >
                  Refresh
                </button>
                <button
                  type="button"
                  className="btn sm primary"
                  disabled={syncState.syncing}
                  onClick={() => {
                    void triggerSync();
                  }}
                >
                  {syncState.syncing ? 'Syncing…' : syncState.err ? 'Retry' : 'Sync now'}
                </button>
              </div>
            </div>
          ) : (
            <div className="bell-activity">
              {staleUpdateMessage ? (
                updateBannerCollapsed ? (
                  <div className="bell-card bell-update-compact" data-stale-banner="">
                    <div className="bell-card-row">
                      <span className="t">Update available</span>
                      <button
                        type="button"
                        className="btn sm"
                        onClick={() => {
                          reviewUpdate();
                        }}
                      >
                        Review
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className="bell-card bell-update-card" data-stale-banner="">
                    <div className="t">Update available</div>
                    <p className="s">{staleUpdateMessage}</p>
                    <div className="acts">
                      <button
                        type="button"
                        className="btn sm"
                        data-dismiss-stale=""
                        onClick={() => {
                          dismissUpdateForLater();
                        }}
                      >
                        Later
                      </button>
                      <button
                        type="button"
                        className="btn sm primary"
                        data-reload=""
                        onClick={() => {
                          reloadApp();
                        }}
                      >
                        Reload
                      </button>
                    </div>
                  </div>
                )
              ) : null}

              <div className="bell-card">
                <div className="t">Library sync</div>
                <p className={`s${syncState.err ? ' bad' : ''}`}>
                  {syncState.syncing
                    ? 'Syncing library with Sonarr and Radarr…'
                    : syncState.err
                      ? syncState.err
                      : syncState.synced
                        ? 'Library synced.'
                        : nextLabel || 'Check Sonarr and Radarr for new items.'}
                </p>
                {syncState.syncing ? (
                  <progress className="bar bell-progress" aria-label="Syncing library" />
                ) : null}
                <div className="acts">
                  <button
                    type="button"
                    className="btn sm"
                    onClick={() => {
                      setBellSubview('log');
                    }}
                  >
                    View log
                  </button>
                  <button
                    type="button"
                    className="btn sm primary"
                    disabled={syncState.syncing}
                    onClick={() => {
                      void triggerSync();
                    }}
                  >
                    {syncState.syncing ? 'Syncing…' : syncState.err ? 'Retry' : 'Sync now'}
                  </button>
                </div>
              </div>

              <button
                type="button"
                className="btn sm bell-back-all"
                onClick={() => {
                  userPickedTabRef.current = true;
                  setBellTab(defaultNotifTab);
                }}
              >
                Back to notifications
              </button>
            </div>
          )
        ) : !box ? (
          <div className="bell-empty">
            <p className="quiet">Loading notifications…</p>
          </div>
        ) : activeTab === 'requests' ? (
          waiting.length > 0 ? (
            <div className="bell-list" role="list">
              {waiting.map(renderRow)}
            </div>
          ) : (
            <div className="bell-empty">
              <p className="quiet">
                {rest.length === 0 ? 'No notifications' : 'No requests'}
              </p>
            </div>
          )
        ) : (
          <>
            {rest.length > 0 ? (
              <>
                <div className="bell-updates-bar">
                  <button
                    type="button"
                    className="btn sm"
                    data-clear=""
                    aria-busy={busyAct === 'clear' ? 'true' : undefined}
                    onClick={() => {
                      runInboxAction('clear', '/api/inbox/clear', 'Completed updates cleared');
                    }}
                  >
                    {busyAct === 'clear' ? <span className="spin" /> : 'Clear completed'}
                  </button>
                </div>
                <div className="bell-list" role="list">
                  {rest.map(renderRow)}
                </div>
              </>
            ) : (
              <div className="bell-empty">
                <p className="quiet">
                  {waiting.length === 0 ? 'No notifications' : 'No updates'}
                </p>
              </div>
            )}
          </>
        )}
      </div>

      {activeTab !== 'activity' ? (
        <button
          type="button"
          className="bell-sync-footer"
          onClick={() => {
            userPickedTabRef.current = true;
            setBellTab('activity');
          }}
        >
          <Icon name="sync" />
          <span className="bell-sync-copy">
            <strong>{staleUpdateMessage ? 'Update available' : 'Sync and app updates'}</strong>
            <span>{[syncSummaryText, nextLabel].filter(Boolean).join(' · ')}</span>
          </span>
          <Icon name="chev" className="chev" />
        </button>
      ) : null}
    </dialog>
  );
}
