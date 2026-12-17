import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { HttpError } from '../api/index';
import {
  ConfirmProvider,
  PasswordSheet,
  ProgressBar,
  SafeImage,
  Sheet,
  activation,
  day,
  epLine,
  language,
  needing,
  posterHue,
  resetAnnouncer,
  safeExternalUrl,
  safeImageUrl,
  say,
  seat,
  size,
  time,
  useConfirm,
  when,
} from './index';

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let appEl: HTMLDivElement;
let liveEl: HTMLDivElement;
let root: Root | null = null;

function mount(element: React.ReactNode): void {
  act(() => {
    root = createRoot(appEl);
    root.render(element);
  });
}

beforeEach(() => {
  document.body.replaceChildren();
  appEl = document.createElement('div');
  appEl.id = 'app';
  appEl.className = 'app';
  liveEl = document.createElement('div');
  liveEl.id = 'live';
  liveEl.className = 'sr';
  liveEl.setAttribute('role', 'status');
  document.body.append(appEl, liveEl);
});

afterEach(() => {
  if (root) {
    const activeRoot = root;
    root = null;
    act(() => {
      activeRoot.unmount();
    });
  }
  resetAnnouncer();
  vi.useRealTimers();
});

describe('format helpers', () => {
  it('formats dates, times, languages, sizes, episodes, activation, and posterHue', () => {
    const now = new Date();
    expect(day(now)).toBeTruthy();
    expect(time(now)).toMatch(/^\d{2}:\d{2}$/);
    expect(when(now)).toBe(time(now));
    expect(when('2020-01-15T12:00:00Z')).toContain('2020');

    expect(language('orig')).toBe('Original');
    expect(language('en')).toBe('English');

    expect(size(512_000)).toBe('512 KB');
    expect(size(2_500_000)).toBe('2.5 MB');

    expect(epLine('S01E02', 'Pilot')).toBe('S01E02 · Pilot');
    expect(epLine('S01E02', 'TBA')).toBe('S01E02');
    expect(epLine(null, 'Pilot')).toBe('Pilot');

    expect(needing('Downloads', 1)).toBe('Downloads, 1 needs you');
    expect(needing('Downloads', 3)).toBe('Downloads, 3 need you');

    expect(posterHue(0)).toBe(0);
    expect(posterHue(10)).toBe((10 * 47) % 18);
    expect(posterHue('not-a-number')).toBe(0);

    const actInfo = activation('Sign in on your TV\nOpen: https://example.com/link\nCode: ABCD-1234');
    expect(actInfo.text).toBe('Sign in on your TV');
    expect(actInfo.url).toBe('https://example.com/link');
    expect(actInfo.code).toBe('ABCD-1234');

    const jsUri = ['javascript', 'alert(1)'].join(':');
    const unsafeAct = activation(`Bad link\nOpen: ${jsUri}`);
    expect(unsafeAct.url).toBeUndefined();

    expect(safeExternalUrl('https://sonarr.local/series/test')).toBe('https://sonarr.local/series/test');
    expect(safeExternalUrl(jsUri)).toBeNull();
    expect(safeExternalUrl('//evil.com/path')).toBeNull();
  });
});

describe('SafeImage and ProgressBar', () => {
  it('enforces safe image URL schemes', () => {
    const jsUri = ['javascript', 'alert(1)'].join(':');
    expect(safeImageUrl('https://cdn.example/poster.jpg')).toBe('https://cdn.example/poster.jpg');
    expect(safeImageUrl('/services/ATVP.png')).toBe('/services/ATVP.png');
    expect(safeImageUrl('//evil.example/x.png')).toBeNull();
    expect(safeImageUrl('/\\evil.example/x.png')).toBeNull();
    expect(safeImageUrl(jsUri)).toBeNull();
    expect(safeImageUrl('data:image/svg+xml,<svg/>')).toBeNull();

    mount(
      <>
        <SafeImage src="/services/ATVP.png" alt="Apple TV" />
        <SafeImage src={jsUri} alt="Blocked" />
        <SafeImage src="//evil.example/p.png" alt="Blocked protocol-relative" />
      </>,
    );
    const images = appEl.querySelectorAll('img');
    expect(images).toHaveLength(1);
    expect(images[0]?.getAttribute('src')).toBe('/services/ATVP.png');
  });

  it('clamps progress bar values and supports busy mode', () => {
    mount(
      <>
        <ProgressBar value={145} max={100} label="Download" />
        <ProgressBar value={-10} max={50} variant="line" label="Line" />
        <ProgressBar busy label="Working" />
      </>,
    );
    const progresses = appEl.querySelectorAll('progress');
    expect(progresses).toHaveLength(2);
    expect(progresses[0]?.getAttribute('aria-valuenow')).toBe('100');
    expect(progresses[0]?.getAttribute('aria-valuemax')).toBe('100');
    expect(progresses[1]?.getAttribute('aria-valuenow')).toBe('0');
    expect(progresses[1]?.className).toBe('line');
    expect(appEl.querySelector('.bar.busy[role="progressbar"]')).not.toBeNull();
  });
});

