# DownStream

## Product decisions

These are settled. Build to them without re-asking; code that contradicts one is a bug. Record each new product decision here in the PR that makes it.

Source selection, availability, ranking or upgrades: read [ADR 0001](docs/adr/0001-automatic-series-source-selection.md) first.

- Every eligible service competes for each episode and movie. A saved match identifies a listing; downloads stay open to all services.
- Service priority only breaks ties after quality, and after stream score when a streaming profile is set. It is global in Settings, with an optional per-series override.
- Learn availability and quality by probing the configured services directly.
- Movies search all configured services and show every match with its quality, for every movie.
- Replacing a file on disk always waits for approval.
- Every provider except the Australian catch-ups (ABC iview, SBS On Demand, 7plus, 9Now, 10 Play) must deliver at least 1080p. Treat lower output from them as a provider bug. Quality ladders and profiles still decide which copy to download.
- DownStream talks to exactly one Sonarr and one Radarr.

Interface:

- Build redesigned screens with [BoardUI](https://www.boardui.com/), matching the design Ryan approved in TasteLab.
- Languages, Statistics, Services and Devices live inside Settings. Notifications open from the bell.
- Show availability as service logos with each one's best quality.
- Show each quality attribute as its own pill, in plain names: H.264, Dolby Digital+, Atmos.
- A service copy that beats the file on disk gets an Upgrade button and appears under Upgrades.
- Movie language is one global setting. A movie's Search Again is an icon-only magnifying glass.
- Settings has Download Profiles, plus separate Movies and TV Shows recheck schedules with Force full and Force partial.
- Configuration is edited through form controls that write the YAML in the background.
- Artwork boxes take the shape of the image the service serves.
- Catch-up rows start collapsed.
- Accessibility features are optional.

Data:

- Library pages, posters and episode details come from DownStream's SQLite database and artwork cache, refreshed by background delta sync from Sonarr and Radarr.
- The React app has no first-load size budget.

## Service adapters

Netflix TV pairing, PlayReady SL3000 licensing, Apple TV+ QR pairing, Netflix playback-stop events, or Stan UHD profiles: read `docs/services/IMPOSSIBLE.md` before changing those adapters.

Stan Android TV service discovery or device-pairing QR: read `docs/reference/stan-androidtv-contract.md` before changing the Stan adapter.

## Local checks

Use this hook only in trusted clones. It runs code from the checkout with your local file permissions. Review unfamiliar changes in an isolated environment before pushing them.

Install the hook once per clone from the repository root. If you already use a pre-push hook or a custom `core.hooksPath`, integrate `tools/ci/pre-push` there and pass it Git's original input.

```sh
hook=$(git rev-parse --git-path hooks/pre-push) &&
  mkdir -p "$(dirname "$hook")" &&
  cp -n tools/ci/pre-push "$hook"
```

Push from a clean checkout with every outgoing branch and tag pointing to `HEAD`. Leave it untouched until the push finishes. Deleting refs alone skips checks.

The hook lints the files changed since the previous remote tip: Ruff, Bandit, mypy for the downloader, the frontend typecheck and ESLint. For a new branch, it compares with the common ancestor of the main or integration branch. Tests run in CI, not before a push.

Each PR runs every Python unit test and the browser tests for the screens it changes. Run `python3 tools/ci/check_local.py --list` to preview those browser tests; `--base <commit>` sets the comparison point. Pushes to main publish the image without re-running tests. CircleCI (`.circleci/config.yml`) runs the full Chromium suite on release tags. Keep pre-publish security and image checks enabled.

## Agent skills

- GitHub Issues and Wayfinder — `docs/agents/issue-tracker.md`
- Triage labels — `docs/agents/triage-labels.md`
- Domain terms and decisions — `docs/agents/domain.md`
