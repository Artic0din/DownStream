export type SettingsPart =
  | 'connections'
  | 'downloads'
  | 'automation'
  | 'availability'
  | 'maintenance'
  | 'account';

export interface SettingsScreenProps {
  part?: SettingsPart;
}

export function SettingsScreen({ part }: SettingsScreenProps) {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        Settings{part ? ` (${part})` : ''}
      </h1>
    </div>
  );
}
