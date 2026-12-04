# Writing a service

This guide covers adding a provider adapter to Molt, or porting one from another project.
It adds Molt's rules on top of the Unshackle service contract and does not repeat that contract.

Read these first:

- `reference/unshackle-docs/pages/dev/creating-a-service/index.md` and `dev/service-architecture/index.md`: the upstream contract for `cli`, `authenticate`, `get_titles`, `get_tracks`, `get_chapters`, the licence hooks, and the title and track models. [AGENTS.md](../AGENTS.md) says how to refresh the mirror.
- [ARCHITECTURE.md](../ARCHITECTURE.md): how a run flows through Molt and which invariants the root tests enforce.
- `TEN/`: the smallest complete pairing adapter in Molt, with its [service doc](../TEN/README.md). Copy its shape, not its provider details.

## Before you start

1. Open or claim the provider's tracking issue.
2. Read [NON_GOALS.md](../NON_GOALS.md). Sports, live TV, extras, kids profiles, and AV1, VP9, and Vorbis handling are out of scope.
3. Choose the starting point under [Service provenance](../DEVELOPMENT.md#service-provenance). Prefer a maintained source or a fresh implementation over `Artic0din/unshackled`.
4. Capture the provider's real requests from its current app or website. Write down field names from live responses, not from a reference adapter.

## The hard rules

An adapter talks to the provider and returns data.
Everything else belongs to the core or to the user.

- The adapter never calls `print()` or `input()`. It reaches the user only through `wait_for_approval` and `request_input`, which work locally, in a remote session, and in a REST job.
- The adapter returns every track the provider will license. Selection by quality, codec, or language belongs to the core. Drop a track only when you know the provider withholds its key, as `HAYU` does for some 1080p tiers.
- The adapter never runs a CDM. Its licence hook sends the core's challenge and returns the provider's response.
- No runtime material reaches a log, an exception, a test fixture, or Git. Runtime material is anything tied to an account, device, or session, as defined in [AGENTS.md](../AGENTS.md#runtime-material).
- Protocol logic stays in the provider folder. Change a root module only for an invariant that holds for every provider ([ADR 0001](adr/0001-keep-volatile-provider-protocols-out-of-root-modules.md)).

## File layout

```text
<TAG>/
├── __init__.py   class <TAG>(Service): hooks, title and track mapping
├── config.yaml   public endpoints, app keys, and headers
├── pairing.py    DevicePairing, when the provider pairs like a TV app
├── README.md     the service doc for agents
└── tests/
```

Add another module only when `__init__.py` holds a second concern that changes on its own schedule, such as a playback lease (`BINGE/lease.py`) or a message protocol (`NF/msl.py`).
Import service modules relatively (`from .pairing import DevicePairing`).
Import root modules by their top-level name (`from session_files import SessionStore`).
The folder name, the class name, and the Click command `name=` must all equal the tag.

## Minimum adapter

```python
from __future__ import annotations

import re
from typing import Any

import click

from payloads import PayloadValidator
import retry_log_filter  # noqa: F401
from session_files import SessionStore

from unshackle.core.service import Service
from unshackle.core.titles import Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks

_PAYLOAD = PayloadValidator("XMPL")


class XMPL(Service):
    GEOFENCE = ("AU",)
    AUTH_METHODS = ("pairing",)
    ANONYMOUS_SEARCH = True
    TITLE_RE = re.compile(r"^https://(?:www\.)?example\.com\.au/shows/(?P<slug>[a-z0-9-]+)/?$")

    _sessions = SessionStore.from_config("XMPL")

    @staticmethod
    @click.command(name="XMPL", short_help="https://example.com.au")
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, **kwargs: Any) -> XMPL:
        return XMPL(ctx, **kwargs)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        super().__init__(ctx)

    def get_titles(self) -> Titles_T: ...
    def get_tracks(self, title: Title_T) -> Tracks: ...
    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()
```

`import retry_log_filter` installs the query-stripping log filter for any run that loads only this service.

## Title references

DownStream and Sonarr usually send a show or series page URL, not an episode URL.
Write `TITLE_RE`, or the parser, to accept the series page first and the episode or movie page second.
Raise `ValueError` that names the accepted shapes when a reference does not match.
Add a test for each shape the provider's own share links produce.

## Authentication

List methods in `AUTH_METHODS` in the order the adapter tries them.
`tests/test_authentication_observations.py` checks that order against the real code path.

### Publish each step

Call `observe_authentication` with an `AuthenticationObservation` at every state change: `READY`, `SESSION_PRESENT`, `RENEWING`, `REPAIRING`, `FALLBACK`, and `AUTHENTICATED`.
DownStream shows these states while a job waits, so the user can tell a renewal from a stuck pairing.

### Pair in two halves

Split `DevicePairing` at the seam between asking and waiting:

- `start()` requests the code once, and sets `code`, `approval_url`, `expires_in`, and `interval`.
- `poll()` asks once whether the user approved. It returns `None` while pending and the new session when approved, and it raises when the provider denies or expires the code.

The adapter then hands `poll` to the core:

```python
ensure_user_present(self._input_bridge)
pairing.start()
return self.wait_for_approval(
    f"Open {pairing.approval_url} and enter code {pairing.code}",
    pairing.poll,
    timeout=pairing.expires_in,
    interval=pairing.interval,
    url=pairing.approval_url,
    code=pairing.code,
    expires_at=pairing.expires_at,
)
```

A `DevicePairing` that loops internally leaves nothing for the core to show or cancel.
Call `ensure_user_present` before `start()`, so a REST job with no user fails before it asks the provider for a code.
Send polls through `provider_http.poll_request`, which returns `None` for `408`, `425`, and `429` so a throttled poll counts as pending.
The code and URL go only into `wait_for_approval`. Never pass them to `self.log`.

### Session files

Declare `_sessions = SessionStore.from_config("<TAG>")` when the adapter stores a paired session.
It reads the private `session_file` key.

- Read, renew, and write inside one `with self._sessions.lock():` block, so concurrent jobs see each other's renewals.
- Store expiry as an absolute time, and renew a margin before it.
- Keep the old session when renewal fails with `ProviderUnavailableError` and the session has not expired.
- `strict=True` raises the write error to the caller instead of warning. Use it when the caller handles that error itself, in one of two ways:
  - The flow must fail without a stored session, such as the `DSNP` bootstrap command, Stan's approved activation, or the Netflix Android cache.
  - The caller retries the write, then warns and continues with the in-memory session, as Binge's refresh does.

The write and failure rules are in [DEVELOPMENT.md](../DEVELOPMENT.md#session-write-failures).

### Cookies and credentials

Add `"cookies"` or `"credentials"` to `AUTH_METHODS` only when the adapter really uses them.
The base `authenticate` loads the cookie jar into `self.session`.
When cookies are a fallback after a rejected pairing, publish `FALLBACK` before you use them.

## HTTP

Send provider requests through `self.session`, so the core's proxy and retries apply.
Use `provider_http.request(..., service="<TAG>", operation="<what>", raise_on_outage=True)` where an outage must be classified.
It turns transient failures, including `429` and `5xx` responses, into `ProviderUnavailableError` and proxy, TLS, and URL faults into `ProviderTransportError`, with the URL removed.
Without `raise_on_outage=True`, it classifies only exceptions and returns `429` and `5xx` responses to the caller.

Two cases need a second session that still uses the run's proxy:

- A request that must not be retried, such as a licence POST that the provider counts. `self.session` retries `429` and `5xx`, so a retried POST can use up an extra licence. `PMTP` sends these through a single-attempt client. See [PMTP](../PMTP/README.md).
- A second client identity, such as a cookie-free TV client beside the web session. Build it with `provider_http.clone_session(self.session, headers=...)`, as `AMZN` does for its living-room traffic.

Keep bearer tokens on each request, not on `self.session.headers`, because the core reuses `self.session` to download segments from CDN hosts.

## Payloads

Treat every provider response as untrusted.
Create one `PayloadValidator("<TAG>")` per adapter and use it at the boundary: `object`, `list`, `string`, `integer`, `positive_int`, `https_url`, and `jwt_claims`.
Validate a manifest or licence URL from the provider with `https_url` or `parse_secure_url` before you request it.
HTTPS alone does not make a host trusted.
Before you attach a credential, pass the provider's own domains, such as `parse_secure_url(url, domains=("apple.com",))`.
Check every redirect hop the same way, requiring HTTPS and an allowed domain, and drop the credential when a hop fails. A same-host redirect to `http://` fails too. `ATVP` does this in `_guard_account_token`.
Past the boundary, trust the validated types.

## Tracks and DRM

- Parse manifests with the core parsers and pass the title's original language: `DASH.from_url(...).to_tracks(language=title.language)`.
- Read the requested ranges and codecs from `self.track_request` only to choose which manifests to request.
- Remove server-side ad segments with `track.OnSegmentFilter`, as `TEN` does for Google DAI.
- Implement `get_widevine_license` and, when the provider supports it, `get_playready_license`. Return the response content unchanged, unless the provider wraps the licence, and then unwrap only that layer.
- Choose Widevine or PlayReady from the CDM the core loaded, not from a setting.

## Errors

The error text is an interface: DownStream reads it to decide whether to retry, rotate the proxy, or ask for a new sign-in.

| Raise | When |
| --- | --- |
| `ProviderUnavailableError` | A retryable outage: `408`, `425`, `429`, `5xx`, a timeout, or a dropped connection. |
| `ProviderTransportError` | A proxy, TLS, or malformed-URL fault. |
| A provider-local error, such as `PairingDeniedError` | The provider refused the session or pairing. Name what the user must do. |
| `ValueError` | A response broke the expected shape, or a title reference did not match. |

- Never put a URL in an error message.
- Keep sign-in words such as "session", "expired", "cookie", and "token" out of outage text. DownStream reads them as a login failure.
- Raise from `None` (`raise ValueError(...) from None`) when the cause would carry the provider's raw text.

## Configuration

- `config.yaml` holds values the provider ships identically to every user: endpoints, client keys, app versions, and headers. Comment each key with its source.
- The private `services.<TAG>` configuration holds the user's `session_file`, credentials, and profile choices. Document those keys in the [README](../README.md#service-setup) setup section for the tag.
- Read optional `default_language` and `default_country` through `payloads.service_default`, which works on runtimes that predate them.

## Search

Implement `search()` when the provider has a catalogue search.
Build results with `payloads.make_search_result` and attach artwork the response already holds.
Set `ANONYMOUS_SEARCH = True` only when search needs no login and no state from `authenticate`.

## Tests

Start each behaviour with a failing synthetic test, as [AGENTS.md](../AGENTS.md#change-workflow) requires.

- Serve fake provider responses through `StubHTTPAdapter` and `make_response` from `conftest.py`, so requests go through a real `requests.Session`.
- Use the `pairing_clock` fixture for pairing expiry.
- Store response fixtures under `<TAG>/tests/fixtures/` with every runtime value replaced.
- Add the adapter to `CONTRACTS` in `tests/test_auth_contracts.py` and to `test_authentication_observations.py`. Add it to `test_approval_transport.py` when it pairs, and to `test_session_lock_wiring.py` when it reads the private `session_file` key through a class-level `_sessions`. A path-based cache, such as `NF`'s, stays out of that list. Read the lists in `test_remote_session_observations.py`, which also cover cookie-only adapters, and add it where its flow matches.
- Add it to `SEARCH_PAYLOADS` in `tests/test_auth_contracts.py` only when it sets `ANONYMOUS_SEARCH = True`.

Run the adapter's tests with `uv run --group test pytest <TAG>/tests`, then the whole suite.

## Documentation

1. Write `<TAG>/README.md` with the same sections as the existing service docs, such as [TEN](../TEN/README.md).
2. Add the adapter to the service table in [ARCHITECTURE.md](../ARCHITECTURE.md#service-adapters).
3. Add its rows to the authentication and availability tables and a setup section in [README.md](../README.md).
4. Add a line under `[Unreleased]` in [CHANGELOG.md](../CHANGELOG.md).

## Checklist

- [ ] Folder, class, Click `name=`, and tag match.
- [ ] `TITLE_RE` accepts the series page URL that Sonarr stores.
- [ ] `AUTH_METHODS` order matches the code path, and each state change publishes an observation.
- [ ] `DevicePairing.poll` asks once and returns `None` while pending.
- [ ] `ensure_user_present` runs before a pairing code is requested.
- [ ] Session reads, renewals, and writes happen inside `self._sessions.lock()`.
- [ ] Provider requests go through `self.session`, or through a session that keeps its proxy for no-retry licence POSTs or a second client identity. Outages raise `ProviderUnavailableError`.
- [ ] Credentials go only to the provider's own domains.
- [ ] Provider responses pass through `PayloadValidator` at the boundary.
- [ ] Tracks are unfiltered except for known unlicensable ones, carry the original language, and drop ad segments.
- [ ] Licence hooks return the provider's response without changes beyond unwrapping.
- [ ] No URL, code, token, or account value appears in logs, errors, fixtures, or Git.
- [ ] The adapter is in every root test inventory, and the full suite passes.
- [ ] `<TAG>/README.md`, `ARCHITECTURE.md`, `README.md`, and `CHANGELOG.md` are updated.
- [ ] Live evidence is reported step by step, as [DEVELOPMENT.md](../DEVELOPMENT.md#live-download-evidence) lists.
