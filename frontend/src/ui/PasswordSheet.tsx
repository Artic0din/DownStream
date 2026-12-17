import { useRef, useState, type ReactNode } from 'react';
import { HttpError } from '../api/index';
import { Field } from './Field';
import { Sheet } from './Sheet';

export interface PasswordSheetProps {
  open: boolean;
  title: string;
  action: string;
  before?: ReactNode;
  onConfirm: (password: string) => Promise<void>;
  onClose: () => void;
}

function PasswordSheetContent({
  title,
  action,
  before,
  onConfirm,
  onClose,
}: Omit<PasswordSheetProps, 'open'>) {
  const [password, setPassword] = useState('');
  const [fieldError, setFieldError] = useState<string | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const handleSubmit = async (): Promise<boolean | undefined> => {
    if (!password || busy) {
      return false;
    }
    setFieldError(undefined);
    setBusy(true);
    try {
      await onConfirm(password);
      setBusy(false);
      setPassword('');
      return undefined;
    } catch (caught: unknown) {
      setBusy(false);
      if (caught instanceof HttpError && caught.status === 403) {
        setFieldError(caught.message);
        queueMicrotask(() => {
          inputRef.current?.focus({ preventScroll: true });
          inputRef.current?.select();
        });
        return false;
      }
      throw caught;
    }
  };

  return (
    <Sheet
      open
      title={title}
      onClose={onClose}
      busy={busy}
      onSubmit={handleSubmit}
    >
      {before}
      <div className="group">
        <Field
          name="password"
          label="Password"
          type="password"
          value={password}
          error={fieldError}
          autoComplete="current-password"
          inputRef={inputRef}
          onChange={(event) => {
            setPassword(event.target.value);
            if (fieldError !== undefined) {
              setFieldError(undefined);
            }
          }}
        />
      </div>
      <div className="stack">
        <button
          className="btn primary block lg"
          type="submit"
          aria-disabled={!password && !busy ? 'true' : undefined}
          aria-busy={busy ? 'true' : undefined}
          aria-label={busy ? action : undefined}
        >
          {busy ? <span className="spin" /> : action}
        </button>
      </div>
    </Sheet>
  );
}

export function PasswordSheet({ open, ...rest }: PasswordSheetProps) {
  if (!open) {
    return null;
  }
  return <PasswordSheetContent {...rest} />;
}
