import { useEffect, useRef, useState, type SyntheticEvent } from 'react';
import { useSession } from '../../app/index';
import { Banner, Field, Wordmark } from '../../ui/index';

export interface SignInScreenProps {
  note?: string | null;
  configError?: boolean;
  expired?: boolean;
}

export function SignInScreen({ note, configError = false }: SignInScreenProps) {
  const { login } = useSession();
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [focusTick, setFocusTick] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    document.title = 'Sign In – DownStream';
  }, []);

  useEffect(() => {
    if (focusTick === 0) {
      return;
    }
    const input = inputRef.current;
    if (input) {
      input.focus({ preventScroll: true });
      input.select();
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

  return (
    <div className="scroll">
      <main className="auth" id="main">
        <form className="col" noValidate onSubmit={handleSubmit}>
          <h1 id="view-h" tabIndex={-1}>
            <Wordmark />
          </h1>
          {configError ? (
            <Banner
              tone="bad"
              icon="alert"
              title="Configuration Error"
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
            error={error || undefined}
            note={note ?? undefined}
            autoComplete="current-password"
            inputRef={inputRef}
          />
          <button
            className="btn primary block lg"
            type="submit"
            aria-busy={submitting ? 'true' : undefined}
            aria-label={submitting ? 'Signing in' : undefined}
          >
            {submitting ? <span className="spin" /> : 'Sign In'}
          </button>
        </form>
      </main>
    </div>
  );
}
