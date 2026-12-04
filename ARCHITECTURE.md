# Architecture

Molt is a service directory for Unshackle 7, not an application.
Unshackle loads each provider folder as a service adapter and owns everything after track discovery.
This page explains how the pieces fit, where each concern lives, and which invariants the tests enforce.
For terms, see [GLOSSARY.md](GLOSSARY.md).
For the steps to add or port an adapter, see [docs/writing-a-service.md](docs/writing-a-service.md).

## Bird's-eye view

```mermaid
flowchart LR
    Sonarr --> DownStream["DownStream (Unshacklarr)"]
    DownStream -->|REST download job| Core["Unshackle core"]
    CLI["unshackle dl / search"] --> Core
    Core -->|loads TAG/__init__.py| Adapter["Molt service adapter"]
    Adapter -->|auth, catalogue, playback, licence| Provider["Provider APIs"]
    Core -->|selection, CDM, download, decrypt, mux| Output["Media file"]
```

The split of work is fixed by the Unshackle service contract:

| Owner | Responsibility |
| --- | --- |
| Adapter | Authentication, title resolution, track discovery through core manifest parsers, the licence transport in `get_*_license`, chapters, and search. |
| Unshackle core | Proxies and geofence, track selection, the CDM and key vaults, download, decryption, and muxing. |
| DownStream | Matching Sonarr's library to a service tag and title reference, starting download jobs, and importing results. |

An adapter returns accurate titles and tracks and leaves every selection decision to the core.
The upstream contract is in `reference/unshackle-docs/pages/dev/service-architecture/index.md`, an ignored local mirror described in [AGENTS.md](AGENTS.md).
Molt tests run against the `dev` branch of the `Artic0din/unshackle` fork, named in `pyproject.toml`.

## Lifecycle of one run

1. Unshackle finds `<TAG>/__init__.py` in the first configured service directory that defines the tag, and puts that directory on `sys.path`.
2. The Click command `cli` builds the `<TAG>` instance.
   `Service.__init__` merges `<TAG>/config.yaml` with the private `services.<TAG>` configuration into `self.config` and prepares `self.session`.
3. `authenticate(cookies, credential)` restores, renews, or creates a provider session.
   It publishes each step as an `AuthenticationObservation` through `observe_authentication`.
4. `get_titles()` turns the title reference into `Movies` or `Series`.
5. `get_tracks(title)` fetches the playback response and parses the manifest into `Tracks`.
6. The core picks tracks and calls the adapter's licence hook with a CDM challenge.
7. `get_chapters(title)` returns chapter markers, often empty.

`search()` follows the same path, except that an adapter with `ANONYMOUS_SEARCH = True` skips `authenticate`.

## Code map

