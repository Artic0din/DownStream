import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
  type SyntheticEvent,
} from 'react';
import { createPortal } from 'react-dom';
import { Icon } from './Icon';
import { seat, unseatFrom } from './announcer';
import { attachSheetDrag } from './drag';

function focusElement(el: HTMLElement | null): void {
  if (!el) {
    return;
  }
  if (el.matches('h1, h2') && !el.hasAttribute('tabindex')) {
    el.tabIndex = -1;
  }
  el.focus({ preventScroll: true });
}

function restoreMainFocus(): void {
  if (typeof document === 'undefined' || document.activeElement !== document.body) {
    return;
  }
  const app = document.getElementById('app');
  const heading = (app ?? document).querySelector<HTMLElement>('main h1');
  focusElement(heading);
}

function openDialogModal(dialog: HTMLDialogElement): void {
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

function closeDialogModal(dialog: HTMLDialogElement, returnValue = ''): void {
  if (!dialog.open) {
    return;
  }
  if (typeof dialog.close === 'function') {
    dialog.close(returnValue);
  } else {
    dialog.returnValue = returnValue;
    dialog.removeAttribute('open');
  }
}

export interface SheetProps {
  open: boolean;
  title: string;
  onClose: () => void;
  action?: string;
  cancel?: string;
  actionDisabled?: boolean;
  busy?: boolean;
  error?: string | null;
  className?: string;
  onSubmit?: (form: HTMLFormElement) => unknown;
  onBeforeDismiss?: () => boolean | Promise<boolean>;
  children: ReactNode;
}

export function Sheet({
  open,
  title,
  onClose,
  action = '',
  cancel = 'Cancel',
  actionDisabled = false,
  busy: externalBusy = false,
  error: externalError = null,
  className,
  onSubmit,
  onBeforeDismiss,
  children,
}: SheetProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const grabRef = useRef<HTMLDivElement | null>(null);
  const formRef = useRef<HTMLFormElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const submitBtnRef = useRef<HTMLButtonElement | null>(null);

  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const isBusy = externalBusy || submitting;
  const activeError = externalError ?? submitError;

  const isBusyRef = useRef(isBusy);
  const onCloseRef = useRef(onClose);
  const onBeforeDismissRef = useRef(onBeforeDismiss);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    isBusyRef.current = isBusy;
  }, [isBusy]);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    onBeforeDismissRef.current = onBeforeDismiss;
  }, [onBeforeDismiss]);

  const requestDismiss = useCallback(async () => {
    const dialog = dialogRef.current;
    if (isBusyRef.current || dialog?.querySelector('[aria-busy="true"]')) {
      return;
    }
    if (onBeforeDismissRef.current) {
      const allowed = await onBeforeDismissRef.current();
      if (!allowed) {
        return;
      }
    }
    onCloseRef.current();
  }, []);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }

    if (open) {
      openDialogModal(dialog);
      seat();

      const grab = grabRef.current;
      const detachDrag = grab ? attachSheetDrag(dialog, grab) : null;

      const invalid = formRef.current?.querySelector<HTMLElement>('[aria-invalid="true"]') ?? null;
      focusElement(invalid ?? headingRef.current);

      const handleCancel = (event: Event) => {
        event.preventDefault();
        if (isBusyRef.current || dialog.querySelector('[aria-busy="true"]')) {
          return;
        }
        void requestDismiss();
      };

      const handleClose = () => {
        unseatFrom(dialog);
        seat();
        restoreMainFocus();
      };

      dialog.addEventListener('cancel', handleCancel);
      dialog.addEventListener('close', handleClose);

      return () => {
        detachDrag?.();
        dialog.removeEventListener('cancel', handleCancel);
        dialog.removeEventListener('close', handleClose);
        unseatFrom(dialog);
        if (dialog.open) {
          closeDialogModal(dialog);
        }
        seat();
      };
    }

    unseatFrom(dialog);
    if (dialog.open) {
      closeDialogModal(dialog);
    }
    seat();
    restoreMainFocus();
    return undefined;
  }, [open, requestDismiss]);

  const handleFormSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!onSubmit || isBusy || actionDisabled) {
      return;
    }
    const form = event.currentTarget;
    setSubmitError(null);
    setSubmitting(true);
    void Promise.resolve()
      .then(() => onSubmit(form))
      .then(
        (result) => {
          if (!mountedRef.current) {
            return;
          }
          setSubmitting(false);
          if (result !== false) {
            onCloseRef.current();
          }
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setSubmitting(false);
          const message = caught instanceof Error ? caught.message : String(caught);
          setSubmitError(message);
          const btn = submitBtnRef.current;
          if (btn) {
            focusElement(btn);
            if (typeof btn.scrollIntoView === 'function') {
              btn.scrollIntoView({ block: 'center' });
            }
          }
        },
      );
  };

  if (!open) {
    return null;
  }

  const dialogClasses = className ? `sheet ${className}` : 'sheet';
  const dialogNode = (
    <dialog ref={dialogRef} className={dialogClasses} aria-label={title}>
      <div ref={grabRef} className="grab" />
      <form
        ref={formRef}
        noValidate
        onSubmit={handleFormSubmit}
        onInput={() => {
          if (submitError !== null) {
            setSubmitError(null);
          }
        }}
      >
        <div className="bar-h">
          <span>
            {cancel ? (
              <button
                className="btn sm"
                type="button"
                data-close=""
                aria-disabled={isBusy ? 'true' : undefined}
                onClick={() => {
                  void requestDismiss();
                }}
              >
                {cancel}
              </button>
            ) : null}
          </span>
          <h2 ref={headingRef} tabIndex={-1}>
            {title}
          </h2>
          <span>
            {action ? (
              <button
                ref={submitBtnRef}
                className="btn sm primary"
                type="submit"
                aria-busy={isBusy ? 'true' : undefined}
                aria-disabled={actionDisabled && !isBusy ? 'true' : undefined}
                aria-label={isBusy ? action : undefined}
              >
                {isBusy ? <span className="spin" /> : action}
              </button>
            ) : null}
          </span>
        </div>
        {activeError ? (
          <p className="fnote bad" id="sheet-err" role="alert">
            <Icon name="alert" />
            {activeError}
          </p>
        ) : null}
        {children}
      </form>
    </dialog>
  );

  const portalTarget = typeof document !== 'undefined' ? document.getElementById('app') : null;
  return portalTarget ? createPortal(dialogNode, portalTarget) : dialogNode;
}
