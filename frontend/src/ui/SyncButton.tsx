import type { SyncState } from '../api/index';
import { Icon } from './Icon';

export type SyncButtonSize = 'block' | 'sm';

export interface SyncButtonProps {
  size: SyncButtonSize;
  state: SyncState;
  onTrigger: () => void;
}

export function SyncButton({ size, state, onTrigger }: SyncButtonProps) {
  const mode = state.syncing ? 'busy' : state.synced ? 'done' : 'idle';
  const on = (candidate: 'idle' | 'busy' | 'done') => (candidate === mode ? 'on' : '');

  return (
    <button
      className={`btn ${size} sync`}
      type="button"
      data-sync=""
      aria-disabled={state.syncing ? 'true' : undefined}
      onClick={() => {
        if (!state.syncing) {
          onTrigger();
        }
      }}
    >
      <span className="swap" aria-hidden="true">
        <Icon name="sync" className={on('idle')} />
        <span data-st="busy" className={on('busy')}>
          <span className="spin" />
        </span>
        <Icon name="check" className={on('done')} />
      </span>
      <span className="swap lbl">
        <span data-st="idle" className={on('idle')}>
          Sync Now
        </span>
        <span data-st="busy" className={on('busy')}>
          Syncing
        </span>
        <span data-st="done" className={on('done')}>
          Synced
        </span>
      </span>
    </button>
  );
}
