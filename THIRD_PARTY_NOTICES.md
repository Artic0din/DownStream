# Third-Party Notices & Modification Notice

DownStream is licensed under the **GNU General Public License v3.0 only** (`GPL-3.0-only`). See [LICENSE](LICENSE) for the full licence text.

## Prominent Notice of Modification (GPL-3.0 §5(a))

On **2026-12-07**, Ryan Foyle (`Artic0din`) created **DownStream** as a hard-fork consolidation combining the full Git commit histories of three repositories into a single repository and application:

1. **`unshackle/`** — imported from `Artic0din/unshackle` (`dev` at `af2002433caf802dd0d289809395265736650b52`), originally forked from `unshackle-dl/unshackle` (licensed under `GPL-3.0-only`). All upstream copyright notices, changelogs (`CHANGELOG.md`, `OLD-CHANGELOG.md`), and licence headers are preserved intact.
2. **`unshacklarr/`** — imported from `Artic0din/Unshacklarr` (`main` at `65ec65ee2fd96f528cb031dc8283e79343c164c8`), originally forked from `OwnzZzZ/Unshacklarr` (licensed under `GPL-3.0-only`). All upstream copyright notices, changelogs, and licence headers are preserved intact.
3. **`molt/`** — imported from `Artic0din/Molt` (`main` at `10238d6ffff7cda27710b75c4a736d896e01f3ea`). All 374 commits on `main` were authored solely by Ryan Foyle (`Artic0din` / `ArticOdin`) and are hereby licensed under `GPL-3.0-only` as part of DownStream.

Subsequent phases unify these trees into the single `downstream` Python package and `aiohttp` server (`#55`–`#59`).

## Service artwork

The icons in `downstream/web/static/services/` come from the services' Australian App Store listings.
They identify the available streaming services. Each service retains its own trademarks and artwork.

## Additional Third-Party Licences

### agent-scripts (MIT)

Issue/PR workflow conventions and triage templates adapted from `Artic0din/agent-scripts` are used under the MIT License:

```text
MIT License

Copyright (c) 2026 Peter Steinberger
Copyright (c) 2026 Ryan Foyle

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## BoardUI

The download journeys adapt BoardUI's Button, SettingsCard, SettingsRow, SegmentedControl,
Select and ProgressTrack registry components and theme for locally scoped CSS.
Source [BoardUI](https://www.boardui.com/).
