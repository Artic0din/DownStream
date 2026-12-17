export function SeriesScreen() {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        Series
      </h1>
    </div>
  );
}

export interface SeriesDetailScreenProps {
  tvdb: string;
  view?: 'episodes' | 'setup';
}

export function SeriesDetailScreen({ tvdb, view }: SeriesDetailScreenProps) {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        Series {tvdb}
        {view ? ` (${view})` : ''}
      </h1>
    </div>
  );
}
