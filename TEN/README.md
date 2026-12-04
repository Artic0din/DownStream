# TEN: 10 Play

`TEN` resolves movies, single episodes, and multi-season series catalogues from 10 Play in Australia (`GEOFENCE = ("au",)`).
It authenticates exclusively through 10 Play TV pairing stored in `session_file` (`AUTH_METHODS = ("pairing",)`).
Streams are DRM-free HLS delivered through Google DAI with stitched ad segments filtered out, requiring no CDM.
User setup: [README](../README.md#ten).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `class TEN` hooks (`cli`, `authenticate`, `search`, `get_titles`, `get_tracks`, `get_chapters`), `_page_data`, `_assigned_json`, `_page_series`, `_authenticated_get`, and `_is_ad_segment`. |
| `pairing.py` | `DevicePairing` (`start`, `poll`), `auth_header` (`X-Network-Ten-Auth` timestamp encoder), `_provider_url`, and `_positive_int`. |
| `config.yaml` | `headers` (`User-Agent`), `endpoints` (`pair`, `pair_status`, `refresh`, `videos`), and `pairing` (`app_version`). |

## Flow

1. **Authenticate.** `authenticate` calls `_ensure_fresh_access_token`, which locks `_sessions` (`SessionStore`), reuses `accessToken` while `expiresAt` exceeds `TOKEN_EXPIRY_MARGIN` (`60` seconds), renews via `_refresh_session` (`POST` to `endpoints.refresh` with `X-Network-Ten-Auth`), and falls back to `_pair_interactively` when missing or rejected (`400`, `401`, `403`) (#245).
2. **Resolve titles.** `get_titles` matches `TITLE_RE`, calling `_episode` (`GET` on `{endpoints.videos}/{video_id}`) for episode URLs, or `_page_data` (`const showPageData = `) for show and movie pages: pages with `seasonList` build episodes straight from `{SHOW_CATALOGUE_URL}/{slug}/episodes/{season_slug}` cards via `_page_series` (#433), while other pages load `{SHOW_CATALOGUE_URL}/{show_id}` via `_show` and dispatch to `_movie` or `_series`.
3. **Discover tracks.** `get_tracks` validates `title.data["playbackApiEndpoint"]` with `_provider_url`, sends `_authenticated_get` (`device=Tv`, `platform=vidaa`, `appVersion=v1`), posts `dai.contentSourceId`, `dai.videoId`, and optional `X-DAI-AUTH` (`auth-token`) to Google DAI with `include_credentials=False`, parses `stream_manifest` via `HLS.from_url(..., self.session).to_tracks(language="en")`, stamps `video.data["audio_language"] = "en"`, and sets `track.OnSegmentFilter = self._is_ad_segment`.
4. **Chapters.** `get_chapters` returns an empty `Chapters` collection, ignoring unverified DAI `time_events_url` ad cuepoints (#26).
5. **Search.** `ANONYMOUS_SEARCH` is `True` (#343).
   `search` probes `https://10.com.au/{slug}` via `_page_data` first and then fetches `SEARCH_URL` (`https://10.com.au/search?query=...`) to decode `const searchLandingPageData = `, keeping any valid direct match if `SEARCH_URL` fails (#60).
   Each result's `id` is its `TITLE_RE` title URL, the same value as `url`, so passing it back opens the title (#552).

## Title references

- Show or movie URL (`TITLE_RE`, HTTPS on `10.com.au` or `www.10.com.au`, optional trailing slash): `https://10.com.au/example-show` or `https://www.10.com.au/example-movie` (#217).
- Episode URL (`season-` and `episode-` segment prefixes are both optional in `TITLE_RE`): `https://10.com.au/example-show/episodes/season-1/episode-1/tpv000000example`.
- Rejected shapes: `http://` URLs, `10play.com.au` URLs, bare video IDs (`tpv000000example`), season-only URLs (`/example-show/episodes/season-1`), and `/extras/` or `/articles/` paths (#60).

## Authentication and session

- `AUTH_METHODS` is `("pairing",)`.
- `_sessions = SessionStore.from_config("TEN")` requires an absolute `services.TEN.session_file` outside the repository, locks `.lock` for up to `SESSION_LOCK_TIMEOUT_SECONDS` (`1860` seconds), and writes with `strict=False` (#313, #328, #415, #513).
- `_normalize_session` and `_session_identity` store and validate `accessToken`, `refreshToken`, `expiresIn` (whole-number floats coerced to `int` via `_positive_int`), and `expiresAt`, merging renewal replies over existing state via `{**state, **payload}` (#26, #247).
- `_ensure_fresh_access_token` renews when `expiresAt <= time.time() + TOKEN_EXPIRY_MARGIN` or when `_authenticated_get` passes `force=True` after HTTP `401`, adopting a newer `accessToken` already written by a peer run before refreshing (#343).
- During a non-forced refresh outage (`ProviderUnavailableError` from network errors or HTTP `408`/`425`/`429`/`5xx`), `_ensure_fresh_access_token` keeps a saved token while `expiresAt > time.time()`, and raises `ProviderUnavailableError` instead of pairing once `expiresAt` has passed (#343, #492).
- `DevicePairing.start` posts Android TV metadata (`app_version`, random UUID `deviceIdentifier`) with `X-Network-Ten-Auth: auth_header()` to `endpoints.pair`, computes `expires_in` from epoch `expiry`, and prompts with `APPROVAL_URL` (`https://10.com.au/activate`) and `POLL_INTERVAL` (`5` seconds) (#245, #524).
- `DevicePairing.poll` posts `code`, `deviceIdentifier`, and `expiry` to `endpoints.pair_status`, returning `None` on transient `poll_request` failures or `payload.get("success") is False`, and raising `ValueError` on non-`200` replies or missing `jwt` fields.
- Runs with `NoUserBridge` execute `search` anonymously without `authenticate`, reuse or renew valid saved sessions, and fail in `ensure_user_present` before `DevicePairing.start` contacts `10.com.au` when pairing is needed (#331, #343).

## Tracks and DRM

- Streams are unencrypted `HLS` manifests resolved via Google DAI VOD (`https://dai.google.com/ondemand/v1/hls/content/{source_id}/vid/{video_id}/stream`), using no DRM and no CDM.
- Verified quality in `README.md` is `540p` (`720p` and `1080p` are unverified, and `2160p` is not offered).
- `get_tracks` passes `ORIGINAL_LANGUAGE` (`"en"`) to `to_tracks` and sets `video.data["audio_language"] = "en"` on each `Video` track because 10 Play muxes audio inside its HLS video variants.
- Every track sets `track.OnSegmentFilter = self._is_ad_segment`, dropping segments whose `uri` contains `AD_HOST` (`"redirector.googlevideo.com"`).

## Configuration

- `config.yaml`: `headers.User-Agent` (applied to `self.session.headers` in `__init__`), `endpoints.pair`, `endpoints.pair_status`, `endpoints.refresh`, `endpoints.videos`, and `pairing.app_version`.
- `SHOW_CATALOGUE_URL` (`https://10.com.au/api/shows`), `SEARCH_URL` (`https://10.com.au/search`), and `APPROVAL_URL` (`https://10.com.au/activate`) are module constants.
- Private `services.TEN` keys: `session_file` (required owner-only `0600` path outside the repository).

## Errors

| Raised | When |
| --- | --- |
| `ProviderUnavailableError` | `DevicePairing.start` or `_refresh_session` hits a retryable network or `408`/`425`/`429`/`5xx` outage when `expiresAt` is no longer valid (#492, #514), so callers should retry later without re-pairing. |
| `ProviderTransportError` | Pairing or renewal hits a proxy, TLS, or invalid-URL fault (#391, #514), so callers should fix TLS or rotate the proxy. |
| `UnsafeSessionFileError` | `session_file` or `.lock` is a symlink, non-regular file, wrong owner, or not `0600` (#507, #513), so callers must fix file ownership and permissions. |
| `SessionFileBusyError` | Another run holds `.lock` past `SESSION_LOCK_TIMEOUT_SECONDS` (#313, #513), so callers should retry after the active run finishes. |
| `SessionFileLockError` | The `.lock` file cannot be opened or locked (#513), so callers must check directory permissions. |
| `RuntimeError` | `ensure_user_present` blocks interactive pairing under `NoUserBridge` (#331), so an operator must pair interactively first. |
| `HTTPError` | `_request` receives a status outside `200`/`201` or `_page_data`, `search`, or `get_tracks` receives a non-`ok` response, raising status-only messages that omit response bodies (#75). |
| `ValueError` | `TITLE_RE` rejects `self.title`, `_provider_url` rejects a non-HTTPS or off-host URL (#75, #343), `showPageData` or `searchLandingPageData` is missing, `_number` rejects an invalid season or episode integer (#217, #433), `DevicePairing` receives an expired code, or `session_file` holds invalid JSON (#507). |

## Invariants and gotchas

- `GEOFENCE` is lowercase `("au",)` on `TEN` rather than uppercase.
- `_provider_url` restricts `endpoints.pair`, `endpoints.pair_status`, `endpoints.refresh`, `playbackApiEndpoint`, and every `_authenticated_get` call strictly to `https://10.com.au`, and `Authorization: Bearer` is passed per-request so Google DAI requests (`include_credentials=False`) never receive `Authorization` or `X-Network-Ten-Auth` (#75, #343).
- `_authenticated_get` repairs a rejected token with `_ensure_fresh_access_token(force=True)` at most once on HTTP `401` and never on HTTP `403` (#294).
- `_page_series` builds `Episode` items directly from season-catalogue `"Episodes"` cards (`urlCode`, `SEASON_SLUG_RE`, `EPISODE_LINK_RE` with `EPISODE_TITLE_RE` fallback for slugged episode links, and `removeprefix(f"{show_title} - ")`) instead of requesting `/api/v1/videos/{id}` per episode (#343, #433).
- `_number` validates season and episode numbers with `minimum=0, allow_str=True` so missing, negative, or non-numeric values raise `ValueError` instead of becoming `S00/E00` (#217).
- `_assigned_json` parses `const showPageData = ` and `const searchLandingPageData = ` with `json.JSONDecoder().raw_decode` because episode descriptions can contain JavaScript assignment delimiters (#60).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_ten.py` | Service loading, anonymous `search` and direct-slug fallback, `authenticate` renewal/outage/unsaved-write handling, `_authenticated_get` host guard and single `401` repair, `_page_series` replay against `tests/fixtures/season_catalogues.json`, `_movie` and `_episode`, DAI `get_tracks` and `_is_ad_segment`, `get_chapters`, and artwork. |
| `tests/test_ten_pairing.py` | `DevicePairing.start` and `poll`, `X-Network-Ten-Auth` signing, whole-float `expiresIn` coercion, `_provider_url` guards, transient poll retries, and fast failure on expired codes or TLS/proxy faults. |

Run: `uv run --group test pytest TEN/tests`.
