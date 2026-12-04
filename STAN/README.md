# STAN: Stan

Stan is an Australian subscription streaming service (`GEOFENCE = ("AU",)`, `ALIASES = ("stan",)`).
`STAN` resolves on-demand movies, episodic series, chapters, and authenticated search results (`Movies` and `Series`).
It authenticates with a paired Android TV session or browser cookies (`AUTH_METHODS = ("pairing", "cookies")`) and licenses MPEG-DASH streams with Widevine or PlayReady according to the loaded CDM.
User setup: [README](../README.md#stan).
Android TV protocol contract: [stan-androidtv-contract.md](../reference/stan-androidtv-contract.md).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `STAN` hooks, programme and chapter mapping, `_get_tracks_variant`, Widevine PSSH fixups (`_unwrap_nested_widevine_pssh`, `_license_by_key_id`), `_license`, and `_request_json` paired-denial retries |
| `auth.py` | `StanSession`, `SessionSnapshot`, `StreamAllocation`, `RequestAuth`, paired TV adoption and renewal, web cookie exchange (`playback_session`), `fallback_to_cookies`, ABA `_generation` tracking, and `store_session_state_locked` |
| `pairing.py` | `DevicePairing` (`start`, `poll`), `renew_paired_token`, `SessionDeniedError`, `REQUEST_TIMEOUT_SECONDS`, and `_provider_url` validation for `api.stan.com.au` |
| `session.py` | `StreamLease` background concurrency heartbeats (`PUT` `/update`) and release (`DELETE` `/unlock`), `RenewalDeferred`, and `CLEANUP_TIMEOUT_SECONDS` |
| `config.yaml` | Bootstrap service discovery key `endpoints.config` |

## Flow

1. **Authenticate.** `STAN.authenticate` delegates to `StanSession.authenticate`, which copies `stan.com.au` cookies into `_fallback_cookies`, reads `_sessions` under `_session_state_under_lock`, adopts or renews a usable paired session via `adopt_or_renew_paired_session`, or falls back to `pair_interactively` or `authenticate_cookies` (which loads `_endpoints` and eagerly calls `playback_session`, deferring `ValueError` and `ProviderUnavailableError` until playback).
2. **Resolve titles.** `get_titles` matches `TITLE_RE`, fetches `/programs/{identifier}.json` via `_program` from `_endpoint('cat', 'v12')`, returns `Movies` for `movie`, resolves `episode` inputs to their parent `seriesId` (#52), skips `bonusFeature` and `seasonNumber` `99` seasons, and follows `url` and `next` pagination across `seen_pages` to return `Series`.
3. **Discover tracks.** `get_tracks` calls `close`, refreshes metadata and artwork on `title.data`, and runs `get_tracks_for_variants` over `_get_tracks_variant`, which calls `prepare_stream_allocation`, posts to `{concurrency_url}/streams` on `_endpoint("concurrency", "v1")` (form-encoded `TV_DEVICE` data when paired, `Stan-Web` query params for cookies), registers a `StreamLease` under `_auth.lock`, parses `videoUrl` via `DASH.from_url`, and runs `_unwrap_nested_widevine_pssh` and `_license_by_key_id`.
4. **Licence.** `get_widevine_license` and `get_playready_license` call `_license`, which reads per-track `stan_playback` (falling back to `title.data["playback"]`), posts `challenge` to `licenseServerUrl` with `dt-custom-data` from `customData` (plus `PLAYREADY_LICENSE_HEADERS` for PlayReady), and base64-decodes JSON `license` fields or returns raw non-blank bytes.
5. **Chapters.** `get_chapters` reads `title.data["chapters"]` and returns `Chapters` built from each entry's numeric `start` and optional string `name`.
6. **Search.** `search` requires prior authentication (`ANONYMOUS_SEARCH` is not set) and calls `/search` on `_endpoint('search', 'v12')` with `q`, yielding `SearchResult` objects via `make_search_result`.

## Title references

- Numeric programme ID, such as `54321`, or an HTTPS `app.stan.com.au` or `play.stan.com.au` programme URL with optional `/play`, trailing slash, and query string, such as `https://app.stan.com.au/programs/54321` or `https://play.stan.com.au/programs/54321/play?resume=1` (`TITLE_RE`).
- Episode programme IDs and URLs are accepted and resolve to the parent series via `seriesId` so `Series` lists all episodes (#52).
- Rejected shapes that Unshacklarr or Sonarr may send include `https://www.stan.com.au/programs/54321` (`www.stan.com.au` fails `TITLE_RE`), `/watch/` paths such as `https://app.stan.com.au/watch/54321`, slug-only strings, and `http://` URLs.

## Authentication and session

- `AUTH_METHODS` is `("pairing", "cookies")` with pairing first, so `StanSession.authenticate` adopts a usable `session_file` even when cookies are present and retains copies of `streamco_token`, `streamco_device_id`, and `streamco_profileid` in `_fallback_cookies` for one automatic switch if Stan rejects the paired session (#289).
- When `session_file` is configured and no usable paired session exists, `StanSession.authenticate` ignores an expired or malformed `streamco_token` cookie and runs `pair_interactively` instead of failing on stale cookies (#335).
- `_sessions` uses `SessionStore.from_config("STAN", required=False, recover_corrupt=True)` to manage an owner-only `0600` JSON file storing `jwToken`, `profileId`, `clientId`, `deviceID`, and optional boolean `rejected`.
- `StanSession.renewal_due` renews paired tokens within 60 seconds of `jwt_expiry`, and `store_session_state_locked` combines a 1-second `SessionStore.lock` wait with `_persisted_state` compare-and-swap checks and `os.link` no-clobber publication (using `os.replace` only when `replace_rejected=True` and `_session_replacement_allowed` passes) (#141, #335).
- `DevicePairing` posts to `/sessions/guest` and `/activation-codes/` on `_endpoint("login", "v1")`, prompts via `wait_for_approval` with `ACTIVATION_APPROVAL_URL` (`https://stan.com.au/activate`), `timeout=300`, and `interval=5`, and polls the provider `url` with `allow_redirects=False` (`204`, `403`, `404`, and `poll_request` `None` results mean pending, `200` returns the session, and other statuses raise `ValueError`).
- Runs under `NoUserBridge` (list, search, and scheduled checks) reuse or renew a stored session or cookies, and fail fast in `ensure_user_present` before making any provider request when interactive pairing would be required (#331, #466).

## Tracks and DRM

- `_load_tracks` requires `media.get("format") == "dash"` and fetches `videoUrl` directly with `DASH.from_url` rather than routing through the Android TV manifest proxy.
- `STAN.__init__` sets `drm_system` to `"playready"` when `is_playready_cdm` matches `ctx.obj.cdm` and `"widevine"` otherwise, sending it as `capabilities.drm` so Stan packages the stream for the loaded CDM (#437).
- `_get_tracks_variant` accepts only `Video.Range.SDR` with `Video.Codec.AVC` (`h264`) or `Video.Codec.HEVC` (`h265`).
- `_unwrap_nested_widevine_pssh` unwraps double-nested Widevine `pssh` boxes that carry inner `key_ids`, and `_license_by_key_id` synthesizes a `Widevine` DRM entry from `keyId` when a Widevine reply returns a manifest listing only generic CENC and PlayReady protection (#463).
- `_audio_language` sets `title.language` from the `main` entry in `audioTracks` (defaulting `to_tracks` to `"en"` and setting `is_original_lang = False` when `title.language` is `None`), and `_load_tracks` attaches `media` to `track.data["stan_playback"]` per track so multi-codec runs license against the selected variant's `licenseServerUrl` and `customData`.

## Configuration

- `config.yaml`: `endpoints.config` points to the service discovery JSON whose flat endpoint groups (`cat`, `search`, `login`, `accounts`, `concurrency`) populate `_endpoints`.
- Private `services.STAN` keys: `session_file` sets an absolute path outside this repository for the `0600` paired TV session file, while cookie sign-in reads `STAN.txt` from `directories.cookies`.

## Errors

| Raised | When |
| --- | --- |
| `SessionDeniedError` | Login renewal returns HTTP `401` or HTTP `403` with `Streamco.Login.*`, or `_resolve_paired_profile` returns HTTP `401`, so callers mark the file `rejected`, fall back to cookies or re-pair, or stop `StreamLease` after 3 deferred denials (#219, #466) |
| `RenewalDeferred` | `renew_playback_session` or `repair_rejected_paired_session` hits `_transitioning`, `SessionFileBusyError`, or `SessionFileLockError`, so `StreamLease` skips the beat and retries on a short schedule (#219) |
| `ProviderUnavailableError` | Pairing start, paired renewal, profile lookup, or web playback exchange hits `429`, `5xx`, timeout, or connection drop via `provider_http.request` (`raise_on_outage=True`), so callers retry without discarding credentials (#537) |
| `ProviderTransportError` | Those same auth requests or `poll_request` hit a proxy, TLS, or invalid-URL fault so dead proxies rotate and TLS errors fail fast (#514, #537) |
| `UnsafeSessionFileError` | `SessionStore` detects a symlink, non-regular file, wrong owner, or permissions wider than `0600` on `session_file` or its `.lock` file |
| `ValueError` | Invalid title input, non-SDR or unsupported codec request, off-host URL, catalogue or `/streams` HTTP or network failure in `_request_json`, refused or blank licence reply (#591), or `StreamLease.close` timeout |
| `OSError` | `store_session_state_required` cannot persist a newly approved pairing or loses a concurrent publish race (#141, #335) |
| `RuntimeError` | `ensure_user_present` blocks interactive pairing under `NoUserBridge` (#331) |

## Invariants and gotchas

- `_session_state_under_lock` releases `SessionStore.lock` before calling `_load_endpoints` whenever a usable paired session is on disk, because core retries on `endpoints.config` can take a minute and block concurrent jobs waiting on the lock (#420, #500).
- `renew_paired_token` renames `TV_DEVICE["timezone"]` to `tz` on `/sessions/app`, and raises `SessionDeniedError` only on HTTP `401` or a `Streamco.Login.*` `403` so region or entitlement `403` replies never mark a valid paired file `rejected` (#296, #466).
- `mark_stored_session_rejected` writes `"rejected": True` on login denial so a later `NoUserBridge` run stops before contacting Stan and the next interactive run re-pairs instead of trusting the unexpired JWT `exp` claim (#466).
- Paired `/streams` requests must override the session's `application/json` header with `FORM_CONTENT_TYPE` and pass the lowercased `common-access-token` response header plus `appName` to `StreamLease` for `/update` and `/unlock` (#141, #201).
- When a paired `/streams` call is rejected (`401`, `Streamco.Login.UNAUTHORIZED`, or `Streamco.Concurrency.InvalidMPXToken`), `_request_json` raises internal `_PairedStreamRejected` so `get_tracks` closes partial variant leases and rebuilds every requested variant under the web or repaired TV contract (#249, #289, #290).
- Web `streamco_token` cookies authorize catalogue reads, whereas `/streams` requires the token from `/sessions/web/app` bound to `userId`, `profileId`, and a pinned `clientId` (`streamco_device_id` or per-session UUID) (#115, #135).
- `StanSession` increments `_generation` before `close` snapshots `_stream_leases`, and `prepare_stream_allocation` checks `(generation, paired, client_id)` around `playback_session` so concurrent re-authentication or ABA switches cannot mix identities or leak outgoing leases (#141, #516).
- `StreamLease` wraps `_playback_session` in `_weak_token_provider` and runs its deferred retry loop outside `except RenewalDeferred` so traceback frames cannot pin a discarded `STAN` instance and stall its `weakref.finalize` hook (#129, #219).
- `CLEANUP_TIMEOUT_SECONDS` budgets connect and read timeouts across `MAX_RETRIES` and `BACKOFF_FACTOR` so a heartbeat retrying a slow renewal on `self.session` finishes before `close` times out (#499).
- `_license` rejects whitespace-only 200 responses before returning `response.content` so empty Widevine or PlayReady replies fail with a clear `ValueError` instead of a CDM parse error (#591).
- Only `pairing.py` and `auth.py` sign-in calls route through `provider_http.request` and `poll_request`, whereas `STAN._request_json` and `STAN._license` call `self.session` directly and normalize `requests.RequestException` into `ValueError` (#514, #537).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_stan.py` | Service discovery, cookie exchange, paired TV bootstrap and renewal, CAS hard-link persistence and `rejected` state, cookie fallback, series and episode resolution, Widevine PSSH fixups, PlayReady SOAP and Widevine licensing, URL validation, and artwork |
| `tests/test_stan_session.py` | Direct `StanSession` snapshot, ABA generation, reference-cycle, and sign-in outage classification tests, plus synchronous and threaded `StreamLease` lifecycle, deferral, and header tests |

Run: `uv run --group test pytest STAN/tests`.
