import { useNavigate } from '@tanstack/react-router';
import { SeriesMatchPanel } from './SeriesMatchPanel';
import type { AppStateData, SeriesConfigEntry, SeriesEpisode, SeriesItem } from './types';

export interface SeriesSetupViewProps {
  state: AppStateData;
  series: SeriesItem;
  config: SeriesConfigEntry | undefined;
  episodes?: readonly SeriesEpisode[] | null;
  onSavedForRecheck: (tvdbId: number) => void;
  onConfigUpdated?: () => void;
  onClose?: () => void;
}

export function SeriesSetupView({
  state,
  series,
  config,
  episodes = null,
  onSavedForRecheck,
  onConfigUpdated,
  onClose,
}: SeriesSetupViewProps) {
  const navigate = useNavigate();

  const handleClose = () => {
    if (onClose) {
      onClose();
      return;
    }
    void navigate({
      to: '/series/$tvdb',
      params: { tvdb: String(series.tvdbId) },
      replace: true,
    });
  };

  return (
    <SeriesMatchPanel
      open
      state={state}
      series={series}
      config={config}
      episodes={episodes}
      onClose={handleClose}
      onSavedForRecheck={onSavedForRecheck}
      onConfigUpdated={() => {
        onConfigUpdated?.();
      }}
    />
  );
}
