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

- A screen is an ES module `downstream/web/static/js/<name>.js` that exports `render(root, params)` and returns a cleanup function.
  Its rules go in `downstream/web/static/css/<name>.css`, which the shell loads with it.
- Use the shared pieces in `app.js` and `app.css`.
  Where one lacks something, add to it in the smallest way and do not change what an export does.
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
- No new dependency and no vendored code.
- A screen loads on demand, so the first load does not grow by it.
  Add a file named by the issue number to `tests/web/beta/line_budget/`, holding the exact number of lines added, then what they are.
- Each screen has a browser test at both widths and an API test against the fakes in `tests/web/beta`.
  Compare a screenshot of each state with the design before opening the pull request, and keep screenshots out of the repository.
