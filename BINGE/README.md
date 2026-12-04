# BINGE: Binge

Binge is an Australian subscription streaming service running on DAZN's discovery, authentication, and playback platform (`GEOFENCE = ("AU",)`).
`BINGE` resolves on-demand movies and episodic shows (`Movies` and `Series`) and supports anonymous catalogue search (`ANONYMOUS_SEARCH = True`).
It authenticates exclusively with second-screen TV device pairing (`AUTH_METHODS = ("pairing",)`) and licenses MPEG-DASH streams with Widevine.
User setup: [README](../README.md#binge).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `BINGE` hooks, `OkHttp4_12` `RnetSession` (`get_session`), paired session restore, refresh, and repair, `Rail` and `Event` title mapping, anonymous `search`, Android TV DASH `get_tracks`, `_manifest_language`, and `get_widevine_license` |
| `pairing.py` | `DevicePairing` (`start`, `poll`), `_trusted_url`, `PAIRING_HOST`, `APPROVAL_HOST`, `PAIRING_TIMEOUT_SECONDS`, and `PAIRING_INTERVAL_SECONDS` |
| `lease.py` | `PlaybackLease` background concurrency heartbeats (`PUT` `/refresh/{identifier}`) and release (`DELETE` `/{identifier}`) for `LockId`, `RefreshDeferred`, and `SessionDeniedError` |
| `config.yaml` | Public client profile (`client.*`), second-screen pairing endpoints (`auth.*`), and DAZN service endpoints (`endpoints.*`) |

## Flow

1. **Authenticate.** `authenticate` reads `_sessions` (`from_disk=True`), runs `_pair_interactively` when missing, extracts `dazn_id` (`user` or `sub` claim) and `jwt_expiry` via `_install_token`, re-pairs when `oauth_refresh_token` is present or the saved JWT is unreadable, and otherwise calls `_refresh_session` (`POST` to `endpoints.refresh` with `max_retries=0`), repairing through `_pair_interactively` on `SessionDeniedError`.
2. **Resolve titles.** `get_titles` parses `self.title` via `_parse_title` into `asset_id` and `direct_episode`, queries `GET` `endpoints.event` for `/watch/` episode URLs or `GET` `endpoints.rail` (`Hero`) otherwise, returns `Movies` or single-episode `Series` for direct items, and walks `Seasons` and per-season `Episodes` rails when `item.get("Type")` is `"Show"`.
3. **Discover tracks.** `get_tracks` calls `close`, sets `User-Agent` from `client.user_agent`, posts `{}` to `endpoints.playback` with Android TV query parameters and `client.player_id`, starts `PlaybackLease` immediately if `PlaybackLock` is present (#333), appends `CdnToken` (`Name`, `Value`) to `ManifestUrl`, fetches the MPD via `DASH.from_url`, strips `aws.manifestfilter` from `manifest.url`, and resolves `title.language` via `_manifest_language` before calling `manifest.to_tracks`.
4. **Licence.** `get_widevine_license` validates `title.data["playback"]["LaUrl"]` against `indazn.com` HTTPS, posts `challenge` via `provider_http.request` with `X-BRAND` (`binge`) and `X-DAZNID` (`self.dazn_id`), and returns raw `response.content` on HTTP `200`.
5. **Chapters.** `get_chapters` returns an empty `Chapters()` collection.
6. **Search.** `search` runs without sign-in (`ANONYMOUS_SEARCH = True`), queries `GET` `endpoints.search` with `X-BRAND` (`binge`), requires `categories` (`all`) and `metadata` (#505), skips non-`Show` and non-`Movie` items, and yields `SearchResult` entries with `https://binge.com.au/title/ArticleId:{asset_id}` URLs (#157).

## Title references

- Bare alphanumeric asset ID matching `TITLE_ID_RE` (`^[A-Za-z0-9_-]+$`), such as `example-asset-01`.
- HTTPS `binge.com.au` or `www.binge.com.au` show or movie URL containing an `ArticleId:<id>` path segment (`URL_ID_RE`), such as `https://binge.com.au/title/ArticleId:example-show-01` or `https://www.binge.com.au/en-AU/show-detail/example-show/ArticleId:example-show-01`.
- HTTPS episode player URL with a literal `/watch/` path segment, such as `https://www.binge.com.au/en-AU/watch/example-show/ArticleId:example-ep-01`, which routes to `endpoints.event` and resolves that single episode (#210).
- Rejected shapes that Unshacklarr or Sonarr may send include slug-only URLs without `ArticleId:<id>` (such as `https://binge.com.au/shows/example-show`), `http://` URLs, other hosts, and free-text strings containing spaces.

## Authentication and session

- `AUTH_METHODS` is `("pairing",)` only, as cookies, credentials, and the retired `BINGE.bootstrap` import module are unsupported (#416).
- `_sessions` uses `SessionStore.from_config("BINGE")` (`required=True`, `recover_corrupt=False`), requiring `services.BINGE.session_file` outside this repository as an owner-only `0600` JSON file storing `token` and `device_id` (preserving extra keys during refresh and replacing obsolete `oauth_refresh_token` files via re-pairing).
- `authenticate` refreshes the saved token on every run, `_request_json` refreshes once and retries on authorized HTTP `401`, and `_session_token` refreshes within `_TOKEN_EXPIRY_MARGIN_SECONDS` (`60` s) of `jwt_expiry` or when the on-disk `token` differs from `_stored_token` (#210, #333).
- `_pair_interactively` writes via `SessionStore.write` (`strict=False`) so a disk `OSError` warns and keeps the spent approval in memory (`_sessions.has_unsaved`), whereas `_write_session_state` during refresh retries `SessionStore.write(..., strict=True)` 3 times before letting `OSError` surface so callers warn and keep the rotated in-memory bearer (#496).
- `DevicePairing` uses a cloned `requests.Session` (`_pairing_session`), posts to `auth.pairing_url` on `PAIRING_HOST` (`200` or `201`), prompts via `wait_for_approval` with `auth.approval_url` on `APPROVAL_HOST`, `PAIRING_TIMEOUT_SECONDS` (`600`), and `PAIRING_INTERVAL_SECONDS` (`5`), and polls `auth.pairing_status_url` (`202`, `204`, `404`, and `poll_request` `None` results mean pending, `200` reads `token`, `Token`, or `AuthToken.Token`, and other statuses raise `ValueError` as denied or expired).
- Runs under `NoUserBridge` execute `search` anonymously without reading `session_file`, complete list or download jobs when the saved session refreshes, and fail fast in `ensure_user_present` before contacting Binge if pairing is required (#331).

## Tracks and DRM

- `get_session` returns `session("OkHttp4_12")` (`RnetSession`) because Binge's playback CloudFront distribution rejects plain `requests` TLS fingerprints in container runtimes (#57).
- `get_tracks` sends Android TV query parameters (`"Platform": "androidtv"`, `"Model": "SHIELD Android TV"`, `"Manufacturer": "NVIDIA"`) to lift DAZN's server-side height filter from 720p to 1080p AVC (#113), while keeping the desktop web `client.player_id` and `X-DAZNID`-only licence headers so Widevine L3 CDMs obtain licences (#76), and 2160p is not offered on this path.
- `get_tracks` appends `CdnToken` (`Name`, `Value`) to `ManifestUrl` before `DASH.from_url`, then strips `aws.manifestfilter` from `manifest.url` before `to_tracks`.
- Catalogue items omit original language metadata, so `_manifest_language` scans the first content `Period` (skipping trick-mode and descriptive `AdaptationSet`s), picks a single `main`-role audio language or a single audio language, and leaves `title.language` as `None` (defaulting `to_tracks` to `"en"` and setting `is_original_lang = False` on all tracks) when audio languages are ambiguous (#103).
- Audio and subtitle tracks come directly from `DASH.to_tracks` with no custom segment or period filters.

## Configuration

- `config.yaml`: `client.app_version`, `client.player_id`, and `client.user_agent` define the client headers and playback query fields, `auth.pairing_url`, `auth.pairing_status_url`, and `auth.approval_url` configure second-screen pairing, and `endpoints.rail`, `endpoints.event`, `endpoints.search`, `endpoints.image`, `endpoints.playback`, `endpoints.refresh`, and `endpoints.concurrency` configure DAZN API URLs (`DEFAULT_IMAGE_ENDPOINT` backs `endpoints.image`).
- Private `services.BINGE` keys: `session_file` is required for all authenticated operations and must name an absolute path outside this repository.

## Errors

| Raised | When |
| --- | --- |
| `SessionDeniedError` | `_decode` receives HTTP `401` or `403`, or `_refresh_session_locked` sees `oauth_refresh_token`, so `authenticate` re-pairs interactively, `PlaybackLease` stops deferred retries after 3 denials (#518), and mid-run `401` retries surface the denial if refresh also fails |
| `RefreshDeferred` | `_session_token` times out on `_HEARTBEAT_LOCK_WAIT_SECONDS` (`1.0` s) or hits `SessionFileLockError`, so `PlaybackLease` skips the beat's `PUT` and retries with exponential backoff (#219) |
| `ProviderUnavailableError` | `_send`, `DevicePairing.start`, or `get_widevine_license` hits `429`, `5xx`, timeout, or connection drop via `provider_http.request` (`raise_on_outage=True`) so callers retry (#497, #514) |
| `ProviderTransportError` | Those same calls or `poll_request` hit a `ProxyError` (including `rnet` tunnel failures mapped to `INVALID_PROXY`), `SSLError`, or invalid URL (#497, #514) |
| `SessionFileBusyError` | Foreground `SessionStore.lock` times out waiting for another process, and `authenticate` and `_request_json` re-raise it instead of reporting an expired session (#213, #233) |
| `SessionFileLockError` | The `.lock` file cannot be opened or locked on foreground operations |
| `UnsafeSessionFileError` | `SessionStore` detects a symlink, non-regular file, wrong owner, or permissions wider than `0600` on `session_file` or its `.lock` file |
| `ValueError` | Missing or corrupt `session_file` (`recover_corrupt=False`), invalid title URL, missing `categories` `all` or `metadata` search keys (#505), unreadable body (`rnet` `BodyError` in `_decode`, #333), untrusted `LaUrl` or non-200 licence reply, or `PlaybackLease.close` timeout (`60` s) |
| `RuntimeError` | `ensure_user_present` blocks `_pair_interactively` under `NoUserBridge` (#331) |

## Invariants and gotchas

- Every `authenticate` call refreshes the shared `session_file` token and invalidates the previous bearer server-side, so `_session_token_stale` checks `stored_token != self._stored_token` on every heartbeat and adopts a peer run's rotated `token` and `device_id` before expiry (#213, #333).
- `_request_legacy_token` sends `max_retries=0` (`timeout=30`) so a slow heartbeat refresh plus a 10-second `PUT` and 10-second `DELETE` finishes inside `PlaybackLease.close`'s 60-second join deadline (#333).
- `get_tracks` starts `PlaybackLease` from `PlaybackLock` before validating `PlaybackDetails`, `ManifestUrl`, or `CdnToken`, so the `except` block releases the newly allocated lock if validation raises (#333).
- `BINGE.close` clears `self._playback_lease` before joining the thread so a timed-out cleanup raises once without stalling every subsequent `get_tracks` call in the batch (#210).
- `PlaybackLease` uses `clone_session` (plain `requests.Session` rather than `RnetSession`) with uppercase `"X-BRAND": "BINGE"`, serializes `start` and `close` under `_lifecycle_lock`, and holds a re-entrant `_release_lock` (`threading.RLock`) across `DELETE` so concurrent or re-entrant `close` calls release once (#518).
- `_parse_title_value` checks `"watch" in parsed.path.split("/")` rather than substring matching so show slugs beginning with `watch` (such as `/show-detail/watchmen/ArticleId:show-id`) stay on the `Rail` show path (#210).
- `get_titles` reads `SeasonNumber` from each episode's `Season` object rather than requiring `SeasonNumber` on `Seasons` rail tiles, which Binge sometimes omits (#506).
- `search` queries the Binge-specific `SearchV2.bingev1` index (`endpoints.search`) rather than generic DAZN search (which ignores `brand` and returns sports), and requires `categories` (`all`) and `metadata` so an empty `{}` error reply raises `ValueError` instead of looking like zero matches (#157, #505).
- `get_widevine_license` sends only `X-BRAND` (`binge`) and `X-DAZNID`, omitting `Authorization` and `x-dazn-device` because Widevine L3 licence issuance depends on that desktop web header shape (#76).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_binge.py` | Service discovery, `OkHttp4_12` `RnetSession`, pairing restore, refresh, repair, and unsaved-pairing fallback, peer token adoption, `rnet` outage and proxy classification, `Rail` and `Event` title mapping, anonymous `search`, Android TV DASH tracks, `_manifest_language`, Widevine licensing, and artwork |
| `tests/test_binge_lease.py` | Direct `PlaybackLease` tests for heartbeat refresh, `RefreshDeferred` exponential backoff, 3-denial `SessionDeniedError` cap, dead weakref exit, and concurrent or re-entrant `start` and `close` races |
| `tests/test_binge_pairing.py` | `DevicePairing` start (`200` and `201`), pending and denied polling, `token`, `Token`, and `AuthToken.Token` extraction, `_trusted_url` host checks, and redacted `ProviderTransportError` polling faults |

Run: `uv run --group test pytest BINGE/tests`.
