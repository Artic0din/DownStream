# DownStream

Feature, UI or behaviour change: read `docs/adr/` first. Those decisions are settled; code that contradicts one is a bug.

Netflix TV pairing, PlayReady SL3000 licensing, Apple TV+ QR pairing, Netflix playback-stop events, or Stan UHD profiles: read `docs/services/IMPOSSIBLE.md` before changing those adapters.

Stan Android TV service discovery or device-pairing QR: read `docs/reference/stan-androidtv-contract.md` before changing the Stan adapter.

Any text a failure shows: follow `docs/error-messages.md`.

Opening a pull request: follow `CONTRIBUTING.md`. The release writes `CHANGELOG.md` and the version from the pull request's title and `## Release Notes`, so leave both alone. Before changing `.github/workflows/release.yml` or `tools/ci/release.py`, read `docs/releasing.md`.

## Local checks

Use this hook only in trusted clones. It runs code from the checkout with your local file permissions. Review unfamiliar changes in an isolated environment before pushing them.

Install the hook once per clone from the repository root. If you already use a pre-push hook or a custom `core.hooksPath`, integrate `tools/ci/pre-push` there and pass it Git's original input.

```sh
hook=$(git rev-parse --git-path hooks/pre-push) &&
  mkdir -p "$(dirname "$hook")" &&
  cp -n tools/ci/pre-push "$hook"
```

`cp -n` leaves an existing copy unchanged, and every worktree of that clone shares the installed hook. `python3 tools/ci/check_local.py` warns when that copy differs from `tools/ci/pre-push`. It does not execute or replace the installed hook.

If the warning appears, compare the files first. Refresh only when the installed file is still a DownStream copy of `tools/ci/pre-push`:

```sh
hook=$(git rev-parse --git-path hooks/pre-push) &&
  diff -u "$hook" tools/ci/pre-push
```

```sh
hook=$(git rev-parse --git-path hooks/pre-push) &&
  cp tools/ci/pre-push "$hook" &&
  chmod +x "$hook"
```

Leave a customized hook in place and fold in the current `tools/ci/pre-push` yourself.

Push from a clean checkout with every outgoing branch and tag pointing to `HEAD`. Leave it untouched until the push finishes. Deleting refs alone skips checks.

The hook lints the files changed since the previous remote tip: Ruff, Bandit, mypy for the downloader, the frontend typecheck and ESLint. For a new branch, it compares with the common ancestor of the main or integration branch. Tests run in CI, not before a push.

Each PR runs every Python unit test and the browser tests for the screens it changes. Run `python3 tools/ci/check_local.py --list` to preview those browser tests; `--base <commit>` sets the comparison point. Pushes to main publish the image without re-running tests. CircleCI (`.circleci/config.yml`) runs the full Chromium suite on release tags. Keep pre-publish security and image checks enabled. `docs/ci-checks.md` lists every check and the settings kept outside Git.

## Agent skills

- GitHub Issues and Wayfinder — `docs/agents/issue-tracker.md`
- Triage labels — `docs/agents/triage-labels.md`
- Domain terms and decisions — `docs/agents/domain.md`
