import { EmptyState } from './EmptyState';

export interface FailedScreenProps {
  label: string;
  title: string;
  message: string;
  onRetry?: () => void;
  showSignOut?: boolean;
  onSignOut?: () => void;
  signingOut?: boolean;
}

export function FailedScreen({
  label,
  title,
  message,
  onRetry,
  showSignOut = label === 'Settings',
  onSignOut,
  signingOut = false,
}: FailedScreenProps) {
  const handleRetry = () => {
    if (onRetry) {
      onRetry();
    } else if (typeof location !== 'undefined') {
      location.reload();
    }
  };

  return (
    <>
      <div className="titlebar">
        <h1 className="large" id="view-h">
          {label}
        </h1>
      </div>
      <EmptyState
        icon="alert"
        title={title}
        text={message}
        bad
        action={
          <>
            <button
              className="btn primary"
              type="button"
              data-reload=""
              onClick={handleRetry}
            >
              Try Again
            </button>
            {showSignOut && onSignOut ? (
              <button
                className="btn"
                type="button"
                data-signout=""
                aria-busy={signingOut ? 'true' : undefined}
                aria-label={signingOut ? 'Signing out' : undefined}
                onClick={() => {
                  if (!signingOut) {
                    onSignOut();
                  }
                }}
              >
                {signingOut ? <span className="spin" /> : 'Sign Out'}
              </button>
            ) : null}
          </>
        }
      />
    </>
  );
}
