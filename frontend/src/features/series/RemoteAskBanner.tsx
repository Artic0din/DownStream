import { useEffect, useState, type SyntheticEvent } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import type { InboxPayload } from '../../query/index';
import { Glyph, Icon, SafeImage, say } from '../../ui/index';
import { asAppState } from './seriesHelpers';
import type { SeriesItem } from './types';

interface RemoteAskAction {
  id?: string;
  kind?: string;
  login?: string;
  service?: string;
  remote?: string;
  text?: string;
  done?: boolean;
}

interface RemoteAskItem {
  id: string;
  action: RemoteAskAction;
}

export interface RemoteAskBannerProps {
  active: boolean;
  series: SeriesItem;
  services: readonly string[];
  waitingLabel: string;
}

function RemoteAskBannerActive({
  series,
  services,
  waitingLabel,
}: Omit<RemoteAskBannerProps, 'active'>) {
  const runtime = useAppRuntime();
  const { state: rawState, svc } = useAppState();
  const state = asAppState(rawState);

  const [shown, setShown] = useState<RemoteAskItem | null>(null);
  const [sentId, setSentId] = useState('');
  const [answerText, setAnswerText] = useState('');
  const [sending, setSending] = useState(false);
  const [error, setError] = useState('');

  const servicesKey = services.join(',');

  useEffect(() => {
    let alive = true;
    let timer = 0;
    let lastAnnouncedId = '';
    const allowed = servicesKey ? servicesKey.split(',') : [];
    const knownServices = state?.services ?? [];

    const read = () => {
      if (!alive) {
        return;
      }
      void runtime.http
        .request<InboxPayload>('/api/inbox')
        .then((box) => {
          if (!alive) {
            return;
          }
          const open: RemoteAskItem[] = [];
          for (const raw of box.items) {
            const action = raw['action'] as RemoteAskAction | undefined;
            const id = typeof raw['id'] === 'string' ? raw['id'] : '';
            if (
              id &&
              action?.kind === 'input' &&
              action.id?.startsWith('rl-') &&
              !action.done
            ) {
              open.push({ id, action });
            }
          }
          const item =
            open.find((i) => i.action.service && allowed.includes(i.action.service)) ??
            open.find(
              (i) => !i.action.service || !knownServices.includes(i.action.service),
            ) ??
            null;
          if (item && item.id !== lastAnnouncedId) {
            lastAnnouncedId = item.id;
            if (item.action.text) {
              say(item.action.text);
            }
          }
          setShown((prev) => {
            if (prev?.id !== item?.id) {
              setAnswerText('');
              setError('');
            }
            return item;
          });
        })
        .catch(() => {})
        .finally(() => {
          if (alive) {
            timer = window.setTimeout(read, 2000);
          }
        });
    };

    read();
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [runtime, servicesKey, state?.services]);

  if (!shown) {
    return null;
  }

  const action = shown.action;
  const loginId = action.login ?? '';
  const questionText = action.text ?? '';
  const headingId = `rq-${loginId}`;
  const isWaiting = sentId === shown.id;
  const ambientSrc = series.fanart || series.poster;

  const handleSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (sending || !loginId) {
      return;
    }
    const submittedItemId = shown.id;
    const response = answerText.trim();
    setSending(true);
    setError('');
    void runtime.http
      .request(`/api/remote-logins/${encodeURIComponent(loginId)}/input`, {
        method: 'POST',
        body: { response },
      })
      .then(
        () => {
          setSending(false);
          setSentId(submittedItemId);
          say('Sent');
        },
        (caught: unknown) => {
          setSending(false);
          const msg = caught instanceof Error ? caught.message : String(caught);
          setError(msg);
          say(msg);
        },
      );
  };

  return (
    <div data-ask="">
      <section className="stage card ask" aria-labelledby={headingId}>
        {ambientSrc ? (
          <div className="amb" aria-hidden="true">
            <SafeImage src={ambientSrc} alt="" />
          </div>
        ) : null}
        {series.fanart ? (
          <div className="band">
            <SafeImage src={series.fanart} alt="" />
          </div>
        ) : null}
        <div className="copy">
          <div className="who">
            <Glyph tone="warn" icon="ask" />
            Needs Your Answer
          </div>
          <div className="ttl">
            <b>{action.service ? svc(action.service) : ''}</b>
            {action.remote ? ` · Remote server ${action.remote}` : ''}
          </div>
          <h2
            className={Array.from(questionText).length > 90 ? 'q long' : 'q'}
            id={headingId}
          >
            {questionText}
          </h2>
          {isWaiting ? (
            <div className="wait" role="status">
              <span className="spin" aria-hidden="true" />
              {waitingLabel}
            </div>
          ) : (
            <>
              <form data-remote={loginId} noValidate onSubmit={handleSubmit}>
                <input
                  className="field"
                  name="answer"
                  aria-labelledby={headingId}
                  autoComplete="one-time-code"
                  inputMode={/\b\d+-digit\b/i.test(questionText) ? 'numeric' : undefined}
                  value={answerText}
                  onChange={(event) => {
                    setAnswerText(event.target.value);
                  }}
                />
                <button
                  className="btn primary"
                  type="submit"
                  aria-busy={sending ? 'true' : undefined}
                  aria-label={sending ? 'Sending' : undefined}
                >
                  {sending ? <span className="spin" /> : 'Send'}
                </button>
              </form>
              {error ? (
                <p className="fnote bad">
                  <Icon name="alert" />
                  {error}
                </p>
              ) : null}
            </>
          )}
        </div>
      </section>
    </div>
  );
}

export function RemoteAskBanner({ active, ...rest }: RemoteAskBannerProps) {
  if (!active) {
    return null;
  }
  return <RemoteAskBannerActive {...rest} />;
}
