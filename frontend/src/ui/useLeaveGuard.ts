import { useBlocker } from '@tanstack/react-router';
import { useEffect, useRef } from 'react';
import { useConfirm } from './ConfirmDialog';

export interface LeaveGuardOptions {
  title?: string;
  text?: string;
  action?: string;
  cancelLabel?: string;
  allowPath?: (nextPathname: string) => boolean;
  onDiscard?: () => void;
}

/**
 * Guards a route with unsaved changes using TanStack Router's `useBlocker` and
 * the shared `ConfirmDialog` ("Discard Changes" / "Keep Editing").
 */
export function useLeaveGuard(dirty: boolean, options: LeaveGuardOptions = {}): void {
  const confirm = useConfirm();
  const promptingRef = useRef(false);
  const optionsRef = useRef(options);

  useEffect(() => {
    optionsRef.current = options;
  }, [options]);

  const blocker = useBlocker({
    shouldBlockFn: ({ next }) => {
      if (!dirty) {
        return false;
      }
      if (optionsRef.current.allowPath?.(next.pathname)) {
        return false;
      }
      return true;
    },
    withResolver: true,
    enableBeforeUnload: dirty,
  });

  useEffect(() => {
    if (blocker.status !== 'blocked' || promptingRef.current) {
      return;
    }
    promptingRef.current = true;
    const current = optionsRef.current;
    void confirm({
      title: current.title ?? 'Discard Changes?',
      text: current.text ?? 'Your unsaved changes will be lost.',
      action: current.action ?? 'Discard Changes',
      cancelLabel: current.cancelLabel ?? 'Keep Editing',
      danger: true,
    }).then((discarded) => {
      promptingRef.current = false;
      if (discarded) {
        optionsRef.current.onDiscard?.();
        blocker.proceed();
      } else {
        blocker.reset();
      }
    });
  }, [blocker, confirm]);
}
