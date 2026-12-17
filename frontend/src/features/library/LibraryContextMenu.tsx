import { useLayoutEffect, useRef } from 'react';
import { closeNativeDialog, openNativeDialog } from './libraryState';

export interface ContextMenuState {
  readonly key: string;
  readonly title: string;
  readonly x: number;
  readonly y: number;
  readonly isSelected: boolean;
}

export interface LibraryContextMenuProps {
  readonly menu: ContextMenuState | null;
  readonly onClose: () => void;
  readonly onOpenDetails: (key: string) => void;
  readonly onDownloadOptions: (key: string) => void;
  readonly onToggleSelect: (key: string) => void;
}

export function LibraryContextMenu({
  menu,
  onClose,
  onOpenDetails,
  onDownloadOptions,
  onToggleSelect,
}: LibraryContextMenuProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    if (!menu) {
      closeNativeDialog(dialog);
      return;
    }
    openNativeDialog(dialog);

    if (typeof window !== 'undefined' && window.innerWidth > 600) {
      const width = 286;
      const height = dialog.offsetHeight || 220;
      const left = Math.max(8, Math.min(window.innerWidth - width - 10, menu.x));
      const top = Math.max(8, Math.min(window.innerHeight - height - 10, menu.y));
      dialog.style.margin = '0';
      dialog.style.left = `${String(left)}px`;
      dialog.style.top = `${String(top)}px`;
      dialog.style.width = `${String(width)}px`;
    } else {
      dialog.style.margin = '';
      dialog.style.left = '';
      dialog.style.top = '';
      dialog.style.width = '';
    }

    const firstBtn = listRef.current?.querySelector<HTMLButtonElement>('button');
    firstBtn?.focus({ preventScroll: true });

    const onCancel = (event: Event) => {
      event.preventDefault();
      onClose();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      closeNativeDialog(dialog);
    };
  }, [menu, onClose]);

  if (!menu) {
    return null;
  }

  const runOpen = () => {
    onClose();
    onOpenDetails(menu.key);
  };
  const runDownload = () => {
    onClose();
    onDownloadOptions(menu.key);
  };
  const runSelect = () => {
    onClose();
    onToggleSelect(menu.key);
  };

  return (
    <dialog
      ref={dialogRef}
      className="lib-dialog lib-menu-dialog"
      aria-label={`Actions for ${menu.title}`}
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          onClose();
        }
      }}
      onKeyDown={(event) => {
        const buttons = Array.from(
          listRef.current?.querySelectorAll<HTMLButtonElement>('button') ?? [],
        );
        if (!buttons.length) {
          return;
        }
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault();
          const currentIdx = buttons.indexOf(document.activeElement as HTMLButtonElement);
          const delta = event.key === 'ArrowDown' ? 1 : -1;
          const nextIdx =
            currentIdx < 0
              ? event.key === 'ArrowDown'
                ? 0
                : buttons.length - 1
              : (currentIdx + delta + buttons.length) % buttons.length;
          buttons[nextIdx]?.focus();
          return;
        }
        const lower = event.key.toLowerCase();
        if (lower === 'd') {
          event.preventDefault();
          runDownload();
        } else if (lower === 'x') {
          event.preventDefault();
          runSelect();
        }
      }}
    >
      <div className="lib-dialog-head">
        <b className="lib-menu-title">{menu.title}</b>
        <button type="button" className="lib-pill-btn" onClick={onClose}>
          Close
        </button>
      </div>
      <div className="lib-menu-acts" ref={listRef}>
        <button type="button" className="lib-menu-act" onClick={runOpen}>
          <span>Open details</span>
          <small>Enter</small>
        </button>
        <button type="button" className="lib-menu-act" onClick={runDownload}>
          <span>Download options</span>
          <small>D</small>
        </button>
        <button type="button" className="lib-menu-act" onClick={runSelect}>
          <span>{menu.isSelected ? 'Deselect title' : 'Select title'}</span>
          <small>X</small>
        </button>
      </div>
    </dialog>
  );
}
