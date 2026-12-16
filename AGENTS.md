# DownStream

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

The hook tests changes since the previous remote tip. For a new branch, it uses the common ancestor with the main or integration branch. Earlier copies of the hook use the local remote-tracking refs. Refresh the copy after comparing it with `tools/ci/pre-push` to pick up the exact remote tip. Preserve any custom hook logic.

Run `python3 tools/ci/check_local.py --list` to preview the affected tests. Omit `--list` to run them. Use `--base <commit>` to choose a comparison point. The script compares committed files at `HEAD`. It groups tests by screen, adapter and Python module. Shared files can select a wider group. Keep these mappings current when adding features.

PRs use the same rules for the diff from the PR base to the merge result. Manual CI runs check the last commit. GitHub runs the full unit, process and Chromium suites nightly. Keep pre-publish security and image checks enabled.

## Agent skills

- GitHub Issues and Wayfinder — `docs/agents/issue-tracker.md`
- Triage labels — `docs/agents/triage-labels.md`
- Domain terms and decisions — `docs/agents/domain.md`
