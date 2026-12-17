import { useEffect, useMemo, useRef, useState, type SyntheticEvent } from 'react';
import { RETURN_TITLE_STORAGE_KEY, useSession } from '../../app/index';
import { Banner, Field, Icon, Wordmark } from '../../ui/index';

export interface SignInScreenProps {
  note?: string | null;
  configError?: boolean;
  expired?: boolean;
}

function readStoredReturnTitle(): string | null {
  try {
    if (typeof sessionStorage === 'undefined') {
      return null;
    }
    const raw = sessionStorage.getItem(RETURN_TITLE_STORAGE_KEY);
    const trimmed = raw?.trim() ?? '';
    return trimmed.length > 0 ? trimmed : null;
  } catch {
    return null;
  }
}

export function SignInScreen({
  note,
  configError = false,
  expired = false,
}: SignInScreenProps) {
  const { login } = useSession();
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [focusTick, setFocusTick] = useState(0);
  const returnTitle = useMemo(
    () => (expired ? readStoredReturnTitle() : null),
    [expired],
  );
  const inputRef = useRef<HTMLInputElement | null>(null);
  const alertRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    document.title = expired ? 'Session expired – DownStream' : 'Sign in – DownStream';
  }, [expired]);

  useEffect(() => {
    if (focusTick === 0) {
      return;
    }
    const input = inputRef.current;
    if (input) {
      input.focus({ preventScroll: true });
      input.select();
    }
    if (alertRef.current && typeof alertRef.current.scrollIntoView === 'function') {
      alertRef.current.scrollIntoView({ block: 'nearest' });
    }
  }, [focusTick]);

  const handleSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitting) {
      return;
    }
    setSubmitting(true);
    setError('');
    const typed = password;
    void login(typed).then(
      () => {
        setSubmitting(false);
      },
      (caught: unknown) => {
        setSubmitting(false);
        const message = caught instanceof Error ? caught.message : String(caught);
        setError(message);
        setFocusTick((tick) => tick + 1);
      },
    );
  };

  const expiredCopy = returnTitle
    ? `Sign in to return to ${returnTitle}.`
    : 'Sign in to continue.';

  return (
    <div className="scroll setup-shell">
      <header className="setup-top">
        <Wordmark className="setup-wordmark" />
      </header>
      <main className="setup-main" id="main">
        <section className="setup-card">
          <form className="setup-form" noValidate onSubmit={handleSubmit}>
            <h1 id="view-h" tabIndex={-1}>
              {expired ? 'Session expired' : 'Sign in'}
            </h1>
            {expired ? <p className="setup-copy">{expiredCopy}</p> : null}
            {configError ? (
              <Banner
                tone="bad"
                icon="alert"
                title="Configuration error"
                text="DownStream’s configuration file couldn’t be read."
              />
            ) : null}
            <Field
              name="password"
              label="Password"
              type="password"
              value={password}
              onChange={(event) => {
                setPassword(event.target.value);
                if (error) {
                  setError('');
                }
              }}
              note={note ?? undefined}
              autoComplete="current-password"
              inputRef={inputRef}
              inputProps={{ 'aria-invalid': error ? 'true' : undefined }}
            />
            {error ? (
              <div ref={alertRef} className="setup-alert" role="alert">
                <Icon name="alert" />
                <span>{error}</span>
              </div>
            ) : null}
            <div className="setup-buttons">
              <button
                className="setup-btn setup-main-btn"
                type="submit"
                aria-busy={submitting ? 'true' : undefined}
                aria-label={submitting ? 'Signing in' : undefined}
              >
                {submitting ? <span className="spin" /> : 'Sign in'}
              </button>
            </div>
          </form>
        </section>
      </main>
    </div>
  );
}
