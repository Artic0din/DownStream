export interface MoviesScreenProps {
  tmdb?: string;
}

export function MoviesScreen({ tmdb }: MoviesScreenProps) {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        {tmdb ? `Movie ${tmdb}` : 'Movies'}
      </h1>
    </div>
  );
}
