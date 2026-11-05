## Summary

What provider behaviour was missing or broken, and what does this change do?

Fixes #NNN
<!-- Use Refs #NNN when this pull request does not complete the issue. -->

## Source and licence

List every imported or consulted implementation and its licence.
Explain the provenance decision and retained attribution, or state that the implementation is fresh.

## Documentation checked

List the relevant pages from `reference/unshackle-docs/pages/` and the pinned Unshackle version.

## Validation

- Static/import checks:
- Focused synthetic tests:
- Live catalogue and track checks:
- Licence, completed-download, and playback checks:
- Checks not run:

Keep each evidence boundary explicit.
Do not present static, mocked, manifest-only, or partial-download evidence as complete live-provider acceptance.

## Risks

Compatibility, authentication, geofence, DRM, subtitle, security, or operational risks, or "None identified".

## Release note

One past-tense, user-facing sentence.

## Checklist

- [ ] The service folder, class, and Click command tags match.
- [ ] Source licence and provenance are verified.
- [ ] Account, device, key, signed-URL, and private-media material remains outside Git.
- [ ] Focused tests cover the changed behaviour and external boundaries.
- [ ] `CHANGELOG.md` is updated under `[Unreleased]`.
- [ ] The complete diff was reviewed and relevant checks passed.

## ELI5

Explain the change in one or two plain sentences.
