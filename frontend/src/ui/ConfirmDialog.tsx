import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { createPortal } from 'react-dom';
import { seat, unseatFrom } from './announcer';

export interface ConfirmOptions {
  title: string;
  action: string;
  text?: string | undefined;
  danger?: boolean;
  cancelLabel?: string;
}

export interface ConfirmDialogProps extends ConfirmOptions {
  open: boolean;
  onResolve: (accepted: boolean) => void;
}

function openModal(dialog: HTMLDialogElement): void {
  if (dialog.open) {
    return;
  }
  dialog.returnValue = '';
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function closeModal(dialog: HTMLDialogElement): void {
  if (!dialog.open) {
    return;
  }
  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}

export function ConfirmDialog({
  open,
  title,
  action,
  text = '',
  danger = true,
  cancelLabel = 'Cancel',
  onResolve,
}: ConfirmDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const cancelRef = useRef<HTMLButtonElement | null>(null);
  const onResolveRef = useRef(onResolve);

  useEffect(() => {
    onResolveRef.current = onResolve;
  }, [onResolve]);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    if (open) {
      openModal(dialog);
      seat();
      cancelRef.current?.focus({ preventScroll: true });

      const handleCancel = (event: Event) => {
        event.preventDefault();
        onResolveRef.current(false);
      };

      dialog.addEventListener('cancel', handleCancel);
      return () => {
        dialog.removeEventListener('cancel', handleCancel);
        unseatFrom(dialog);
        if (dialog.open) {
          closeModal(dialog);
        }
        seat();
      };
    }

    unseatFrom(dialog);
    if (dialog.open) {
      closeModal(dialog);
    }
    seat();
    return undefined;
  }, [open]);

  if (!open) {
    return null;
  }

  const dialogNode = (
    <dialog
      ref={dialogRef}
      className="confirm"
      role="alertdialog"
      aria-label={title}
      aria-description={text || undefined}
    >
      <h2>{title}</h2>
      {text ? <p>{text}</p> : null}
      <form
        method="dialog"
        onSubmit={(event) => {
          event.preventDefault();
        }}
      >
        <button
          ref={cancelRef}
          className="btn lg"
          type="button"
          autoFocus
          onClick={() => {
            onResolve(false);
          }}
        >
          {cancelLabel}
        </button>
        <button
          className={`btn lg ${danger ? 'danger' : 'primary'}`}
          type="button"
          value="yes"
          onClick={() => {
            onResolve(true);
          }}
        >
          {action}
        </button>
      </form>
    </dialog>
  );

  const portalTarget = typeof document !== 'undefined' ? document.getElementById('app') : null;
  return portalTarget ? createPortal(dialogNode, portalTarget) : dialogNode;
}

export type ConfirmFn = (options: ConfirmOptions) => Promise<boolean>;

interface PendingConfirm {
  options: ConfirmOptions;
  resolve: (accepted: boolean) => void;
}

const ConfirmContext = createContext<ConfirmFn | null>(null);

export interface ConfirmProviderProps {
  routeKey?: string;
  children: ReactNode;
}

export function ConfirmProvider({ routeKey, children }: ConfirmProviderProps) {
  const [pending, setPending] = useState<PendingConfirm | null>(null);
  const pendingRef = useRef<PendingConfirm | null>(null);
  const lastRouteKeyRef = useRef<string | undefined>(routeKey);

  const settle = useCallback((accepted: boolean) => {
    const current = pendingRef.current;
    if (!current) {
      return;
    }
    pendingRef.current = null;
    setPending(null);
    current.resolve(accepted);
  }, []);

  const confirm = useCallback<ConfirmFn>((options) => {
    if (pendingRef.current) {
      const stale = pendingRef.current;
      pendingRef.current = null;
      stale.resolve(false);
    }
    return new Promise<boolean>((resolve) => {
      const next: PendingConfirm = { options, resolve };
      pendingRef.current = next;
      setPending(next);
    });
  }, []);

  useEffect(() => {
    if (routeKey !== undefined && lastRouteKeyRef.current !== undefined && routeKey !== lastRouteKeyRef.current) {
      settle(false);
    }
    lastRouteKeyRef.current = routeKey;
  }, [routeKey, settle]);

  useEffect(() => {
    return () => {
      if (pendingRef.current) {
        const active = pendingRef.current;
        pendingRef.current = null;
        active.resolve(false);
      }
    };
  }, []);

  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      {pending ? (
        <ConfirmDialog
          open
          title={pending.options.title}
          action={pending.options.action}
          text={pending.options.text}
          danger={pending.options.danger ?? true}
          cancelLabel={pending.options.cancelLabel ?? 'Cancel'}
          onResolve={settle}
        />
      ) : null}
    </ConfirmContext.Provider>
  );
}

export function useConfirm(): ConfirmFn {
  const confirm = useContext(ConfirmContext);
  if (!confirm) {
    throw new Error('useConfirm must be used within ConfirmProvider');
  }
  return confirm;
}
