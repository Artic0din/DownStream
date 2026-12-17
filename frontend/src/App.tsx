import { StrictMode } from 'react';
import { AppRuntimeProvider, SessionGate } from './app/index';
import { createAppQueryClient } from './query/client';
import { createAppRouter } from './router/index';

export { createAppQueryClient, createAppRouter };

export function App() {
  return (
    <StrictMode>
      <AppRuntimeProvider>
        <SessionGate createRouter={createAppRouter} />
      </AppRuntimeProvider>
    </StrictMode>
  );
}
