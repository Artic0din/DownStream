const LIVE_ELEMENT_ID = 'live';
const APP_ELEMENT_ID = 'app';
const ANNOUNCE_DELAY_MS = 50;

let pendingTimer: ReturnType<typeof setTimeout> | null = null;

function getAnnouncer(): HTMLElement | null {
  if (typeof document === 'undefined') {
    return null;
  }
  return document.getElementById(LIVE_ELEMENT_ID);
}

function findTopOpenDialog(exclude?: Element | null): HTMLElement | null {
  if (typeof document === 'undefined') {
    return null;
  }
  const app = document.getElementById(APP_ELEMENT_ID);
  const scope: ParentNode = app ?? document.body;
  const openDialogs = [...scope.querySelectorAll<HTMLDialogElement>('dialog[open]')].filter(
    (dialog) => dialog !== exclude,
  );
  return openDialogs.at(-1) ?? null;
}

/**
 * Reparents the external `#live` live region into the topmost open top-layer
 * `<dialog>`, or back into `document.body` once all dialogs close. Keeping `#live`
 * outside React's root prevents React `removeChild` conflicts.
 */
export function seat(excludeDialog?: Element | null): void {
  const announcer = getAnnouncer();
  if (!announcer || typeof document === 'undefined') {
    return;
  }
  const host = findTopOpenDialog(excludeDialog) ?? document.body;
  if (announcer.parentNode !== host) {
    host.append(announcer);
  }
}

/**
 * Moves `#live` out of a dialog before or after it closes/unmounts so React
 * never orphans `#live` inside a detached `<dialog>` node.
 */
export function unseatFrom(dialog: Element | null): void {
  if (!dialog || typeof document === 'undefined') {
    return;
  }
  const announcer =
    dialog.querySelector<HTMLElement>(`#${LIVE_ELEMENT_ID}`) ?? getAnnouncer();
  if (!announcer || !dialog.contains(announcer)) {
    return;
  }
  const host = findTopOpenDialog(dialog) ?? document.body;
  if (announcer.parentNode !== host) {
    host.append(announcer);
  }
}

/**
 * Announces a status message via `#live`, re-seating the region first so screen
 * readers inside an active modal `<dialog>` still hear it.
 */
export function say(text: string, from?: Node | null): void {
  const announcer = getAnnouncer();
  if (!announcer) {
    return;
  }
  seat();
  announcer.textContent = '';
  if (pendingTimer !== null) {
    globalThis.clearTimeout(pendingTimer);
    pendingTimer = null;
  }
  pendingTimer = globalThis.setTimeout(() => {
    pendingTimer = null;
    if (!from || from.isConnected) {
      announcer.textContent = text;
    }
  }, ANNOUNCE_DELAY_MS);
}

/** Cancels any queued announcement and restores `#live` to `document.body`. */
export function resetAnnouncer(): void {
  if (pendingTimer !== null) {
    globalThis.clearTimeout(pendingTimer);
    pendingTimer = null;
  }
  const announcer = getAnnouncer();
  if (announcer) {
    announcer.textContent = '';
    if (typeof document !== 'undefined' && announcer.parentNode !== document.body) {
      document.body.append(announcer);
    }
  }
}
