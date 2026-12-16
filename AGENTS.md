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

With the hook installed, `git push` runs the full suite automatically unless you only delete refs. Push from a clean checkout with every branch and tag you push pointing to `HEAD`. Leave the worktree untouched until the push finishes. To run the suite directly, use `python3 tools/ci/check_local.py`.

## Agent skills

- GitHub Issues and Wayfinder — `docs/agents/issue-tracker.md`
- Triage labels — `docs/agents/triage-labels.md`
- Domain terms and decisions — `docs/agents/domain.md`
