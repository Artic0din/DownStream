interface ActiveDrag {
  start: PointerEvent;
  origin: number;
  previous: PointerEvent;
  last: PointerEvent;
}

type DialogWithRequestClose = HTMLDialogElement & {
  requestClose?: () => void;
};

/**
 * Attaches the mobile bottom-sheet pointer drag-to-dismiss gesture to a native
 * `<dialog class="sheet">` and its `.grab` handle. Uses CSSOM property writes
 * (`element.style.*`) which comply with `style-src-attr 'none'`.
 */
export function attachSheetDrag(
  sheet: HTMLDialogElement,
  handle: HTMLElement,
): () => void {
  sheet.style.removeProperty('--drop');
  let active: ActiveDrag | null = null;

  function reset(): void {
    active = null;
    sheet.removeEventListener('close', reset);
    sheet.style.transition = '';
    sheet.style.translate = '';
  }

  function onPointerDown(e: PointerEvent): void {
    if (active || !e.isPrimary || e.button !== 0 || !sheet.open) {
      return;
    }
    e.preventDefault();
    if (typeof handle.setPointerCapture === 'function') {
      handle.setPointerCapture(e.pointerId);
    }
    const y = sheet.getBoundingClientRect().bottom - window.innerHeight;
    active = {
      start: e,
      origin: e.clientY - (y < 0 ? y * 4 : y),
      previous: e,
      last: e,
    };
    sheet.style.transition = 'none';
    sheet.style.translate = `0 ${String(y)}px`;
    sheet.addEventListener('close', reset);
  }

  function onPointerMove(e: PointerEvent): void {
    if (active?.start.pointerId !== e.pointerId) {
      return;
    }
    if (e.clientY !== active.last.clientY) {
      active.previous = active.last;
      active.last = e;
    }
    const dy = e.clientY - active.origin;
    sheet.style.translate = `0 ${String(dy < 0 ? dy / 4 : dy)}px`;
  }

  function onPointerEnd(e: PointerEvent): void {
    if (active?.start.pointerId !== e.pointerId) {
      return;
    }
    const { start, origin, previous, last } = active;
    reset();
    if (e.type !== 'pointerup' || !sheet.open || !handle.offsetWidth) {
      return;
    }

    const sample = e.clientY === last.clientY ? previous : last;
    const dy = e.clientY - origin;
    const elapsed = e.timeStamp - sample.timeStamp;
    const speed =
      elapsed > 0 && elapsed < 100 ? (e.clientY - sample.clientY) / elapsed : 0;
    const flick = e.clientY - start.clientY >= 32 && dy > 0 && speed > 0.65;
    const pull = dy >= 150 && speed > -0.3;
    if (!pull && !flick) {
      return;
    }
    const dialog = sheet as DialogWithRequestClose;
    if (typeof dialog.requestClose === 'function') {
      dialog.requestClose();
    } else if (sheet.dispatchEvent(new Event('cancel', { cancelable: true }))) {
      sheet.close();
    }
    if (!dialog.hasAttribute('open')) {
      sheet.style.setProperty('--drop', '100%');
    }
  }

  handle.setAttribute('aria-hidden', 'true');
  handle.style.visibility = 'visible';

  handle.addEventListener('pointerdown', onPointerDown);
  handle.addEventListener('pointermove', onPointerMove);
  handle.addEventListener('pointerup', onPointerEnd);
  handle.addEventListener('pointercancel', onPointerEnd);
  handle.addEventListener('lostpointercapture', onPointerEnd);
  sheet.addEventListener('dragreset', reset);

  return () => {
    reset();
    handle.removeEventListener('pointerdown', onPointerDown);
    handle.removeEventListener('pointermove', onPointerMove);
    handle.removeEventListener('pointerup', onPointerEnd);
    handle.removeEventListener('pointercancel', onPointerEnd);
    handle.removeEventListener('lostpointercapture', onPointerEnd);
    sheet.removeEventListener('dragreset', reset);
  };
}
