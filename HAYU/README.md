# HAYU: Hayu

Hayu is NBCUniversal's reality-TV subscription service outside the United States (`GEOBLOCK = ("US",)`), backed by the Accedo One catalogue API, Gigya authentication, and thePlatform MPX playback.
`HAYU` resolves episodic series from show, season, and episode URLs, supports anonymous show search, authenticates through Android TV device pairing or exported browser cookies, and licenses MPEG-DASH streams with Widevine.
User setup: [README](../README.md#hayu).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `HAYU` service hooks, `parse_title`, Gigya JWT and MPX token exchange (`gigya_jwt`, `mpx_token`), SMIL parsing (`_read_smil`, `_smil_playback`), and bounded MPX concurrency lock release (`_ConcurrencyLock`, `_NoRedirectSession`, `_release_concurrency_lock`). |
| `pairing.py` | `DevicePairing` (`start`, `poll`), `authorize_paired_device` proof encryption, `PairingDeniedError`, and `POLL_TIMEOUT_SECONDS`. |

## Flow

1. **Authenticate.** `authenticate` checks the cookie jar for `glt_<site_id>` and the `idp.hayu.com` `gmid` cookie, then tries any saved session in `_sessions` via `_authenticate_paired` (`authorize_paired_device` against `endpoints.pair_authorize`).
   When no paired session exists or `PairingDeniedError` is raised without a `glt_<site_id>` cookie, `_pair_interactively` pairs a new Android TV device and calls `_authenticate_paired`.
   Otherwise `authenticate` falls back to cookies and mints a token through `mpx_token`, which calls `gigya_jwt` (`endpoints.jwt`) and `endpoints.authorize`.
2. **Resolve titles.** `get_titles` rejects free-text `query` inputs and dispatches on `content_type`.
   A `show` URL calls `show_metadata`, which fetches `endpoints.show` (`show_payload`) and then `endpoints.season` (`season_items`) for every listed season.
   A `season` URL fetches `season_items`, resolves the parent show from the first episode via `episode_show` (`endpoints.episode`), and calls `show_details` (`endpoints.show`) on a best-effort basis for availability language and artwork (#300).
   An `episode` URL fetches `episode` (`endpoints.episode`) to read the parent `show.id` and calls `show_metadata` so every season of the show is listed (#236).
   `is_episode` keeps items where `subtype == "episode"` and `isTrailer` is not `True`, and `episode_title` builds `Series` of `Episode` items with `media_url` and `language_inferred` in `title.data`.
3. **Discover tracks.** `get_tracks` validates `title.data["media_url"]` on `link.theplatform.eu`, gets a token from `mpx_token`, and calls `_playback_smil` against `mpx.release_url`.
   `_playback_smil` extracts the MPD URL and `releasePid` (`_smil_playback`) and releases any `<head>` concurrency lock via `_release_concurrency_lock` in a `finally` block (#511).
   On `_PlaybackAuthRejectedError` from a paired token, `_retry_playback_with_cookies` retries once with browser cookies (#283).
   `DASH.from_url` parses the MPD with fallback `"unk"`, relabels `"unk"` and `"und"` `Audio` and `Video` tracks from `title.language`, stamps `hayu_release_pid` in `track.data`, and drops video tracks above 720p that carry an unlicensed per-tier `default_KID` (#419).
4. **Licence.** `get_widevine_license` reads `hayu_release_pid` from `track.data` and POSTs raw `challenge` bytes to `mpx.license_url` formatted with `mpx_token()` and `release_pid`.
   On HTTP `401` or `403`, it resets `_mpx_exp` to `0.0` so `mpx_token()` renews, then retries the challenge once (#598).
5. **Chapters.** `get_chapters` returns an empty `Chapters()` collection.
6. **Search.** `search` runs without login (`ANONYMOUS_SEARCH = True`), queries `endpoints.search`, validates the response with `api_payload`, and yields `SearchResult` items (`label="show"`) for `https://www.hayu.com/show/<id>`.
   Each result's `id` is that show URL, the same value as `url`, so passing it back opens the show (#638).

## Title references

`parse_title` requires `https://` on `HOSTS` (`hayu.com` or `www.hayu.com`) and accepts four path shapes:

- Show page, such as `https://www.hayu.com/show/10001` or `https://hayu.com/show/10001`.
- Season page, such as `https://www.hayu.com/show/season/20001`.
- Episode page, such as `https://www.hayu.com/show/episode/30001`, which resolves the whole show (#236).
- Legacy watch URL, such as `https://www.hayu.com/watch/episode/sample-show/sample-episode/30001`, which resolves as an episode URL.

`__init__` keeps inputs without a host and without an `http://` or `https://` prefix as `content_type == "query"` for `search`, and `get_titles` rejects them.
Bare numeric IDs, slug-only show URLs such as `https://www.hayu.com/show/sample-show`, player URLs such as `https://www.hayu.com/player/episode/30001`, and `http://` URLs are rejected.

## Authentication and session

- `AUTH_METHODS` is `("pairing", "cookies")`.
  Saved `pairing` state runs before `cookies`, while valid cookies remain retained in `_glt` and `self.session.cookies` for automatic fallback after pairing revocation in `authenticate`, `mpx_token`, or `get_tracks` (#231, #283).
- Cookie authentication requires the `idp.hayu.com` `gmid` cookie and `glt_<site_id>`, which `login_token` URL-decodes and trims before `"|"`.
  When `glt_<site_id>` changes, `authenticate` clears cached `_jwt` and `_mpx_token` so tokens from the previous account are dropped.
- `_sessions` uses `SessionStore.from_config("HAYU", required=False)` on private `services.HAYU.session_file` and stores `did` and `key`.
  `authorize_paired_device` derives a 32-byte AES-CBC key from `key` with PBKDF2-HMAC-SHA256 and encrypts `"{did}|{timestamp_ms}"` with `cipherMode` set to `"cryptojs"` to mint an MPX token guarded by `mpx.token_guard_seconds`.
  `_sessions.write` uses `strict=False`, and `_sessions.lock()` wraps `_pair_interactively` and re-reads disk with `from_disk=True` before it registers a new device (#279, #415).
- Interactive pairing shows `APPROVAL_URL` (`https://www.hayu.com/pair`) through `wait_for_approval` with a 5-second interval, a timeout taken from the registration reply's `pinExpiry` (milliseconds, corrected by the provider clock offset; a value more than `MAX_CLOCK_OFFSET_SECONDS` in the past or later than `MAX_APPROVAL_TIMEOUT_SECONDS` ahead is ignored and the 600-second default applies), and `POLL_TIMEOUT_SECONDS` (10 seconds, cut to the time left) per `DevicePairing.poll` request (#539).
  `DevicePairing` keeps that deadline on the monotonic clock: a poll after it sends no request and a key that arrives after it counts as pending, and a code already expired at registration reports `TIMED_OUT` and raises `No approval within 0s` before any approval is shown (#605).
  `poll_request` transient failures (`None`), HTTP `404`, and `200` payloads with an empty `key` all mean pending.
  `authorize_paired_device` raises `PairingDeniedError` on HTTP `400` with `errorCode == "5003_0000_0003"`, HTTP `401` or `403`, or `success: False` (#231, #334).
- Runs with `NoUserBridge` skip `authenticate` during `search` (`ANONYMOUS_SEARCH = True`) and stop at `ensure_user_present` in `_pair_interactively` before `DevicePairing.start` makes any network call (#331).

## Tracks and DRM

- `get_tracks` fetches an MPX SMIL XML document from `mpx.release_url` and parses the MPEG-DASH manifest via `DASH.from_url` with fallback `"unk"`.
- Every SMIL request on `link.theplatform.eu` acquires a single-stream concurrency lock in `<head><meta>` (`_CONCURRENCY_LOCK_FIELDS`).
  `_release_concurrency_lock` immediately POSTs to `/web/Concurrency/unlock` on a validated `theplatform.eu` HTTPS host using `_NoRedirectSession` (`max_retries=0`, `allow_redirects=False`), bounded by `_CONCURRENCY_UNLOCK_DEADLINE_SECONDS` (5 seconds) and `_CONCURRENCY_UNLOCK_WORKERS` (4 daemon threads), and logs a warning on failure (#511).
- Streams use Widevine (`get_widevine_license`).
  Newer episodes key each video tier under its own `default_KID` (`_key_id`) and Hayu's licence withholds the 1080p key on both L3 and L1 CDMs, so `get_tracks` removes `Video` tracks above 720p whose `default_KID` is absent from `<= 720p` tracks and keeps 1080p on single-key episodes (#419).
- Hayu's DASH manifests label streams `"und"` or `"unk"` and catalogue payloads carry no explicit language field.
  `availability_language` infers a language only when `show["availability"]` maps to a single valid language, `get_tracks` relabels `"und"` and `"unk"` `Audio` and `Video` tracks while leaving `Subtitle` languages untouched, and `language_inferred` clears `is_original_lang` on every track (#277, #300).

## Configuration

- `config.yaml`: `endpoints` (`show`, `season`, `episode`, `search`, `jwt`, `authorize`, `pair_register`, `pair_poll`, `pair_authorize`), `gigya` (`site_id`, `jwt_expiration`, `jwt_fields`), and `mpx` (`token_guard_seconds`, `release_url`, `license_url`).
- Private `services.HAYU` keys: `session_file`, optional when using browser cookies and required before pairing.

## Errors

| Raised | When |
| --- | --- |
| `ProviderUnavailableError` | Transient network, `429`, or `5xx` outage on `DevicePairing.start` or `authorize_paired_device`, which callers retry without re-pairing. |
| `ProviderTransportError` | Proxy, TLS, or URL fault on `DevicePairing.start`, `DevicePairing.poll`, or `authorize_paired_device`, so callers fail fast and dead proxies rotate. |
| `PairingDeniedError` | Stored pairing rejected in `authorize_paired_device`, which `authenticate` and `mpx_token` catch to fall back to cookies or start `_pair_interactively`. |
| `HTTPError` | Non-outage HTTP error on pairing registration, non-`404` poll status, or catalogue, search, and Gigya requests. |
| `UnsafeSessionFileError` | `session_file` or its `.lock` is a symlink, non-regular file, wrong owner, or not `0600`, so the user must fix the file path or permissions. |
| `RuntimeError` | `ensure_user_present` refuses interactive pairing under `NoUserBridge`, so the user must pair interactively first or supply browser cookies. |
| `ValueError` | Unsupported URL, missing `session_file` or `gmid` cookie, API error payload, empty episode list (#494), untrusted `media_url`, SMIL error, or sanitized playback and licence failures (#598). |

## Invariants and gotchas

- `_pair_interactively` writes `{"did", "key"}` before calling `_authenticate_paired` so a transient failure on the first token exchange does not lose the user's approval (#334).
- `DevicePairing.poll` calls `json.loads` with `parse_float=str` and `parse_int=str` because Hayu returns numeric `key` tokens whose exact text must feed PBKDF2 in `authorize_paired_device` (#231).
- `is_episode` ignores `isAvailable` because Hayu sets `isAvailable` to `False` on every item when catalogue requests run without user headers.
- `Episode.data["language_inferred"]` must stay on the title dict rather than on `self` because a `TitleCacher` hit skips `get_titles` and would otherwise leave `DASH.to_tracks` fallback streams marked `is_original_lang = True` (#300).
- `mpx.release_url` and `mpx.license_url` carry the MPX token in the query string, so `get_tracks`, `_playback_smil`, and `get_widevine_license` catch `RequestException`, raise URL-free `ValueError` messages (`from None`), and append `(HTTP 401)` or `(HTTP 403)` after a failed licence token retry so DownStream detects sign-in rejection (#226, #598).
- `_retry_playback_with_cookies` leaves the rejected `session_file` on disk, sets `_paired_state_denied = True` in memory, and falls back only on `_PLAYBACK_AUTH_REJECTIONS` (`invalidauthtoken`, `invalidtoken`), never on unrelated SMIL errors such as `ConcurrentStreams` (#283).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_hayu.py` | Loader discovery, `parse_title`, paired AES-CBC proof and poll timeouts, cookie fallback, SMIL concurrency-lock cleanup, language inference, per-tier >720p KID filtering, Widevine licence retry, anonymous search, artwork, and retry-log redaction. |

Run: `uv run --group test pytest HAYU/tests`.
