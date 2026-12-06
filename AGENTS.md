# AGENTS.md

Repository rules for `Artic0din/Unshacklarr` (shipped as DownStream). Global rules stay in the workspace `AGENTS.md`.

## Branches

- Beta UI work (screens, shell, the play D wordmark) targets `feat/beta-ui-rebuild`, not `main`. The approved design and the rules of a UI build live in `docs/design/beta-ui/README.md` on that branch.
- Everything else targets `main`.

## Names

The Python package and module are `unshacklarr`; the command, image and product name are `downstream`. Both commands and both image names stay, for installs from before the rename.

## Checks

- `uvx ruff@0.17.6 check --select F,RUF100 .`
- `uvx ruff@0.17.6 format --check .`
- `TZ=Europe/Paris uv run --group test pytest -q`
- CI is defined twice, in `.github/workflows/` and `.forgejo/workflows/`. A change to one gets the matching change in the other.

## Changelog

Add every user-visible change to `CHANGELOG.md` under `## [Unreleased]`. The file ships inside the app as its What's new page, so write entries for the person running it.

## Agent skills

### Issue tracker

Issues live in GitHub Issues on Artic0din/Unshacklarr (the fork, not upstream OwnzZzZ). See `docs/agents/issue-tracker.md`.

### Triage labels

Default five labels: needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: root `GLOSSARY.md` + `docs/adr/`, created lazily. See `docs/agents/domain.md`.
