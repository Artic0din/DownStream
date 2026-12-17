import { RouterProvider } from '@tanstack/react-router';
import { useEffect, useState } from 'react';
import { SignInScreen, SetupWizardScreen } from '../features/auth/index';
import type { AppRouter } from '../router/router';
import { useSession } from './AppRuntimeContext';
import { UnreachableScreen } from './UnreachableScreen';

interface AuthenticatedRouterProps {
  createRouter: () => AppRouter;
}

function AuthenticatedRouter({ createRouter }: AuthenticatedRouterProps) {
  const [router] = useState(createRouter);
  return <RouterProvider router={router} />;
}

export interface SessionGateProps {
  createRouter: () => AppRouter;
}

export function SessionGate({ createRouter }: SessionGateProps) {
  const { snapshot, bootError, retryBoot, enterApp } = useSession();

  // Global interaction listeners on #app: keyboard vs pointer, touch tile press, disabled click guard.
  useEffect(() => {
    const appEl = document.getElementById('app');
    if (!appEl) {
      return;
    }
    const onKeyDown = () => {
      appEl.classList.add('kbd');
    };
    const onPointerDown = () => {
      appEl.classList.remove('kbd');
    };
    const onTouchTile = (event: PointerEvent) => {
      if (event.pointerType !== 'touch' || !event.isPrimary) {
        return;
      }
      const target = event.target instanceof Element ? event.target : null;
      target?.closest('.tile')?.classList.toggle('pressed', event.type === 'pointerdown');
    };
    const onDisabledClick = (event: MouseEvent) => {
      const target = event.target instanceof Element ? event.target : null;
      const control = target?.closest('button, a');
      if (
        control &&
        (control.getAttribute('aria-disabled') === 'true' ||
          control.getAttribute('aria-busy') === 'true')
      ) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    };

    window.addEventListener('keydown', onKeyDown, true);
    window.addEventListener('pointerdown', onPointerDown, true);
    appEl.addEventListener('pointerdown', onTouchTile);
    appEl.addEventListener('pointerup', onTouchTile);
    appEl.addEventListener('pointercancel', onTouchTile);
    appEl.addEventListener('click', onDisabledClick, true);

    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener('pointerdown', onPointerDown, true);
      appEl.removeEventListener('pointerdown', onTouchTile);
      appEl.removeEventListener('pointerup', onTouchTile);
      appEl.removeEventListener('pointercancel', onTouchTile);
      appEl.removeEventListener('click', onDisabledClick, true);
    };
  }, []);

  // Register service worker whenever we enter the authenticated app.
  useEffect(() => {
    if (snapshot.status !== 'app') {
      return;
    }
    if (typeof navigator !== 'undefined' && 'serviceWorker' in navigator) {
      void navigator.serviceWorker
        .register('/sw.js', { updateViaCache: 'none' })
        .catch(() => {});
    }
  }, [snapshot.status, snapshot.generation]);

  if (bootError !== null) {
    return <UnreachableScreen message={bootError} onRetry={retryBoot} />;
  }

  if (snapshot.status === 'loading') {
    return null;
  }

  if (snapshot.status === 'signin') {
    return (
      <SignInScreen
        note={snapshot.signInNote}
        configError={snapshot.configError}
        expired={snapshot.expired}
      />
    );
  }

  if (snapshot.status === 'setup') {
    return (
      <SetupWizardScreen
        setup={snapshot.session?.setup ?? null}
        onComplete={() => {
          enterApp();
        }}
      />
    );
  }

  return <AuthenticatedRouter key={snapshot.generation} createRouter={createRouter} />;
}
