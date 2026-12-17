import { useCallback, useEffect, useRef, useState } from 'react';
import { useAppRuntime, useCounts } from '../../app/index';
import type { InboxPayload } from '../../query/index';
import {
  EmptyState,
  FailedScreen,
  Glyph,
  Icon,
  Skeleton,
  say,
  useConfirm,
  when,
  type GlyphTone,
  type IconName,
} from '../../ui/index';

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
  read_at?: string;
  unread?: number;
  items: InboxItem[];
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

function itemHref(item: InboxItem): string {
  if (item.action?.kind === 'input') {
    if (!item.action.run) {
      return '#/services';
    }
    if (isPending(item)) {
      return '#/downloads';
    }
    return `#/downloads/log/${encodeURIComponent(item.action.run)}`;
  }
  if (item.action?.kind === 'confirm-audio') {
    return '#/downloads/languages';
  }
  return item.service ? '#/services' : '';
}

function liveSig(
  cards: ReadonlyArray<{ id: string; prompt?: { id?: string } | null }>,
  queue: string,
): string {
  return `${queue}|${cards
    .map((c) => `${c.id}:${c.prompt?.id ?? ''}`)
    .sort()
    .join(',')}`;
}

function asTypedInbox(raw: InboxPayload): TypedInboxPayload {
  return {
    ...(raw.read_at === undefined ? {} : { read_at: raw.read_at }),
    ...(raw.unread === undefined ? {} : { unread: raw.unread }),
    items: raw.items as unknown as InboxItem[],
  };
}

