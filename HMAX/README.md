# HMAX: HBO Max

`HMAX` resolves on-demand movies, series, limited series, and authenticated catalogue search from HBO Max (`hbomax.com` and `max.com`), using Australian regional defaults from `ace_region` and `time_zone` in `config.yaml`.
It authenticates with a paired Android TV bearer stored in `session_file` or with exported browser `st` cookies.
Media delivery uses `DASH` manifests protected by Widevine or PlayReady.
User setup: [README](../README.md#hmax).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `class HMAX`, `raise_for_status`, `playready_max_security_level`, `parse_title`, paired and cookie auth, `search`, `get_titles`, `get_tracks`, `get_chapters`, and DRM licence hooks. |
| `pairing.py` | `DevicePairing` (`PAIRING_TIMEOUT`, `POLL_INTERVAL`, `REQUEST_TIMEOUT`), driving `discomax.com` anonymous token, bootstrap, `/authentication/linkDevice/initiate`, and `/authentication/linkDevice/login` polling. |
| `config.yaml` | Checked-in `endpoints`, base `headers`, `ace_region`, `ace_tier`, `ace_flags`, `time_zone`, `pairing` settings, and `device` (`headers` and `playback`). |

## Flow

1. **Authenticate.** `authenticate` calls `super().authenticate` and checks `services.HMAX.session_file`.
   Without `session_file`, `_authenticate_cookies` extracts the `st` cookie (plus optional `session` cookie UUID via `_session_device_id`) and validates it in `_install_authentication` (`POST` `bootstrap` with `timeout=REQUEST_TIMEOUT` to capture `x-wbd-session-state`).
   With `session_file`, `_ensure_fresh_paired_session` locks `SessionStore`, checks any saved `token`, `device_id`, and `expires_at` via `_session_identity` and `_install_authentication`, falls back to cookies or `_pair_interactively` (`DevicePairing.start` then `wait_for_approval` on `DevicePairing.poll`) when needed, and writes new pairings via `SessionStore.write`.
   Every later API and licence call goes through `_authenticated_request`, which checks expiry beforehand and, on paired `_authentication_rejected`, calls `_ensure_fresh_paired_session` with `force=True` and `rejected_token` and retries once (#252, #288).
2. **Resolve titles.** `get_titles` rejects `self.content_type == "query"` and fetches `content`.
   `_title_name` reads `title` from the `-blueprint-page` item or falls back to `name` on the matching `("show", self.content_id)` item (#599).
   For `show`, `_other_seasons` finds the `seasonNumber` collection filter, skips `initiallySelectedOptionIds`, fetches `collection` for each remaining `pf[seasonNumber]`, reads `itemsTotalPages` from `meta`, and iterates `range(2, total_pages + 1)` with `page[items.number]` (#427), returning `Series` of `EPISODE` items.
   For `movie` and `standalone`, `get_titles` selects the first playable `video` belonging to `content_id` whose `_video_type` is neither `TRAILER` nor `EXTRA` (#217) and returns `Movies`.
3. **Discover tracks.** `get_tracks` posts `_playback_body` via `json_factory` to `playback`.
   From the `videos` entry whose `type` is `"main"`, it sets `title.language` from `defaultAudioSelection`, stores `annotations` in `title.data`, parses the primary `manifest` `url` (#112) with `DASH.from_url` and `to_tracks`, and records `licenseUrl` in `track.data["hmax_license_url"]` on each track.
4. **Licence.** `get_widevine_license` (`application/octet-stream`) and `get_playready_license` (`text/xml`) call `_license`, which posts raw `challenge` bytes through `_authenticated_request` to `track.data["hmax_license_url"]`, checks `raise_for_status`, and returns `response.content`.
5. **Chapters.** `get_chapters` reads `annotations` from `title.data`, maps `secondaryType` `"intro"` to `"Intro"` and `type` `"end-credits"` to `"Credits"` at `start` seconds with unnamed `None` end markers at `end` seconds, and deduplicates markers keyed by `Chapter(float(start)).timestamp` (#337).
6. **Search.** `search` (`ANONYMOUS_SEARCH` is not set) resolves the `search-page-rail-results` collection ID from `search_page` (`_search_collection_id`), queries `search` with `pf[query]`, filters targets whose canonical `route` round-trips `parse_title`, and yields one 25-result page via `make_search_result` (#154, #547).

## Title references

Accepted shapes in `HMAX.parse_title` (`HOSTS`, `CONTENT_TYPES`, `CONTENT_TYPE_ALIASES`):

- Shorthand `show/<id>`, `movie/<id>`, `standalone/<id>`, or `mini-series/<id>` (aliased to `show`, #446) where `<id>` matches `[A-Za-z0-9-]{4,}`, such as `show/93ba22b1-833e-47ba-ae94-8ee7b9eefa9a`.
- HTTPS URLs on `hbomax.com`, `www.hbomax.com`, `play.hbomax.com`, `max.com`, `www.max.com`, or `play.max.com` ending in `/<type>/<id>` (optional locale prefix), such as `https://www.hbomax.com/de/de/movie/80bc4915-c826-499f-9961-b422b17559b6` or `https://play.hbomax.com/mini-series/396999a6-3fff-4af3-802b-10c46d10deff`.

`__init__` keeps non-URL free text (including titles with colons or an `HTTP:` prefix without `http://`, `https://`, or a host, #154) with `self.content_type` set to `"query"` for `search`, while `get_titles` raises `ValueError` on `"query"`.
Rejected shapes include bare UUIDs without a type prefix, URLs with a trailing slug segment after the ID, `/series/`, `/watch/`, `/episode/`, and `http://` URLs.

## Authentication and session

- `AUTH_METHODS` is `("pairing", "cookies")`, and credentials are unused.
  Without `session_file`, `authenticate` uses `st` cookies only.
  With `session_file`, unexpired saved pairing wins, where a bootstrap rejection or `expires_at != cls._token_expiry(token)` (#414) triggers `_reject_saved_session` to try retained `st` cookies before re-pairing (#288, #337), whereas a missing or expired `session_file` on an interactive run pairs first before trying cookies (#337).
- `services.HMAX.session_file` uses `SessionStore.from_config("HMAX")` (`required=True` when accessed, `recover_corrupt` `False`) and stores `device_id`, `expires_at` (JWT `exp`), and `token`.
  Paired bearers have no refresh endpoint, so `HMAX` reuses the JWT until `TOKEN_EXPIRY_MARGIN` (60s before `expires_at`) and then re-pairs under `SessionStore.lock` (`SESSION_LOCK_TIMEOUT_SECONDS` default 1860s, #513), writing with `strict=False` (#415).
- `DevicePairing.start` requests an anonymous token at `/token`, posts `/session-context/headwaiter/v1/bootstrap`, and posts `/authentication/linkDevice/initiate` for six-digit `linkingCode` and `targetUrl` (`https://www.hbomax.com/signin`, validated against `hbomax.com` and `max.com`).
  `wait_for_approval` polls `DevicePairing.poll` every `POLL_INTERVAL` (5s) for `PAIRING_TIMEOUT` (600s), where `poll_request` returns `None` on HTTP `204` or transient outages, returns the token payload on HTTP `200`, and raises `ValueError` on other HTTP statuses or `ProviderTransportError` on proxy or TLS faults (#337, #514).
- Under `NoUserBridge`, unexpired saved pairings restore directly, and when `session_file` is missing, expired, or rejected, `_ensure_fresh_paired_session` catches the `ensure_user_present` `RuntimeError` to fall back to valid `st` cookies or re-raises without contacting `discomax.com` (#331, #337).

## Tracks and DRM

- `get_tracks` fetches MPEG-DASH (`DASH.from_url`) from primary `manifest` `url` rather than `fallback` `manifest` `url` (which caps streams at 720p AVC, #112), re-raises `RequestException` as URL-free `ValueError` (#337), and replaces a parser `ValueError` or `SyntaxError` from `from_url` or `to_tracks` with a `ValueError` naming only the exception type, with nothing chained (#641).
- `self.drm_system` selects `"playready"` when `is_playready_cdm` is true and `"widevine"` otherwise, advertising `width` and `height` `h265` and `h264` (`dolbyvision8`, `hdr10plus`, `hdr10`, `hlg`, `mlp`) from `device` (`playback`, #112).
  `playready_max_security_level` maps declared `3000` to `"sl3000"`, `2000` to `"sl2000"`, and `150` through `1999` to `"sl150"`, keeping unrecognized or undeclared values (including `3` from `CustomRemoteCDM`) at `"sl2000"` (#112, #124, #128).
- `get_titles` sets `language=Language.get("en")` on `Movie` and `Episode`, and `get_tracks` updates `title.language` from `defaultAudioSelection` before `to_tracks`, with no segment or period filter.

## Configuration

- `config.yaml`: `endpoints` (`bootstrap`, `collection`, `content`, `playback`, `search_page`, `search`), `headers`, `ace_region`, `ace_tier`, `ace_flags`, `time_zone`, `pairing` (`base_url`, `realm`, `headers`), and `device` (`headers` and `playback` keys `app_bundle`, `platform`, `device_type`, `make`, `model`, `browser`, `browser_version`, `os_name`, `os_version`, `player_sdk`, `player_version`, `media_engine`, `media_engine_version`, `width`, `height`).
- Private `services.HMAX` keys: `session_file` (optional absolute `0600` path outside the repository) and optional `default_language` read via `service_default` to override `x-wbd-preferred-language` (#551).

## Errors

| Raised | When |
| --- | --- |
| `ProviderUnavailableError` | `raise_for_status` (`raise_if_outage`) or `DevicePairing._request` hits HTTP `429` or `5xx` or a transient outage, so callers retry. |
| `ProviderTransportError` | `DevicePairing` hits a proxy, TLS, or invalid-URL fault in `request` or `poll_request`, so callers rotate proxies or abort. |
| `HTTPError` | `raise_for_status` sees a non-outage `4xx` response, formatting status and standard reason phrase without the request URL (#595). |
| `UnsafeSessionFileError` | `session_file` or its `.lock` fails `SessionStore` regular-file, owner, or `0600` checks, requiring permission repair. |
| `SessionFileBusyError` | Another run holds `.lock` past `SESSION_LOCK_TIMEOUT_SECONDS` (`SessionFileLockError` if `.lock` cannot be opened), so callers retry later. |
| `RuntimeError` | `NoUserBridge` blocks interactive pairing (`ensure_user_present`) and no valid `st` cookie fallback is available. |
| `TimeoutError` | `wait_for_approval` expires after `PAIRING_TIMEOUT` (600s) without user approval. |
| `TypeError` | Non-dict `headers` argument is passed to `_authenticated_request`. |
| `ValueError` | Invalid title or `"query"` in `get_titles`, missing or rejected `st` cookie, corrupt `session_file`, untyped season episode, bad payload or URL, or failed manifest fetch or parse. |

## Invariants and gotchas

- Call `raise_for_status` instead of `response.raise_for_status()`, which leaks signed `auth=` licence URLs and omits HTTP/2 reason phrases that `responses` from `http.client` backfills so `401` and `403` still classify as `AUTH_FAILED` (#595).
- Keep `_api_headers` off `self.session.headers` so CDN manifest and segment requests never carry `Authorization` (#35), and pass `json_factory` to `_authenticated_request` whenever a body embeds `self.device_id` so peer-session adoption or cookie fallback rebuilds it (#252).
- `_authentication_rejected` triggers repair or cookie fallback only on HTTP `401`, or HTTP `400` or `403` with `invalid.token` in `errors`, leaving bare `403` responses (including licence `403`) and codes like `not.entitled` or `region.blocked` untouched (#252, #288).
- `_rejected_paired_tokens` records rejected bearers in memory so an `OSError` during `SessionStore.write` that leaves the old token on disk cannot trick a later recovery into adopting that rejected file as a peer repair (#415).
- `_other_seasons` stops at `itemsTotalPages` from page 1 because pages past the end return HTTP `200` with no `meta`, while the opening season (`initiallySelectedOptionIds`) comes unpaginated from `content` (#427).
- Image IDs such as `i:0` restart in every `content` and season reply, so `_other_seasons` returns one item list per reply and `get_titles` resolves each episode's still against its own reply and the series poster against `content`, never against a merged map (#572).
- A playable `video` without `videoType` raises `ValueError` when it comes from a `pf[seasonNumber]` fetch (every item there is an episode, #495), whereas untyped playable items in `content` may be show extras and are skipped (#217).
- HBO Max types movie catalogue entries `"show"`, so `_title_name` falls back to `("show", self.content_id)` when `-blueprint-page` is absent (#599), and movie selection skips `TRAILER` and `EXTRA` items and `null` `edit` relations (#217).
- `_episode` omits `air_date` and `year` because Unshackle switches episode filenames from `SxxExx` to date naming whenever `air_date` is set (#337).
- The `search` collection ignores all page, offset, and size parameters, capping `search` at one 25-result page (#154).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_hmax.py` | Service discovery, `parse_title`, cookie auth, show and multi-page season `get_titles`, untyped-episode and extra handling, movie filtering, title naming, DASH `get_tracks`, `playready_max_security_level`, licences, chapters, `search` (`tests/fixtures/search_results_chernobyl.json`), artwork, and URL-redacted `raise_for_status`. |
| `tests/test_hmax_pairing.py` | `DevicePairing` initiate and poll contract, transport fault classification, saved-session reuse, expiry and mismatched-expiry recovery, mid-run `401` and `invalid.token` repair, peer-session adoption, `st` cookie fallback, `_rejected_paired_tokens`, and `NoUserBridge` handling. |

Run: `uv run --group test pytest HMAX/tests`.
