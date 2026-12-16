export function drag(sheet) {
  const handle = sheet.querySelector('.grab');
  sheet.cancelDrag?.();
  sheet.style.removeProperty('--drop');
  let active;
  handle.onpointerdown = e => {
    if (active || !e.isPrimary || e.button || !sheet.open) return;
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    const y = sheet.getBoundingClientRect().bottom - innerHeight;
    active = { start: e, origin: e.clientY - (y < 0 ? y * 4 : y), previous: e, last: e };
    sheet.style.transition = 'none';
    sheet.style.translate = `0 ${y}px`;
    sheet.cancelDrag = reset;
    sheet.addEventListener('close', reset);
  };
  handle.onpointermove = e => {
    if (active?.start.pointerId !== e.pointerId) return;
    if (e.clientY !== active.last.clientY) {
      active.previous = active.last;
      active.last = e;
    }
    const dy = e.clientY - active.origin;
    sheet.style.translate = `0 ${dy < 0 ? dy / 4 : dy}px`;
  };
  handle.onpointerup = handle.onpointercancel = handle.onlostpointercapture = e => {
    if (active?.start.pointerId !== e.pointerId) return;
    const { start, origin, previous, last } = active;
    reset();
    if (e.type !== 'pointerup' || !sheet.open || !handle.offsetWidth) return;

    const sample = e.clientY === last.clientY ? previous : last;
    const dy = e.clientY - origin, elapsed = e.timeStamp - sample.timeStamp;
    const speed = elapsed > 0 && elapsed < 100 ? (e.clientY - sample.clientY) / elapsed : 0;
    const flick = e.clientY - start.clientY >= 32 && dy > 0 && speed > 0.65;
    const pull = dy >= 150 && speed > -0.3;
    if (!pull && !flick) return;
    if (sheet.requestClose) sheet.requestClose();
    else if (sheet.dispatchEvent(new Event('cancel', { cancelable: true }))) sheet.close();
    if (!sheet.open) sheet.style.setProperty('--drop', '100%');
  };
  handle.ariaHidden = 'true';
  handle.style.visibility = 'visible';

  function reset() {
    active = null;
    sheet.cancelDrag = null;
    sheet.removeEventListener('close', reset);
    sheet.style.transition = sheet.style.translate = '';
  }
}
