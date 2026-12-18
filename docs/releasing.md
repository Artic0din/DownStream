# Releasing

Every merge to `main` that people using DownStream would notice becomes a release by itself. You don't start it.

## What happens after a merge

The [Release workflow](../.github/workflows/release.yml) does this:

1. It picks the next version from the pull requests merged since the last release. If none calls for one, it stops.
2. It waits for CircleCI to pass on the merge.
3. It writes the version and the release notes to the files, commits them to `main` and tags the commit `vX.Y.Z`.
4. It waits for CircleCI to run every test on the tag and publish `ghcr.io/threadalus/downstream:X.Y.Z`.
5. It publishes the GitHub Release.

Releases run one at a time. Merges that land during one go out together in the next.

## How the version is picked

| Pull request title | Next version after 2.3.4 |
| --- | --- |
| Any type with `!`, such as `feat!:` or `fix(web)!:` | 3.0.0 |
| `feat:` | 2.4.0 |
| `fix:`, `perf:`, `revert:` or `Revert "…"` | 2.3.5 |
| Anything else, such as `docs:`, `ci:` or `test:` | No release |

The largest change wins. A pull request whose release notes say `None` doesn't call for a release, unless it is breaking.

## Where the notes come from

Each pull request's `## Release Notes` section goes into the GitHub Release and into `CHANGELOG.md`, which the app shows as What's New.

```markdown
## Release Notes

### Added

- Added a search box to Downloads.

### Fixed

- Fixed the queue disappearing after a restart.
```

- The headings are `### Added`, `### Changed`, `### Fixed`, `### Security` and `### Removed`.
  Text under no heading, or another one, goes where the title's type puts it: `feat` in Added, `fix` in Fixed, anything else in Changed.
- A single `Release note:` line works too.
- Without either, the title is used.
- An entry someone wrote under `[Unreleased]` in `CHANGELOG.md` is kept, and that pull request's own notes are left out.

To see the notes for a version, run `python3 tools/ci/release.py notes X.Y.Z`.

## Choose the version yourself

Set the version in a pull request: change it in every file that `STAMPS` lists in [`tools/ci/release.py`](../tools/ci/release.py), and move `[Unreleased]` to a section for it in `CHANGELOG.md`.
When it merges, the workflow sees a version without a tag and releases it as it is.

## When a release stops

| Stopped at | Do this |
| --- | --- |
| Waiting for CircleCI on the merge | Fix `main`. The next merge releases both. If the failure was a fluke, rerun the job in CircleCI, then choose **Re-run failed jobs** in GitHub. |
| Pushing the commit and tag | Check the deploy key below, then choose **Re-run failed jobs**. |
| Waiting for the image | The tag exists without a release. Rerun the failed job in CircleCI, then choose **Re-run failed jobs** in GitHub. If the code is at fault, fix it: the next merge releases a newer version. |

You can also run the workflow by hand from **Actions › Release**. It releases nothing if there is nothing new.

## The deploy key

The workflow pushes with `RELEASE_DEPLOY_KEY`, a write deploy key stored in the `release` environment, which only `main` can use.
GitHub credits a push with a deploy key to the person who added it. A bot's push would risk CircleCI refusing the token that publishes the image.

To replace it:

```sh
ssh-keygen -t ed25519 -N "" -C "DownStream release" -f release-key
gh repo deploy-key add release-key.pub --allow-write --title "Release push"
gh secret set RELEASE_DEPLOY_KEY --env release < release-key
rm release-key release-key.pub
```

Then delete the old key under **Settings › Deploy keys**.
GitHub also removes a key added this way if you sign the GitHub CLI out of your account, so replace it then too.
