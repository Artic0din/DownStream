import { useState, type ReactNode } from 'react';
import { language } from '../format';
import { Button, Card } from './Board';

export interface TrackChoices {
  audio?: string[];
  subtitles?: string[];
}

export type Tracks = { audio: string; subtitles: string };

export function episodeTrackOptions({ audio, subtitles }: Tracks) {
  if (!audio && !subtitles) return {};
  return {
    options: {
      ...(audio ? { '--a-lang': audio } : {}),
      ...(subtitles === 'off' ? { '--no-subs': true } : subtitles ? { '--s-lang': subtitles } : {}),
    },
  };
}

function trackName(value: string) {
  return value === 'off' ? 'Off' : value ? language(value) : 'Default';
}

interface Props {
  title: string;
  titleId: string;
  service: string;
  choices: TrackChoices;
  review: ReactNode;
  action: string;
  confirmAttr: string;
  onBack: () => void;
  onClose: () => void;
  onQueue: (tracks: Tracks) => void;
}

export function TrackReview({
  title,
  titleId,
  service,
  choices,
  review,
  action,
  confirmAttr,
  onBack,
  onClose,
  onQueue,
}: Props) {
  const [step, setStep] = useState<'tracks' | 'review'>('tracks');
  const [tracks, setTracks] = useState<Tracks>({ audio: '', subtitles: '' });
  const reviewing = step === 'review';
  const field = (key: keyof Tracks, label: string) => {
    const values = ['', ...(key === 'subtitles' ? ['off'] : []), ...(choices[key] ?? [])];
    return (
      <label className="board-row">
        <span className="board-copy">{label}</span>
        <select
          aria-label={label}
          className="board-select"
          value={tracks[key]}
          onChange={(event) => {
            setTracks({ ...tracks, [key]: event.target.value });
          }}
        >
          {values.map((value) => (
            <option key={value} value={value}>
              {trackName(value)}
            </option>
          ))}
        </select>
      </label>
    );
  };
  return (
    <div className="board-dialog">
      <header>
        <div>
          <h2 id={titleId}>{reviewing ? `${action} preview` : 'Choose tracks'}</h2>
          <span className="detail-dialog-sub">
            {title} · {service}
          </span>
        </div>
        <Button variant="ghost" onClick={onClose}>
          Close
        </Button>
      </header>
      {reviewing ? (
        <div className="board-note detail-dialog-body" role="status">
          {review}
          <div>
            Audio · {trackName(tracks.audio)} / Subtitles · {trackName(tracks.subtitles)}
          </div>
          {action !== 'Download' && <small>The existing file stays until import.</small>}
        </div>
      ) : (
        <Card>
          {field('audio', 'Audio')}
          {field('subtitles', 'Subtitles')}
        </Card>
      )}
      <div className="board-actions">
        <Button
          variant="ghost"
          onClick={() => {
            if (reviewing) setStep('tracks');
            else onBack();
          }}
        >
          Back
        </Button>
        {reviewing ? (
          <Button
            key="queue"
            {...{ [confirmAttr]: '' }}
            onClick={() => {
              onQueue(tracks);
            }}
          >
            Queue {action.toLowerCase()}
          </Button>
        ) : (
          <Button
            key="review"
            onClick={() => {
              setStep('review');
            }}
          >
            Review
          </Button>
        )}
      </div>
    </div>
  );
}
