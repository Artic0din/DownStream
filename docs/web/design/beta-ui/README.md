# Beta UI design source

The approved design of the beta web UI (#105), direction B, "Shelf".
Where this design and an issue differ, the design wins.

- Core screens: approved as Shelf v6 on 2026-12-05, recorded in the body of #105.
- Thirteen brought-back screens: approved on 2026-12-06, recorded in
  [this comment on #105](https://github.com/threadalus/DownStream/issues/105#issuecomment-7512065626).
- Settings index, secondary navigation and wording: #196 supersedes Shelf v6 where they differ.
  `#/settings` is an index of five places, each its own screen: Connections, Downloads, Automation, Maintenance and Account & Security.
  The sidebar and a phone list the same places inside Downloads and Services.
  The labels in `src/` follow #196; the drawn Settings screen there is still the single form it replaced.

## Build the prototype

Run [build-added.py](build-added.py) with Python 3.
Open `prototype.html` beside the script to interact with the screens.
Use `added-board.html` and `shelf-v6.html` to review individual states.

## What is not here

This repository is public, so nothing owned by someone else is kept in it.
- Series artwork: the pages draw their no-artwork fallbacks.
- Series and episode synopses: emptied in `meta-gen.js`.
- The reference screenshots of every state, which show that artwork.
- The Roboto font files: the pages fall back to the system font.

The full copy, with artwork and a screenshot of every state at each width in light and dark,
is `claude/beta-ui-directions/added-v6/` under the scratch folder of the owner's main machine.
Never copy a file from it into this repository and never attach one to an issue or a pull request.

## Rules of a build

- New and migrated screens live in `frontend/src/` using React 19, strict TypeScript, Vite, TanStack Router, and TanStack Query, with screen-scoped CSS (CSS Modules or route-wrapper scoping). Unmigrated vanilla screens remain under `downstream/web/static/js/<name>.js` (`render(root, params)` returning a cleanup function) and `downstream/web/static/css/<name>.css` until migrated.
- Use shared UI primitives and design tokens consistently. Where a shared piece lacks something, extend it in the smallest way without breaking existing callers.
- Match the design: layout, spacing, type, colour, motion, wording and every state.
  Markup and CSS may be ported from `src/`; its fake data layer is not the app's.
- Nothing on screen may depend on something the backend does not provide.
  Check each route and field against `downstream/web/web.py` and `downstream/web/sync.py`. Where the design shows what the server cannot give, leave it out and say so.
- A message from the server is shown exactly as the server writes it.
- An answer that comes back after its screen was left draws nothing and says nothing.
- Every async action has its loading, error and empty state, as the design draws them.
- English only. No emojis, helper text, taglines or secondary labels beyond what the design shows.
- Works at 390 and 1280 px, light and dark, by keyboard and by screen reader, with reduced motion honoured.
- Dates and times are local, never derived from UTC. The only time zone built for is Australia/Melbourne.
- Frontend dependencies live in `frontend/package.json` with pinned versions and a locked `frontend/pnpm-lock.yaml`; avoid unnecessary runtime dependencies.
- Screens load lazily on demand; report decoded and compressed production asset sizes informatively (source-line budgets and first-load byte caps are retired).
- Each screen has a browser test at both widths and an API test against the fakes in `tests/web/beta`.
  Compare a screenshot of each state with the design before opening the pull request, and keep screenshots out of the repository.
