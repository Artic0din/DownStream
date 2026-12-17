import { useRouter } from '@tanstack/react-router';
import { useEffect, useLayoutEffect, useRef, type MouseEvent } from 'react';
import type { LiveRunCard } from '../api/index';
import { Icon } from '../ui/index';
import {
  useAppRuntime,
  useCounts,
  useLiveConnection,
  useLiveRuns,
} from './AppRuntimeContext';

function readProgressPct(card: LiveRunCard): number | null {
  const live = card['live'];
  if (!live || typeof live !== 'object' || Array.isArray(live)) {
    return null;
  }
  const pct = (live as Record<string, unknown>)['progress'];
  if (typeof pct === 'number' && Number.isFinite(pct)) {
    return Math.max(0, Math.min(100, Math.round(pct)));
  }
  return null;
}

function readCardTitle(card: LiveRunCard): string {
  const series = typeof card['series'] === 'string' ? card['series'] : '';
  const title = typeof card['title'] === 'string' ? card['title'] : '';
  return series || title || 'Downloading';
}

function readCardMeta(card: LiveRunCard): string {
  const code = typeof card['code'] === 'string' ? card['code'] : '';
  const episode = typeof card['episode'] === 'string' ? card['episode'] : '';
  const state = typeof card['state'] === 'string' ? card['state'] : '';
  const parts = [code, episode].filter(Boolean);
  if (parts.length > 0) {
    return parts.join(' · ');
  }
  if (state) {
    return state;
  }
  return 'In progress';
}

export function FloatingProgress() {
  const router = useRouter();
  const runtime = useAppRuntime();
  const { runs } = useLiveRuns();
  const { counts } = useCounts();
  const connectionState = useLiveConnection();

  const cardRef = useRef<HTMLDivElement | null>(null);

  const activeRuns = runs ?? [];
  const totalCount = Math.max(
    activeRuns.length,
    counts ? counts.running + counts.queued : 0,
  );
  const hasActive = totalCount > 0;
  const isDisconnected = connectionState !== 'connected';
  const visible = hasActive || isDisconnected;

  useLayoutEffect(() => {
    if (typeof document === 'undefined') {
      return;
    }
    const root = document.documentElement;
    if (!visible) {
      root.style.setProperty('--floating-clearance', '32px');
      return;
    }
    const updateClearance = () => {
      const el = cardRef.current;
      if (!el) {
        root.style.setProperty('--floating-clearance', '32px');
        return;
      }
      const rect = el.getBoundingClientRect();
      const bottomBarHeight = window.innerWidth <= 700 ? 64 : 0;
      const needed = Math.max(
        32,
        Math.ceil(window.innerHeight - rect.top + 14 - bottomBarHeight),
      );
      root.style.setProperty('--floating-clearance', `${String(needed)}px`);
    };

    updateClearance();
    const ro =
      typeof ResizeObserver !== 'undefined' && cardRef.current
        ? new ResizeObserver(updateClearance)
        : null;
    if (ro && cardRef.current) {
      ro.observe(cardRef.current);
    }
    window.addEventListener('resize', updateClearance);
    return () => {
      ro?.disconnect();
      window.removeEventListener('resize', updateClearance);
      root.style.setProperty('--floating-clearance', '32px');
    };
  }, [visible]);

  useEffect(() => {
    return () => {
      if (typeof document !== 'undefined') {
        document.documentElement.style.setProperty('--floating-clearance', '32px');
      }
    };
  }, []);

  if (!visible) {
    return null;
  }

  const primaryRun = activeRuns[0];
  const pct = primaryRun ? readProgressPct(primaryRun) : null;

  const handleOpenDownloads = (event: MouseEvent<HTMLAnchorElement>) => {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    ) {
      return;
    }
    event.preventDefault();
    void router.navigate({ to: '/downloads', viewTransition: true });
  };

  const handleRetryConnection = () => {
    runtime.live.reconnectNow();
    void runtime.queryClient.invalidateQueries({ refetchType: 'active' });
  };

  return (
    <div
      ref={cardRef}
      className={`floating-progress material${isDisconnected ? ' disconnected' : ''}`}
      role="status"
      aria-live="polite"
      data-floating-progress=""
    >
      {isDisconnected ? (
        <div className="fp-row">
          <div className="fp-copy">
            <div className="t">
              {connectionState === 'offline'
                ? 'Offline · Showing saved data'
                : 'Reconnecting…'}
            </div>
            {hasActive ? (
              <div className="s num">
                {totalCount === 1
                  ? '1 active download'
                  : `${String(totalCount)} active downloads`}
              </div>
            ) : null}
          </div>
          <button
            type="button"
            className="btn sm primary"
            data-live-retry=""
            onClick={handleRetryConnection}
          >
            Retry
          </button>
        </div>
      ) : (
        <a className="fp-link" href="#/downloads" onClick={handleOpenDownloads}>
          <div className="fp-row">
            <div className="fp-copy">
              <div className="t ell">
                {primaryRun ? readCardTitle(primaryRun) : 'Downloading'}
              </div>
              <div className="s ell">
                {primaryRun
                  ? `${readCardMeta(primaryRun)}${
                      totalCount > 1 ? ` · +${String(totalCount - 1)} more` : ''
                    }`
                  : `${String(totalCount)} active`}
              </div>
            </div>
            <span className="fp-pct num">
              {pct !== null ? `${String(pct)}%` : <Icon name="down" />}
            </span>
          </div>
          <progress
            className="bar fp-bar"
            max={100}
            value={pct !== null ? pct : undefined}
            aria-label="Download progress"
          />
        </a>
      )}
    </div>
  );
}
