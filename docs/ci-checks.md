# CI checks

[CircleCI](https://app.circleci.com/pipelines/circleci/9LLaSr9J5M7kVFoeQ1Ma6a/8MwhN1XPkaGpa1ChmNvXjx) runs every test and publishes every image, from [`.circleci/config.yml`](../.circleci/config.yml).
GitHub Actions runs only the [Release](releasing.md) workflow.

## What runs when

| Job | Pull request | `main` | `v*` tag |
| --- | --- | --- | --- |
| `lint-and-security` | Yes, with the browser tests for the screens it changes | Yes, with the route and backup secret tests | Yes, with the route and backup secret tests |
| `test-unit` | Yes | No | Yes |
| `test-playwright` (every browser test) | No | No | Yes |
| `docker-build-and-smoke` | When the image changes | No | No |
| `docker-publish` | No | Publishes `sha-<commit>`, and `latest` unless it is already at a newer commit | Publishes the version and `sha-<commit>` |

A job with nothing to do stops early and counts as passed, so a green check doesn't mean that its tests ran.

`lint-and-security` runs the frontend checks, Ruff, mypy, Bandit, Gitleaks and a search for names DownStream no longer uses.
It also builds and checks the wheel, on a pull request only when the wheel changes.

`python3 tools/ci/check_local.py --list` prints the browser tests that your branch will run.

## Checks on a pull request

| Check | From |
| --- | --- |
| `ci/circleci: <job>` | One for each CircleCI job |
| `ci - <id>` | The CircleCI workflow as a whole |
| `Kody Code Review` | A GitHub App that reviews the change |
| `Sourcery review` | A GitHub App that reviews the change, with [SOURCERY.md](../SOURCERY.md) |

## Settings outside Git

- **CircleCI:** the `downstream-ghcr` context holds `GHCR_TOKEN`, and only `docker-publish` reads it.
  CircleCI can refuse a context to a push from a bot, so the release pushes with a deploy key.
- **GitHub ruleset `main`:** changes need a pull request with every review thread resolved, and nobody can delete or force-push `main`.
  It doesn't require any check to pass before a merge.
  Deploy keys bypass it. Otherwise it would block the release commit.
- **GitHub environment `release`:** holds `RELEASE_DEPLOY_KEY`, and only `main` can use it.

## Rename a job

The Release workflow waits for `ci/circleci: docker-publish`.
If you rename that job, change [`release.yml`](../.github/workflows/release.yml) in the same pull request. `tests/web/test_release.py` fails if they differ.
