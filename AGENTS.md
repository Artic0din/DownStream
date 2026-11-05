# Repository instructions

## Local Unshackle documentation

The ignored local mirror of the official documentation lives at `reference/unshackle-docs/pages/`.
The complete Firecrawl response is `reference/unshackle-docs/crawl.json`.

Before implementing or reviewing provider code:

1. Read `dev/creating-a-service/index.md`, `dev/service-architecture/index.md`, and the relevant API or configuration pages from the local mirror.
2. Check the service folder and class names, imported symbols, required hooks, configuration, and title, track, chapter, and DRM contracts against the pinned Unshackle version.
3. Record the documentation pages checked and the local snapshot date or crawl job in the pull request evidence.
4. Refresh the mirror from `https://docs.unshackle.dev` before continuing if it is missing or older than the Unshackle version being targeted.

Do not treat documentation review as runtime proof.
Focused synthetic tests and separately reported live-provider evidence are still required.

## Scope discipline

Apply YAGNI: implement only behaviour required by the current provider issue and verified operating needs.
Do not add speculative abstractions, configuration, compatibility layers, or extension points; add them only when a concrete second use case requires them.
