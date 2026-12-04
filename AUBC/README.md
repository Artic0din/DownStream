# AUBC: ABC iview

ABC iview is the Australian Broadcasting Corporation's free-to-air catch-up and on-demand service, geofenced to Australia (`GEOFENCE = ("AU",)`).
`AUBC` resolves movies and episodic series from show, season, and video URLs, supports anonymous keyword search, links an ABC Account through TV device pairing, and delivers Widevine-protected DASH, falling back to DRM-free HLS streams signed with short-lived Akamai tokens.
User setup: [README](../README.md#aubc).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `AUBC` service hooks, `parse_title_url`, v3 show and season pagination (`iter_show_episodes`, `iter_season_episodes`, `catalogue_entry`), program metadata mapping (`get_program`, `titles_from_program`), DASH selection and the 1080p probe (`dash_tracks`, `probe_1080`), the HLS fallback (`hls_tracks`), the DRM key and licence (`drm_customdata`, `get_widevine_license`), and HMAC-SHA256 HLS signing (`sign_manifest_url`). |
| `pairing.py` | `DevicePairing` (`start`, `poll`, `check`), `LinkedAccount`, `LinkStatusUnavailableError`, and `PROFILE_HOST` and `APPROVAL_HOSTS` URL checks. |

## Flow

1. **Authenticate.** `authenticate` acquires `_sessions.lock()`, reads any saved session from `_sessions`, and builds `DevicePairing` via `_device_pairing`.
   When a saved session exists, `DevicePairing.check` queries `ctv/status` on `profile_url` with `x-api-key` set from `profile_api_key`, and returns when `LinkedAccount.uid` matches the saved `uid` or repairs via `_pair_interactively` after remote unlinking (#240, #340).
   With no saved session, `_pair_interactively` checks `ensure_user_present`, calls `DevicePairing.start` (`ctv/link`), waits in `wait_for_approval` with `DevicePairing.poll`, and writes `{"device_id", "uid"}` to `_sessions`.
2. **Resolve titles.** `get_titles` rejects free-text `query` inputs.
   For a `show` URL, `get_show_titles` calls `show_episodes` and `iter_show_episodes`, which requests `endpoints.show` with `embed=seriesList,selectedSeries` and `include=episodeNumber,seriesNumber`, reuses `selectedSeries` when its ID matches, and follows remaining seasons and `videoEpisodes._links.next` pages through `get_season` and `get_season_page` (`endpoints.season`) (#56).
   For a `video` URL, `get_program` fetches `endpoints.metadata` and verifies `episodeHouseNumber`, then `titles_from_program` builds `Movies` when `format == "MOVIE"` or `Series` otherwise and consults `catalogue_entry` to replace title-parsed season and episode numbers when `href` links to a show (#431).
3. **Discover tracks.** `get_tracks` reads `streams` and `captions` from `title.data` and calls `get_program(title.id)` lazily for episodes resolved from `get_show_titles` (#56).
   `dash_tracks` reads the groups present from `("mpegdash-h265-cbcs", "mpegdash")`, or only `mpegdash` when `track_request.codecs` asks for codecs without HEVC, takes the highest key from `("1080", "720", "sd", "sd-low")` with an HTTPS URL in the first well-formed group that lists one, skipping a malformed group or URL, then calls `DASH.from_url` with `en-AU` fallback.
   When that key is `720` and the path ends in `/720.mpd`, `probe_1080` loads the sibling `1080.mpd` and uses it only when it has a 1080-line video and both manifests state the same `mediaPresentationDuration`.
   It then calls `drm_customdata` once so a refused DRM key falls back to HLS.
   A `RequestException`, `ProviderRequestError`, `ValueError`, or `SyntaxError` on this path, or a title with no DASH group, falls back to `hls_tracks` when an HLS group exists; otherwise the DASH error is raised.
   `hls_tracks` picks the first group present from `("hls-latest", "hls")` and the highest key present, signs the URL via `sign_manifest_url` (`endpoints.signer`), and calls `HLS.from_url`.
   When `captions["src-vtt"]` is set, it marks an existing matching WebVTT `Subtitle` as `cc = True` or adds a new `Subtitle` (`warn_only=True`).
4. **Licence.** `get_widevine_license` fetches a fresh DRM key with `drm_customdata` (the key expires about a minute after issue), posts the challenge to `endpoints.licence` with the key in the `customdata` header and `allow_redirects=False`, so a redirect is a refused licence instead of a key sent to another host, and returns the response bytes.
5. **Chapters.** `catalogue_episode` keeps each catalogue item's `cuePoints` list in `Episode.data["cue_points"]`.
   `get_chapters` maps each cue's `start`, whole seconds, to a chapter: `recap` to Recap, `opening-credits` to Intro, and `end-credits` to Credits.
   It skips other types, non-integer or negative starts, and a repeated start, and returns an empty `Chapters()` without cue points.
   The programme reply has no `cuePoints`, so a `video` URL resolved through `titles_from_program` gets no chapters.
6. **Search.** `search` runs without login (`ANONYMOUS_SEARCH = True`), queries `endpoints.search` with `keyword`, keeps `show` and `video` entities whose `_links` resolve to URLs accepted by `parse_title_url`, deduplicates URLs, and yields `SearchResult` items whose `id_` is the full `iview.abc.net.au` URL (#149).

## Title references

`parse_title_url` requires `https://` on `iview.abc.net.au` and accepts four URL shapes:

- Show page, such as `https://iview.abc.net.au/show/sample-show`.
- Browser season page, such as `https://iview.abc.net.au/show/sample-show/series/1`, which resolves the whole show across all seasons (#217).
- Direct video page, such as `https://iview.abc.net.au/video/AB1234C001S00`, where the house number has 4 or more alphanumeric characters.
- Nested show video page, such as `https://iview.abc.net.au/show/sample-show/series/1/video/AB1234C001S00`, which resolves that single video.

`__init__` keeps inputs without a host and without an `http://` or `https://` prefix, including colon titles such as `"Bluey: The Sign"` and `"HTTP: The Story of the Web"`, as `title_type == "query"` for `search`, and `get_titles` rejects them (#149, #211).
Bare house numbers, bare show slugs, `abc.net.au` URLs outside `iview.abc.net.au`, `/collection/` or `/programmes/` paths, and `http://` URLs are rejected.

## Authentication and session

- `AUTH_METHODS` is `("pairing",)`.
  ABC disables OIDC device linking on its production Android TV app, so `AUBC` uses the active `mylogin-api.abc.net.au` TV-link endpoints (`ctv/link` and `ctv/status`) with no OAuth access or refresh token (#240).
  Catalogue requests and `sign_manifest_url` remain public and do not send `device_id` or `uid`.
- `_sessions` uses `SessionStore.from_config("AUBC")` (`required=True`) on private `services.AUBC.session_file` and stores `device_id` and `uid` with `strict=False` inside `_sessions.lock()` (default 31-minute `SESSION_LOCK_TIMEOUT_SECONDS`) (#413, #415).
- `DevicePairing.start` validates `profile_url` against `PROFILE_HOST` (`mylogin-api.abc.net.au` with trailing `/`), validates `approval_url` against `APPROVAL_HOSTS` (`abc.net.au`, `www.abc.net.au`, `account.abc.net.au`), requires timezone-aware ISO timestamps for `time` and `expiryAt`, and polls every 5 seconds in `wait_for_approval` until `expires_in` (`expires_at=pairing.expires_at`) (#340, #524).
- `DevicePairing.check` returns `None` only when `ctv/status` responds with HTTP `404` and JSON `statusCode == 404` (unlinked or pending), returns `LinkedAccount` on `200`, and raises `LinkStatusUnavailableError` on `408`, `425`, `429`, `5xx`, or transient network errors (#340).
- Runs with `NoUserBridge` skip `authenticate` during `search` (`ANONYMOUS_SEARCH = True`) and stop at `ensure_user_present` in `_pair_interactively` before `DevicePairing.start` contacts ABC (#331).

## Tracks and DRM

- `sign_manifest_url` computes an HMAC-SHA256 signature with `SIGNING_KEY` over `"{signer_path}?ts={timestamp}&hn={house_number}&d={device}"`, requests a short-lived token from `endpoints.signer` via `provider_http.request`, and appends `hdnea=<token>` to the master HLS URL before `HLS.from_url` fetches it (#28, #492).
- `drm_customdata` posts the public `drm_client_id` to `endpoints.drm_jwt`, sends the returned JWT as a bearer token to `endpoints.drm_key`, and returns the reply's `license` field, the KeyOS customdata.
  The JWT carries only the client ID, and a paired account identifier changes neither it nor the key, so DASH playback does not use the paired session.
  The DRM key URL must be on `api.iview.abc.net.au` and the licence URL on `widevine.keyos.com`, as `pairing.py` pins `PROFILE_HOST`, so a changed endpoint cannot send the JWT, DRM key, or CDM challenge elsewhere.
- DASH needs a Widevine CDM; the manifests also list PlayReady, but `AUBC` implements only the Widevine licence.
  `__init__` keeps `ctx.obj.cdm`, and when `is_widevine_cdm` rejects it (PlayReady or no CDM) `dash_tracks` returns `None` so a title with an HLS group uses clear HLS; a DASH-only title keeps DASH so Unshackle names the missing Widevine CDM.
  The live 2026-12-04 manifests list 1080p for both DASH groups; 2160p is not offered.
- `AUBC.program` selects only the `playlist` entry with `type == "program"` so `preroll` entries drop without `OnSegmentFilter`; `get_tracks` ignores `mpegdash-h265`, `cmaf-drm-h265-hls`, and `fairplay` groups.
  `optional_object` normalizes `null` `captions` fields to `{}` and still raises on non-dict values (#212).

## Configuration

- `config.yaml`: `endpoints` (`metadata`, `show`, `season`, `signer`, `search`, `drm_jwt`, `drm_key`, `licence`), `device` (signer device parameter), `drm_client_id` (public client ID for the DRM JWT), `profile_url` (`mylogin-api.abc.net.au` base URL), and `profile_api_key` (public TV-app `x-api-key` header) (#535).
- Private `services.AUBC` keys: `session_file`, a required owner-only `0600` path outside the repository.

## Errors

| Raised | When |
| --- | --- |
| `LinkStatusUnavailableError` | Transient network error or HTTP `408`, `425`, `429`, or `5xx` in `DevicePairing.check` during `authenticate`, which callers retry without re-pairing (#340). |
| `ProviderUnavailableError` | Transient outage on `DevicePairing.start`, `sign_manifest_url`, show-catalogue lookup in `catalogue_entry`, or the DRM key or licence request in `get_widevine_license`, which callers retry (#492, #508). |
| `ProviderTransportError` | Proxy, TLS, or URL fault on pairing, link status, `sign_manifest_url`, or `catalogue_entry`, so callers fail fast (#340, #508). |
| `HTTPError` | Non-outage `4xx` on `sign_manifest_url` without the request URL, `get_program`, `iter_show_episodes`, `get_season_page`, or `search`. |
| `UnsafeSessionFileError` | `session_file` or its `.lock` is a symlink, non-regular file, wrong owner, or not `0600`, so the user must fix the file path or permissions. |
| `RuntimeError` | `ensure_user_present` refuses interactive pairing under `NoUserBridge`, so the user must pair interactively first. |
| `ValueError` | Unsupported URL, mismatched `episodeHouseNumber` or saved `uid`, naive pairing timestamps, repeated `_links.next` page, missing `program` or HLS stream, non-HTTPS URL, or a DRM key or licence URL off its approved host. |
| `ValueError` (DRM) | "ABC iview refused the DRM key request" or "ABC iview refused the Widevine licence request": a non-200 DRM key or licence reply, which Unshackle classifies as a DRM error, not a sign-in failure. |

## Invariants and gotchas

- `authenticate` calls `DevicePairing.check` while `wait_for_approval` calls `DevicePairing.poll`.
  `poll` catches `LinkStatusUnavailableError` and returns `None` to keep a 30-minute approval wait alive across transient faults, whereas `authenticate` lets `LinkStatusUnavailableError` raise so an outage never marks a still-linked saved device `SESSION_REJECTED` (#340).
- Single-video `/api/programs/{id}` responses carry no integer season or episode numbers, so `titles_from_program` calls `catalogue_entry` when `href` matches `programs/<show>/<house_number>` and stops iterating `iter_show_episodes` at the first match so a broken later page cannot discard it (#431).
- `catalogue_entry` falls back to `EPISODE_TITLE_RE` only on a non-`429` `4xx`, `ValueError`, or missing episode.
  `429`, `5xx`, and network errors raise `classify_error` so a catalogue outage retries instead of saving an unprefixed episode title as `S00E00` (#508).
- `sign_manifest_url` never uses `response.raise_for_status()`, because the `/auth/hls/sign` URL path contains `"auth"`, which Unshackle and DownStream would misclassify as a sign-in failure (#492).
- When `EPISODE_TITLE_RE` matches an episode titled only `"Series 1 Episode 3"`, `catalogue_episode` leaves `name` as `None` instead of using `displaySubtitle` or `title`, which matches the video-URL path (#340).
- `get_season_page` rejects any `href` with a scheme, netloc, or path outside `/series/`, and `iter_season_episodes` tracks `seen_pages` to stop infinite `_links.next` loops.

## Tests

| File | Covers |
| --- | --- |
| `tests/test_aubc.py` | Loader discovery, `parse_title_url` and `HTTP:` search queries, `/v2/search`, v3 show pagination, video-URL `catalogue_entry` numbering and outage errors, `sign_manifest_url` HMAC and redacted errors, captions, and artwork. |
| `tests/test_aubc_pairing.py` | `DevicePairing` `ctv/link` and `ctv/status`, `poll` versus `check` outage behaviour, URL and timezone validation, remote-unlink repair, `NoUserBridge` guard, and `SessionStore` write-failure warnings. |

Run: `uv run --group test pytest AUBC/tests`.
