import { useLayoutEffect, useRef, useState } from 'react';
import { closeNativeDialog, openNativeDialog } from './libraryState';

export interface BatchReviewItem {
  readonly key: string;
  readonly title: string;
  readonly currentStatus: string;
  readonly targetSummary: string;
  readonly actionable: boolean;
}

export interface BatchReviewDialogProps {
  readonly open: boolean;
  readonly items: readonly BatchReviewItem[];
  readonly onRemove: (key: string) => void;
  readonly onClearAll: () => void;
  readonly onClose: () => void;
  readonly onQueueDownloads?: (items: readonly BatchReviewItem[]) => Promise<void>;
}

export function BatchReviewDialog({
  open,
  items,
  onRemove,
  onClearAll,
  onClose,
  onQueueDownloads,
}: BatchReviewDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const [busy, setBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    if (!open) {
      closeNativeDialog(dialog);
      return;
    }
    openNativeDialog(dialog);
    closeBtnRef.current?.focus({ preventScroll: true });

    const onCancel = (event: Event) => {
      event.preventDefault();
      onClose();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      closeNativeDialog(dialog);
    };
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  const actionableItems = items.filter((item) => item.actionable);

  const handleQueue = () => {
    if (!onQueueDownloads || busy || actionableItems.length === 0) {
      return;
    }
    setBusy(true);
    setErrorMsg(null);
    void onQueueDownloads(actionableItems).then(
      () => {
        setBusy(false);
        onClose();
      },
      (caught: unknown) => {
        setBusy(false);
        setErrorMsg(caught instanceof Error ? caught.message : String(caught));
      },
    );
  };

  return (
    <dialog
      ref={dialogRef}
      className="lib-dialog lib-batch-dialog"
      aria-labelledby="lib-batch-title"
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          onClose();
        }
      }}
    >
      <div className="lib-dialog-head">
        <h2 id="lib-batch-title">{`Review downloads · ${String(items.length)}`}</h2>
        <button
          ref={closeBtnRef}
          type="button"
          className="lib-pill-btn"
          onClick={onClose}
        >
          Close
        </button>
      </div>

      {errorMsg ? (
        <p className="lib-dialog-err" role="alert">
          {errorMsg}
        </p>
      ) : null}

      <div className="lib-batch-list">
        {items.length === 0 ? (
          <p className="lib-picker-empty">No titles selected.</p>
        ) : (
          items.map((item) => (
            <div className="lib-batch-row" key={item.key}>
              <div className="lib-batch-copy">
                <strong>{item.title}</strong>
                <small>{`${item.currentStatus} → ${item.targetSummary}`}</small>
              </div>
              <button
                type="button"
                className="lib-batch-remove"
                disabled={busy}
                onClick={() => {
                  onRemove(item.key);
                  if (items.length <= 1) {
                    onClose();
                  }
                }}
              >
                Remove
              </button>
            </div>
          ))
        )}
      </div>

      <div className="lib-dialog-foot">
        <button
          type="button"
          className="lib-pill-btn"
          disabled={busy || items.length === 0}
          onClick={() => {
            onClearAll();
            onClose();
          }}
        >
          Clear selection
        </button>
        {onQueueDownloads && actionableItems.length > 0 ? (
          <button
            type="button"
            className="lib-pill-btn primary"
            disabled={busy}
            aria-busy={busy ? 'true' : undefined}
            onClick={handleQueue}
          >
            {busy
              ? 'Queuing…'
              : `Queue ${String(actionableItems.length)} ${actionableItems.length === 1 ? 'title' : 'titles'}`}
          </button>
        ) : (
          <button type="button" className="lib-pill-btn primary" onClick={onClose}>
            Done
          </button>
        )}
      </div>
    </dialog>
  );
}
