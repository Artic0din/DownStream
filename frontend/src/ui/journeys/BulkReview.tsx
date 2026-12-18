import { useNavigate } from '@tanstack/react-router';
import { useEffect, useRef } from 'react';
import { SafeImage } from '../SafeImage';
import { Button, Card, SegmentedControl } from './Board';

type Tab = 'Catch-up' | 'Upgrades';

export function BulkTabs({ tab }: { tab: Tab }) {
  const navigate = useNavigate();
  return (
    <SegmentedControl
      label="Download selection"
      options={['Catch-up', 'Upgrades'] as const}
      value={tab}
      onChange={(next) => {
        void navigate({ to: next === 'Catch-up' ? '/downloads/catchup' : '/downloads/upgrades' });
      }}
    />
  );
}

interface Episode {
  series: string;
  sxxeyy: string;
  episodeId: number;
  title?: string | null;
}

interface Props<T extends Episode> {
  items: T[];
  skipped: (item: T) => string | null;
  detail: (item: T) => string;
  poster: (item: T) => string | null | undefined;
  replacing?: boolean;
  onBack: () => void;
  onQueue: (items: T[]) => void;
}

export function BulkReview<T extends Episode>({
  items,
  skipped,
  detail,
  poster,
  replacing,
  onBack,
  onQueue,
}: Props<T>) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = dialog.current;
    el?.showModal();
    return () => {
      el?.close();
    };
  }, []);
  const valid = items.filter((item) => !skipped(item));
  return (
    <dialog
      className="detail-dialog board-dialog"
      aria-labelledby="review-selection"
      ref={dialog}
      onCancel={onBack}
    >
      <header>
        <h2 id="review-selection">Review selection</h2>
      </header>
      <Card>
        {items.map((item) => {
          const art = poster(item);
          return (
            <div className="board-row" key={item.episodeId}>
              {art && <SafeImage className="board-poster" alt="" src={art} />}
              <div className="board-copy">
                <b>{item.series}</b>
                <small>
                  {[item.sxxeyy, item.title, skipped(item) ?? detail(item)]
                    .filter(Boolean)
                    .join(' · ')}
                </small>
              </div>
            </div>
          );
        })}
      </Card>
      {replacing && (
        <div className="board-note">
          Existing files are replaced only after a successful import.
        </div>
      )}
      <div className="board-actions">
        <Button variant="ghost" onClick={onBack}>
          Back
        </Button>
        <Button
          disabled={!valid.length}
          onClick={() => {
            onQueue(valid);
          }}
        >
          Queue {valid.length}
        </Button>
      </div>
    </dialog>
  );
}
