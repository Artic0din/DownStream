# SEVEN: 7plus

`SEVEN` resolves movies, single episodes, and multi-season series catalogues from 7plus in Australia (`GEOFENCE = ("AU",)`).
It prefers Android TV device pairing stored in `session_file` and falls back to exported `7plus.com.au` Gigya cookies (`AUTH_METHODS = ("pairing", "cookies")`).
Playback prefers Widevine-protected DASH manifests and falls back to clear HLS when DASH is absent.
User setup: [README](../README.md#seven).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `class SEVEN` hooks (`cli`, `authenticate`, `search`, `get_titles`, `get_tracks`, `get_widevine_license`, `get_chapters`), `parse_title_url`, `series_titles`, `find_component`, `require_identity`, and `disable_ad_rule`. |
| `pairing.py` | `DevicePairing` (`start`, `poll`), `PairingDeniedError`, `refresh_paired_device`, and `_token_result`. |
| `config.yaml` | `endpoints` (`auth`, `content`, `device_authorize`, `playback`, `search`, `token`), `market_id`, `search`, `playback`, and public Android TV `api_key`. |

## Flow

1. **Authenticate.** `authenticate` copies any unexpired `glt_<apiKey>` cookie into `_cookie_fallback`, locks `_sessions` (`SessionStore`), renews a saved pairing via `_authenticate_paired` (`refresh_paired_device` on `endpoints.token`), runs `_pair_interactively` when no saved pairing or `glt_` cookie exists and `session_file` and `api_key` are configured, or exchanges the `glt_` cookie for a JWT at `endpoints.auth` via `_refresh_auth_token` (#232, #293).
2. **Resolve titles.** `get_titles` sends an unauthenticated `GET` to `endpoints.content` with header `market-id` (and query `episode-id` when set), building a full `Series` via `series_titles` when `episode_id` is `None` and `find_component(content, "seasonSelector")` succeeds, or reading `mediaPlayer` and `infoPanel` to return a single-item `Series` or `Movies`.
3. **Discover tracks.** `get_tracks` builds `Authorization: Bearer` via `_playback_headers`, calls `GET` on `endpoints.playback` with `playback_params(title)`, reconciles paired `401` rejections via `_recover_rejected_pairing`, checks `require_identity` on `media.reference_id`, prefers `application/dash+xml` (`DASH.from_url`, saving `com.widevine.alpha.license_url` on `_widevine_license_url`), and falls back to `application/x-mpegURL` (`HLS.from_url` after `disable_ad_rule`).
4. **Licence.** `get_widevine_license` posts the raw `challenge` with `Content-Type: application/octet-stream` to `_widevine_license_url` and strips the ticket-bearing URL from transport and HTTP errors (#345).
5. **Chapters.** `get_chapters` returns an empty `Chapters` collection.
6. **Search.** `ANONYMOUS_SEARCH` is `True`.
   `search` queries `endpoints.search` with `searchTerm`, `market-id`, `platform-id`, `size`, and `api-version`, mapping items through `search_result`, skipping unmappable entries (#94), and deduplicating URLs.
   Each result's `id` is its `https://7plus.com.au/<path>` title URL, the same value as `url`, so passing it back opens the title (#552).

## Title references

- Show or movie URL (`http` or `https` on `7plus.com.au` or `www.7plus.com.au`): `https://7plus.com.au/example-show`.
- Direct episode URL: `https://7plus.com.au/example-show?episode-id=EXSH01-001`.
- Non-`http(s)` inputs (including colon-prefixed search queries such as `NCIS: New Orleans`) set `title_path = ""` in `__init__` for `search` and raise `ValueError` in `get_titles` (#65).
- Rejected shapes: root URLs with no path, URLs with empty `episode-id=` or repeated `episode-id` parameters (#345), bare episode IDs (`EXSH01-001`), and foreign hosts.

## Authentication and session

- `AUTH_METHODS` is `("pairing", "cookies")`, with saved pairing tried first, interactive pairing used only when `session_file` is configured and no valid `glt_` cookie exists, and `_cookie_fallback` used after `PairingDeniedError` or paired playback HTTP `401` (#232, #293).
- `_sessions = SessionStore.from_config("SEVEN", required=False)` leaves `services.SEVEN.session_file` optional for cookie-only runs and uses the shared `1860`-second `SESSION_LOCK_TIMEOUT_SECONDS` wait when configured (#413, #513).
- `_token_result` persists `device_id` and `refresh_token` at `0600`, and `refresh_paired_device` keeps the stored `refresh_token` when a renewal reply omits it or returns `null` or `""` while `DevicePairing.poll` still requires one (#541).
- `_playback_headers` renews `JWT_REFRESH_MARGIN_SECONDS` (`30` seconds) before `_auth_token_expires_at`, derived from `expires_in` for paired tokens and from JWT `exp` via `_token_expiration` (`_PAYLOAD.jwt_claims`) for Gigya tokens.
- On paired playback HTTP `401`, `_recover_rejected_pairing` checks under `_sessions.lock()` for a newer in-memory `_paired_state` or (when `_sessions.has_unsaved` is `False`) a newer peer pairing via `_sessions.read(from_disk=True)`, retrying that pairing once before falling back at most once to `_activate_cookie_fallback` (#293, #415).
- `DevicePairing.start` checks `verification_uri` against `SIGN_IN_HOST` (`7plus.com.au`) via `_sign_in_url`, and `DevicePairing.poll` returns `None` on `poll_request` `None` or HTTP `400` with string `error` in `PENDING_ERRORS` (`"authorization_pending"`, `"slow_down"`) while raising `PairingDeniedError` on any other `400` (#345).
- Runs with `NoUserBridge` run `search` anonymously, authenticate unattended when a saved pairing or `glt_` cookie works, and fail in `ensure_user_present` before `DevicePairing.start` contacts 7plus when interactive pairing is needed (#331).

## Tracks and DRM

- `get_tracks` calls `endpoints.playback` with `playback_params` (`appId`, `deviceType`, `platformType`, `accountId`, `referenceId` as `ref:<title.id>`, `deliveryId`, and `videoType` from `title.data["video_type"]`).
- `DASH` (`application/dash+xml`) is chosen ahead of `HLS` (`application/x-mpegURL`) because protected 7plus HLS streams can advertise FairPlay only while DASH exposes Widevine (`com.widevine.alpha`) (#65).
- Authenticated playback unlocks `720p` (`HD`) tracks (`1080p` and `2160p` remain unverified, and unauthenticated playback caps lower).
- Only Widevine (`.wvd`) is supported through `get_widevine_license`, and PlayReady is not implemented.
- When falling back to `HLS`, `disable_ad_rule` replaces any `rule` query parameter with `rule=""` to suppress server-side ad stitching, and both parsers receive `language=title.language or "en"`.

## Configuration

- `config.yaml`: `endpoints` (`auth`, `content`, `device_authorize`, `playback`, `search`, `token`), `market_id`, `search` (`api_version`, `platform_id`, `results_limit`), `playback` (`app_id`, `account_id`, `device_type`, `platform_type`, `delivery_id`), and `api_key` (public Android TV `x-swm-apikey`) (#535).
- Private `services.SEVEN` keys: `session_file` (optional owner-only `0600` path outside the repository) and optional `api_key` override, alongside Unshackle's cookie jar holding `glt_<apiKey>` on `7plus.com.au` or `login.7plus.com.au`.

## Errors

| Raised | When |
| --- | --- |
| `PairingDeniedError` | `DevicePairing.poll` receives a non-pending `400` or `refresh_paired_device` receives `400` or `401` (#232, #345), triggering cookie fallback when present or failing otherwise. |
| `ProviderUnavailableError` | `DevicePairing.start`, `refresh_paired_device`, or `_refresh_auth_token` hits a retryable network or `429`/`5xx` outage (#492, #514), so callers should retry later. |
| `ProviderTransportError` | Pairing, renewal, or Gigya token exchange hits a proxy, TLS, or URL fault (#391, #514), so callers should fix TLS or rotate the proxy. |
| `UnsafeSessionFileError` | `session_file` or `.lock` is a symlink, non-regular file, wrong owner, or not `0600` (#513), so callers must fix file ownership and permissions. |
| `SessionFileBusyError` | Another run holds `.lock` past `SESSION_LOCK_TIMEOUT_SECONDS` (#413, #513), so callers should retry once the active run finishes. |
| `SessionFileLockError` | The `.lock` file cannot be opened or acquired (#513), so callers must check directory permissions. |
| `RuntimeError` | `ensure_user_present` blocks pairing under `NoUserBridge` (#331), `get_widevine_license` runs with `_widevine_license_url` unset, or `_refresh_auth_token` or `_playback_headers` runs without initialized authentication state. |
| `HTTPError` | `endpoints.content`, `endpoints.search`, or `endpoints.playback` returns a non-2xx status, or `_refresh_auth_token`, `_check_status`, or `get_widevine_license` raises a URL-redacted status error (#345, #391). |
| `ValueError` | Input URL is invalid, unpaired runs lack a `glt_` cookie, Gigya returns `errorCode != 0`, `session_file` vanishes before renewal, `require_identity` mismatches (#24), `find_component` finds no matching `componentType`, `series_titles` finds zero valid episodes (#542), or `PayloadValidator` rejects malformed JSON, JWT, or URL fields. |

## Invariants and gotchas

- `_playback_headers` supplies `Authorization: Bearer` per request only to `endpoints.playback`, leaving `self.session.headers` untouched.
- When a paired rotation fails to write to disk (`_sessions.has_unsaved` is `True`), `_recover_rejected_pairing` skips `_sessions.read(from_disk=True)` and goes straight to `_activate_cookie_fallback` because the file on disk still holds the spent refresh token (#415).
- Non-`401` playback errors (`403`, `429`, `500`) never trigger `_recover_rejected_pairing` or spend `_cookie_fallback` (#293).
- `get_widevine_license` catches `RequestException` and raises status-only `HTTPError` without `__cause__` because `_widevine_license_url` embeds a private `ticket` query parameter (#345).
- `_parse_episode_card` falls back from `EPISODE_TITLE` and `GENERIC_EPISODE_TITLE` to `ALT_TAG_EPISODE` (`image.altTag`), `CATALOGUE_EPISODE_PATTERNS` (`catalogueNumber`), and `LEADING_EPISODE_NUMBER`, warning without logging untrusted `catalogueNumber` values when skipping an unnumbered card (#542).
- `_normalize_image_url` rewrites internal `INTERNAL_IMAGE_HOST` (`imagemap.swm.digital`, which has no public DNS) onto `IMAGE_PROXY_URL` (`https://images.swm.digital/image?u=...`) (#546).
- `require_identity` checks `episodePlayerId` in `get_titles` and `media.reference_id` in `get_tracks` so a redirected or stale page cannot silently return another episode (#24).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_seven.py` | Service loading, `DevicePairing` and `refresh_paired_device` (including omitted `refresh_token` and URL redaction), paired-to-cookie fallback and peer pairing adoption, Gigya JWT renewal, `parse_title_url`, `search`, `series_titles` and `_parse_episode_card` fallbacks, `DASH` vs `HLS` `disable_ad_rule`, `get_widevine_license` ticket redaction, and `imagemap.swm.digital` artwork proxying. |

Run: `uv run --group test pytest SEVEN/tests`.