| Path | Role |
| --- | --- |
| `<TAG>/` | One service adapter per provider. See the table below. |
| `session_files.py` | `SessionStore`: path validation, re-entrant cross-process locking, atomic `0600` writes, and in-memory fallback for Session files. Also `ensure_user_present`. |
| `provider_http.py` | `request` and `poll_request` with URL redaction, `classify_error`, `raise_if_outage`, `clone_session`, and the `ProviderRequestError` hierarchy. |
| `payloads.py` | Zero-I/O validation: `PayloadValidator`, strict HTTPS URLs, JWT claims and expiry, artwork fields, and `make_search_result`. |
| `retry_log_filter.py` | One process-wide logging filter that strips query strings from urllib3 retry logs. Every adapter imports it. |
| `conftest.py` | Shared fixtures: `StubHTTPAdapter`, `make_response`, `pairing_clock`, `provider_requests`, and outage assertions. |
| `tests/` | Contract tests that run against every adapter. See [Invariants the tests enforce](#invariants-the-tests-enforce). |
| `docs/adr/` | Architecture decisions. |
| `reference/` | `stan-androidtv-contract.md` is committed. `unshackle-docs/` is the ignored upstream mirror. |

The full contracts of the shared modules are in [DEVELOPMENT.md](DEVELOPMENT.md#modules-shared-between-services).

### Service adapters

Auth methods are each adapter's `AUTH_METHODS`, in priority order.

| Tag | Provider | Auth methods | Modules beyond `__init__.py` | Doc |
| --- | --- | --- | --- | --- |
| `AMZN` | Amazon Prime Video | pairing, cookies | `pairing.py` | [AMZN](AMZN/README.md) |
| `ATVP` | Apple TV+ | cookies | none | [ATVP](ATVP/README.md) |
| `AUBC` | ABC iview | pairing | `pairing.py` | [AUBC](AUBC/README.md) |
| `BINGE` | Binge | pairing | `pairing.py`, `lease.py` | [BINGE](BINGE/README.md) |
| `DSNP` | Disney+ | pairing, credentials | `auth.py`, `bootstrap.py`, `pairing.py`, `socks.py` | [DSNP](DSNP/README.md) |
| `HAYU` | Hayu | pairing, cookies | `pairing.py` | [HAYU](HAYU/README.md) |
| `HMAX` | HBO Max | pairing, cookies | `pairing.py` | [HMAX](HMAX/README.md) |
| `NF` | Netflix | cookies, credentials | `android.py`, `msl.py`, `playback.py` | [NF](NF/README.md) |
| `NINE` | 9Now | pairing | `pairing.py` | [NINE](NINE/README.md) |
| `PMTP` | Paramount+ | pairing, cookies | `catalogue.py`, `client.py`, `pairing.py` | [PMTP](PMTP/README.md) |
| `SBS` | SBS On Demand | pairing | `pairing.py` | [SBS](SBS/README.md) |
| `SEVEN` | 7plus | pairing, cookies | `pairing.py` | [SEVEN](SEVEN/README.md) |
| `STAN` | Stan | pairing, cookies | `auth.py`, `pairing.py`, `session.py` | [STAN](STAN/README.md) |
| `TEN` | 10 Play | pairing | `pairing.py` | [TEN](TEN/README.md) |

`tests/test_auth_contracts.py` holds the same inventory as `CONTRACTS` and fails when an adapter folder is added without an entry.
User-facing setup, CDM support, and verified quality per tag are in [README.md](README.md#services).

## Cross-cutting concerns

### Shared code stays provider-agnostic

Unshackle hot-reloads one service folder at a time, but a change to a root module reloads nothing and reaches every adapter at once.
Providers change their protocols often, so pairing rules, status-code meanings, leases, and response schemas stay inside each provider folder.
Root modules hold only invariants that do not depend on any provider: file safety, transport redaction, and payload validation.
The decision and its rejected alternatives are in [ADR 0001](docs/adr/0001-keep-volatile-provider-protocols-out-of-root-modules.md).
A shared module is one `<name>.py` file at the root, never a package, because the loader treats every `*/__init__.py` as a service.

### Sessions

A Session file is private, owner-only state outside the repository, named by the private `session_file` key.
Each adapter that reads `session_file` declares a class-level `SessionStore.from_config("<TAG>")`, and `tests/test_session_lock_wiring.py` enforces it.
Renewal and pairing run under `self._sessions.lock()`, which serializes concurrent jobs, so a job can install a token that another job just renewed instead of renewing it again.
`NF` (its Android session and title caches) and the `DSNP` bootstrap command open a store for an explicit path with `SessionStore.for_path`.
A failed write warns and the run continues with the renewed state held in memory.
[DEVELOPMENT.md](DEVELOPMENT.md#session-write-failures) lists which flows write strictly.

### Device pairing

Most adapters pair like a TV app: request a code, show it, and poll until the user approves on another device.
Each adapter keeps its own `DevicePairing` in `pairing.py`, because pending, denied, and expired responses differ per provider.
The code and URL reach the user only through `wait_for_approval`, which shows them on a transient channel and never logs them.
Before it requests a code, an adapter calls `ensure_user_present`, so a REST job with no user fails at once and asks the provider for nothing.

### Authentication observations

Adapters publish redacted lifecycle states, such as `SESSION_PRESENT`, `RENEWING`, `REPAIRING`, `FALLBACK`, and `AUTHENTICATED`, through `observe_authentication`.
DownStream shows them while a job runs.
The order of methods an adapter tries must match its `AUTH_METHODS` order.

### Errors carry meaning to the scheduler

DownStream decides whether to retry, rotate a proxy, or ask for a new sign-in by matching the error text.
Its `LOGIN` pattern in `unshacklarr/sync.py` matches words such as "session", "expired", "cookie", "token", and "401".
So an error message is an interface.

- `ProviderUnavailableError` means a retryable outage: `408`, `425`, `429`, `5xx`, a timeout, a dropped connection, or exhausted retries.
- `ProviderTransportError` means a proxy, TLS, or malformed-URL fault that must not be retried in a loop.
- A provider-local error, such as a refused session or denied pairing, names what the user must do.
- `ValueError` marks a payload that breaks the expected contract.

Messages never contain request URLs, because URLs carry signed tokens and pairing codes.
Outage text also avoids those sign-in words, so DownStream retries an outage instead of asking the user to pair again.
`ProxyError` stays visible in transport faults, because DownStream rotates the proxy when it sees it.

### Logs never hold runtime material

`retry_log_filter.py` removes query strings from urllib3 retry logs.
Approval codes go only through `wait_for_approval`.
Adapters log the shape of a response, such as a count or a status, never its secrets.

### Title references

Unshacklarr and Sonarr usually send a show or series page URL.
Each adapter's `TITLE_RE` or parser decides which shapes it accepts.
A rejected shape is a title-acceptance gap, not an authentication or DRM failure.

### Scope

[NON_GOALS.md](NON_GOALS.md) excludes sports, live TV, radio, podcasts, extras, kids profiles, and AV1, VP9, and Vorbis handling.

## Invariants the tests enforce

The root `tests/` folder parametrizes over every adapter, so a new adapter inherits these checks.

| Test file | Invariant |
| --- | --- |
| `test_auth_contracts.py` | Every adapter is in the inventory. Each constructs without a title, dispatches cookies and credentials correctly, searches without login when it claims to, and ships its public app keys. |
| `test_authentication_observations.py` | The published method order matches the real authentication priority. |
| `test_approval_transport.py` | Pairing codes travel only on the transient approval channel and never reach durable logs. |
| `test_provider_bridge_safety.py` | A Session Store lock ignores a request with no user but still stops a cancelled run. |
| `test_remote_session_observations.py` | Observations publish after login, and a request with no user asks the provider for no pairing code. |
| `test_session_lock_wiring.py` | Every adapter with a `session_file` declares a `SessionStore`, and a busy lock gives a retryable timeout that names the service. |
| `test_shared_module_loading.py` | A single-file root module loads under Unshackle's real `load_service`. |
| `test_provider_http.py`, `test_payloads.py`, `test_session_files.py`, `test_retry_log_filter.py` | The shared modules keep their contracts. |

## Evidence boundaries

A passing test suite proves synthetic behaviour only.
Live readiness is reported as separate steps, from title-URL acceptance through observed playback.
The steps are listed in [DEVELOPMENT.md](DEVELOPMENT.md#live-download-evidence).
