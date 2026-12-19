import { useBlocker } from '@tanstack/react-router';
import { useEffect, useRef, useState } from 'react';
import { HttpError, UnauthorizedError } from '../../api/index';
import { isLastInputKeyboard, suppressNextViewTransition } from '../../router/router';
import { Field, Sheet } from '../../ui/index';
import type { SettingsStore } from './settingsStore';
import type { SettingsDraft } from './types';

export interface SettingsLeaveSheetProps {
  store: SettingsStore;
  onDiscard: () => void;
  onRefuse: (message: string, fieldName: string) => void;
}

export function SettingsLeaveSheet({
  store,
  onDiscard,
  onRefuse,
}: SettingsLeaveSheetProps) {
  const [password, setPassword] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [capturedDraft, setCapturedDraft] = useState<
    (SettingsDraft & { save?: (extra?: Record<string, unknown>) => Promise<void> }) | null
  >(null);

  const savingRef = useRef(false);
  const nextHrefRef = useRef<string | null>(null);
  const blockedByKeyboardRef = useRef(false);
  const capturedEraRef = useRef(0);
  const onDiscardRef = useRef(onDiscard);
  const onRefuseRef = useRef(onRefuse);

  useEffect(() => {
    onDiscardRef.current = onDiscard;
  }, [onDiscard]);

  useEffect(() => {
    onRefuseRef.current = onRefuse;
  }, [onRefuse]);

  const blocker = useBlocker({
    shouldBlockFn: ({ next }) => {
      if (/^\/settings(\/|$)/.test(next.pathname)) {
        return false;
      }
      if (savingRef.current) {
        return true;
      }
      const pending = store.getPending();
      if (pending) {
        nextHrefRef.current = typeof next.fullPath === 'string' ? next.fullPath : next.pathname;
        blockedByKeyboardRef.current = isLastInputKeyboard();
        setCapturedDraft(pending);
        capturedEraRef.current = store.getEra();
        setPassword('');
        setError(null);
        return true;
      }
      return false;
    },
    withResolver: true,
    enableBeforeUnload: false,
  });

  const isBlocked = blocker.status === 'blocked';
  const blockerRef = useRef(blocker);
  useEffect(() => {
    blockerRef.current = blocker;
  }, [blocker]);

  const pendingDraft = isBlocked ? capturedDraft : null;

  const needsPassword = Boolean(
    pendingDraft &&
      ('proxy_auth_header' in pendingDraft.fields || 'proxy_auth_from' in pendingDraft.fields),
  );

  const handleContinueEditing = () => {
    if (savingRef.current) {
      return;
    }
    setError(null);
    setPassword('');
    if (blocker.status === 'blocked') {
      blocker.reset();
    }
  };

  const handleDiscard = () => {
    if (savingRef.current) {
      return;
    }
    setError(null);
    setPassword('');
    store.setDraft(null);
    onDiscardRef.current();
    if (blocker.status === 'blocked') {
      if (blockedByKeyboardRef.current) {
        suppressNextViewTransition();
      }
      blocker.proceed();
    }
  };

  const handleSave = async (): Promise<boolean> => {
    if (savingRef.current) {
      return false;
    }
    if (needsPassword && !password) {
      return false;
    }
    const current =
      store.getPending() ?? (capturedEraRef.current === store.getEra() ? pendingDraft : null);
    if (!current) {
      if (blocker.status === 'blocked') {
        blocker.proceed();
      }
      return false;
    }

    const mineEra = store.getEra();
    const extra: Record<string, unknown> = needsPassword ? { password } : {};
    savingRef.current = true;
    setSaving(true);
    setError(null);

    const work = current.save
      ? current.save(extra)
      : store.saveDraftDirect(current, extra).then(() => undefined);

    const tracked = work.catch(() => undefined);
    store.setLeavingPromise(tracked);

    try {
      await work;
      if (store.getLeavingPromise() === tracked) {
        store.setLeavingPromise(null);
      }
      savingRef.current = false;
      setSaving(false);
      setPassword('');
      store.setDraft(null);
      if (blockerRef.current.status === 'blocked') {
        blockerRef.current.proceed();
      }
      return false;
    } catch (caught: unknown) {
      if (store.getLeavingPromise() === tracked) {
        store.setLeavingPromise(null);
      }
      savingRef.current = false;
      setSaving(false);
      if (caught instanceof UnauthorizedError) {
        store.setDraft(null);
        const dest = nextHrefRef.current;
        if (dest && typeof window !== 'undefined') {
          window.location.hash = `#${dest}`;
        }
        return false;
      }
      const err = caught instanceof Error ? caught : new Error(String(caught));
      const status = caught instanceof HttpError ? caught.status : 0;

      if (!(needsPassword && status === 403) && mineEra === store.getEra()) {
        const names = Object.keys(current.fields);
        const targetField = status === 400 && names.length === 1 ? (names[0] ?? '') : '';
        onRefuseRef.current(err.message, targetField);
      }

      setError(err.message);
      return false;
    }
  };

  if (!isBlocked || !pendingDraft) {
    return null;
  }

  return (
    <Sheet
      open
      title="Save Changes to Settings?"
      cancel=""
      busy={saving}
      error={error}
      onClose={handleContinueEditing}
      onSubmit={handleSave}
    >
      {needsPassword ? (
        <div className="group">
          <Field
            name="password"
            label="Password"
            type="password"
            value={password}
            autoComplete="current-password"
            onChange={(event) => {
              setPassword(event.target.value);
              if (error !== null) {
                setError(null);
              }
            }}
          />
        </div>
      ) : null}
      <div className="stack">
        <button
          className="btn primary block lg"
          type="submit"
          aria-busy={saving ? 'true' : undefined}
          aria-disabled={needsPassword && !password && !saving ? 'true' : undefined}
          aria-label={saving ? 'Saving' : undefined}
        >
          {saving ? <span className="spin" /> : 'Save Changes'}
        </button>
        <button
          className="btn danger block lg"
          type="button"
          aria-disabled={saving ? 'true' : undefined}
          onClick={handleDiscard}
        >
          Discard Changes
        </button>
        <button
          className="btn block lg"
          type="button"
          aria-disabled={saving ? 'true' : undefined}
          onClick={handleContinueEditing}
        >
          Continue Editing
        </button>
      </div>
    </Sheet>
  );
}