describe('Announcer and Sheet', () => {
  it('reparents #live into open Sheet and back to body on close without React errors', async () => {
    vi.useFakeTimers();

    function SheetHarness() {
      const [open, setOpen] = useState(true);
      return (
        <>
          <button
            type="button"
            id="toggle-sheet"
            onClick={() => {
              setOpen((v) => !v);
            }}
          >
            Toggle
          </button>
          <Sheet
            open={open}
            title="Edit Options"
            action="Save"
            onClose={() => {
              setOpen(false);
            }}
            onSubmit={() => {
              throw new Error('Could not save');
            }}
          >
            <input name="sample" defaultValue="abc" />
          </Sheet>
        </>
      );
    }

    mount(<SheetHarness />);

    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.sheet');
    expect(dialog).not.toBeNull();
    expect(dialog?.open).toBe(true);
    expect(liveEl.parentNode).toBe(dialog);

    say('Saved settings');
    vi.advanceTimersByTime(60);
    expect(liveEl.textContent).toBe('Saved settings');

    // Submit error renders #sheet-err with role="alert"
    const form = dialog?.querySelector('form');
    await act(async () => {
      form?.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await Promise.resolve();
      await Promise.resolve();
    });

    const errNode = dialog?.querySelector('#sheet-err[role="alert"]');
    expect(errNode?.textContent).toContain('Could not save');

    // Closing the sheet unseats #live back to document.body without throwing
    const toggle = appEl.querySelector<HTMLButtonElement>('#toggle-sheet');
    act(() => {
      toggle?.click();
    });
    expect(appEl.querySelector('dialog.sheet')).toBeNull();
    expect(liveEl.parentNode).toBe(document.body);
    seat();
    expect(liveEl.parentNode).toBe(document.body);
  });

  it('prevents cancel event while Sheet is busy', () => {
    const onClose = vi.fn();
    mount(
      <Sheet open busy title="Saving" action="Save" onClose={onClose}>
        <p>Working</p>
      </Sheet>,
    );
    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.sheet');
    expect(dialog).not.toBeNull();
    const cancelEvent = new Event('cancel', { cancelable: true });
    act(() => {
      dialog?.dispatchEvent(cancelEvent);
    });
    expect(cancelEvent.defaultPrevented).toBe(true);
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe('ConfirmDialog and ConfirmProvider', () => {
  it('resolves confirm/cancel and auto-resolves false on route change', async () => {
    const results: boolean[] = [];
    let triggerConfirm: (() => void) | null = null;
    let changeRoute: ((next: string) => void) | null = null;

    function Inner() {
      const confirm = useConfirm();
      triggerConfirm = () => {
        void confirm({
          title: 'Delete Backup?',
          action: 'Delete',
          text: 'This cannot be undone.',
          danger: true,
        }).then((accepted) => {
          results.push(accepted);
        });
      };
      return null;
    }

    function Harness() {
      const [routeKey, setRouteKey] = useState('/settings/backups');
      changeRoute = setRouteKey;
      return (
        <ConfirmProvider routeKey={routeKey}>
          <Inner />
        </ConfirmProvider>
      );
    }

    mount(<Harness />);

    act(() => {
      triggerConfirm?.();
    });
    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.confirm[role="alertdialog"]');
    expect(dialog).not.toBeNull();
    expect(dialog?.textContent).toContain('Delete Backup?');

    const confirmBtn = dialog?.querySelector<HTMLButtonElement>('button[value="yes"]');
    act(() => {
      confirmBtn?.click();
    });
    await Promise.resolve();
    expect(results).toEqual([true]);

    // Trigger again and change route -> auto-resolves false
    act(() => {
      triggerConfirm?.();
    });
    expect(appEl.querySelector('dialog.confirm')).not.toBeNull();
    act(() => {
      changeRoute?.('/series');
    });
    await Promise.resolve();
    expect(appEl.querySelector('dialog.confirm')).toBeNull();
    expect(results).toEqual([true, false]);
  });
});

describe('PasswordSheet', () => {
  it('keeps submit disabled while empty, surfaces 403 inline, and closes on success', async () => {
    const onClose = vi.fn();
    let attempt = 0;
    const onConfirm = vi.fn(async (password: string) => {
      await Promise.resolve();
      attempt += 1;
      if (attempt === 1) {
        throw new HttpError('Wrong password', 403);
      }
      expect(password).toBe('correct-horse');
    });

    mount(
      <PasswordSheet
        open
        title="Confirm Password"
        action="Continue"
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );

    const dialog = appEl.querySelector<HTMLDialogElement>('dialog.sheet');
    const input = dialog?.querySelector<HTMLInputElement>('input[name="password"]');
    const submitBtn = dialog?.querySelector<HTMLButtonElement>('button[type="submit"]');
    expect(submitBtn?.getAttribute('aria-disabled')).toBe('true');

    const setValue = (val: string) => {
      act(() => {
        if (input) {
          Reflect.set(HTMLInputElement.prototype, 'value', val, input);
        }
        input?.dispatchEvent(new Event('input', { bubbles: true }));
      });
    };

    setValue('wrong-pw');
    expect(submitBtn?.getAttribute('aria-disabled')).toBeNull();

    await act(async () => {
      dialog?.querySelector('form')?.dispatchEvent(
        new Event('submit', { bubbles: true, cancelable: true }),
      );
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(input?.getAttribute('aria-invalid')).toBe('true');
    expect(dialog?.textContent).toContain('Wrong password');

    setValue('correct-horse');
    await act(async () => {
      dialog?.querySelector('form')?.dispatchEvent(
        new Event('submit', { bubbles: true, cancelable: true }),
      );
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(onConfirm).toHaveBeenCalledTimes(2);
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
