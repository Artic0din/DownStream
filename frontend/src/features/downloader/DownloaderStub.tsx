export interface DownloaderScreenProps {
  view?: 'yaml';
}

export function DownloaderScreen({ view }: DownloaderScreenProps) {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        Downloader{view ? ` (${view})` : ''}
      </h1>
    </div>
  );
}
