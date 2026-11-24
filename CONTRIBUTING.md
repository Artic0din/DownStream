# Contributing

This private repository contains provider services for Unshackle 6.
Keep each change limited to one service or one repository-wide maintenance concern.

## Before implementation

1. Use the provider's tracking issue and confirm nobody else is implementing it.
2. Read the relevant pages in `reference/unshackle-docs/pages/`, starting with `dev/creating-a-service/index.md` and `dev/service-architecture/index.md`.

## Service contract

- Put each service in `<TAG>/__init__.py` and define `class <TAG>`.
- Keep the Click command name, folder name, class name, and documented tag aligned.
- Implement `get_titles`, `get_tracks`, and `get_chapters`.
- Use relative imports for service-local modules.
- Put shared defaults in `<TAG>/config.yaml`; keep account and device material in the user's private Unshackle configuration.
- Send provider requests through `self.session` unless a documented contract requires an explicitly proxy-exempt session.
- Return accurate title and track objects; leave selection, downloading, decryption, and muxing to the Unshackle core.

## Runtime material

Provider development and live verification may require access to credentials, cookies, API keys, signed URLs, content keys, CDM or device material, downloaded samples, and runtime configuration.
Inspect those values locally when they are needed; do not block or redact the inspection solely because a value is secret-shaped.
If a tool filters the output, use a narrower local inspection method against the same source rather than stopping the review.
Keep runtime material in ignored private files and out of commits, pull requests, issues, chat responses, and shared logs.
Values a provider ships in its public app or website and that are the same for every user (client keys, app secrets, site identifiers) are configuration: commit them with a comment naming their source.
Anything tied to an account, device, or session stays out.

## Validation

Each provider change must include focused synthetic tests for its public behaviour and external boundaries.
Check imports, constructors, hooks, configuration, and service discovery against the installed Unshackle fork commit and the local documentation snapshot.
Report static, synthetic, title-URL acceptance, live catalogue, track, licence, completed-download, and playback evidence separately.
A successful import, authentication response, or manifest response is not complete live-provider acceptance.
If Unshacklarr or Sonarr supplies a show/series page, say whether the adapter accepted that URL shape before classifying the failure as auth, DRM, or account state.

Before committing, run the relevant tests and `gitleaks git --staged --redact`.
Before pushing, run Gitleaks over the exact outgoing range.
Use Gitleaks as the commit and push boundary, not as a restriction on authorised local inspection.

## Pull requests

- Use an issue-backed feature branch such as `feat/17-stan`.
- Use a conventional commit and pull request title.
  The repository baseline check rejects non-conventional titles and commit messages, coding-tool attribution trailers and footers, and changes under forbidden paths such as `node_modules`.
- Update `CHANGELOG.md` under `[Unreleased]`.
- Link the provider issue with `Fixes #<number>` only when the pull request completes it; otherwise use `Refs #<number>`.
- State the documentation pages checked, validation performed, and remaining live-provider limits.
- End the pull request body with a short ELI5 section.
