# Contributing to DownStream

The most useful contribution is a clear, accurate [issue](https://github.com/threadalus/DownStream/issues/new/choose).
Open one before you start a pull request, so the change is agreed first. Small fixes to documentation don't need one.

Report security problems privately, as [SECURITY.md](SECURITY.md) explains.

## Write a useful issue

- Search first. If an issue already covers the problem, add what is new there.
- Keep it to one problem or proposal.
- Describe what you saw before any theory about the cause.
- Paste the exact error and log lines. Remove passwords, keys, cookies, licence keys and private addresses, and mark where you did.

## Set up

You need [uv](https://docs.astral.sh/uv/), Node.js 26.14 and pnpm 12.29.

```sh
uv sync --locked --python 3.13 --group dev --group test
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend run build
```

Install the pre-push hook from [AGENTS.md](AGENTS.md#local-checks). It lints the files you changed.
[The installation guide](docs/downloader/getting-started/installation.md) covers FFmpeg and the other tools a download needs.

Keep `downstream.yaml`, cookies, device files (`.wvd`, `.prd`), keys, logs and media out of Git.

## Make the change

- Read the decisions in [docs/adr](docs/adr) before you change a feature, a screen or how something behaves.
- Use the terms in [GLOSSARY.md](GLOSSARY.md).
- Follow [docs/error-messages.md](docs/error-messages.md) for any text a failure shows.
- Add a test that fails without your change.

Run the tests near your change while you work, then the checks for what you touched:

```sh
uv run pytest -c pyproject.toml -n auto --dist loadfile tests/web --ignore=tests/web/beta -m "not live and not slow and not process" -q
pnpm --dir frontend run check
```

CircleCI runs the rest on your pull request. [docs/ci-checks.md](docs/ci-checks.md) lists every check.

## Open the pull request

1. Give it a [Conventional Commit](https://www.conventionalcommits.org/en/v1.0.0/) title, such as `fix(web): keep the queue after a restart`.
   The title picks the next version. Add `!` before the colon for a breaking change.
2. Fill in the template. Its `## Release Notes` section is published as written, so write it for people who use DownStream.
   Write `None` if they won't notice the change.
3. Leave `CHANGELOG.md` and the version alone. [The release](docs/releasing.md) updates both.
4. Answer every review comment with a fix or a reason.

By contributing, you agree that your work is licensed under the [GNU General Public License v3.0 only](LICENSE).
Don't add AI attribution to commits, issues, pull requests or comments.
