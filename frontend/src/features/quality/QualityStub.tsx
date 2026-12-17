export interface QualityScreenProps {
  ladder?: string;
}

export function QualityScreen({ ladder }: QualityScreenProps) {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        Quality{ladder ? ` (${ladder})` : ''}
      </h1>
    </div>
  );
}

export interface ProfilesScreenProps {
  ladder?: string;
  preset?: string;
}

export function ProfilesScreen({ ladder, preset }: ProfilesScreenProps) {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        Download Profiles
        {ladder ? ` (${ladder})` : ''}
        {preset ? ` (${preset})` : ''}
      </h1>
    </div>
  );
}
