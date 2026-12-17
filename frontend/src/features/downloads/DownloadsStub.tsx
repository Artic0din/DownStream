export interface DownloadsScreenProps {
  view?: 'waiting';
  run?: string;
}

export function DownloadsScreen({ view, run }: DownloadsScreenProps) {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        Downloads
        {view ? ` (${view})` : ''}
        {run ? ` (${run})` : ''}
      </h1>
    </div>
  );
}
