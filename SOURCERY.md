# Review notes

- The decisions in `docs/adr/` are settled.
  Report code that contradicts one. Don't suggest changing the decision.
- A verified copy from a service that answered is offered at once, even when a service with higher priority failed (ADR 0001).
  Don't ask for a complete search first.
- DownStream connects to one Sonarr and one Radarr (ADR 0003).
  Don't report missing support for a second one.
- The web app has no first-load size budget (ADR 0007).
  Don't report the number of bytes a screen adds.
- React escapes the text it renders, and `tests/web/test_dom_xss_guard.py` fails on raw HTML in `frontend/src`.
  Don't ask for escaping in JSX.
- Text from an exception or another server goes through `no_credentials()` before a person sees it.
  Report any that doesn't. `docs/error-messages.md` has the rules.
- A line marked `shortcut:` names a limit kept on purpose.
  Don't report that limit.
- Report a test that can pass while the behaviour it names is broken.
  Don't ask for more cases of behaviour another test already covers.
- The release writes `CHANGELOG.md` and the version from the pull request.
  Don't ask a pull request to update them.
