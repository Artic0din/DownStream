import type { SessionSetupInfo } from '../../api/index';
import { Wordmark } from '../../ui/Wordmark';

export interface SignInScreenProps {
  note?: string | null;
  configError?: boolean;
  expired?: boolean;
}

export function SignInScreen({ note }: SignInScreenProps) {
  return (
    <div className="scroll">
      <main className="auth" id="main">
        <div className="col">
          <h1 id="view-h">
            <Wordmark />
          </h1>
          {note ? <p>{note}</p> : null}
        </div>
      </main>
    </div>
  );
}

export interface SetupWizardScreenProps {
  setup?: SessionSetupInfo | null;
  onComplete: () => void;
}

export function SetupWizardScreen({ setup, onComplete }: SetupWizardScreenProps) {
  return (
    <div className="scroll">
      <main className="auth" id="main">
        <div className="col">
          <Wordmark />
          <h1 id="view-h">Set Up DownStream</h1>
          {setup ? <p>{setup.timezone}</p> : null}
          <button className="btn primary block lg" type="button" onClick={onComplete}>
            Continue
          </button>
        </div>
      </main>
    </div>
  );
}
