# SBS: SBS On Demand

`SBS` resolves movies and TV episodes from SBS On Demand in Australia (`GEOFENCE = ("AU",)`).
It authenticates exclusively through Android TV device pairing (`AUTH_METHODS = ("pairing",)`).
Streams arrive as Google DAI HLS protected by Widevine or PlayReady via KeyOS, or as clear AES-128 HLS when the title permits it.
User setup: [README](../README.md#sbs).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `class SBS` hooks (`cli`, `authenticate`, `search`, `get_titles`, `get_tracks`, `get_widevine_license`, `get_playready_license`, `get_chapters`), `parse_title_url`, `catalogue_language`, `TransientSessionError`, `_subtitle_codec`, `_media_time_ms`, and `_is_dai_ad_segment`. |
| `pairing.py` | `DevicePairing` (`start`, `poll`), `PairedSession`, `CookieState`, and `refresh_cookie_states` against `AUTH_BASE_URL` (`https://auth.sbs.com.au/`). |
| `config.yaml` | `endpoints` (`catalogue`, `image`, `playback`, `search`) and public client keys (`search_api_key`, `auth_api_key`). |

## Flow

1. **Authenticate.** `authenticate` calls `_ensure_fresh_access_token`, which locks `_sessions` (`SessionStore`), reuses `access_token` while `expires_at` exceeds `TOKEN_EXPIRY_MARGIN` (`60` seconds), renews expired tokens via `_refresh_paired_session`, and falls back to `_pair_interactively` when missing or rejected (`400`, `401`, `403`).
2. **Resolve titles.** `get_titles` dispatches `series` URLs to `_get_series_titles` (unauthenticated `GET` on `endpoints.catalogue`, building `Episode` items keyed by `mpxMediaID`) and `watch` URLs to `_request_stream` (`POST` on `endpoints.playback`, mapping `TV_EPISODE`, `NEWS_EPISODE`, or `SPORTS_EPISODE` to `Series` and `MOVIE` or `TV_PROGRAM` to `Movies`).
3. **Discover tracks.** `get_tracks` calls `_request_stream` (reusing `_streams` cached during `watch` title resolution), prefers `DRM_STREAM` (`GoogleDAI_DRM_HLS`) over `CLEAR_STREAM` (`AES_HLS`), parses HLS with `HLS.from_url(...).to_tracks` using `catalogue_language` or `"unk"`, attaches `_is_dai_ad_segment` as `OnSegmentFilter` on DAI tracks, and appends `textTracks` as `Subtitle` objects on clear streams.
4. **Licence.** `_drm_tracks` verifies `{system}LicenseURL` ends with `LICENCE_HOST_SUFFIX` (`.keyos.com`) and stores `(system, licence_url, authenticationXML)` in `_licences` by `title.id`, which `get_widevine_license` and `get_playready_license` read via `_licence` to `POST` the raw `challenge` with header `customdata` set to `authenticationXML` and `allow_redirects=False`.
5. **Chapters.** `get_chapters` reads the top-level `playbackEvents` list from the playback reply `get_tracks` cached, with no new request.
   `openingCreditsBegin` starts an Intro chapter, `openingCreditsEnd` starts an unnamed chapter after it, and `closingCreditsBegin` starts a Credits chapter.
   Times are ISO-8601 durations (`PT50M35S`, `P0D`); a malformed time, a marker at or past the reply's `duration`, a repeated event type, or an intro end that is not after the intro start is dropped.
6. **Search.** `search` paginates `GET` requests to `endpoints.search` with `x-api-key` set to `search_api_key` and `cursor` from `meta.nextCursor`, yielding `TV_SERIES` items as `tv-series/{slug}` URLs and non-live `MOVIE` and `TV_PROGRAM` items as `watch/{mpxMediaID}` URLs.
   `ANONYMOUS_SEARCH` is `False`, so Unshackle runs `authenticate` before `search` even though `endpoints.search` uses only the public `search_api_key`.

## Title references

- Watch URL (`WATCH_PATH`, HTTPS on `sbs.com.au` or `www.sbs.com.au`): `https://www.sbs.com.au/ondemand/watch/2000000000001`.
- TV series URL (`SERIES_PATH`, optional trailing slash): `https://www.sbs.com.au/ondemand/tv-series/example-series`.
- Free-text strings without `http://`, `https://`, or a network host (including colon titles like `HTTP: The Story of the Web`) become `title_kind = "query"` in `__init__` for `search` and fail closed in `get_titles` (#150).
- Rejected shapes: `http://` URLs, bare numeric `mpxMediaID` values, and paths other than `watch` and `tv-series`, such as `NEWS_SERIES` and `PAGE` items (`search` skips those `entityType` values and live streams for the same reason) (#150).

## Authentication and session

- `AUTH_METHODS` is `("pairing",)`.
- `_sessions = SessionStore.from_config("SBS")` requires `services.SBS.session_file`, acquires `.lock` with the `1860`-second `SESSION_LOCK_TIMEOUT_SECONDS` window around `_ensure_fresh_access_token`, and writes with `strict=False` (#313, #415, #513).
- `_paired_state` stores `access_token`, `expires_at`, and `cookies` (one serialized `auth.refresh-token` entry scoped to `REFRESH_COOKIE_DOMAINS`: `auth.sbs.com.au` or `sbs.com.au`) (#244, #344).
- `_ensure_fresh_access_token` renews when `expires_at <= time.time() + TOKEN_EXPIRY_MARGIN` or when `_request_stream` passes `force=True` after HTTP `401`, adopting any newer unexpired `access_token` written by a peer run before hitting the network.
- On a non-forced refresh outage (`TransientSessionError` from `408`, `425`, `429`, `5xx`, or dropped connections), `_ensure_fresh_access_token` keeps a saved token while `expires_at > time.time()`, whereas TLS and proxy faults raise `ProviderTransportError` immediately (#391, #514).
- `DevicePairing.start` posts `DEVICE_NAME` (`"Unshackle"`) to `PAIRING_PATH` (`device/link`), validates `verifyURI` against `APPROVAL_HOSTS` (`sbs.com.au`, `www.sbs.com.au`, `myaccount.sbs.com.au`), and passes structured `url`, `code`, and `expires_at` to `wait_for_approval` (#344, #524).
- `DevicePairing.poll` posts `deviceCode` to `POLLING_PATH` (`device/poll`) and returns `None` on transient `poll_request` failures, `PENDING_STATUSES` (`401`, `403`, `404`, `409`, `428`), or HTTP `400` with `detail == "authorization_pending"` (`PENDING_DETAIL`), while any other `400` raises `ValueError` immediately (#422).
- Unattended runs served by `NoUserBridge` can reuse or renew a saved session, and fail in `ensure_user_present` before `DevicePairing.start` makes any network call when pairing would be required (#331).

## Tracks and DRM

- `_request_stream` sets `drm` from `_drm_request` using `is_playready_cdm(self.cdm)` (`SL3000` or `SL2000` for PlayReady, `L1` or `L3` for Widevine) and requests `["GoogleDAI_DRM_HLS", "AES_HLS"]` when a CDM is loaded or `["AES_HLS"]` when `self.cdm` is `None` (#407).
- Current protected SBS titles reject clear-only playback requests with HTTP `400`, so they require a `.wvd` or `.prd` CDM (#407).
- Verified quality reaches `1080p` (`2160p` is not offered on this path).
- `_drm_tracks` posts `contentSourceID` and `videoID` to `DAI_STREAM_URL` without `Authorization` headers, parses `stream_manifest` via `HLS.from_url`, and sets `track.OnSegmentFilter = _is_dai_ad_segment` to drop clear Google DAI ad segments on `googlevideo.com` and `*.googlevideo.com` (#407).
- `AES_HLS` streams attach external `textTracks` as `Subtitle` tracks (`cc=True` when `type == "CAPTION"`), resolving codecs via `_subtitle_codec` from `format` then URL suffix and logging a warning instead of failing the title when `lang` or `format` is unusable (#592).
- `catalogue_language` resolves a single valid `languages` name via `Language.find` and returns `None` for multilingual or unrecognised entries so `to_tracks` receives `"unk"` instead of mislabelling non-English titles or failing on `"und"` (#302).

## Configuration

- `config.yaml`: `endpoints.catalogue`, `endpoints.image` (falls back to `DEFAULT_IMAGE_ENDPOINT`), `endpoints.playback`, `endpoints.search`, `search_api_key` (web search `x-api-key`), and `auth_api_key` (Android TV `x-api-key`) (#535).
- `AUTH_BASE_URL` (`https://auth.sbs.com.au/`) is fixed in `pairing.py` rather than read from `config.yaml` (#344).
- Private `services.SBS` keys: `session_file` (required owner-only `0600` path outside the repository) and optional `auth_api_key` or `search_api_key` overrides.

## Errors

| Raised | When |
| --- | --- |
| `TransientSessionError` | `_refresh_paired_session` hits a network outage or HTTP `408`/`425`/`429`/`5xx` after `expires_at` (#514), so callers should retry later without re-pairing. |
| `ProviderUnavailableError` | `DevicePairing.start` hits a transient network or `429`/`5xx` outage (#514), so callers should retry later. |
| `ProviderTransportError` | Pairing or renewal hits a proxy, TLS, or invalid-URL fault (#391, #514), so callers should fix TLS or rotate the proxy. |
| `UnsafeSessionFileError` | `session_file` or `.lock` is a symlink, non-regular file, wrong owner, or not `0600` (#513), so callers must fix file ownership and permissions. |
| `SessionFileBusyError` | Another run holds `.lock` past `SESSION_LOCK_TIMEOUT_SECONDS` (#313, #513), so callers should retry after the active pairing finishes. |
| `SessionFileLockError` | The `.lock` file cannot be opened or locked (#513), so callers must check parent directory permissions. |
| `RuntimeError` | `ensure_user_present` blocks interactive pairing under `NoUserBridge` (#331), so an operator must pair interactively first. |
| `HTTPError` | `endpoints.catalogue`, `endpoints.search`, `endpoints.playback` (including `403` entitlement denial or a second `401`), `DAI_STREAM_URL`, or KeyOS licence `POST` returns a `4xx` or `5xx` status, so callers should inspect the HTTP status. |
| `ValueError` | `get_titles` receives an invalid URL, `query`, or unsupported `entityType`, `PayloadValidator` rejects malformed JSON or URLs, `DevicePairing.poll` receives a rejected `400` (#422), `auth.refresh-token` is missing or duplicated (#244), or `_licence` receives a non-KeyOS URL, an unnegotiated DRM system (#407), or a `3xx` reply (#628). |

## Invariants and gotchas

- `Authorization: Bearer` is sent per-request only to `endpoints.playback` and never placed on `self.session.headers`, keeping user tokens off catalogue, search, DAI, manifest, and CDN calls (#99).
- `_request_stream` forces session repair once on HTTP `401` and never on HTTP `403`, so entitlement or region denials fail directly (#294).
- `_drm_tracks` restricts licence URLs to `LICENCE_HOST_SUFFIX` (`.keyos.com`) before storing `authenticationXML`, and `_licence` rejects challenges for a DRM system the stream did not negotiate when `--all-drm` probes both (#407).
  `_licence` does not follow redirects, because `requests` strips only `Authorization` on a cross-host redirect and would resend `customdata`; a `3xx` reply raises `ValueError` naming only the DRM system and status (#628).
- `auth.refresh-token` can rotate between `auth.sbs.com.au` and `.sbs.com.au`: `_refresh_cookie_states` selects the newly rotated cookie when both scopes exist in `self.session.cookies`, and `_ensure_fresh_access_token` clears stale refresh cookies before re-pairing (#244).
- `search` tracks every cursor in `seen_cursors` to break `A -> B -> A` upstream cycles (#158), and requires both `items` and `meta` so malformed `200` replies raise `ValueError` instead of looking like zero matches (#536).
- `_image_url` checks `IMAGE_ID_RE` (`^[A-Za-z0-9_-]+$`) before formatting `endpoints.image` to prevent path traversal (#546).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_sbs.py` | Service loading, `parse_title_url`, `search` pagination and schema checks, `get_titles` series/watch/language/artwork mapping, bearer scoping, `401` repair, clear `textTracks` fallback, and `GoogleDAI_DRM_HLS` KeyOS licensing and ad filtering. |
| `tests/test_sbs_pairing.py` | `DevicePairing.start` and `poll` host/status/transport rules, `auth.refresh-token` domain rotation, `SessionStore` locking and unsaved-write fallback, `NoUserBridge` guard, and `TransientSessionError` outages. |

Run: `uv run --group test pytest SBS/tests`.
