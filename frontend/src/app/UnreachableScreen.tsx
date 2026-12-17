import { useEffect, useRef } from 'react';
import { Wordmark } from '../ui/Wordmark';

export interface UnreachableScreenProps {
  message: string;
  onRetry: () => void;
}

export function UnreachableScreen({ message, onRetry }: UnreachableScreenProps) {
  const headingRef = useRef<HTMLHeadingElement | null>(null);

  useEffect(() => {
    document.title = 'Can’t reach DownStream – DownStream';
    headingRef.current?.focus({ preventScroll: true });
  }, []);

  return (
    <div className="scroll setup-shell">
      <header className="setup-top">
        <Wordmark className="setup-wordmark" />
      </header>
      <main className="setup-main" id="main">
        <section className="setup-card">
          <form
            className="setup-form"
            noValidate
            onSubmit={(event) => {
              event.preventDefault();
              onRetry();
            }}
          >
            <h1 id="view-h" ref={headingRef} tabIndex={-1}>
              Can’t reach DownStream
            </h1>
            <p className="setup-copy">{message}</p>
            <div className="setup-buttons">
              <button className="setup-btn setup-main-btn" type="submit">
                Try again
              </button>
            </div>
          </form>
        </section>
      </main>
    </div>
  );
}
