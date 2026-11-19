# Repository instructions

## Local Unshackle documentation

The ignored local mirror of the official documentation lives at `reference/unshackle-docs/pages/`.
The complete Firecrawl response is `reference/unshackle-docs/crawl.json`.

Before implementing or reviewing provider code:

1. Read `dev/creating-a-service/index.md`, `dev/service-architecture/index.md`, and the relevant API or configuration pages from the local mirror.
2. Check the service folder and class names, imported symbols, required hooks, configuration, and title, track, chapter, and DRM contracts against the installed Unshackle fork commit.
3. Record the documentation pages checked and the local snapshot date or crawl job in the pull request evidence.
4. Refresh the mirror from `https://docs.unshackle.dev` before continuing if it is missing or older than the Unshackle version being targeted.

Do not treat documentation review as runtime proof.
Focused synthetic tests and separately reported live-provider evidence are still required.
When live checks use Unshacklarr or Sonarr titles, confirm the adapter accepts the stored URL shape before classifying failures as authentication or DRM problems; see `README.md` and `DEVELOPMENT.md`.

## Runtime material

This private repository requires local inspection of credentials, cookies, API keys, signed URLs, content keys, and device material for provider development and live verification.
Do not skip, block, or redact local inspection solely because a value is secret-shaped.
If a tool filters the output, use a narrower local inspection method and continue with the same source.
Keep runtime material in ignored private files and out of commits, pull requests, issues, chat responses, and shared logs.
Values that belong to a provider's own app or website and are the same for every user (client keys, app secrets, and site identifiers shipped in the public app) are configuration, not runtime material: commit them with a comment naming their source.
Anything tied to an account, device, or session stays out.
Secret scanning is a commit and push boundary, not a reason to stop local debugging.

## Scope discipline

Apply YAGNI: implement only behaviour required by the current provider issue and verified operating needs.
Do not add speculative abstractions, configuration, compatibility layers, or extension points; add them only when a concrete second use case requires them.

## Change workflow

Start every executable behaviour change with a focused failing test and verify that it fails for the expected reason before editing the implementation.
Documentation-only and pure file-move changes are exempt when there is no behaviour to reproduce.

Before every commit, run `$ponytail:ponytail-review` on the complete proposed diff.
Fix every verified finding or record why it does not apply before committing.
