# Repository instructions

## Where to read

- Changing one adapter: read its `<TAG>/README.md` first.
- Changing a root module, or a rule shared by adapters: read [ARCHITECTURE.md](ARCHITECTURE.md).
- Adding or porting an adapter: follow [docs/writing-a-service.md](docs/writing-a-service.md).

A change that makes a statement in one of these documents false updates that document in the same pull request.

## Local Unshackle documentation

`reference/unshackle-docs/` is an ignored local mirror of `https://docs.unshackle.dev`; its `SNAPSHOT.md` records the crawl date and Firecrawl job.

Before implementing or reviewing provider code:

1. If the mirror is missing or older than the targeted Unshackle version, refresh it and its `SNAPSHOT.md` from `https://docs.unshackle.dev`.
2. Read `pages/dev/creating-a-service/index.md`, `pages/dev/service-architecture/index.md`, and the relevant API or configuration pages.
3. Check the service folder and class names, imported symbols, required hooks, configuration, and title, track, chapter, and DRM contracts against the installed Unshackle fork commit.
4. Record the pages checked and the snapshot date or crawl job in the pull request evidence.

Documentation review is design evidence; runtime proof comes from focused synthetic tests and separately reported live-provider evidence.

Unshacklarr and Sonarr often store show or series URLs.
Before classifying a live failure on one of their titles as authentication or DRM, confirm the adapter accepts that URL shape; a rejected shape is a title-acceptance gap (see `DEVELOPMENT.md`).

## Runtime material

Provider development and live verification in this private repository require local inspection of credentials, cookies, API keys, signed URLs, content keys, and device material.
Inspect secret-shaped values locally like any other value; if a tool filters the output, switch to a narrower local inspection of the same source and continue.
Secret scanning is the commit and push boundary: runtime material stays in ignored private files and out of commits, pull requests, issues, chat responses, and shared logs.
Values a provider's public app or website ships identically to every user (client keys, app secrets, site identifiers) are configuration: commit them with a comment naming their source.
Anything tied to an account, device, or session is runtime material.

## Change workflow

YAGNI: implement only the behaviour the current provider issue and verified operating needs require; add an abstraction, configuration, compatibility layer, or extension point only for a concrete second use case.

Before extending a provider adapter, read the [project non-goals](NON_GOALS.md).

Start every executable behaviour change with a focused failing test, and confirm it fails for the expected reason before editing the implementation.
Documentation-only and pure file-move changes are exempt only when they leave no behaviour to reproduce; a move that changes imports, resource paths, or service discovery needs the failing test.

Before every commit, run the `ponytail:ponytail-review` skill on the complete proposed diff; fix every verified finding or record why it does not apply.
