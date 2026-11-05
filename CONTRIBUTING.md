# Contributing

This private repository contains provider services for Unshackle 6.
Keep each change limited to one service or one repository-wide maintenance concern.

## Before implementation

1. Use the provider's tracking issue and confirm nobody else is implementing it.
2. Read the relevant pages in `reference/unshackle-docs/pages/`, starting with `dev/creating-a-service/index.md` and `dev/service-architecture/index.md`.
3. Verify every candidate source's licence and provenance.
4. Treat archived, unlicensed, or provenance-conflicted code as behaviour evidence only.

## Service contract

- Put each service in `<TAG>/__init__.py` and define `class <TAG>`.
- Keep the Click command name, folder name, class name, and documented tag aligned.
- Implement `get_titles`, `get_tracks`, and `get_chapters`.
- Use relative imports for service-local modules.
- Put shared defaults in `<TAG>/config.yaml`; keep account and device material in the user's private Unshackle configuration.
- Send provider requests through `self.session` unless a documented contract requires an explicitly proxy-exempt session.
- Return accurate title and track objects; leave selection, downloading, decryption, and muxing to the Unshackle core.

## Security and source policy

Never commit credentials, cookies, API keys, signed URLs, content keys, CDM or device material, downloaded media, or private runtime configuration.
Do not assume public code is reusable without an explicit compatible licence.
Preserve required attribution and third-party notices for imported code.

## Validation

Each provider change must include focused synthetic tests for its public behaviour and external boundaries.
Check imports, constructors, hooks, configuration, and service discovery against the pinned Unshackle version and the local documentation snapshot.
Report static, synthetic, live catalogue, track, licence, completed-download, and playback evidence separately.
A successful import, authentication response, or manifest response is not complete live-provider acceptance.

Before committing, run the relevant tests and `gitleaks git --staged --redact`.
Before pushing, run Gitleaks over the exact outgoing range.

## Pull requests

- Use an issue-backed feature branch such as `feat/17-stan`.
- Use a conventional commit and pull request title.
- Update `CHANGELOG.md` under `[Unreleased]`.
- Link the provider issue with `Fixes #<number>` only when the pull request completes it; otherwise use `Refs #<number>`.
- State the source and licence decision, documentation pages checked, validation performed, and remaining live-provider limits.
- End the pull request body with a short ELI5 section.