export function InboxScreen() {
  const runtime = useAppRuntime();
  const { askCounts } = useCounts();
  const confirm = useConfirm();

  const [box, setBox] = useState<TypedInboxPayload | null>(null);
  const [loadError, setLoadError] = useState('');
  const [actionError, setActionError] = useState('');
  const [busyAct, setBusyAct] = useState<'read' | 'clear' | null>(null);

  const mountedRef = useRef(true);
  const loadingRef = useRef(false);
  const dirtyRef = useRef(false);
  const lastSnapRef = useRef('');

  const load = useCallback((): Promise<void> => {
    const run = (): Promise<void> => {
      if (!mountedRef.current) {
        return Promise.resolve();
      }
      if (loadingRef.current) {
        dirtyRef.current = true;
        return Promise.resolve();
      }
      loadingRef.current = true;
      return runtime.http
        .request<InboxPayload>('/api/inbox')
        .then(
          (raw) => {
            if (!mountedRef.current) {
              return;
            }
            const typed = asTypedInbox(raw);
            const snap = JSON.stringify([typed, typed.items.map(isPending)]);
            if (snap !== lastSnapRef.current) {
              lastSnapRef.current = snap;
              setBox(typed);
              setLoadError('');
            }
          },
          (caught: unknown) => {
            if (!mountedRef.current) {
              return;
            }
            lastSnapRef.current = '';
            setLoadError(caught instanceof Error ? caught.message : String(caught));
          },
        )
        .finally(() => {
          loadingRef.current = false;
          if (dirtyRef.current && mountedRef.current) {
            dirtyRef.current = false;
            void run();
          }
        });
    };
    return run();
  }, [runtime]);

  useEffect(() => {
    mountedRef.current = true;
    let prevSig: string | null = null;
    const stopLive = runtime.live.subscribe((cards, queue) => {
      const next = liveSig(cards, queue);
      if (
        prevSig !== null
          ? next !== prevSig
          : loadingRef.current && cards.some((c) => Boolean(c.prompt))
      ) {
        void load();
      }
      prevSig = next;
    });
    void load();
    const tick = load as unknown as () => void;
    const timer = window.setInterval(tick, 15000);
    return () => {
      mountedRef.current = false;
      stopLive();
      window.clearInterval(timer);
    };
  }, [runtime, load]);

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
          const typed = asTypedInbox(raw);
          lastSnapRef.current = JSON.stringify([typed, typed.items.map(isPending)]);
          setBox(typed);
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

  if (loadError && !box) {
    return (
      <FailedScreen
        label="Inbox"
        title="Can’t Load the Inbox"
        message={loadError}
        onRetry={() => {
          void load();
        }}
      />
    );
  }

  if (!box) {
    return (
      <>
        <div className="titlebar">
          <h1 className="large" id="view-h" tabIndex={-1}>
            Inbox
          </h1>
          <div className="tb-acts" />
        </div>
        <Skeleton rows={4} />
        <span className="sr" role="status">
          Loading the inbox
        </span>
      </>
    );
  }

  const readAt = box.read_at ?? '';
  const waiting = box.items.filter(isPending);
  const rest = box.items.filter((i) => !isPending(i));

  const renderRow = (item: InboxItem, idx: number) => {
    const unread = item.at > readAt;
    const [tone, icon]: [GlyphTone, IconName] =
      (item.level ? LEVEL_MAP[item.level] : undefined) ?? ['neutral', 'bang'];
    const href = itemHref(item);
    const key = item.id || `${item.at}-${String(idx)}`;

    const inner = (
      <>
        <Glyph tone={tone} icon={icon} />
        <div>
          <div className="t">
            {unread ? <span className="sr">Unread: </span> : null}
            {item.title}
          </div>
          {item.message ? <div className="s">{item.message}</div> : null}
        </div>
        <span className="trail">
          <time className="num" dateTime={item.at}>
            {when(item.at)}
          </time>
          {href ? <Icon name="chev" className="chev" /> : null}
        </span>
      </>
    );

    if (href) {
      return (
        <a
          key={key}
          className={`cell lead go${unread ? ' unread' : ''}`}
          href={href}
        >
          {inner}
        </a>
      );
    }
    return (
      <div key={key} className={`cell lead${unread ? ' unread' : ''}`}>
        {inner}
      </div>
    );
  };

  return (
    <>
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Inbox
        </h1>
        <div className="tb-acts">
          {box.items.length > 0 ? (
            <button
              className="btn sm"
              type="button"
              data-read=""
              aria-disabled={!box.unread ? 'true' : undefined}
              aria-busy={busyAct === 'read' ? 'true' : undefined}
              aria-label={busyAct === 'read' ? 'Marking all read' : undefined}
              onClick={() => {
                if (box.unread) {
                  runInboxAction('read', '/api/inbox/read', 'All marked read');
                }
              }}
            >
              {busyAct === 'read' ? <span className="spin" /> : 'Mark All Read'}
            </button>
          ) : null}
          {rest.length > 0 ? (
            <button
              className="btn sm danger"
              type="button"
              data-clear=""
              aria-busy={busyAct === 'clear' ? 'true' : undefined}
              aria-label={busyAct === 'clear' ? 'Clearing' : undefined}
              onClick={() => {
                void confirm({
                  title: 'Clear Notifications?',
                  action: 'Clear',
                  danger: true,
                }).then((ok) => {
                  if (ok && mountedRef.current) {
                    runInboxAction('clear', '/api/inbox/clear', 'Notifications cleared');
                  }
                });
              }}
            >
              {busyAct === 'clear' ? <span className="spin" /> : 'Clear'}
            </button>
          ) : null}
        </div>
      </div>

      <p className="fnote bad" data-err="" role="alert">
        {actionError ? (
          <>
            <Icon name="alert" />
            {actionError}
          </>
        ) : null}
      </p>

      <div className="inbox">
        {waiting.length > 0 ? (
          <section aria-labelledby="ib-w">
            <div className="sec">
              <h2 id="ib-w">Waiting for You</h2>
            </div>
            <div className="group">{waiting.map(renderRow)}</div>
          </section>
        ) : null}
        {rest.length > 0 ? (
          <section aria-labelledby="ib-n">
            <div className="sec">
              <h2 id="ib-n">Notifications</h2>
            </div>
            <div className="group">{rest.map(renderRow)}</div>
          </section>
        ) : waiting.length === 0 ? (
          <EmptyState icon="tray" title="No Notifications" />
        ) : null}
      </div>
    </>
  );
}
