import { useEffect, useRef } from 'react';
import { Wordmark } from '../ui/Wordmark';

export interface UnreachableScreenProps {
  message: string;
  onRetry: () => void;
}

export function UnreachableScreen({ message, onRetry }: UnreachableScreenProps) {
  const headingRef = useRef<HTMLHeadingElement | null>(null);

  useEffect(() => {
    document.title = 'DownStream';
    headingRef.current?.focus({ preventScroll: true });
  }, []);

  return (
    <div className="scroll">
      <main className="auth" id="main">
        <form
          className="col"
          noValidate
          onSubmit={(event) => {
            event.preventDefault();
            onRetry();
          }}
        >
          <Wordmark />
          <h1 id="view-h" ref={headingRef} tabIndex={-1}>
            Can’t Reach DownStream
          </h1>
          <p>{message}</p>
          <button className="btn primary block lg" type="submit">
            Try Again
          </button>
        </form>
      </main>
    </div>
  );
}
