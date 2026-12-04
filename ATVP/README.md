# ATVP: Apple TV+

Apple TV+ (`ATVP`) serves regional Apple TV storefronts (`default_country` or the `itua` cookie, with no `GEOFENCE`) and resolves movies (`Movies`), shows, and single episodes (`Series`) across Apple TV+ subscriptions, subscribed Apple TV Channels, and owned iTunes Store purchases.
It authenticates exclusively with browser cookies and licenses HLS streams with PlayReady (`get_playready_license`) or Widevine (`get_widevine_license`), whichever the configured CDM uses (#603).
User setup: [README](../README.md#authentication-and-cdm).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `ATVP` service class, `PlaybackData`, `LICENCE_STATUS_REASONS`, `parse_title`, `_guard_account_token`, `_load_web_config`, UTS catalogue and entitlement checks, store-wide `search` and `_purchases`, `_itunes_playback`, `_prefer_apple_cdn`, `get_playready_license`, `get_widevine_license`, and their shared `_licence` |

## Flow

1. **Authenticate.** `ATVP.authenticate` calls `super().authenticate`, emits `AuthenticationState.READY`, resolves `country` from `service_default(self, "default_country")` or `_cookie("itua")`, reads `_user_token` from `_cookie("media-user-token")`, emits `AuthenticationState.SESSION_PRESENT`, installs `_guard_account_token` on `self.session.send`, and calls `_load_web_config(country, cookie_session=True)` (#109, #551).
   `_load_web_config` fetches `endpoints.home`, parses `<script id="serialized-server-data">` (`SERVER_DATA_RE`) for `api_base`, `_developer_token`, and `api_params` (overriding `locale` when `default_language` is set), and sets `Origin` and `Referer` on `self.session.headers` (#30, #101, #551).
2. **Resolve titles.** `ATVP.get_titles` checks `TITLE_RE`, then probes `_content("show")`, `_content("movie")`, and `_content("episode")` (`endpoints.show`, `endpoints.movie`, `endpoints.episode`), advancing on HTTP `404` and emitting `AuthenticationState.AUTHENTICATED` on `200` (#30, #183).
   Shows compute `_entitled_show_ids` from returned `playables`, paginate `endpoints.episodes` (`PAGE_SIZE = 10`, `nextToken="{offset}:{PAGE_SIZE}"`) up to `totalEpisodeCount` in `_episodes`, and filter to entitled seasons or episodes (#393, #533), while unentitled or punchout-only shows, movies, and episodes return empty `Movies([])` or `Series([])` (#533).
3. **Discover tracks.** `ATVP.get_tracks` fetches `endpoints.playables` (`_playables`), filters to `canonicalId == title_id`, selects the first `_is_streamable` playable, and emits `AuthenticationState.AUTHENTICATED` (#528, #532).
   Subscription and channel playables stash `assets.hlsUrl`, `assets.fpsKeyServerUrl`, and `assets.fpsKeyServerQueryParameters` in `_playback[title_id]` with `is_external=True`, whereas iTunes purchases (`isItunes is True`) run `_itunes_playback` (`kind == "redownload"` in `itunesMediaApiData.personalizedOffers`, preferring `variant == "HD"`, with `MZPlayLocal` `fpsRequest` and `is_external=False`, #528).
   `HLS.from_url(...).to_tracks(language=title.language)` parses the master playlist, and `_prefer_apple_cdn` deduplicates CDN alternates while preserving `tracks.manifest_url` (#161, #338).
4. **Licence.** `ATVP.get_playready_license` (`key-system: "com.microsoft.playready"`, `PLAYREADY_FORMATS`) and `ATVP.get_widevine_license` (`key-system: "com.widevine.alpha"`, `WIDEVINE_FORMATS`) share `_licence`, which fetches the track's media playlist in `_pssh_uri` (`provider_http.request`, then `m3u8.loads`) to extract that system's `data:text/plain` base64 key URI, `POST`s `streaming-request` JSON (`lease-action: "start"`, `adamId`, `svcId`, `isExternal`) to `playback["licence_url"]` with `_credentials(...)` and `allow_redirects=False`, checks integer `status` against `LICENCE_STATUS_REASONS`, and returns `license` (#30, #528, #593, #603).
5. **Chapters.** `ATVP.get_chapters` returns an empty `Chapters()`.
6. **Search.** `ANONYMOUS_SEARCH = False` because entitlement checks and purchase listings require `media-user-token` (#528).
   Searching for `"purchases"` (`PURCHASES_QUERY`) paginates `endpoints.purchases` (`PURCHASE_PAGE_SIZE = 100`, `X-Apple-Store-Front: "{sf}-1,42"`) for `movies` and `tv-shows` and maps iTunes IDs to `umc.cmc.*` entries in batches of `LOOKUP_BATCH` (`50`) via `endpoints.lookup` (#528).
   Other queries call `endpoints.search` with `pfm="appletv"` (`SEARCH_PLATFORM`) and `topResultsOnly="true"`, keeping `Show` and `Movie` items that pass `_entitled_playable` (`endpoints.show` for shows, `endpoints.playables` for movies) and labelling purchases and non-`APPLE_TV_CHANNEL` channels via `_source_label` (#528, #532).

## Title references

Accepted by `ATVP.parse_title` (`TITLE_RE`):

- Bare canonical ID: `umc.cmc.1example2show3id4`
- Show URL (optional two-letter storefront): `https://tv.apple.com/au/show/example-show/umc.cmc.1example2show3id4`
- Movie URL: `https://tv.apple.com/au/movie/example-movie/umc.cmc.5example6film7id8`
- Episode URL (#183): `https://tv.apple.com/episode/example-episode/umc.cmc.9example0ep1id2?showId=umc.cmc.1example2show3id4`

`ATVP.__init__` keeps non-URL free text (including `"purchases"` and colon titles like `"HTTP: ..."`) on `self.title_id` for `search()`, and `get_titles` fails closed when `TITLE_RE.fullmatch` does not match (#153).
`http://` URLs, non-`tv.apple.com` hosts, `/season/` or `/person/` or `/room/` paths, and numeric iTunes `adamId` values are rejected.

## Authentication and session

- `AUTH_METHODS = ("cookies",)` with no credentials login, no device pairing (`wait_for_approval` is unused), and no `SessionStore` or `session_file`.
- `_cookie` requires `media-user-token` and (unless `default_country` is set) `itua` from cookie domains matching `APPLE_HOST_RE` (`apple.com` or `*.apple.com`), ignoring foreign-domain cookies (#294, #551).
- `Authorization` and `media-user-token` are never placed on `self.session.headers` (#101).
  `_credentials(url)` attaches them per request only when `parse_secure_url(url, domains=("apple.com",))` passes, and `_guard_account_token` wraps `self.session.send` (`_apply_account_token`) so off-host or `http://` hops strip both headers and `media-user-token=` from `Cookie`, restoring `_held_account_headers` only if a redirect returns to HTTPS `apple.com` (#109).
- HTTP `401` on `endpoints.home` (`cookie_session=True`), `show`, `movie`, `episode`, `episodes`, `playables`, `search`, `purchases`, `lookup`, or either licence call calls `_reject_session`, which emits `AuthenticationState.SESSION_REJECTED` and raises `RuntimeError` (#421, #504).
- Headless `NoUserBridge` runs work normally when cookies are valid and fail immediately without interactive prompts when cookies are missing or rejected.

## Tracks and DRM

- Manifests are HLS master playlists parsed by `HLS.from_url(url=manifest_url, session=self.session).to_tracks(language=title.language)`.
- PlayReady (`.prd`) and Widevine (`.wvd`) are both supported; Unshackle picks the media playlist's key for the configured CDM, and the PlayReady path is unchanged (#603).
  Widevine sends a plain challenge: ATVP defines no `get_widevine_service_certificate`, so no privacy-mode certificate is requested.
  Because Apple puts the PSSH in media-playlist `#EXT-X-KEY` or `#EXT-X-SESSION-KEY` tags (FairPlay, PlayReady, and Widevine side by side) rather than the master playlist, `_pssh_uri` fetches `self._track_url(track)` during the licence call.
- Quality reaches 1080p on verified paths (`2160p` unverified).
  Per-key licence refusals report `LICENCE_STATUS_REASONS` (`-1001` invalid PSSH, `-1002` quality not owned, `-1021` L1 required or revoked key, #593).
- `_prefer_apple_cdn` groups tracks by `_alternate_key` (including HLS `#EXT-X-MEDIA` `NAME` from `_rendition_name` for `Audio` and `Subtitle`) and prefers `cdn=vod-ap-*` URLs over `cdn=vod-ak-*` alternates within each group while keeping tracks that have no `vod-ap-*` counterpart (#161).
- No ad-removal or `OnSegmentFilter` hook is needed.

## Configuration

- `config.yaml`: `endpoints` (`home`, `show`, `movie`, `episode`, `episodes`, `playables`, `search`, `purchases`, `lookup`).
- Private `services.ATVP` and global keys: optional `default_country` and `default_language` (via `service_default`, #551), `media-user-token` and `itua` cookies in `directories.cookies`, and a PlayReady or Widevine CDM in `cdm.ATVP`.

## Errors

| Raised | When |
| --- | --- |
| `RuntimeError` | `_reject_session` on HTTP `401` (re-export cookies), third-party punchout-only or unentitled title in `get_tracks`, missing `"redownload"` offer in `_itunes_playback`, missing `_playback` entry in `_licence`, or a non-outage `4xx` on the media playlist in `_pssh_uri` (status only, #627) |
| `ProviderUnavailableError`, `ProviderTransportError` | Media playlist `429`, `5xx`, or network failure (retryable), or proxy/TLS fault, in `_pssh_uri` via `provider_http.request`, without the playlist URL (#627) |
| `ValueError` | Invalid URL/ID or search query in `get_titles`, missing `itua`/`media-user-token` cookies, missing/invalid `serialized-server-data`, off-`apple.com` `_credentials` target, `404` across all content types, `id`/`showId` or episode-count mismatch, missing PlayReady or Widevine URI, non-zero licence `status` (#593), or a `3xx` reply to the licence `POST` (#627) |
| `TypeError` | `_alternate_key` receives a track outside `Video`, `Audio`, or `Subtitle` |
| `requests.HTTPError` | Non-`401` (and non-`404` where probed) HTTP failures via `raise_for_status()` |

## Invariants and gotchas

- Keep `_developer_token` and `_user_token` off `self.session.headers` and keep `_guard_account_token` installed, because `HLS` and segment downloads share `self.session` against non-Apple CDN hosts and `requests` only strips `Authorization` (not `media-user-token` or `http://` same-host cookies) on redirects (#101, #109).
- Never treat `isEntitledToPlay: true` as sufficient on its own: linked third-party apps (Paramount+, SBS, Binge) set `isEntitledToPlay: true` with `punchoutUrls` and no streamable assets, so `get_titles`, `get_tracks`, and `search` must all check `_is_streamable` (`isItunes is True` or `_has_hls_assets`), and `get_titles` must fail closed to `[]` when `playables` are empty (#532, #533).
- Subscription and channel licences require `isExternal: True` (failing with `-1002` if `False`), whereas iTunes purchases (`isItunes: True`) carry no `assets`, resolve HLS from `itunesMediaApiData.personalizedOffers` (`kind == "redownload"`), and require `isExternal: False` against `MZPlayLocal.woa/wa/fpsRequest` (failing with `-1020` if `True`, #528).
- `search` must pass `pfm="appletv"` rather than `api_params["pfm"]` (`"web"`) so owned iTunes titles appear in results, and `_entitled_playable` must fetch `endpoints.show` for `Show` containers because `endpoints.playables` returns only the smart default episode and misses partially owned iTunes seasons (#532).
- `_prefer_apple_cdn` must include `_rendition_name` (`track.data["hls"]["media"].name`) in `_alternate_key` so commentary tracks with matching language/codec/bitrate are not dropped as CDN duplicates, and `get_tracks` must pass `manifest_url=tracks.manifest_url` when rebuilding `Tracks` (#161, #338).
- `_episodes` breaks on an empty page and enforces `fetched == total` (`totalEpisodeCount`) and `episode["showId"] == self.title_id` so truncated pagination or cross-show responses fail loudly (#338, #393), and `_year` converts millisecond `releaseDate` in `MELBOURNE` (`Australia/Melbourne`).
- The licence `POST` sends `allow_redirects=False` and fails on any `3xx`, because `requests` resends the body on a `307` or `308` and `_guard_account_token` strips only headers and cookies; a Widevine challenge without privacy mode identifies the device (#627).
- `_pssh_uri` reports a failed media-playlist fetch by status alone, raised outside any `except`, because `requests` quotes the whole playlist URL, signed query included, in `HTTPError` and transport errors (#627).
- `_licence` validates per-key `status` through `_PAYLOAD.integer` before `LICENCE_STATUS_REASONS` lookup so malformed upstream values cannot raise `TypeError` or echo raw text into errors (#593).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_atvp.py` | Service load, `parse_title`, cookie domain checks, wire-level token and redirect stripping, `get_titles` pagination and iTunes season/episode entitlement filtering, `search` and `"purchases"` lookup, `_prefer_apple_cdn`, subscription and iTunes `get_playready_license` (`isExternal` and `LICENCE_STATUS_REASONS`), Widevine key-system selection, plain challenge, and redacted refusals, unfollowed licence redirects, URL-free media-playlist failures, artwork, and `default_country`/`default_language` |

Run: `uv run --group test pytest ATVP/tests`.
