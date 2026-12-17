import { type SyntheticEvent } from 'react';
import { useNavigation } from '../../app/index';
import { Icon } from '../../ui/index';

export interface EpisodeDetailViewProps {
  tvdb: string;
  episodeId: string;
}

export function EpisodeDetailView({ tvdb, episodeId }: EpisodeDetailViewProps) {
  const { goBackTo } = useNavigation();
  const seriesHref = `#/series/${encodeURIComponent(tvdb)}`;

  const handleBack = (event: SyntheticEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    goBackTo(`/series/${encodeURIComponent(tvdb)}`);
  };

  return (
    <>
      <div className="navrow">
        <a className="back" href={seriesHref} onClick={handleBack}>
          <Icon name="back" />
          Series
        </a>
      </div>
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Episode {episodeId}
        </h1>
      </div>
      <div className="group">
        <div className="cell">
          <div>
            <div className="t">Episode details</div>
            <div className="s">Series #{tvdb} · Episode #{episodeId}</div>
          </div>
          <a className="btn sm" href={seriesHref} onClick={handleBack}>
            Back to Series
          </a>
        </div>
      </div>
    </>
  );
}
