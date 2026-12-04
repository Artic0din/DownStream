# NINE: 9Now

9Now is Nine Network's Australian free-to-air catch-up and on-demand streaming platform (`GEOFENCE = ("AU",)`, `ALIASES = ("9NOW",)`).
`NINE` resolves episodic series from show and episode URLs, supports anonymous series search, authenticates with 9Now's six-digit TV activation flow, and delivers Brightcove MPEG-DASH streams protected by Widevine or PlayReady, or clear when unencrypted.
User setup: [README](../README.md#nine).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `NINE` service hooks, host-scoped bearer requests and `401` refresh (`_provider_get`), Next.js Flight page parsing (`FLIGHT_RE`, `_extract_payload`), Melbourne air-date conversion (`_melbourne_date`), Brightcove playback, DRM hooks, and cue-point chapters (`_playback_chapters`). |
| `pairing.py` | `DevicePairing` (`start`, `poll`, `refresh`), `PairedSession`, `RefreshDeniedError`, `DENIED_STATUSES`, and `_service_url` host and path validation. |

## Flow

1. **Authenticate.** `authenticate` acquires `_sessions.lock()` and reads `_sessions`.
   When a saved session has `expires_at > time.time() + ACCESS_TOKEN_GUARD` (60 seconds), `_install_saved_session` sets `_access_token` offline with no HTTP call (#241, #339).
   Otherwise `_renew_session` opens a temporary `clone_session(self.session)`, tries `DevicePairing.refresh` (`api/device/refresh-token`) when saved state exists, falls back on `RefreshDeniedError` to `_pair_interactively` (`DevicePairing.start` at `api/device/code` and `wait_for_approval` with `DevicePairing.poll` at `api/device/token`), installs `_access_token`, and writes `{"access_token", "expires_at", "refresh_token"}` to `_sessions`.
2. **Resolve titles.** `get_titles` matches `self.title` against `SHOW_RE` (whole string) or `TITLE_RE` (scheme, netloc, and path only) (#105, #218).
   A show URL calls `_show_episodes`, which fetches `endpoints.show` via `_provider_get`, skips seasons with `episodeCount == 0`, and fetches `endpoints.season_episodes` (`take=500`) for each remaining season.
   An episode URL fetches the HTML page at `endpoints.page` via `_provider_get` and extracts the embedded season payload from Next.js `self.__next_f.push` scripts via `_extract_payload` and `_find_payload`.
   Both paths call `_season_episodes` to return `Series` of `Episode` objects with `zfill(4)` IDs and `brightcove_id` in `title.data`.
3. **Discover tracks.** `get_tracks` fetches `endpoints.player_config` once per service instance to cache `_policy_key` (`video_cloud.policy_key`) (#218), then calls `endpoints.playback` on `self.session` with `Accept: application/json;pk=<policy_key>`.
   It selects an `application/dash+xml` source (preferring `https://` first and the highest `key_systems` count second), stores per-system `license_url` entries in `_license_urls`, parses tracks via `DASH.from_url`, merges WebVTT `text_tracks`, and stores `_playback_chapters(playback)` in `_chapters[video_id]` (#339, #556).
4. **Licence.** `get_widevine_license` calls `_request_license` for `com.widevine.alpha` (`Content-Type: application/octet-stream`), and `get_playready_license` calls `_request_license` for `com.microsoft.playready` (`Content-Type: text/xml; charset=utf-8`), and `_request_license` POSTs raw `challenge` bytes to the URL in `_license_urls`.
5. **Chapters.** `get_chapters` returns `_chapters.get(video_id, Chapters())` for `title.data["brightcove_id"]`, built from Brightcove `CODE` cue points in `_playback_chapters` (#556).
6. **Search.** `search` runs without login (`ANONYMOUS_SEARCH = True`), queries `endpoints.search` via `_provider_get`, reads only rails with `title == "Search results"`, filters `tv-series` items whose `https://www.9now.com.au/<slug>` URL matches `SHOW_RE`, deduplicates URLs, and yields `SearchResult` items (#152).

## Title references

`get_titles` accepts two `https://` URL shapes on `9now.com.au` or `www.9now.com.au`:

- Show page (`SHOW_RE`), such as `https://www.9now.com.au/sample-show` or `https://9now.com.au/sample-show/`, which lists every available season (#105).
- Episode page (`TITLE_RE`), such as `https://www.9now.com.au/sample-show/season-1/episode-1` or `https://www.9now.com.au/sample-show/season-1/episode-1?autoplay=1`, which strips any query or fragment and lists that episode's season (#218).

`__init__` stores `self.title` unvalidated for `search`, and `get_titles` fails closed on non-matching text (#152).
Season-only URLs such as `https://www.9now.com.au/sample-show/season-1`, show URLs with queries such as `https://www.9now.com.au/sample-show?tab=clips`, bare slugs or IDs, and `http://` URLs are rejected.

## Authentication and session

- `AUTH_METHODS` is `("pairing",)`.
- `_sessions` uses `SessionStore.from_config("NINE")` (`required=True`) on private `services.NINE.session_file` and stores `access_token`, `expires_at`, and `refresh_token` with `strict=False` (#415).
  `_sessions.lock()` wraps `authenticate` and the `401` refresh block in `_provider_get`.
- When `_provider_get` receives HTTP `401` with an active `_access_token`, it locks `_sessions`, adopts any fresher `access_token` written by a concurrent run (#339), otherwise calls `_renew_session`, retries the GET once, and holds `_authentication_recovery_pending` until a non-search `tv-api.9now.com.au` request returns `2xx` (#294).
- `_renew_session` runs pairing and refresh calls on a closed-after-use `clone_session(self.session)` that inherits proxies and `trust_env`.
  `DevicePairing` validates `login_url` (`https://login.nine.com.au`, empty path) and `approval_url` (`https://www.9now.com.au/activate`) via `_service_url`, then polls `DevicePairing.poll` at the server-supplied `interval` up to `expires_in` (`expires_at=pairing.expires_at`) (#339, #524).
  `poll_request` transient `None` results and `200` with `{"error": "Authorization pending"}` mean pending, while `DENIED_STATUSES` (`400`, `401`, `403`, `422`) raise `ValueError` in `poll` and `RefreshDeniedError` in `refresh`, which keeps the saved `refresh_token` when a refresh reply omits a new one.
- Runs with `NoUserBridge` skip `authenticate` during `search` (`ANONYMOUS_SEARCH = True`) and stop at `ensure_user_present` in `_pair_interactively` before `DevicePairing.start` requests a code (#331).

## Tracks and DRM

- `get_tracks` fetches Brightcove playback JSON using `Accept: application/json;pk=<policy_key>` and parses the chosen `application/dash+xml` manifest with `DASH.from_url`.
- Protected titles expose Widevine and PlayReady in `source["key_systems"]`, while unencrypted titles omit `key_systems` and need no CDM.
  Verified live quality reaches 720p, 1080p is unverified, and 2160p is not offered.
- `_season_episodes` stamps `en-AU` on every `Episode`.
  Out-of-band `text_tracks` (`captions` or `subtitles` with `text/vtt` or `text/webvtt`) upgrade `http://` URLs to `https://`, deduplicate against manifest WebVTT tracks, and set `cc = (kind == "captions")`.
  `_playback_chapters` converts `CODE` cue points (`Intro`, `Recap`, `Credits`, and `Chapter <N>`) from seconds to rounded integer milliseconds and skips `AD` cues, non-finite or out-of-range times, duplicates, and invalid UTF-8 (#556).

## Configuration

- `config.yaml`: `login_url`, `client_id`, `approval_url`, `brightcove` (`account_id`, `player_id`), and `endpoints` (`page`, `player_config`, `playback`, `show`, `season_episodes`, `search`).
- Private `services.NINE` keys: `session_file`, a required owner-only `0600` path outside the repository.

## Errors

| Raised | When |
| --- | --- |
| `ProviderUnavailableError` | Transient network, `429`, or `5xx` outage on `DevicePairing.start` or `DevicePairing.refresh`, which callers retry without re-pairing (#497). |
| `ProviderTransportError` | Proxy, TLS, or URL fault on `DevicePairing.start`, `DevicePairing.poll`, or `DevicePairing.refresh`, so callers fail fast (#339, #497). |
| `RefreshDeniedError` | `DevicePairing.refresh` received `DENIED_STATUSES`, which `_renew_session` catches to start `_pair_interactively`. |
| `HTTPError` | Non-`404` catalogue error or HTTP failure on `endpoints.page`, Brightcove `player_config` and `playback`, or licence POSTs. |
| `UnsafeSessionFileError` | `session_file` or its `.lock` is a symlink, non-regular file, wrong owner, or not `0600`, so the user must fix the file path or permissions. |
| `RuntimeError` | `ensure_user_present` refuses pairing under `NoUserBridge`, or `_request_license` lacks a URL for the requested DRM system. |
| `ValueError` | Unsupported URL, `404` or empty show, untrusted host in `_provider_get`, denied pairing code, missing Flight payload, missing DASH manifest, or unsupported caption `mime_type`. |

## Invariants and gotchas

- `_season_episodes` sets `air_date` and `year` only when `season_number >= 1900`, and `_melbourne_date` converts the UTC `airDate` instant to `AIR_DATE_ZONE` (`Australia/Melbourne`) or keeps `air_date[:10]` when unparseable (#109, #110, #432).
  Numbered seasons leave `air_date` and `year` as `None` so Unshackle names episodes `SxxExx` instead of by date and does not split one show across air-year folders.
- Older 9Now seasons use integer episode IDs below `1000`, which Unshackle's `Title` constructor rejects as too short, so `_season_episodes` formats `id_` with `str(episode_id).zfill(4)` (#105).
- `SHOW_RE` rejects query strings because `?tab=clips` changes show-page content, whereas `get_titles` strips queries and fragments before matching `TITLE_RE` because browser-copied episode URLs carry `?autoplay=1` (#218).
- `_show_episodes` fetches one page of `take=500` episodes per season (`endpoints.season_episodes`) without `skip` pagination.
- Zero-hit queries on `endpoints.search` omit the `"Search results"` rail and return curated promotional rails instead, so `search` ignores every rail whose `title` is not `"Search results"` (#152).
- `_provider_get` sends `Authorization: Bearer` only to `www.9now.com.au` and `tv-api.9now.com.au` and raises `ValueError` on any other host (#241), so Brightcove config, playback, and licence calls must use `self.session` directly.
- `get_tracks` writes `_chapters[video_id]` at the end of the method so a failed manifest or caption check does not clobber cached chapters (#556).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_nine.py` | Loader discovery, `config.yaml` parity, `"Search results"` rail filtering, RSC Flight extraction, `tv-api` multi-season resolution, `zfill(4)` IDs, Melbourne air dates, `_policy_key` caching, DRM source selection, captions, chapters, and artwork. |
| `tests/test_nine_pairing.py` | `DevicePairing` start, poll, and refresh, outage versus `ProviderTransportError` and `DENIED_STATUSES`, `ACCESS_TOKEN_GUARD`, `_provider_get` host guard and `401` refresh or peer adoption, `NoUserBridge` guard, and `SessionStore` write failures. |

Run: `uv run --group test pytest NINE/tests`.
