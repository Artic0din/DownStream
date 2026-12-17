export interface ServicesScreenProps {
  signin?: string;
  returnTo?: string;
}

export function ServicesScreen({ signin }: ServicesScreenProps) {
  return (
    <div className="titlebar">
      <h1 className="large" id="view-h">
        Services{signin ? ` (${signin})` : ''}
      </h1>
    </div>
  );
}
