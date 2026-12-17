import { useLayoutEffect, useRef } from 'react';
import {
  LIBRARY_SORT_OPTIONS,
  RELEASE_DATE_OPTIONS,
  closeNativeDialog,
  openNativeDialog,
  type LibrarySortKey,
  type ReleaseDateBucket,
  type SelectOption,
} from './libraryState';

export interface SortFilterDialogProps {
  readonly open: boolean;
  readonly onClose: () => void;
  readonly service: string;
  readonly onServiceChange: (next: string) => void;
  readonly serviceOptions: readonly SelectOption[];
  readonly status: string;
  readonly onStatusChange: (next: string) => void;
  readonly statusOptions: readonly SelectOption[];
  readonly statusLabel: string;
  readonly dateBucket: ReleaseDateBucket;
  readonly onDateBucketChange: (next: ReleaseDateBucket) => void;
  readonly sort: LibrarySortKey;
  readonly onSortChange: (next: LibrarySortKey) => void;
  readonly filteredCount: number;
  readonly onReset: () => void;
}

export function SortFilterDialog({
  open,
  onClose,
  service,
  onServiceChange,
  serviceOptions,
  status,
  onStatusChange,
  statusOptions,
  statusLabel,
  dateBucket,
  onDateBucketChange,
  sort,
  onSortChange,
  filteredCount,
  onReset,
}: SortFilterDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const firstFieldRef = useRef<HTMLSelectElement | null>(null);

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
    firstFieldRef.current?.focus({ preventScroll: true });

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

  return (
    <dialog
      ref={dialogRef}
      className="lib-dialog"
      aria-labelledby="lib-sf-title"
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          onClose();
        }
      }}
    >
      <div className="lib-dialog-head">
        <h2 id="lib-sf-title">Sort and filter</h2>
      </div>
      <div className="lib-sf-fields">
        <label className="lib-sf-field">
          <span>Service</span>
          <select
            ref={firstFieldRef}
            value={service}
            onChange={(event) => {
              onServiceChange(event.target.value);
            }}
          >
            <option value="">All services</option>
            {serviceOptions.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>

        <label className="lib-sf-field">
          <span>{statusLabel}</span>
          <select
            value={status}
            onChange={(event) => {
              onStatusChange(event.target.value);
            }}
          >
            {statusOptions.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>

        <label className="lib-sf-field">
          <span>Release date</span>
          <select
            value={dateBucket}
            onChange={(event) => {
              onDateBucketChange(event.target.value as ReleaseDateBucket);
            }}
          >
            {RELEASE_DATE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>

        <label className="lib-sf-field">
          <span>Sort by</span>
          <select
            value={sort}
            onChange={(event) => {
              onSortChange(event.target.value as LibrarySortKey);
            }}
          >
            {LIBRARY_SORT_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>
      </div>

      <div className="lib-dialog-foot">
        <button type="button" className="lib-pill-btn" onClick={onReset}>
          Reset
        </button>
        <button type="button" className="lib-pill-btn primary" onClick={onClose}>
          {`Show ${String(filteredCount)} ${filteredCount === 1 ? 'title' : 'titles'}`}
        </button>
      </div>
    </dialog>
  );
}
