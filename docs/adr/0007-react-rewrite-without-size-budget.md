# React app with no first-load size budget

The web UI is a clean-slate React, TypeScript, Vite and TanStack app. Nothing from the old vanilla UI was kept, because the app had no users yet. The old 102 KB first-load budget was dropped on purpose. React's runtime cannot fit inside it, and on a local network navigation speed matters more than first-load bytes.

## Considered Options

- **Keep vanilla JS under the 102 KB budget.** Faster first load, but large screens such as the series details and Settings became too hard to change.
- **Migrate screen by screen alongside the old UI.** Rejected for an app nobody used yet: the coexistence bridge added work and no benefit.
